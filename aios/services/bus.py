"""The service bus: the router and the assembly behind every method.

`Bus` owns two things. The first is routing - `dispatch` decides which domain owns a call,
and the namespace facades (`run`, `schedule`, `team`, each in its own package) turn a
method name into a call on that domain. The second is assembly: constructing every service
in one place, holding the model gateway seam, and the reference-validity checks that decide
whether a run's sources are still authorized.

Executing a run is not here. The step router, the model and child-run calls, and the
executors behind them live in `agent/runs`, so `Bus.step` is only the seam the engine calls.
Everything else in `aios/services` is an independently callable service that this bus wires
together but does not reimplement.
"""
import json

from ..agent import definitions
from ..agent.runs.engine import Runs
from ..agent.runs.router import Router
from ..agent.skills import Skills
from ..agent.tools.registry import Tools
from ..infra.errors import AiosError, require
from ..models.context import build_context
from ..models.gateway import InProcessModelGateway
from ..policy import Assets, permit, uid
from .evaluation.evaluation import Evaluations
from .extensions.extensions import Extensions
from .isolate.code import CodeSandbox
from .knowledge.documents import Documents
from .learning import Learning
from .mcp import MCP
from .memory import Memory
from .recording import Recorder
from .run import Run
from .schedule import Schedule
from .schedule.scheduler import Scheduler
from .team import Team


class Bus:
    def __init__(self, core, model_gateway=None):
        self.core, self.store = core, core.store
        self.assets = Assets(self.store)
        self.run = Run(self)
        self.schedule = Schedule(self)
        self.team = Team(self)
        self.router = Router(self)
        # The one seam between this layer and the model layer. Constructed here rather
        # than reached for as `core.runtime` so the run layer's dependency on the model
        # layer is a named, replaceable thing.
        self.model_gateway = model_gateway or InProcessModelGateway(core.runtime)
        self.memory = Memory(self)
        self.documents = Documents(self)
        # The controlled-code boundary is wired here so the Agent layer reaches it through
        # `platform.code` at runtime, never by importing a service (tests/test_layering.py).
        self.code = CodeSandbox()
        self.tools = Tools(self)
        self.skills = Skills(self)
        self.mcp = MCP(self)
        self.runs = Runs(self)
        self.scheduler = Scheduler(self)
        self.learning = Learning(self)
        self.recorder = Recorder(self)
        self.evaluations = Evaluations(self)
        self.extensions = Extensions(core.extension_root, self.skills, self.tools)
        # No built-in Skills ship in code any more. A Skill is the method layer and is
        # authored as Markdown, and a DAG is a Workflow - neither belongs hardcoded in a
        # release. Both come from the extension root or an application registration.
        core.sessions.refs_valid = self.refs_valid
        core.sessions.cancel_pending = self.cancel_pending
        core.sessions.pause_pending = lambda app, run_id: self.runs.pause(app, run_id) if run_id.startswith("run.") else self.cancel_pending(app, run_id)
        core.runtime.on_delta = self.model_delta
        core.runtime.sources_valid = self.refs_valid

    def model_delta(self, task_id, chunk):
        row = self.store.db.execute("SELECT context FROM task_context WHERE task_id=?", (task_id,)).fetchone()
        if row:
            context = json.loads(row[0])
            run_id = context.get("run_id")
            if run_id:
                self.runs.event(run_id, "model.delta", {"text": chunk})

    def resolve_workflow(self, app, workflow_id):
        """Resolve a Workflow reference from an Agent definition or a run request.

        A reference is either an id of a registered Workflow asset, or the name of a
        document in the external workflow root. Both return one shape, including a ready
        provenance ref so `refs_valid` can re-check it later: an asset ref is validated
        against `platform_assets`, a root document against the file's own digest.
        """
        asset = None
        try:
            asset = self.assets.row(app, "workflow", workflow_id)
        except AiosError:
            document = self.core.workflow_root.get(workflow_id)
            require(document is not None, "NOT_FOUND",
                    "workflow not found as an asset or in the workflow root: " + str(workflow_id))
            return {"id": document["name"], "name": document["name"], "owner": "system",
                    "source": "workflow-root", "path": document["path"],
                    "definition": document["definition"], "digest": document["digest"],
                    "ref": {"kind": "workflow", "id": document["name"],
                            "digest": document["digest"]}}
        return {"id": asset["id"], "name": asset["name"], "owner": asset["owner"],
                "source": "asset", "definition": json.loads(asset["definition"]),
                "digest": asset["digest"],
                "ref": {"kind": "asset", "asset_kind": "workflow", "id": asset["id"],
                        "digest": asset["digest"]}}

    def workflow_validator(self, definition):
        from ..agent.definitions import dag
        dag(definition)
        self.tools.validate_workflow(definition)
        return definition

    @staticmethod
    def handles(method):
        return method.startswith(("run.", "schedule.", "memory.", "rag.", "tool.", "callable.", "skill.", "agent.", "team.", "orchestrator.", "mcp.", "context.", "evaluation.", "learning.", "dataset.", "knowledge.collection.", "knowledge.document.")) or method in (
            "knowledge.ingest", "knowledge.index_document", "knowledge.retrieve", "workflow.register", "workflow.list", "workflow.definition", "workflow.share", "workflow.revoke", "workflow.run")

    def dispatch(self, app, method, params):
        """Route one platform method. Order matters: asset actions shadow run methods.

        Each branch delegates to a focused method; this function only decides which
        domain owns the call, so adding a method means extending one domain helper.
        """
        if method.startswith("run."):
            return self.run.handle(app, method, params)
        if method.startswith("schedule."):
            return self.schedule.handle(app, method, params)
        if method.startswith("memory."):
            return self._memory(app, method, params)
        if method.startswith("knowledge.") or method.startswith("rag."):
            return self._knowledge(app, method, params)
        if method in ("learning.preferences", "learning.hint", "learning.forget"):
            # Learning is installation-scoped and advisory. It is exposed read-mostly:
            # an application may read its own preferences and forget them, but nothing
            # here lets it write a signal directly - signals come from run outcomes only.
            handler = {"learning.preferences": self.learning.preferences,
                       "learning.hint": lambda a, p: self.learning.hint(a, p.get("signal")),
                       "learning.forget": lambda a, p: self.learning.forget(a)}[method]
            return handler(app, params)
        if method == "context.build":
            return self.context(app, params)
        # Callable actions resolve to the tool registry, not to the asset table, so they
        # must stay ahead of the generic asset routes below. `tool.*` is the transitional
        # alias of `callable.*` (contracts/00-glossary.md): same gate, same assets, same
        # result, so an SDK written against either name behaves identically.
        if method in ("callable.invoke", "tool.invoke", "callable.list", "tool.list",
                     "callable.get", "tool.get", "callable.import_mcp", "tool.import_mcp"):
            return self._tool(app, method, params)
        if method in ("skill.execute", "agent.run", "team.run", "workflow.run"):
            return self._asset_run(app, method, params)
        if method == "orchestrator.run":
            return self._orchestrator_run(app, params)
        if method == "evaluation.run":
            permit(app, "agent.run")
            # A dataset is resolved here rather than inside the run, so an unreadable or
            # revoked dataset fails the submission instead of burning a run.
            if params.get("dataset_id") is not None:
                self.evaluations.dataset_cases(app, params)
            return self.runs.submit(app, "evaluation", params)
        if method == "evaluation.result":
            return self.evaluations.result(app, params)
        if method == "evaluation.trend":
            return self.evaluations.trend(app, params)
        if method == "evaluation.compare":
            return self.evaluations.compare(app, params)
        if method in ("team.send", "team.messages"):
            return self.team.handle(app, method, params)
        if method.startswith("mcp."):
            return self._mcp(app, method, params)
        # `callable` is the canonical asset kind; `tool` is the transitional alias and
        # resolves to the same rows, the same permissions and the same assets.
        if method.split(".")[0] in ("tool", "callable", "skill", "agent", "workflow", "team", "dataset"):
            return self._asset_method(app, method, params)
        raise AiosError("METHOD_NOT_FOUND", "unknown platform service method")

    def _memory(self, app, method, params):
        action = method.split(".")[1]
        if action == "extract":
            permit(app, "ai.generate", "memory.write")
            return self.runs.submit(app, "memory_extract", params)
        if action == "get":
            return self.memory.get(app, params.get("memory_id"))
        require(action in ("remember", "query", "share", "forget"), "METHOD_NOT_FOUND", "unknown memory method")
        return getattr(self.memory, action)(app, params)

    def _knowledge(self, app, method, params):
        if method == "knowledge.collection.create":
            return self.documents.create(app, params)
        if method == "knowledge.collection.list":
            return self.documents.list(app)
        if method == "knowledge.collection.share":
            return self.documents.share(app, params)
        if method == "knowledge.document.get":
            return self.documents.get(app, params)
        if method == "knowledge.document.delete":
            return self.documents.delete(app, params)
        if method == "knowledge.ingest":
            self.documents.collection(app, params.get("collection_id"), True)
            return self.runs.submit(app, "ingest", params)
        if method == "knowledge.index_document":
            permit(app, "ai.embed")
            self.documents.document(app, params.get("document_id"), True)
            return self.runs.submit(app, "index", params)
        if method in ("rag.retrieve", "knowledge.retrieve"):
            return self.runs.submit(app, "retrieve", params)
        require(method == "rag.answer", "METHOD_NOT_FOUND", "unknown knowledge method")
        permit(app, "ai.generate")
        return self.runs.submit(app, "rag", params)

    def _tool(self, app, method, params):
        """Callable actions. `callable.*` is canonical; `tool.*` is its alias."""
        action = method.split(".", 1)[1]
        if action == "invoke":
            # The filled arguments (DDS-022) go into the run's request, so the idempotency
            # fingerprint is stable between "omitted" and "explicitly equal to the default",
            # and a resumed step_tool reads back exactly what was validated here.
            _, _, filled = self.tools.prepare(app, params.get("tool_id"), params.get("arguments", {}))
            return self.runs.submit(app, "tool", {**params, "arguments": filled})
        if action == "list":
            return self.tools.list(app)
        if action == "get":
            permit(app, "tool.read")
            return self.tools.get(app, params.get("tool_id"))
        require(action == "import_mcp", "METHOD_NOT_FOUND", "unknown callable method")
        permit(app, "tool.register")
        self.mcp.config(app, params.get("server_id"))
        return self.runs.submit(app, "mcp", {**params, "method": "tools/list", "import_tools": True})

    def _asset_run(self, app, method, params):
        """Submit a run for a registered Skill/Agent/Team/Workflow, or an inline DAG."""
        kind = method.split(".")[0]
        if params.get(kind + "_id"):
            if kind == "skill":
                self.skills.get(app, params["skill_id"])
                if method == "skill.execute":
                    self.skills.prepare(app, params["skill_id"], params.get("input", {}))
            elif kind == "workflow":
                # Resolved through the same path the run harness uses, so a document in
                # the external root is accepted here as well as a registered asset.
                self.resolve_workflow(app, params["workflow_id"])
            else:
                self.assets.row(app, kind, params[kind + "_id"])
        else:
            require(kind == "workflow" and isinstance(params.get("definition"), dict), "INVALID_ARGUMENT", "registered asset ID required")
            self.workflow_validator(params["definition"])
        return self.runs.submit(app, kind, params)

    def _orchestrator_run(self, app, params):
        """Validate an inline orchestration before handing it to the run engine.

        The engine is still the authoritative door (a caller can use generic `run.submit`
        with `kind=orchestrator`), but resolving the referenced agents here means an
        unreadable, revoked or tool-bearing planner fails the submission instead of
        spending a run and queuing children that cannot execute.
        """
        require(params.get("orchestrator_id") is None, "NOT_SUPPORTED",
                "orchestration definitions are inline; registered orchestrator assets are not supported")
        if not params.get("idempotency_key"):
            # The method's key is optional. An omitted key means "this call is a new
            # orchestration", so the platform supplies a unique one; a caller that wants a
            # replay-safe submission passes its own.
            params = {**params, "idempotency_key": "orchestrator." + uid()}
        require("session_id" not in params, "NOT_SUPPORTED",
                "orchestration does not accept a session")
        definition = params.get("definition")
        definitions.orchestrator(definition)
        agents = {}
        for agent_id in [definition["planner_agent_id"], *definition["worker_agent_ids"],
                         definition["reviewer_agent_id"],
                         definition.get("synthesizer_agent_id")]:
            if agent_id and agent_id not in agents:
                agents[agent_id] = json.loads(
                    self.assets.row(app, "agent", agent_id)["definition"])
        # Planner and Reviewer reason over text only. A tool-bearing reviewer could act
        # during "review", and a tool-bearing planner could bypass the worker allowlist.
        for agent_id in (definition["planner_agent_id"], definition["reviewer_agent_id"]):
            agent = agents[agent_id]
            require(not any(agent.get(field) for field in ("tools", "skills", "workflows")),
                    "INVALID_ARGUMENT",
                    "planner and reviewer agents must not declare tools, skills or workflows")
        return self.runs.submit(app, "orchestrator", params)

    def _mcp(self, app, method, params):
        if method == "mcp.servers":
            return self.mcp.list(app)
        if method == "mcp.close":
            self.mcp.config(app, params.get("server_id"))
            self.mcp.disconnect(owner=app["id"], server_id=params["server_id"])
            return {"closed": True}
        require(method in ("mcp.request", "mcp.discover"), "METHOD_NOT_FOUND", "unknown mcp method")
        self.mcp.config(app, params.get("server_id"))
        request = {**params, "method": "tools/list"} if method == "mcp.discover" else params
        return self.runs.submit(app, "mcp", request)

    def _resolve_prompts(self, app, kind, params):
        """Inline prompt documents at registration so the asset digest pins the prompt.

        Resolution order is app-signed-release first, then the platform prompt root, which
        lets an application override a platform default only with code that was signed.
        Doing this here (not at run time) keeps the run path free of file I/O and means an
        edited prompt invalidates the asset version instead of drifting silently.
        """
        references = [("system_md", "system_prompt")]
        if kind == "workflow":
            references.append(("workflow_md", "workflow_prompt"))
        definition = params.get("definition")
        if not isinstance(definition, dict):
            return params
        resolved = dict(params)
        provenance = []
        for source_field, target_field in references:
            reference = definition.get(source_field)
            if not reference:
                continue
            document = self.core.prompts.resolve(reference, app)
            definition = {**definition, target_field: document["text"]}
            provenance.append({"field": target_field, "path": document["path"],
                               "origin": document["origin"], "digest": document["digest"],
                               "meta": document["meta"]})
        if not provenance:
            return params
        resolved["definition"] = {**definition, "prompt_provenance": provenance}
        return resolved

    def _asset_method(self, app, method, params):
        """Register, inspect, share and revoke versioned Skill/Agent/Team/Workflow/Callable assets."""
        kind, action = method.split(".")
        # The alias maps onto the same table, permissions and validator as `tool`.
        kind = "tool" if kind == "callable" else kind
        validator = {"tool": self.tools.validate, "skill": self.skills.validate, "agent": definitions.agent,
                     "workflow": self.workflow_validator, "team": definitions.team,
                     "dataset": definitions.dataset}[kind]
        if action == "register":
            definition = self._compile_definition(app, kind, params)
            self._check_declared_budget(app, kind, definition.get("definition", {}))
            return self.assets.put(app, kind, definition, validator)
        if action == "catalog":
            require(kind == "skill", "METHOD_NOT_FOUND", "catalog is a Skill method")
            return self.skills.catalog(app)
        if action in ("get", "definition"):
            permit(app, kind + ".read")
            return self.skills.get(app, params["skill_id"]) if kind == "skill" else self.assets.get(app, kind, params.get(kind + "_id"))
        if action == "list":
            permit(app, kind + ".read")
            return self.skills.list(app) if kind == "skill" else self.assets.list(app, kind)
        if action == "share":
            if kind == "skill":
                require(self.skills.get(app, params["skill_id"])["owner"] != "system", "PERMISSION_DENIED", "built-in skills cannot be shared")
            return self.assets.share(app, kind, params.get(kind + "_id"), params.get("readers", []))
        if action == "revoke":
            if kind == "skill":
                require(self.skills.get(app, params["skill_id"])["owner"] != "system", "PERMISSION_DENIED", "built-in skills cannot be revoked")
            return self.assets.revoke(app, kind, params.get(kind + "_id"))
        raise AiosError("METHOD_NOT_FOUND", "unknown platform service method")

    @staticmethod
    def _check_declared_budget(app, kind, definition):
        """Refuse a DAG whose declared per-node token budgets cannot fit the installation.

        This is what makes automatic decomposition affordable. If a workflow's nodes already
        add up to more than the installation allows, then running them once already needs
        more than the budget, and a plan that runs each of them several times is not a
        recovery strategy - it is a larger bill than the one that got truncated.

        Only what the author actually declared is summed. Nodes that say nothing keep the
        existing default, and the runtime charge still guards those; this check is for the
        case where the author *did* write numbers down and they do not add up.
        """
        if kind != "workflow":
            return
        declared = 0
        for node in definition.get("nodes", []) if isinstance(definition, dict) else []:
            if not isinstance(node, dict) or node.get("kind") != "model":
                continue
            value = (node.get("params") or {}).get("max_tokens")
            if isinstance(value, int) and not isinstance(value, bool):
                declared += value
        if declared == 0:
            return
        ceiling = (app["manifest"].get("resources", {}).get("ai", {}) or {}).get("max_tokens")
        if ceiling is None:
            # No installation ceiling declared, so there is nothing to compare against; the
            # runtime budget remains the only bound and will refuse the run if it is too small.
            return
        require(declared <= ceiling, "INVALID_ARGUMENT",
                "declared node output budgets total %d tokens, above this installation's "
                "resources.ai.max_tokens of %d" % (declared, ceiling))

    def _compile_definition(self, app, kind, params):
        """Accept either a `definition` object or Markdown `content`, returning params
        that carry a compiled `definition`.

        Markdown is the authoring form for Skills: it is the same reviewable document a
        system prompt already is. Workflows keep JSON, because a DAG is orchestration
        data rather than something a reviewer reads as prose.
        """
        if "content" not in params:
            return self._resolve_prompts(app, kind, params)
        require("definition" not in params, "INVALID_ARGUMENT",
                "give either Markdown content or a definition, not both")
        require(kind == "skill", "NOT_SUPPORTED",
                "Markdown content is a Skill authoring form; register a Workflow with a definition")
        require(isinstance(params["content"], str), "INVALID_ARGUMENT", "skill content must be Markdown text")
        from ..agent.skills.markdown import to_definition
        compiled = to_definition(params["content"].encode("utf-8"))
        return self._resolve_prompts(app, kind, {k: v for k, v in params.items() if k != "content"}
                                     | {"definition": compiled})

    def refs_valid(self, app, refs, seen=None):
        if not isinstance(refs, list) or len(refs) > 512:
            return False
        seen = set() if seen is None else set(seen)
        try:
            for ref in refs:
                require(isinstance(ref, dict), "INVALID_ARGUMENT", "invalid reference")
                key = (ref["kind"], ref["id"])
                require(key not in seen and len(seen) < 32, "SOURCE_REVOKED", "provenance cycle/depth")
                if ref["kind"] == "memory":
                    permit(app, "memory.read")
                    row = self.memory.row(app, ref["id"])
                    require(row["revision"] == ref["revision"], "SOURCE_REVOKED", "memory revision changed")
                    require(self.refs_valid(app, json.loads(row["provenance"]), seen | {key}), "SOURCE_REVOKED", "memory source invalid")
                elif ref["kind"] == "document":
                    permit(app, "knowledge.read")
                    row = self.documents.document(app, ref["id"])
                    require(row["revision"] == ref["revision"], "SOURCE_REVOKED", "document revision changed")
                elif ref["kind"] == "asset":
                    row = self.assets.row(app, ref["asset_kind"], ref["id"])
                    require(row["digest"] == ref["digest"], "SOURCE_REVOKED", "asset changed")
                elif ref["kind"] == "workflow":
                    # A document in the external workflow root: no asset row exists, so it
                    # is re-read from the root and compared by digest. Editing the file
                    # invalidates every run that pinned it.
                    document = self.core.workflow_root.get(ref["id"])
                    require(document is not None and document["digest"] == ref["digest"],
                            "SOURCE_REVOKED", "workflow document changed")
                elif ref["kind"] == "builtin":
                    row = (self.skills.builtins.get(ref["id"]) or self.tools.builtins.get(ref["id"])
                           or self.tools.external.get(ref["id"]))
                    require(row is not None and row["digest"] == ref["digest"], "SOURCE_REVOKED", "built-in extension changed")
                elif ref["kind"] == "permission":
                    permit(app, ref["id"])
                elif ref["kind"] == "artifact":
                    # An artifact this run produced. It exists precisely so that an output
                    # too large for the checkpoint is still attributable: without this the
                    # ref would be rejected as unknown and the run that wrote it would fail
                    # with SOURCE_REVOKED on its own output.
                    row = self.store.db.execute(
                        "SELECT id FROM artifacts WHERE id=? AND run_id=?",
                        (ref["id"], ref.get("run_id", ""))).fetchone()
                    require(row is not None, "SOURCE_REVOKED", "artifact not found for this run")
                else:
                    return False
            return True
        except (AiosError, KeyError, TypeError):
            return False

    def guard_task(self, app, task_id):
        row = self.store.db.execute("SELECT context FROM task_context WHERE task_id=?", (task_id,)).fetchone()
        if row:
            context = json.loads(row[0])
            require(self.refs_valid(app, context.get("refs", [])), "SOURCE_REVOKED", "session-derived task source invalidated")
            run_id = context.get("run_id")
            if run_id:
                run = self.store.db.execute("SELECT refs FROM runs WHERE id=?", (run_id,)).fetchone()
                require(run is not None and self.refs_valid(app, json.loads(run[0])), "SOURCE_REVOKED", "task context source no longer authorized")

    def cancel_pending(self, app, pending_id):
        if pending_id.startswith("run."):
            return self.runs.cancel({"id": app["id"], "user_id": app["user_id"]}, pending_id)
        return self.model_gateway.cancel(app, pending_id)

    def context(self, app, params):
        return build_context(self.memory, self.documents, self.core.sessions, self.store, app, params)

    def tick(self):
        self.memory.tick()
        # Schedules release before runs so a due occurrence is queued in the same tick.
        self.scheduler.tick()
        self.runs.tick()

    def close(self):
        self.runs.close()
        self.mcp.disconnect()

    def uninstall(self, installation_id):
        self.runs.suspend_owner(installation_id, False)
        self.mcp.disconnect(owner=installation_id)
        self.scheduler.uninstall(installation_id)
        self.learning.uninstall(installation_id)
        self.store.db.execute("DELETE FROM chunks WHERE document_id IN (SELECT id FROM documents WHERE owner=?)", (installation_id,))
        # reason_notes belongs here too. It was left out, so an uninstalled installation
        # kept every operator note it had ever written - rows nothing could read and
        # nothing counted against a quota.
        for table in ("eval_results", "documents", "collections", "memories", "platform_assets", "artifacts", "team_messages", "run_events", "runs", "reason_notes"):
            self.store.db.execute(f"DELETE FROM {table} WHERE owner=?", (installation_id,))

    def step(self, app, row, request, checkpoint):
        """The seam the engine calls. The router decides what one step of a run means."""
        return self.router.step(app, row, request, checkpoint)

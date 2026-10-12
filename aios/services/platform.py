"""Independently callable platform services and their shared durable execution harness."""
import json
import time

from ..agent import definitions
from ..models.gateway import InProcessModelGateway
from ..agent.runs.engine import Runs, WAIT, TERMINAL
from ..infra.errors import AiosError, integer, require, text
from .memory import Memory
from .mcp import MCP
from ..policy import Assets, digest, permit, schema_check, schema_validate
from .learning import Learning
from ..models.context import build_context
from .knowledge.documents import Documents, parse_document
from ..agent.skills import Skills
from ..infra.database.store import encode
from ..agent.tools.registry import Tools
from . import steps
from .extensions.extensions import Extensions
from .evaluation.evaluation import Evaluations
from .schedule.scheduler import Scheduler


class Platform:
    def __init__(self, core, model_gateway=None):
        self.core, self.store = core, core.store
        self.assets = Assets(self.store)
        # The one seam between this layer and the model layer. Constructed here rather
        # than reached for as `core.runtime` so the run layer's dependency on the model
        # layer is a named, replaceable thing.
        self.model_gateway = model_gateway or InProcessModelGateway(core.runtime)
        self.memory = Memory(self)
        self.documents = Documents(self)
        self.tools = Tools(self)
        self.skills = Skills(self)
        self.mcp = MCP(self)
        self.runs = Runs(self)
        self.scheduler = Scheduler(self)
        self.learning = Learning(self)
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
        return definition

    @staticmethod
    def handles(method):
        return method.startswith(("run.", "schedule.", "memory.", "rag.", "tool.", "callable.", "skill.", "agent.", "team.", "mcp.", "context.", "evaluation.", "learning.", "dataset.", "knowledge.collection.", "knowledge.document.")) or method in (
            "knowledge.ingest", "knowledge.index_document", "knowledge.retrieve", "workflow.register", "workflow.list", "workflow.definition", "workflow.share", "workflow.revoke", "workflow.run")

    def dispatch(self, app, method, params):
        """Route one platform method. Order matters: asset actions shadow run methods.

        Each branch delegates to a focused method; this function only decides which
        domain owns the call, so adding a method means extending one domain helper.
        """
        if method.startswith("run."):
            return self.run_api(app, method, params)
        if method.startswith("schedule."):
            return self.schedule_api(app, method, params)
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
            return self.team_api(app, method, params)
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
            self.tools.prepare(app, params.get("tool_id"), params.get("arguments", {}))
            return self.runs.submit(app, "tool", params)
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
            definitions.dag(params["definition"])
        return self.runs.submit(app, kind, params)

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
                     "workflow": definitions.dag, "team": definitions.team,
                     "dataset": definitions.dataset}[kind]
        if action == "register":
            return self.assets.put(app, kind, self._compile_definition(app, kind, params), validator)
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
        return self._resolve_prompts(app, kind, {k: v for k, v in params.items() if k != "content"}
                                     | {"definition": compiled})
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

    def run_api(self, app, method, params):
        run_id = params.get("run_id")
        if method == "run.submit":
            return self.runs.submit(app, params.get("kind", "model"), params.get("request", {}))
        if method == "run.list":
            return self.runs.list(app, params)
        if method in ("run.get", "run.cancel", "run.pause", "run.resume", "run.forget"):
            return getattr(self.runs, method.split(".")[1])(app, run_id)
        if method in ("run.events", "run.trace"):
            return self.runs.events(app, params)
        if method == "run.signal":
            return self.runs.signal(app, params)
        if method == "run.artifacts":
            row = self.runs.row(app, run_id)
            self.runs.view(app, row)
            result = []
            for artifact in self.store.db.execute("SELECT * FROM artifacts WHERE run_id=?", (run_id,)):
                valid = self.refs_valid(app, json.loads(artifact["refs"]))
                result.append({"id": artifact["id"], "name": artifact["name"], "content": json.loads(artifact["content"]) if valid else None, "redacted": not valid})
            return result
        if method == "run.replay":
            row = self.runs.row(app, run_id)
            require(row["state"] in TERMINAL, "INVALID_STATE", "replay requires a terminal run")
            # Recorded replay does not repeat effects or call a model.
            return {"mode": "recorded", "run": self.runs.view(app, row), "trace": self.runs.events(app, params)}
        raise AiosError("METHOD_NOT_FOUND", "unknown run method")

    def schedule_api(self, app, method, params):
        """Periodic schedules. A schedule holds no authority: it names a run kind, and the
        run is authorised by the owning installation's credential when it fires."""
        if method == "schedule.create":
            return self.scheduler.create(app, params)
        if method == "schedule.list":
            return self.scheduler.list(app, params)
        if method == "schedule.get":
            return self.scheduler.get(app, params)
        if method == "schedule.update":
            return self.scheduler.update(app, params)
        if method == "schedule.delete":
            return self.scheduler.delete(app, params)
        raise AiosError("METHOD_NOT_FOUND", "unknown schedule method")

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
    def _asset_definition(self, app, row, request, checkpoint, kind):
        """Resolve the definition a run should execute and pin its digest as a source ref."""
        asset_id = request.get(kind + "_id")
        if asset_id:
            if kind == "workflow":
                # A Workflow is either a registered asset or a document in the external
                # root; the resolver returns one shape from both, so this stays uniform.
                workflow = self.resolve_workflow(app, asset_id)
                self.runs.save(row, checkpoint, refs=[workflow["ref"]])
                return workflow["definition"]
            asset = self.assets.get(app, kind, asset_id)
            definition = asset["definition"]
            ref = {"kind": "asset", "asset_kind": kind, "id": asset_id, "digest": asset["digest"]}
            self.runs.save(row, checkpoint, refs=[ref])
        else:
            definition = request.get("definition")
            require(kind == "workflow" and isinstance(definition, dict), "INVALID_ARGUMENT", "asset not registered")
            definitions.dag(definition)
        return definition

    def _model(self, app, row, request, checkpoint, label, prompt, operation="generate", messages=None, tools=None):
        permit(app, "ai.embed" if operation == "embed" else "ai.generate")
        self.runs.save(row, checkpoint, row["state"], refs=[{"kind": "permission", "id": "ai.embed" if operation == "embed" else "ai.generate"}])
        pending = checkpoint.get("pending")
        if pending:
            require(pending.get("source") == "model" and pending.get("label") == label, "INVALID_STATE", "run pending step mismatch")
            task = self.model_gateway.get(app, pending["id"])
            if task["state"] in ("queued", "running"):
                return WAIT
            checkpoint.pop("pending", None)
            self.runs.save(row, checkpoint)
            require(task["state"] == "succeeded", (task.get("error") or {}).get("code", "MODEL_FAILED"), (task.get("error") or {}).get("message", "model request did not succeed"))
            return task["result"]
        category = request.get("model_category") or ("embedding" if operation == "embed" else "generation")
        profile = self.model_gateway.resolve_profile(app, category, request.get("model_profile"))
        identity = self.model_gateway.model_identity(profile)
        pins = checkpoint.setdefault("model_pins", {})
        require(profile not in pins or pins[profile] == identity, "VERSION_CONFLICT", "model profile changed during a run")
        pins[profile] = identity
        output_tokens = 0 if operation == "embed" else integer(request.get("max_tokens", 512), "max_tokens", 1, 4096)
        charge = {"model_calls": 1, "max_tokens": output_tokens}
        self.runs.charge(row, charge, check_only=True)
        # A node may ask for a longer model call than the 60s default, but never past the run deadline.
        wanted_timeout = integer(request["timeout_ms"], "timeout_ms", 100, 300000) if "timeout_ms" in request else 60000
        remaining = max(100, int((row["deadline"] - time.time()) * 1000))
        params = {"input" if operation == "embed" else "prompt": prompt, "max_tokens": max(1, output_tokens),
                  "idempotency_key": f"{row['id']}:{label}:{row['generation']}", "model_profile": profile,
                  "timeout_ms": min(wanted_timeout, remaining),
                  "stream": request.get("stream", False) if operation == "generate" else False}
        self.core.router["vehicle"].admit("compute.inference", row["priority"])
        # `messages` stays None when there is none: AIRuntime uses `is not None` to decide
        # between the single-prompt path and the messages path, and coercing it here would
        # silently move every plain model call onto generate_messages.
        task = self.model_gateway.submit(app, params, operation, messages=messages, tools=tools)
        self.runs.charge(row, charge)
        context = self.store.db.execute("SELECT context FROM task_context WHERE task_id=?", (task["id"],)).fetchone()
        self.store.db.execute("UPDATE task_context SET context=? WHERE task_id=?", (encode({**json.loads(context[0]), "run_id": row["id"]}), task["id"]))
        checkpoint["pending"] = {"source": "model", "id": task["id"], "label": label}
        self.runs.save(row, checkpoint, "waiting")
        self.runs.event(row["id"], "model.started", {"profile": profile, "model_identity": identity, "operation": operation, "output_token_reservation": output_tokens})
        return WAIT

    def _child(self, app, row, checkpoint, label, kind, params):
        children = checkpoint.setdefault("children", {})
        if label not in children:
            child = self.runs.submit(app, kind, params, parent=row, label=label)
            children[label] = child["id"]
            self.runs.save(row, checkpoint, "waiting")
        child = self.runs.row(app, children[label])
        if child["state"] not in TERMINAL:
            return WAIT
        require(child["state"] == "succeeded", "CHILD_FAILED", encode(json.loads(child["error"]) if child["error"] else {"state": child["state"]})[:1024])
        self.runs.save(row, checkpoint, "running", json.loads(child["refs"]))
        require(self.refs_valid(app, json.loads(child["refs"])), "SOURCE_REVOKED", "child result invalidated")
        return json.loads(child["result"]) if child["result"] else None

    def step(self, app, row, request, checkpoint):
        kind = row["kind"]
        if kind in ("model", "embedding"):
            value = text(request.get("input") if kind == "embedding" else request.get("prompt"), "model input", 32768)
            result = self._model(app, row, request, checkpoint, "model", value, "embed" if kind == "embedding" else "generate", checkpoint.get("session_messages"))
            if result is not WAIT and request.get("output_schema"):
                schema_check(request["output_schema"])
                result["structured"] = json.loads(result["text"])
                schema_validate(result["structured"], request["output_schema"])
            return result
        if kind == "value":
            return request.get("value")
        if kind == "wait":
            text(request.get("topic"), "topic", 128)
            schema_check(request.get("schema", {}))
            self.runs.save(row, checkpoint, "waiting_event")
            self.runs.event(row["id"], "run.waiting_event", {"topic": request["topic"]})
            return WAIT
        if kind == "ingest":
            self.documents.collection(app, request.get("collection_id"), True)
            if not checkpoint.get("pending"):
                self.runs.start_external(row, checkpoint, lambda: parse_document(request))
                return WAIT
            chunks = self.runs.external_result(row)
            if chunks is WAIT:
                return WAIT
            checkpoint.pop("pending", None)
            return self.documents.commit(app, request, chunks)
        if kind == "index":
            return self.step_index(app, row, request, checkpoint)
        if kind in ("retrieve", "rag"):
            return self.step_rag(app, row, request, checkpoint)
        if kind == "tool":
            return self.step_tool(app, row, request, checkpoint)
        if kind == "mcp":
            return self.step_mcp(app, row, request, checkpoint)
        if kind == "memory_extract":
            permit(app, "ai.generate")
            value = text(request.get("content"), "content", 16384)
            prompt = 'Extract candidate facts/preferences. Return ONLY JSON {"candidates":[{"kind":"fact","content":"..."}]}. Do not invent information.\n' + value
            result = self._model(app, row, request, checkpoint, "extract", prompt)
            if result is WAIT:
                return WAIT
            candidates = json.loads(result["text"])
            schema_validate(candidates, {"type": "object", "required": ["candidates"], "properties": {"candidates": {"type": "array", "maxItems": 16, "items": {"type": "object", "required": ["kind", "content"], "properties": {"kind": {"enum": ["fact", "preference", "episode", "summary"]}, "content": {"type": "string", "maxLength": 16384}}, "additionalProperties": False}}}, "additionalProperties": False})
            return {**candidates, "committed": False}
        if kind == "skill":
            skill, definition, payload = self.skills.prepare(app, request.get("skill_id"), request.get("input", {}))
            request = {**request, "input": payload}
            if skill["owner"] == "system":
                self.runs.save(row, checkpoint, refs=[{"kind": "builtin", "id": skill["id"], "digest": skill["digest"]}])
            else:
                self.runs.save(row, checkpoint, refs=[{"kind": "asset", "asset_kind": "skill",
                                                       "id": skill["id"], "digest": skill["digest"]}])
            if "workflow" in definition:
                result = self.step_workflow(app, row, request, checkpoint, definition["workflow"])
            else:
                result = self.step_agent(app, row, request, checkpoint, definition)
            if result is not WAIT and definition.get("output_schema"):
                schema_validate(result.get("structured", result) if isinstance(result, dict) else result, definition["output_schema"])
            return result
        if kind == "agent":
            return self.step_agent(app, row, request, checkpoint, self._asset_definition(app, row, request, checkpoint, "agent"))
        if kind == "workflow":
            return self.step_workflow(app, row, request, checkpoint, self._asset_definition(app, row, request, checkpoint, "workflow"))
        if kind == "team":
            return self.step_team(app, row, request, checkpoint, self._asset_definition(app, row, request, checkpoint, "team"))
        if kind == "evaluation":
            return self.step_evaluation(app, row, request, checkpoint)
        raise AiosError("NOT_SUPPORTED", "run kind unavailable")

    def step_index(self, app, row, request, checkpoint):
        """Delegate to services/steps.py (see that module for the step logic)."""
        return steps.index.step_index(self, app, row, request, checkpoint)

    def step_rag(self, app, row, request, checkpoint):
        """Delegate to services/steps.py (see that module for the step logic)."""
        return steps.index.step_rag(self, app, row, request, checkpoint)

    def step_tool(self, app, row, request, checkpoint):
        """Delegate to services/steps.py (see that module for the step logic)."""
        return steps.tool.step_tool(self, app, row, request, checkpoint)

    def step_mcp(self, app, row, request, checkpoint):
        """Delegate to services/steps.py (see that module for the step logic)."""
        return steps.mcp.step_mcp(self, app, row, request, checkpoint)

    def step_agent(self, app, row, request, checkpoint, definition):
        """Delegate to services/steps.py (see that module for the step logic)."""
        return steps.agent.step_agent(self, app, row, request, checkpoint, definition)

    def step_workflow(self, app, row, request, checkpoint, definition):
        """Delegate to services/steps.py (see that module for the step logic)."""
        return steps.workflow.step_workflow(self, app, row, request, checkpoint, definition)

    def step_team(self, app, row, request, checkpoint, definition):
        """Delegate to services/steps.py (see that module for the step logic)."""
        return steps.team.step_team(self, app, row, request, checkpoint, definition)

    def team_api(self, app, method, params):
        permit(app, "team.run")
        run_id = app.get("_team_id", params.get("run_id"))
        row = self.runs.row(app, run_id)
        require(row["kind"] == "team", "INVALID_ARGUMENT", "not a Team run")
        request = json.loads(row["request"])
        definition = self.assets.get(app, "team", request["team_id"])["definition"]
        names = {r["name"] for r in definition["agents"]} | ({"supervisor"} if definition.get("supervisor") else set())
        if method == "team.send":
            require(row["state"] not in TERMINAL, "INVALID_STATE", "Team already ended")
            recipient = params.get("to", "*")
            require(recipient == "*" or recipient in names, "INVALID_ARGUMENT", "unknown recipient")
            content = text(params.get("content"), "content", 8192)
            count = self.store.db.execute("SELECT COUNT(*) FROM team_messages WHERE run_id=?", (run_id,)).fetchone()[0]
            require(count < 128, "QUOTA_EXCEEDED", "Team message budget exceeded")
            sender = app.get("_role", "application")
            self.store.db.execute("INSERT INTO team_messages(run_id,owner,user_id,sender,recipient,content,created) VALUES(?,?,?,?,?,?,?)", (run_id, app["id"], app["user_id"], sender, recipient, content, time.time()))
            return {"sent": True, "sender": sender}
        rows = self.store.db.execute("SELECT * FROM team_messages WHERE run_id=? ORDER BY seq", (run_id,)).fetchall()
        return [{"sequence": r["seq"], "sender": r["sender"], "to": r["recipient"], "content": r["content"]} for r in rows
                if not app.get("_role") or r["recipient"] in ("*", app["_role"]) or r["sender"] == app["_role"]]

    def step_evaluation(self, app, row, request, checkpoint):
        """Delegate to services/steps.py (see that module for the step logic)."""
        return steps.evaluation.step_evaluation(self, app, row, request, checkpoint)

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
        for table in ("eval_results", "documents", "collections", "memories", "platform_assets", "artifacts", "team_messages", "run_events", "runs"):
            self.store.db.execute(f"DELETE FROM {table} WHERE owner=?", (installation_id,))

"""The run-step router: which executor runs a run, and the two calls they share.

`Router` owns the part of executing a run that belongs to no single executor: choosing an
executor for the run's kind, resolving the asset a run should execute, and the model and
child-run calls that `agent`, `index`, `team`, `workflow` and `evaluation` all make. Each
executor keeps its own logic in `agent/runs/executors/`.

The router forwards attribute lookup to the platform it is given, so a body that says
`self.runs` or `self.store` resolves against the platform exactly as it did when these
methods sat on the bus. Nothing here decides policy: the bus still owns dispatch, and the
engine still owns the checkpoint and the budget.
"""
import json
import time

from ..definitions import dag
from ...infra.database.store import encode
from ...infra.errors import AiosError, integer, require, text
from ...infra.trace import trace
from ...policy import permit, schema_check, schema_validate
from .engine import TERMINAL, WAIT
from . import executors


class Router:
    """Routes one step of a run to the executor that implements it."""

    def __init__(self, platform):
        self.platform = platform

    def __getattr__(self, name):
        # Forward on lookup: the platform wires its subsystems after it builds the router,
        # so a copy taken at construction time would be a snapshot of a half-built bus.
        return getattr(self.platform, name)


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
                self.runs.start_external(row, checkpoint, lambda: self.documents.parse(request))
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
            dag(definition)
        return definition


    def _model(self, app, row, request, checkpoint, label, prompt, operation="generate", messages=None, tools=None):
        permit(app, "ai.embed" if operation == "embed" else "ai.generate")
        self.runs.save(row, checkpoint, row["state"], refs=[{"kind": "permission", "id": "ai.embed" if operation == "embed" else "ai.generate"}])
        task = self._model_task(app, row, request, checkpoint, label, prompt, operation, messages, tools)
        if task is WAIT:
            return WAIT
        require(task["state"] == "succeeded", (task.get("error") or {}).get("code", "MODEL_FAILED"), (task.get("error") or {}).get("message", "model request did not succeed"))
        return task["result"]

    def _model_task(self, app, row, request, checkpoint, label, prompt, operation, messages, tools):
        """The model task for this step: started, reused, or WAIT while it runs.

        There are two ways to arrive at a step. Either the checkpoint still points at the
        call this step started, or it does not - the marker was lost, or the step is being
        replayed after a recovery. In the second case the call is re-submitted under the
        same idempotency key, and `runtime.submit` hands back the task that key already ran
        instead of starting a second one. This is what makes a replay recoverable rather
        than fatal, and it is why the fingerprint must not contain anything that changes
        between two attempts of the same step.

        A task that comes back already finished is consumed now. Parking it in pending and
        waiting another tick would revisit the same checkpoint, which is exactly the loop the
        oscillation guard refuses - so recovery that only stops the CONFLICT still killed
        the run, one step later.

        A reused task is not charged again: charging on the way out would bill one model call
        per replay rather than per call.
        """
        task = None
        charged = False
        if checkpoint.get("pending"):
            pending = checkpoint["pending"]
            require(pending.get("source") == "model" and pending.get("label") == label, "INVALID_STATE", "run pending step mismatch")
            task = self.model_gateway.get(app, pending["id"])
        else:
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
            key = f"{row['id']}:{label}:{row['generation']}"
            # Whether this key has already run decides the accounting, not the submit:
            # runtime.submit answers with the reused task either way, so the question has
            # to be asked here, where the key is built.
            replayed = self.store.db.execute(
                "SELECT 1 FROM tasks WHERE app_id=? AND user_id=? AND request_key=?",
                (app["id"], app["user_id"], key)).fetchone() is not None
            if replayed:
                # The forensic point. A model call whose key has already run, reached from a
                # step with no pending marker, means the marker was lost: the run either
                # re-entered a step it had already started, or was replayed after a
                # recovery. This is the state that killed an agent run - the marker was
                # gone, the step was re-entered, and the replay was refused with
                # CONFLICT from runtime.submit, which named nothing about the run
                # having been here before.
                existing = self.store.db.execute(
                    "SELECT id, state FROM tasks WHERE app_id=? AND user_id=? AND request_key=?",
                    (app["id"], app["user_id"], key)).fetchone()
                trace("run", "model.marker_absent", run_id=row["id"], label=label,
                      generation=row["generation"], key=key,
                      previous_task=existing["id"], previous_state=existing["state"])
            params = {"input" if operation == "embed" else "prompt": prompt, "max_tokens": max(1, output_tokens),
                      "idempotency_key": key, "model_profile": profile,
                      "timeout_ms": min(wanted_timeout, remaining),
                      "stream": request.get("stream", False) if operation == "generate" else False}
            self.core.router["vehicle"].admit("compute.inference", row["priority"])
            # messages stays None when there is none: AIRuntime uses is not None to decide
            # between the single-prompt path and the messages path, and coercing it here would
            # silently move every plain model call onto generate_messages.
            task = self.model_gateway.submit(app, params, operation, messages=messages, tools=tools)
            if not replayed:
                self.runs.charge(row, charge)
                charged = True
                context = self.store.db.execute("SELECT context FROM task_context WHERE task_id=?", (task["id"],)).fetchone()
                self.store.db.execute("UPDATE task_context SET context=? WHERE task_id=?", (encode({**json.loads(context[0]), "run_id": row["id"]}), task["id"]))
            trace("model", "model.submitted", run_id=row["id"], label=label,
                  operation=operation, replayed=replayed, task_id=task["id"],
                  state=task["state"], max_tokens=max(1, output_tokens),
                  timeout_ms=min(wanted_timeout, remaining))
        marker = {"source": "model", "id": task["id"], "label": label}
        if task["state"] in ("queued", "running"):
            # Still in flight. Only write when the marker is new: while a call is running this
            # step is re-entered every tick, and rewriting the same value advances updated
            # for nothing.
            if checkpoint.get("pending") != marker:
                checkpoint["pending"] = marker
                self.runs.save(row, checkpoint, "waiting")
                if charged:
                    self.runs.event(row["id"], "model.started",
                                    {"profile": profile, "model_identity": identity,
                                     "operation": operation,
                                     "output_token_reservation": output_tokens})
            return WAIT
        checkpoint.pop("pending", None)
        self.runs.save(row, checkpoint)
        trace("model", "model.consumed", run_id=row["id"], label=label,
              task_id=task["id"], state=task["state"])
        return task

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


    def step_index(self, app, row, request, checkpoint):
        """Delegate to the run executor for this kind (see `agent/runs/executors/`)."""
        return executors.index.step_index(self, app, row, request, checkpoint)


    def step_rag(self, app, row, request, checkpoint):
        """Delegate to the run executor for this kind (see `agent/runs/executors/`)."""
        return executors.index.step_rag(self, app, row, request, checkpoint)


    def step_tool(self, app, row, request, checkpoint):
        """Delegate to the run executor for this kind (see `agent/runs/executors/`)."""
        return executors.tool.step_tool(self, app, row, request, checkpoint)


    def step_mcp(self, app, row, request, checkpoint):
        """Delegate to the run executor for this kind (see `agent/runs/executors/`)."""
        return executors.mcp.step_mcp(self, app, row, request, checkpoint)


    def step_agent(self, app, row, request, checkpoint, definition):
        """Delegate to the run executor for this kind (see `agent/runs/executors/`)."""
        return executors.agent.step_agent(self, app, row, request, checkpoint, definition)


    def step_workflow(self, app, row, request, checkpoint, definition):
        """Delegate to the run executor for this kind (see `agent/runs/executors/`)."""
        return executors.workflow.step_workflow(self, app, row, request, checkpoint, definition)


    def step_team(self, app, row, request, checkpoint, definition):
        """Delegate to the run executor for this kind (see `agent/runs/executors/`)."""
        return executors.team.step_team(self, app, row, request, checkpoint, definition)


    def step_evaluation(self, app, row, request, checkpoint):
        """Delegate to the run executor for this kind (see `agent/runs/executors/`)."""
        return executors.evaluation.step_evaluation(self, app, row, request, checkpoint)
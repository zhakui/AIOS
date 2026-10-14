"""Durable tenant-scoped run scheduler shared by models, tools, RAG and agents."""
import copy
import json
import time
from concurrent.futures import ThreadPoolExecutor

from ...infra.states import TERMINAL
from ...infra.errors import AiosError, integer, require, text
from ...infra.trace import trace
from .loop import STALL_LIMIT, StallDetector, progress_token
from ...policy import digest, permit, uid, state_budget
from ...infra.database.store import encode

WAIT = object()
PERMISSIONS = {"model": "ai.generate", "embedding": "ai.embed", "tool": "tool.invoke",
               "retrieve": "rag.read", "rag": "rag.read", "index": "knowledge.write",
               "skill": "skill.run", "agent": "agent.run", "workflow": "workflow.execute",
               "team": "team.run", "evaluation": "evaluation.run", "value": None, "wait": "workflow.execute",
               "ingest": "knowledge.write", "mcp": "mcp.call", "memory_extract": "memory.write"}
DEFAULTS = {"model_calls": 16, "tool_calls": 32, "child_runs": 32, "max_tokens": 8192, "timeout_ms": 120000}


class Runs:
    def __init__(self, platform):
        self.platform = platform
        self.core = platform.core
        self.store = self.core.store
        self.pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix="aios-tool")
        self.jobs = {}
        self.stalls = StallDetector(STALL_LIMIT)
        self.last_owner = None

    def row(self, app, run_id):
        text(run_id, "run_id", 128)
        row = self.store.db.execute("SELECT * FROM runs WHERE id=? AND user_id=?", (run_id, app["user_id"])).fetchone()
        # A run is readable by its owner, and by the installation that triggered it - a
        # capability executes under the provider's identity but belongs to whoever asked
        # for it. Read-only: nothing here changes what the run is allowed to do.
        require(row is not None and (row["owner"] == app["id"] or
                json.loads(row["authority"]).get("requester") == app["id"]),
                "NOT_FOUND", "run not found")
        return row

    def context(self, row):
        app = self.core._resolve_app(row["owner"], row["user_id"])
        authority = json.loads(row["authority"])
        require(app["token_hash"] == authority["credential_hash"], "REVOKED", "run credential rotated")
        app["grants"] = sorted(set(app["grants"]) & set(authority["grants"]))
        services = set(app["manifest"]["resources"].get("network", {}).get("services", [])) & set(authority["services"])
        app["manifest"]["resources"].setdefault("network", {})["services"] = sorted(services)
        if PERMISSIONS[row["kind"]]:
            permit(app, PERMISSIONS[row["kind"]])
        if row["session_id"]:
            self.core.sessions.active(app, row["session_id"])
        app["_run_id"] = row["id"]
        app["_root_id"] = row["root_id"]
        root = self.store.db.execute("SELECT kind,request FROM runs WHERE id=?", (row["root_id"],)).fetchone()
        app["_read_only"] = root["kind"] == "evaluation" or json.loads(root["request"]).get("_replay_readonly", False)
        for name in ("_team_id", "_role"):
            if name in authority:
                app[name] = authority[name]
        return app

    def submit(self, app, kind, request, parent=None, label=None):
        require(kind in PERMISSIONS, "NOT_SUPPORTED", "unsupported run kind")
        if PERMISSIONS[kind]:
            permit(app, PERMISSIONS[kind])
        require(isinstance(request, dict) and len(encode(request).encode()) <= 262144, "INVALID_ARGUMENT", "invalid run request")
        request = copy.deepcopy(request)
        require(parent is not None or not any(k.startswith("_") for k in request), "INVALID_ARGUMENT", "reserved run request field")
        key = text(request.pop("idempotency_key", None) if not parent else f"child:{parent['id']}:{label}:{parent['generation']}", "idempotency_key", 128)
        fingerprint = digest([kind, request])
        old = self.store.db.execute("SELECT * FROM runs WHERE owner=? AND user_id=? AND request_key=?", (app["id"], app["user_id"], key)).fetchone()
        if old:
            require(old["fingerprint"] == fingerprint, "CONFLICT", "run idempotency key changed")
            return self.view(app, old)
        count = self.store.db.execute("SELECT COUNT(*) FROM runs WHERE owner=?", (app["id"],)).fetchone()[0]
        require(count < 512, "QUOTA_EXCEEDED", "run history full; forget terminal roots")
        policy = app["manifest"]["resources"].get("ai", {})
        if not parent:
            queued = self.store.db.execute("SELECT COUNT(*) FROM runs WHERE owner=? AND parent_id IS NULL AND state NOT IN ('succeeded','failed','cancelled','timed_out','interrupted')", (app["id"],)).fetchone()[0]
            require(queued < policy.get("queue_limit", 32) + policy.get("max_active_runs", 2), "QUOTA_EXCEEDED", "root run queue full")
        budget_request = request.get("budget", {})
        require(isinstance(budget_request, dict) and set(budget_request) <= set(DEFAULTS), "INVALID_ARGUMENT", "invalid run budget")
        budget = {k: integer(budget_request.get(k, policy.get(k, default)), k, 1, policy.get(k, default)) for k, default in DEFAULTS.items()}
        now = time.time()
        run_id = "run." + uid()
        root_id = parent["root_id"] if parent else run_id
        deadline = min(parent["deadline"], now + budget["timeout_ms"] / 1000) if parent else now + budget["timeout_ms"] / 1000
        session_id = request.get("session_id") if not parent else None
        checkpoint = {"stage": "new"}
        initial_refs = [{"kind": "permission", "id": PERMISSIONS[kind]}] if PERMISSIONS[kind] else []
        if session_id:
            permit(app, "ai.session")
            prompt = request.get("prompt", request.get("question", request.get("input", "")))
            prompt = prompt if isinstance(prompt, str) and prompt else encode(prompt)
            checkpoint["session_messages"] = self.core.sessions.prepare(app, session_id, prompt)
            initial_refs += [ref for message in checkpoint["session_messages"] for ref in message.get("refs", [])]
        profile = request.get("profile", "background" if app["state"] == "background" else "foreground")
        require(profile in ("interactive", "foreground", "background", "idle"), "INVALID_ARGUMENT", "invalid run profile")
        require(app["state"] != "background" or profile in ("background", "idle"), "STATE_RESTRICTED", "background priority escalation denied")
        authority = {"credential_hash": app["token_hash"], "grants": app["grants"],
                     "services": app["manifest"]["resources"].get("network", {}).get("services", [])}
        for name in ("_team_id", "_role"):
            if name in app:
                authority[name] = app[name]
        if app.get("_requester_id"):
            authority["requester"] = app["_requester_id"]
        if parent:
            self.consume(parent, "child_runs", 1)
        state_budget(self.store, app, len(encode(request).encode()) + len(encode(checkpoint).encode()))
        self.store.db.execute("INSERT INTO runs VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", (
            run_id, app["id"], app["user_id"], session_id, parent["id"] if parent else None, root_id,
            kind, key, fingerprint, encode(request), encode(authority), "queued", encode(checkpoint), None, None,
            encode(initial_refs), encode(budget), encode({k: 0 for k in DEFAULTS}), profile, now, now, deadline, 0))
        if session_id:
            self.core.sessions.reserve(app, session_id, run_id)
        self.event(run_id, "run.queued", {"kind": kind, "parent_id": parent["id"] if parent else None, "label": label})
        return self.get(app, run_id)

    def view(self, app, row):
        # The requester already proved the capability permission to start this run; asking
        # them to also hold the run kind's permission just to read the answer adds nothing.
        is_requester = json.loads(row["authority"]).get("requester") == app["id"]
        if is_requester:
            # The result was produced under the owner's authority, so its provenance is
            # the owner's to satisfy. Re-checking it against the requester's grants would
            # redact the answer the capability just computed for them.
            owner = self.core._resolve_app(row["owner"], row["user_id"])
        else:
            owner = app
            if PERMISSIONS[row["kind"]]:
                permit(app, PERMISSIONS[row["kind"]])
        refs = json.loads(row["refs"])
        valid = self.platform.refs_valid(owner, refs)
        return {"id": row["id"], "installation_id": row["owner"], "session_id": row["session_id"],
                "parent_id": row["parent_id"], "root_id": row["root_id"], "kind": row["kind"], "state": row["state"],
                "result": json.loads(row["result"]) if row["result"] and valid else None,
                "error": json.loads(row["error"]) if row["error"] else None, "redacted": not valid,
                "usage": json.loads(row["usage"]), "budget": json.loads(row["budget"]),
                "created": row["created"], "updated": row["updated"], "deadline": row["deadline"]}

    def get(self, app, run_id):
        return self.view(app, self.row(app, run_id))

    def list(self, app, params):
        limit = integer(params.get("limit", 50), "limit", 1, 100)
        rows = self.store.db.execute("SELECT * FROM runs WHERE owner=? AND user_id=? AND parent_id IS NULL ORDER BY created DESC LIMIT ?", (app["id"], app["user_id"], limit)).fetchall()
        return [self.view(app, row) for row in rows if PERMISSIONS[row["kind"]] is None or PERMISSIONS[row["kind"]] in app["grants"]]

    def event(self, run_id, kind, data):
        row = self.store.db.execute("SELECT * FROM runs WHERE id=?", (run_id,)).fetchone()
        if row:
            self.store.db.execute("INSERT INTO run_events(run_id,root_id,owner,user_id,type,data,created) VALUES(?,?,?,?,?,?,?)",
                                  (run_id, row["root_id"], row["owner"], row["user_id"], kind, encode(data), time.time()))

    def events(self, app, params):
        row = self.row(app, params.get("run_id"))
        self.view(app, row)
        cursor = integer(params.get("cursor", 0), "cursor", 0, 2**63 - 1)
        rows = self.store.db.execute("SELECT * FROM run_events WHERE root_id=? AND owner=? AND user_id=? AND seq>? ORDER BY seq LIMIT 100", (row["root_id"], app["id"], app["user_id"], cursor)).fetchall()
        events = []
        for r in rows:
            child = self.store.db.execute("SELECT refs FROM runs WHERE id=?", (r["run_id"],)).fetchone()
            valid = child is not None and self.platform.refs_valid(app, json.loads(child[0]))
            events.append({"cursor": r["seq"], "run_id": r["run_id"], "type": r["type"], "data": json.loads(r["data"]) if valid else {"redacted": True}, "timestamp": r["created"]})
        return {"events": events, "cursor": rows[-1]["seq"] if rows else cursor}

    def consume(self, row, kind, amount):
        self.charge(row, {kind: amount})

    def charge(self, row, amounts, check_only=False):
        root = self.store.db.execute("SELECT * FROM runs WHERE id=?", (row["root_id"],)).fetchone()
        require(root is not None and root["state"] not in TERMINAL, "INVALID_STATE", "root run ended")
        budget, usage = json.loads(root["budget"]), json.loads(root["usage"])
        for kind, amount in amounts.items():
            require(usage[kind] + amount <= budget[kind], "BUDGET_EXCEEDED", "root budget exhausted: " + kind)
            usage[kind] += amount
        if not check_only:
            self.store.db.execute("UPDATE runs SET usage=? WHERE id=?", (encode(usage), root["id"]))

    def save(self, row, checkpoint, state="running", refs=None):
        require(len(encode(checkpoint).encode()) <= 524288, "QUOTA_EXCEEDED", "run checkpoint too large")
        app_row = self.store.db.execute("SELECT manifest FROM apps WHERE id=?", (row["owner"],)).fetchone()
        current_checkpoint = self.store.db.execute("SELECT checkpoint FROM runs WHERE id=?", (row["id"],)).fetchone()
        if app_row:
            state_budget(self.store, {"id": row["owner"], "manifest": json.loads(app_row[0])}, len(encode(checkpoint).encode()) - len(current_checkpoint[0].encode()))
        if refs is not None:
            current = json.loads(self.store.db.execute("SELECT refs FROM runs WHERE id=?", (row["id"],)).fetchone()[0])
            current = list({digest(r): r for r in current + refs}.values())
            self.store.db.execute("UPDATE runs SET refs=? WHERE id=?", (encode(current), row["id"]))
        self.store.db.execute("UPDATE runs SET checkpoint=?,state=?,updated=? WHERE id=?", (encode(checkpoint), state, time.time(), row["id"]))

    def finish(self, row, state, result=None, error=None):
        trace("run", "run.finished", run_id=row["id"], kind=row["kind"], state=state,
              error_code=error.get("code") if error else None,
              usage=json.loads(row["usage"]) if row["usage"] else None)
        if state != "succeeded":
            for child in self.store.db.execute("SELECT id FROM runs WHERE parent_id=? AND state NOT IN ('succeeded','failed','cancelled','timed_out','interrupted')", (row["id"],)).fetchall():
                self.cancel({"id": row["owner"], "user_id": row["user_id"]}, child[0])
        result_json = encode(result) if result is not None else None
        require(result_json is None or len(result_json.encode()) <= 524288, "QUOTA_EXCEEDED", "run result too large")
        if state == "succeeded" and result_json:
            app_row = self.store.db.execute("SELECT manifest FROM apps WHERE id=?", (row["owner"],)).fetchone()
            if app_row:
                state_budget(self.store, {"id": row["owner"], "manifest": json.loads(app_row[0])}, 2 * len(result_json.encode()))
        if row["session_id"]:
            checkpoint = json.loads(row["checkpoint"])
            messages = checkpoint.get("session_messages", [])
            response = {"text": result.get("text", result.get("answer", encode(result)))} if isinstance(result, dict) else {"text": str(result)}
            self.core.sessions.finish(row["session_id"], row["id"], messages, response if state == "succeeded" else None, json.loads(row["refs"]))
        self.store.db.execute("UPDATE runs SET state=?,result=?,error=?,updated=? WHERE id=?", (state, result_json, encode(error) if error else None, time.time(), row["id"]))
        if result is not None:
            self.store.db.execute("INSERT INTO artifacts VALUES(?,?,?,?,?,?,?,?)", (uid(), row["id"], row["owner"], row["user_id"], "result", result_json, row["refs"], time.time()))
        self.event(row["id"], "run." + state, {"error_code": error.get("code") if error else None})
        # Learning reads the finished trace. It is advisory: observe() cannot raise, so a
        # terminal state already persisted here is never rolled back by a learning problem.
        self.platform.learning.observe({"id": row["owner"], "user_id": row["user_id"]},
                                        {**row, "state": state})

    def _cancel_work(self, row):
        checkpoint = json.loads(row["checkpoint"])
        pending = checkpoint.get("pending")
        if pending and pending.get("source") == "model":
            try:
                self.core.runtime.cancel({"id": row["owner"], "user_id": row["user_id"]}, pending["id"])
            except AiosError:
                pass
        if pending and pending.get("source") == "network":
            try:
                self.core.network.cancel({"id": row["owner"], "user_id": row["user_id"]}, pending["id"])
            except AiosError:
                pass
        return checkpoint

    def cancel(self, app, run_id, state="cancelled"):
        row = self.row(app, run_id)
        for child in self.store.db.execute("SELECT * FROM runs WHERE parent_id=?", (run_id,)).fetchall():
            self.cancel(app, child["id"], state)
        if row["state"] not in TERMINAL:
            self._cancel_work(row)
            self.finish(row, state)
        return self.view(app, self.row(app, run_id)) if "grants" in app else {"id": run_id, "state": state}

    def pause(self, app, run_id):
        row = self.row(app, run_id)
        require(row["state"] not in TERMINAL, "INVALID_STATE", "run is terminal")
        for child in self.store.db.execute("SELECT * FROM runs WHERE parent_id=? AND state NOT IN ('succeeded','failed','cancelled','timed_out','interrupted')", (run_id,)).fetchall():
            self.pause(app, child["id"])
        checkpoint = self._cancel_work(row)
        pending = checkpoint.pop("pending", None)
        # A pause that lands after a model call finished drops a marker whose task is
        # already terminal: `_cancel_work` is a no-op on it, so nothing is cancelled, and
        # the marker is simply gone. This is one of the two paths that can leave a run
        # pointing at nothing for a call it already made - the other is a replay after a
        # recovery, which `_model_task` traces separately. Tracing here means the next
        # occurrence names which of the two it was instead of surfacing as a bare CONFLICT.
        if pending and pending.get("source") == "model":
            task = self.store.db.execute("SELECT state FROM tasks WHERE id=?", (pending["id"],)).fetchone()
            trace("run", "run.pending_dropped", run_id=run_id, source=pending.get("source"),
                  label=pending.get("label"), cancelled_task=pending["id"],
                  task_state=task[0] if task else "gone")
        if pending and pending.get("source") == "external" and pending.get("side_effect") not in ("none", "read"):
            checkpoint["indeterminate"] = True
        self.save(row, checkpoint, "paused")
        self.event(run_id, "run.paused", {})
        return {"id": run_id, "state": "paused"}

    def resume(self, app, run_id):
        row = self.row(app, run_id)
        # An approval gate parks the run in `waiting_approval`; an operator pause uses
        # `paused`. Both are resumable, but only with the run's own authority re-checked.
        require(row["state"] in ("paused", "waiting_approval"), "INVALID_STATE", "run is not resumable")
        self.context(row)
        if row["session_id"]:
            session = self.core.sessions.row(app, row["session_id"])
            if session["pending"] != run_id:
                self.core.sessions.reserve(app, row["session_id"], run_id)
        checkpoint = json.loads(row["checkpoint"])
        pending = checkpoint.pop("pending", None)
        checkpoint.pop("approval", None)
        # The resume counterpart of `run.pending_dropped`: a resume always drops the
        # marker and bumps `generation`, which is why a run that has been resumed cannot
        # collide with its own earlier model calls. Traced so a replay investigation can
        # tell "this run was resumed" from "this run never paused".
        if pending and pending.get("source") == "model":
            trace("run", "run.resumed_marker_dropped", run_id=run_id,
                  label=pending.get("label"), generation=row["generation"] + 1,
                  cancelled_task=pending["id"])
        require(not checkpoint.get("indeterminate") and not checkpoint.get("write_intent") and not (pending and pending.get("source") == "external" and pending.get("side_effect") not in ("none", "read")),
                "INDETERMINATE_SIDE_EFFECT", "external write outcome must be reconciled; not replaying it")
        for child in self.store.db.execute("SELECT * FROM runs WHERE parent_id=? AND state='paused'", (run_id,)).fetchall():
            self.resume(app, child["id"])
        now = time.time()
        self.store.db.execute("UPDATE runs SET state='queued',checkpoint=?,generation=generation+1,deadline=deadline+?,updated=? WHERE id=?", (encode(checkpoint), max(0, now - row["updated"]), now, run_id))
        self.event(run_id, "run.resumed", {})
        return self.get(app, run_id)

    def suspend_owner(self, owner, checkpoint=True):
        for row in self.store.db.execute("SELECT * FROM runs WHERE owner=? AND parent_id IS NULL AND state NOT IN ('succeeded','failed','cancelled','timed_out','interrupted')", (owner,)).fetchall():
            app = {"id": owner, "user_id": row["user_id"]}
            if checkpoint:
                self.pause(app, row["id"])
            else:
                self.cancel(app, row["id"])

    def forget(self, app, run_id):
        row = self.row(app, run_id)
        require(row["parent_id"] is None and row["state"] in TERMINAL, "INVALID_STATE", "forget a terminal root")
        ids = [r[0] for r in self.store.db.execute("SELECT id FROM runs WHERE root_id=?", (run_id,))]
        require(not any(i in self.jobs for i in ids), "RESOURCE_BUSY", "external worker still finishing")
        for child_id in ids:
            self.store.db.execute("DELETE FROM artifacts WHERE run_id=?", (child_id,))
            self.store.db.execute("DELETE FROM team_messages WHERE run_id=?", (child_id,))
        self.store.db.execute("DELETE FROM run_events WHERE root_id=?", (run_id,))
        self.store.db.execute("DELETE FROM runs WHERE root_id=?", (run_id,))
        return {"forgotten": True}

    def signal(self, app, params):
        row = self.row(app, params.get("run_id"))
        require(row["kind"] == "wait" and row["state"] == "waiting_event", "INVALID_STATE", "run is not waiting for an event")
        self.context(row)
        request = json.loads(row["request"])
        require(params.get("topic") == request.get("topic"), "INVALID_ARGUMENT", "event topic mismatch")
        from ...policy import schema_validate
        value = params.get("value")
        schema_validate(value, request.get("schema", {}))
        self.finish(row, "succeeded", value)
        return self.get(app, row["id"])

    def start_external(self, row, checkpoint, function, side_effect="read"):
        require(row["id"] not in self.jobs and len(self.jobs) < 4, "RESOURCE_BUSY", "external workers occupied")
        checkpoint["pending"] = {"source": "external", "side_effect": side_effect}
        self.save(row, checkpoint, "waiting")
        self.jobs[row["id"]] = self.pool.submit(function)

    def external_result(self, row):
        future = self.jobs.get(row["id"])
        require(future is not None, "INTERRUPTED", "external invocation lost across restart")
        if not future.done():
            return WAIT
        self.jobs.pop(row["id"], None)
        return future.result()

    def cancelled(self, run_id):
        with self.store.lock:
            row = self.store.db.execute("SELECT state,deadline FROM runs WHERE id=?", (run_id,)).fetchone()
            return row is None or row["state"] in TERMINAL | {"paused"} or time.time() >= row["deadline"]

    def _outstanding(self, row):
        """True while the run still owes progress it cannot observe itself: child runs or
        external I/O. Used by the M3 stall detector so waiting is never counted as spinning."""
        children = self.store.db.execute(
            "SELECT COUNT(*) FROM runs WHERE parent_id=? AND state NOT IN ('succeeded','failed','cancelled','timed_out','interrupted')",
            (row["id"],)).fetchone()[0]
        if children:
            return True
        checkpoint = json.loads(row["checkpoint"])
        return bool(checkpoint.get("pending"))

    def tick(self):
        # Completed cancelled I/O still occupies its physical slot until it really exits.
        for run_id, future in list(self.jobs.items()):
            row = self.store.db.execute("SELECT state FROM runs WHERE id=?", (run_id,)).fetchone()
            if future.done() and (row is None or row[0] in TERMINAL | {"paused"}):
                self.jobs.pop(run_id, None)
        rows = self.store.db.execute("SELECT * FROM runs WHERE state IN ('queued','running','waiting','waiting_event','compensating') ORDER BY created").fetchall()
        now = time.time()
        levels = {"interactive": 0, "foreground": 1, "background": 2, "idle": 3}
        rows.sort(key=lambda r: (max(-1, levels[r["priority"]] - int((now - r["created"]) / 2)), r["owner"] == self.last_owner, r["updated"]))
        visited = {}
        for row in rows[:64]:
            row = self.store.db.execute("SELECT * FROM runs WHERE id=?", (row["id"],)).fetchone()
            if row is None or row["state"] in TERMINAL | {"paused"}:
                continue
            try:
                app = self.context(row)
                if row["parent_id"]:
                    root_state = self.store.db.execute("SELECT state FROM runs WHERE id=?", (row["root_id"],)).fetchone()
                    if root_state is None or root_state[0] in {"queued", "paused"}:
                        continue
                elif row["state"] == "queued":
                    occupied = self.store.db.execute("SELECT COUNT(*) FROM runs WHERE owner=? AND parent_id IS NULL AND state IN ('running','waiting','waiting_event','compensating')", (row["owner"],)).fetchone()[0]
                    if occupied >= app["manifest"]["resources"].get("ai", {}).get("max_active_runs", 2):
                        continue
                    self.store.db.execute("UPDATE runs SET state='running' WHERE id=?", (row["id"],))
                if now >= row["deadline"]:
                    self.cancel({"id": row["owner"], "user_id": row["user_id"]}, row["id"], "timed_out")
                    continue
                if not self.platform.refs_valid(app, json.loads(row["refs"])):
                    raise AiosError("SOURCE_REVOKED", "context source changed or authorization revoked")
                limit = app["manifest"]["resources"].get("ai", {}).get("max_active_runs", 2)
                coordinator = row["kind"] in ("workflow", "team", "evaluation", "skill", "agent")
                if not coordinator and visited.get(row["owner"], 0) >= limit:
                    continue
                if not coordinator:
                    visited[row["owner"]] = visited.get(row["owner"], 0) + 1
                self.last_owner = row["owner"]
                if row["state"] == "waiting_event":
                    continue
                request, checkpoint = json.loads(row["request"]), json.loads(row["checkpoint"])
                trace("run", "step.enter", run_id=row["id"], kind=row["kind"],
                      state=row["state"], generation=row["generation"],
                      iteration=checkpoint.get("iteration"))
                result = self.platform.step(app, row, request, checkpoint)
                self.store.db.execute("UPDATE runs SET updated=? WHERE id=?", (time.time(), row["id"]))
                # `outstanding` is read *after* the step, from what the step persisted. A
                # step that starts a model call marks one outstanding in the same tick it
                # runs, so the pre-step value is stale by then - and a stale `False` paired
                # with a token the run has visited before is indistinguishable from an
                # A->B->A cycle, which is how a replayed model step was failed as
                # `LOOP_OSCILLATING` on the tick it should have recovered on.
                fresh = self.store.db.execute("SELECT * FROM runs WHERE id=?", (row["id"],)).fetchone()
                if result is not WAIT:
                    self.stalls.release(row["id"])
                    self.finish(fresh, "succeeded", result)
                    continue
                # M3/M9: two ways a run can spin without finishing. A stall is an
                # unchanged checkpoint with nothing outstanding; an oscillation is a
                # cycle that keeps revisiting states it has already seen. Fail both with
                # a specific code instead of letting the run burn its whole budget.
                stall, oscillating = self.stalls.observe(row["id"], progress_token(checkpoint), self._outstanding(fresh))
                trace("run", "step.wait", run_id=row["id"], stall=stall, oscillating=oscillating,
                      outstanding=self._outstanding(fresh))
                if stall >= STALL_LIMIT:
                    self._cancel_work(row)
                    self.finish(row, "failed", error={"code": "LOOP_NO_PROGRESS",
                                                      "message": "executor made no observable progress"})
                elif oscillating:
                    self._cancel_work(row)
                    self.finish(row, "failed", error={"code": "LOOP_OSCILLATING",
                                                      "message": "executor revisited an earlier state without converging"})
            except AiosError as error:
                if error.code == "RESOURCE_BUSY":
                    self.store.db.execute("UPDATE runs SET updated=? WHERE id=?", (time.time(), row["id"]))
                    continue
                if error.code == "INVALID_STATE":
                    self.pause({"id": row["owner"], "user_id": row["user_id"]}, row["id"])
                else:
                    self._cancel_work(row)
                    self.finish(row, "failed", error=error.as_dict())
            except Exception:
                self._cancel_work(row)
                self.finish(row, "failed", error={"code": "INTERNAL", "message": "run execution failed"})

    def close(self):
        with self.store.lock:
            for row in self.store.db.execute("SELECT * FROM runs WHERE parent_id IS NULL AND state NOT IN ('succeeded','failed','cancelled','timed_out','interrupted','paused')").fetchall():
                self.pause({"id": row["owner"], "user_id": row["user_id"]}, row["id"])
        self.pool.shutdown(wait=True)

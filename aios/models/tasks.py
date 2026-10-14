import hashlib
import json
import time
import uuid
from concurrent.futures import ThreadPoolExecutor

from ..infra.states import TERMINAL
from ..infra.errors import AiosError, integer, require, text
from ..infra.database.store import encode
from ..infra.schema import check_schema, validate
from ..infra.trace import trace
from ..policy import state_budget



class AIRuntime:
    def __init__(self, store, broker, backend):
        self.store = store
        self.broker = broker
        self.backend = backend
        self.pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="aios-model")
        self.active = {}
        self.sessions = None
        # Injected by the kernel: media resolution needs the blob store and the broker,
        # which live above this layer. Set to None by tests that never use multimodal.
        self.media_resolve = None
        self.backends = {}
        self.profile_configs = {}
        self.on_delta = None
        self.sources_valid = lambda app, refs: True
        from .profiles import ModelProfiles
        self.profiles = ModelProfiles(self)

    def select_backend(self, profile):
        require(profile in ("default", "generation", "embedding") or profile in self.backends,
                "NOT_FOUND", "model profile not registered")
        return self.backends.get(profile, self.backend)

    def model_identity(self, profile):
        backend = self.select_backend(profile)
        return hashlib.sha256(encode([backend.name, getattr(backend, "url", ""),
            getattr(backend, "model", backend.name), getattr(backend, "revision", "unversioned")]).encode()).hexdigest()

    def resolve_profile(self, app, category, requested=None):
        """Resolve a category (or an explicitly requested profile) against the installation allowlist."""
        declared = app["manifest"]["resources"].get("ai", {}).get("model_profiles")
        allowed = list(declared) if declared is not None else None
        return self.profiles.resolve(category, requested, allowed)

    # Closed parameter set for a model call. Anything outside it is rejected rather than
    # ignored: a caller that sends `messages`, `images` or `body` would otherwise get a
    # successful run whose payload was silently discarded, which is data loss that looks
    # like success. `media` is the one multimodal field: a list of media_id references.
    SUBMIT_FIELDS = {"prompt", "input", "max_tokens", "timeout_ms", "session_id",
                     "stream", "output_schema", "idempotency_key", "model_profile", "media"}
    MAX_MEDIA_PARTS = 8

    def _media_parts(self, app, media_ids):
        """Turn media blob references into OpenAI-style content parts.

        The bytes are inlined into the request body rather than passed as a handle,
        because that is what an OpenAI-compatible vision endpoint expects. The platform
        resolves and meters the bytes; the application never sees them again.

        A blob whose capture lease was revoked or superseded is refused here, which is
        the whole point of binding: a stale frame must not reach a model.
        """
        require(self.media_resolve is not None, "NOT_SUPPORTED", "media input is not available")
        require(isinstance(media_ids, list) and 1 <= len(media_ids) <= self.MAX_MEDIA_PARTS,
                "INVALID_ARGUMENT", "media must list 1..%d media_id references" % self.MAX_MEDIA_PARTS)
        parts = []
        for media_id in media_ids:
            require(isinstance(media_id, str) and media_id, "INVALID_ARGUMENT", "media_id must be a string")
            mime, encoded = self.media_resolve(app, media_id)
            parts.append({"type": "image_url",
                          "image_url": {"url": "data:%s;base64,%s" % (mime, encoded)}})
        return parts

    def submit(self, app, params, operation="generate", messages_override=None, tools=None):
        unknown = set(params) - self.SUBMIT_FIELDS
        require(not unknown, "UNSUPPORTED_FIELD",
                "unsupported model request fields: " + ",".join(sorted(unknown)))
        prompt = text(params.get("input" if operation == "embed" else "prompt"), "model input", 32768)
        category = "embedding" if operation == "embed" else "generation"
        profile_name = self.resolve_profile(app, category, params.get("model_profile"))
        backend = self.select_backend(profile_name)
        require(operation in ("generate", "embed", "agent") and (operation != "embed" or hasattr(backend, "embed")),
                "NOT_SUPPORTED", "model operation not supported")
        key = text(params.get("idempotency_key"), "idempotency_key", 128)
        max_tokens = integer(params.get("max_tokens", 1024), "max_tokens", 1, 4096)
        timeout_ms = integer(params.get("timeout_ms", 30000), "timeout_ms", 100, 300000)
        session_id = params.get("session_id")
        if session_id is not None:
            text(session_id, "session_id", 128)
        stream = params.get("stream", False)
        require(type(stream) is bool, "INVALID_ARGUMENT", "stream must be boolean")
        require(not stream or (operation == "generate" and hasattr(backend, "stream_generate")),
                "NOT_SUPPORTED", "streaming is unavailable for this operation/backend")
        output_schema = params.get("output_schema")
        if output_schema is not None:
            check_schema(output_schema)
        require(operation == "generate" or (session_id is None and output_schema is None), "INVALID_ARGUMENT", "embedding cannot use session/output schema")
        media_ids = params.get("media")
        media_parts = None
        if media_ids is not None:
            # Multimodal is generation-only and vision-only. Failing closed here means a
            # text-only endpoint is told why rather than silently ignoring the images.
            require(operation == "generate", "INVALID_ARGUMENT", "media is only supported for generation")
            require("media.read" in app["grants"], "PERMISSION_DENIED", "media.read grant required")
            require("vision" in self.profiles.capabilities(backend), "NOT_SUPPORTED",
                    "model profile %r does not declare the 'vision' capability; "
                    "set capabilities:[\"generation\",\"vision\"] on the profile" % profile_name)
            media_parts = self._media_parts(app, media_ids)
        # A timeout is a patience bound, not part of what a request *is*. Retrying the same
        # call with longer patience is the ordinary retry, and `Router._model` clamps
        # `timeout_ms` to the deadline a run has left, which shrinks with the wall clock -
        # so including it made the fingerprint change between two attempts of the *same*
        # step and refused a replay that should have reused the task. What still separates
        # two requests is the content: prompt, messages, tools, media, limits and profile.
        fingerprint = hashlib.sha256(encode([prompt, max_tokens, session_id, output_schema, operation, stream, profile_name, messages_override, tools, media_ids]).encode()).hexdigest()
        existing = self.store.db.execute(
            "SELECT * FROM tasks WHERE app_id=? AND user_id=? AND request_key=?",
            (app["id"], app["user_id"], key)).fetchone()
        if existing:
            require(existing["fingerprint"] == fingerprint, "CONFLICT", "idempotency key reused with different request")
            # A repeated key with a matching request is the idempotent path: the caller
            # gets the task that key already ran, in whatever state it is in. Traced
            # because it is also the recovery path for a run replaying a step, and
            # "reused" vs "started" is exactly the distinction a truncation or a
            # cost investigation needs.
            trace("model", "task.reused", task_id=existing["id"], state=existing["state"],
                  operation=operation, profile=profile_name, app=app["id"])
            return self._view(existing)
        trace("model", "task.submit", app=app["id"], operation=operation,
              profile=profile_name, max_tokens=max_tokens,
              prompt_chars=len(prompt), messages=len(messages_override or []),
              tools=len(tools or []))
        count = self.store.db.execute("SELECT COUNT(*) FROM tasks WHERE app_id=?", (app["id"],)).fetchone()[0]
        require(count < 1000, "QUOTA_EXCEEDED", "task history full; forget terminal tasks")
        # Count physical work even if its logical task has been cancelled.
        require(len(self.active) < 2, "RESOURCE_BUSY", "inference workers occupied")
        require(sum(x["app_id"] == app["id"] for x in self.active.values()) <
                app["manifest"]["resources"].get("max_concurrent_tasks", 1),
                "QUOTA_EXCEEDED", "application inference concurrency exceeded")
        messages = messages_override or [{"role": "user", "content": prompt}]
        if media_parts:
            # Attach to the final user turn only. Parts stay out of the session history and
            # the idempotency fingerprint: they are a bounded, inlined view of blobs that
            # already have their own digest, so persisting them would double the state cost.
            messages = [dict(m) for m in messages]
            messages[-1]["content"] = [{"type": "text", "text": prompt}] + media_parts
        if session_id:
            require("ai.session" in app["grants"], "PERMISSION_DENIED", "ai.session grant required")
            require(self.sessions is not None and hasattr(backend, "generate_messages"),
                    "NOT_SUPPORTED", "backend does not support conversation history")
            messages = self.sessions.prepare(app, session_id, prompt)
        require(self.sources_valid(app, [ref for message in messages for ref in message.get("refs", [])]),
                "SOURCE_REVOKED", "model input contains unauthorized context")
        profile = "background" if app["state"] == "background" else app["manifest"]["resources"].get("inference", {}).get("profile", "foreground")
        permission = "ai.embed" if operation == "embed" else "ai.generate"
        lease = self.broker.acquire(app, "compute.inference", timeout_ms, profile, permission)
        task_id = uuid.uuid4().hex
        now = time.time()
        try:
            self.store.db.execute("INSERT INTO tasks VALUES(?,?,?,?,?,?,?,?,?,?)",
                                  (task_id, app["id"], app["user_id"], key, fingerprint,
                                   "queued", None, None, now, now))
            self.store.db.execute("INSERT INTO task_context VALUES(?,?)", (task_id, encode({"operation": "embed" if operation == "embed" else "generate", "model_identity": self.model_identity(profile_name),
                "refs": [ref for message in messages for ref in message.get("refs", [])]})))
        except Exception:
            self.broker.release(app, lease["id"])
            raise
        self.active[task_id] = {"app_id": app["id"], "user_id": app["user_id"],
                                "lease_id": lease["id"], "deadline": self.broker.deadlines[lease["id"]],
                                "session_id": session_id, "messages": messages, "output_schema": output_schema, "operation": operation, "stream": stream,
                                "backend": backend, "override": messages_override is not None, "tools": tools or []}
        if session_id:
            self.sessions.reserve(app, session_id, task_id)
        self.store.event("task.queued", {"task_id": task_id}, app["id"], app["user_id"])
        try:
            self.pool.submit(self._execute, task_id, app, prompt, max_tokens)
        except RuntimeError:
            self._finish(task_id, "interrupted", error={"code": "RUNTIME_SHUTDOWN"})
            self.active.pop(task_id, None)
        return self.get(app, task_id)

    @staticmethod
    def _view(row):
        return {key: json.loads(row[key]) if row[key] is not None and key in {"result", "error"} else row[key]
                for key in ("id", "state", "result", "error", "created", "updated")}

    def get(self, app, task_id):
        text(task_id, "task_id", 128)
        row = self.store.db.execute("SELECT * FROM tasks WHERE id=? AND app_id=? AND user_id=?",
                                    (task_id, app["id"], app["user_id"])).fetchone()
        require(row is not None, "NOT_FOUND", "task not found")
        if "grants" in app:
            context = self.store.db.execute("SELECT context FROM task_context WHERE task_id=?", (task_id,)).fetchone()
            operation = json.loads(context[0])["operation"] if context else "generate"
            require("ai." + operation in app["grants"], "PERMISSION_DENIED", "task operation permission revoked")
        return self._view(row)

    def _complete(self, task_id, state, result=None, error=None):
        """Make a task terminal and release its slot in one critical section.

        The terminal row state and the task's entry in `self.active` have to become visible
        together. A caller that has been told a task succeeded will immediately submit the
        next one, and `submit` counts `active` to enforce the application's concurrency
        limit - so if the slot were freed a lock release later, that submission could be
        refused with `QUOTA_EXCEEDED` while the runtime was in fact idle. That window was
        real and showed up as an intermittent failure in the suite, not as a flake in the
        test: the observable state and the resource accounting disagreed.

        Idempotent: `_finish` is a compare-and-set, so a late caller cannot resurrect a finished
        task, and the pop is a no-op once the slot is gone. The lease is released by
        `_finish` itself; only the `active` entry is this method's business.

        Cancellation is deliberately not routed through here. `cancel`, `cancel_app` and the
        deadline sweep call `_finish` alone, because the worker is still running and
        `forget` refuses to drop a task whose backend has not exited - that is what keeps
        the slot occupied for a cancelled task.
        """
        with self.store.lock:
            self._finish(task_id, state, result=result, error=error)
            self.active.pop(task_id, None)

    def _finish(self, task_id, state, result=None, error=None):
        info = self.active.get(task_id)
        result_json = encode(result) if result is not None else None
        error_json = encode(error) if error is not None else None
        if state == "succeeded" and result_json and info:
            app_row = self.store.db.execute("SELECT manifest FROM apps WHERE id=?", (info["app_id"],)).fetchone()
            if app_row:
                state_budget(self.store, {"id": info["app_id"], "manifest": json.loads(app_row[0])}, len(result_json.encode()))
        self.store.db.execute("BEGIN IMMEDIATE")
        try:
            changed = self.store.db.execute(
                "UPDATE tasks SET state=?,result=?,error=?,updated=? WHERE id=? AND state IN ('queued','running')",
                (state, result_json, error_json, time.time(), task_id)).rowcount
            if changed and info:
                if info.get("session_id"):
                    self.sessions.finish(info["session_id"], task_id, info["messages"], result if state == "succeeded" else None)
                self.store.event("task." + state, {"task_id": task_id}, info["app_id"], info["user_id"])
            self.store.db.execute("COMMIT")
        except Exception:
            self.store.db.execute("ROLLBACK")
            raise
        if changed and info:
            lease = self.broker.leases.get(info["lease_id"])
            if lease:
                self.broker._remove(lease, "task." + state)

    def cancel(self, app, task_id):
        self.get(app, task_id)
        self._finish(task_id, "cancelled")
        return self.get(app, task_id)

    def forget(self, app, task_id):
        require(self.get(app, task_id)["state"] in TERMINAL and task_id not in self.active,
                "INVALID_STATE", "task must be terminal and backend execution finished")
        self.store.db.execute("DELETE FROM tasks WHERE id=?", (task_id,))
        self.store.db.execute("DELETE FROM task_context WHERE task_id=?", (task_id,))
        return {"forgotten": True}

    def cancel_app(self, app_id, reason):
        for task_id, info in list(self.active.items()):
            if info["app_id"] == app_id:
                self._finish(task_id, "cancelled", error={"code": "REVOKED", "message": reason})

    def tick(self):
        self.broker.sweep()
        for task_id, info in list(self.active.items()):
            if time.monotonic() >= info["deadline"]:
                self._finish(task_id, "timed_out", error={"code": "DEADLINE_EXCEEDED"})
            elif info["lease_id"] not in self.broker.leases:
                self._finish(task_id, "cancelled", error={"code": "LEASE_REVOKED"})

    def _execute(self, task_id, app, prompt, max_tokens):
        try:
            with self.store.lock:
                self.tick()
                if self.get(app, task_id)["state"] in TERMINAL:
                    return
                self.store.db.execute("UPDATE tasks SET state='running',updated=? WHERE id=?",
                                      (time.time(), task_id))
                self.store.event("task.running", {"task_id": task_id}, app["id"], app["user_id"])
                timeout = max(0.001, self.active[task_id]["deadline"] - time.monotonic())
                info = dict(self.active[task_id])
            model_messages = [{k: v for k, v in message.items() if k in ("role", "content", "tool_calls", "tool_call_id", "name")} for message in info["messages"]]
            if info["operation"] == "embed":
                result = info["backend"].embed(prompt, timeout)
            elif info["operation"] == "agent":
                require(hasattr(info["backend"], "agent_step"), "NOT_SUPPORTED", "backend has no agent tool-call protocol")
                result = info["backend"].agent_step(model_messages, info["tools"], max_tokens, timeout)
            elif info["stream"]:
                chunks = []
                size = 0
                generator = info["backend"].stream_generate(model_messages, max_tokens, timeout)
                try:
                    for chunk in generator:
                        require(isinstance(chunk, str), "BACKEND_ERROR", "model delta must be text")
                        size += len(chunk.encode())
                        require(size <= 2097152, "BACKEND_ERROR", "model text exceeds output budget")
                        with self.store.lock:
                            self.tick()
                            if self.get(app, task_id)["state"] in TERMINAL:
                                return
                            require(self.sources_valid(app, [ref for m in info["messages"] for ref in m.get("refs", [])]), "SOURCE_REVOKED", "session context source invalidated")
                            state_budget(self.store, app, 2 * len(chunk.encode()) + 256)
                            self.store.event("task.delta", {"task_id": task_id, "text": chunk}, app["id"], app["user_id"])
                            if self.on_delta:
                                self.on_delta(task_id, chunk)
                        chunks.append(chunk)
                finally:
                    if hasattr(generator, "close"):
                        generator.close()
                result = {"text": "".join(chunks), "model": getattr(info["backend"], "model", info["backend"].name),
                          "backend": info["backend"].name, "simulated": info["backend"].name == "fixture"}
            else:
                # A multimodal turn carries content parts, so it must go through
                # generate_messages even with no session: `generate(prompt)` would take the
                # plain-text prompt and silently drop every image part.
                multimodal = isinstance(info["messages"][-1].get("content"), list)
                result = (info["backend"].generate_messages(model_messages, max_tokens, timeout)
                          if info["session_id"] or info["override"] or multimodal
                          else info["backend"].generate(prompt, max_tokens, timeout))
            if info["output_schema"] is not None:
                try:
                    structured = json.loads(result["text"])
                except (ValueError, TypeError) as error:
                    raise AiosError("SCHEMA_MISMATCH", "model did not produce JSON") from error
                validate(structured, info["output_schema"])
                result["structured"] = structured
            with self.store.lock:
                self.tick()
                require(self.sources_valid(app, [ref for m in info["messages"] for ref in m.get("refs", [])]), "SOURCE_REVOKED", "session context source invalidated")
                # _finish is a compare-and-set: late outputs never resurrect a task.
                self._complete(task_id, "succeeded", result=result)
        except Exception as exc:
            error = exc.as_dict() if isinstance(exc, AiosError) else {"code": "BACKEND_ERROR", "message": "backend failed"}
            self._complete(task_id, "failed", error=error)
        finally:
            # Only reached on an early return (the task was already terminal, or was
            # cancelled while this worker was running). `_complete` is a no-op otherwise,
            # which is what lets the normal path release the slot in one step.
            self._complete(task_id, "interrupted", error={"code": "RUNTIME_SHUTDOWN"})

    def close(self):
        with self.store.lock:
            for task_id in list(self.active):
                self._finish(task_id, "interrupted", error={"code": "RUNTIME_SHUTDOWN"})
        self.pool.shutdown(wait=True, cancel_futures=False)

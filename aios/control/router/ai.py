"""Direct model calls and the tasks they become.

Reached from `Core._app_call`, which decides only which router owns a method. The body is
what it always was; what changed is that it is no longer sitting in the middle of the
control plane's method table.
"""

from ...infra.errors import require


class Deferred:
    """A result the router cannot produce while the dispatch lock is held.

    `Core._dispatch` holds the store lock for the whole call, and a model worker needs
    the same lock before it can write the terminal row. Waiting here would therefore
    wait for a lock this thread is holding: a deadlock, not a slow call. The router
    submits and returns this sentinel; `Core.dispatch` resolves it *after* `_dispatch`
    has returned and the `with self.store.lock` block has exited.
    """

    def __init__(self, core, app, task_id, requested_model=None, timeout_ms=30000):
        self.core = core
        self.app = app
        self.task_id = task_id
        self.requested_model = requested_model
        self.timeout_ms = timeout_ms

    def resolve(self):
        return self.core.wait_chat(self.app, self.task_id,
                                   requested_model=self.requested_model,
                                   timeout_ms=self.timeout_ms)


class AIRouter:
    """Direct model calls and the tasks they become."""

    def __init__(self, core):
        self.core = core

    def __getattr__(self, name):
        # Forward on lookup: Core wires its subsystems in __init__ and these routers are
        # built with it, so a copy taken now would be a snapshot of a half-built Core.
        return getattr(self.core, name)

    def submit_chat(self, app, params):
        """Admit a chat request and return its task, without waiting for it.

        The HTTP adapter uses this for `stream=true` (it follows the task's deltas) and
        the synchronous RPC path uses it for the non-streaming case. Both get the same
        permission, admission, idempotency and audit path as every other model call.
        """
        self._permit(app, "ai.generate")
        self.router["vehicle"].admit(
            "compute.inference",
            "background" if app["state"] == "background" else "foreground")
        return self.runtime.submit_chat(app, params)

    def handle(self, app, method, params):
        if method == "ai.generate":
            # SSE is an HTTP transport. The RPC envelope has no frame channel, and
            # accepting `stream=true` here would silently downgrade it to a non-stream
            # call - the caller would believe it had subscribed to deltas.
            require(params.get("stream") is not True, "NOT_SUPPORTED",
                    "stream=true is only available on POST /v1/chat/completions; "
                    "drop the field to use the synchronous ai.generate call")
            task = self.submit_chat(app, params)
            return Deferred(self.core, app, task["id"],
                            requested_model=params.get("model"),
                            timeout_ms=params.get("timeout_ms", 30000))
        if method == "ai.embed":
            self._permit(app, method)
            self.router["vehicle"].admit(
                "compute.inference",
                "background" if app["state"] == "background" else "foreground")
            return self.runtime.submit(app, params, "embed")
        require(method in ("task.get", "task.cancel", "task.forget"), "METHOD_NOT_FOUND", "unknown method")
        require(bool({"ai.generate", "ai.embed"} & set(app["grants"])), "PERMISSION_DENIED", "AI task permission required")
        self.platform.guard_task(app, params.get("task_id"))
        handler = {"task.get": self.runtime.get, "task.cancel": self.runtime.cancel,
                   "task.forget": self.runtime.forget}[method]
        return handler(app, params.get("task_id"))

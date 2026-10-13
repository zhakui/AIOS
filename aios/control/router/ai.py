"""Direct model calls and the tasks they become.

Reached from `Core._app_call`, which decides only which router owns a method. The body is
what it always was; what changed is that it is no longer sitting in the middle of the
control plane's method table.
"""

from ...infra.errors import require


class AIRouter:
    """Direct model calls and the tasks they become."""

    def __init__(self, core):
        self.core = core

    def __getattr__(self, name):
        # Forward on lookup: Core wires its subsystems in __init__ and these routers are
        # built with it, so a copy taken now would be a snapshot of a half-built Core.
        return getattr(self.core, name)

    def handle(self, app, method, params):
        if method in ("ai.generate", "ai.embed"):
            self._permit(app, method)
            self.router["vehicle"].admit("compute.inference", "background" if app["state"] == "background" else "foreground")
            return self.runtime.submit(app, params, method.split(".")[1])
        require(method in ("task.get", "task.cancel", "task.forget"), "METHOD_NOT_FOUND", "unknown method")
        require(bool({"ai.generate", "ai.embed"} & set(app["grants"])), "PERMISSION_DENIED", "AI task permission required")
        self.platform.guard_task(app, params.get("task_id"))
        handler = {"task.get": self.runtime.get, "task.cancel": self.runtime.cancel,
                   "task.forget": self.runtime.forget}[method]
        return handler(app, params.get("task_id"))

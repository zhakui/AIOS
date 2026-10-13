"""Session lifetime: create, attach, fork, compact, suspend.

Reached from `Core._app_call`, which decides only which router owns a method. The body is
what it always was; what changed is that it is no longer sitting in the middle of the
control plane's method table.
"""

from ...infra.errors import require


class SessionRouter:
    """Session lifetime: create, attach, fork, compact, suspend."""

    def __init__(self, core):
        self.core = core

    def __getattr__(self, name):
        # Forward on lookup: Core wires its subsystems in __init__ and these routers are
        # built with it, so a copy taken now would be a snapshot of a half-built Core.
        return getattr(self.core, name)

    def handle(self, app, method, params):
        self._permit(app, "ai.session")
        if method == "session.create":
            return self.sessions.create(app, params)
        if method == "session.get":
            return self.sessions.get(app, params.get("session_id"))
        if method == "session.close":
            return self.sessions.close(app, params.get("session_id"))
        if method in ("session.list", "session.attach", "session.detach", "session.compact", "session.fork"):
            return getattr(self.sessions, method.split(".")[1])(app, params)
        require(method in ("session.suspend", "session.resume"), "METHOD_NOT_FOUND", "unknown session method")
        return self.sessions.transition(app, params.get("session_id"), "active" if method.endswith("resume") else "suspended")

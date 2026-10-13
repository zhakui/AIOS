"""Resource leases, admitted against live vehicle state before every operation.

Reached from `Core._app_call`, which decides only which router owns a method. The body is
what it always was; what changed is that it is no longer sitting in the middle of the
control plane's method table.
"""

from ...infra.errors import require


class ResourceRouter:
    """Resource leases, admitted against live vehicle state before every operation."""

    def __init__(self, core):
        self.core = core

    def __getattr__(self, name):
        # Forward on lookup: Core wires its subsystems in __init__ and these routers are
        # built with it, so a copy taken now would be a snapshot of a half-built Core.
        return getattr(self.core, name)

    def handle(self, app, method, params):
        """Resource leases are admitted against live vehicle state before every operation."""
        if method == "resource.acquire":
            profile = params.get("profile", "foreground")
            require(app["state"] != "background" or profile in ("background", "idle"),
                    "INVALID_ARGUMENT", "background app must request background/idle profile")
            self.router["vehicle"].admit(params.get("resource"), profile)
            return self.broker.acquire(app, params.get("resource"), params.get("ttl_ms", 30000), profile)
        if method == "resource.renew":
            lease = self.broker.get(app, params.get("lease_id"))
            self.router["vehicle"].admit(lease.resource, lease.profile)
            return self.broker.renew(app, lease.id, params.get("ttl_ms", 30000))
        require(method == "resource.release", "METHOD_NOT_FOUND", "unknown resource method")
        return self.broker.release(app, params.get("lease_id"))

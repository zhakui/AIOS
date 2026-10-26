"""The managed outbound proxy. Every request is scoped by the application's own grants.

Reached from `Core._app_call`, which decides only which router owns a method. The body is
what it always was; what changed is that it is no longer sitting in the middle of the
control plane's method table.
"""

from ...infra.errors import require, text
from ...infra.hardware import OPERATIONS


class NetworkRouter:
    """The managed outbound proxy. Every request is scoped by the application's own grants."""

    def __init__(self, core):
        self.core = core

    def __getattr__(self, name):
        # Forward on lookup: Core wires its subsystems in __init__ and these routers are
        # built with it, so a copy taken now would be a snapshot of a half-built Core.
        return getattr(self.core, name)

    def handle(self, app, method, params):
        if method in ("network.link.subscribe", "network.link.unsubscribe"):
            # Link subscriptions share the stream data plane; only the namespace is
            # owned by this router, so that `network.*` keeps resolving in one place.
            return self.streams.handle(app, method, params)
        if method == "network.link":
            # Link state is a device reading, not the managed outbound proxy. It is
            # authorized by `network.link.read`, not by the proxy's request grant.
            self._permit(app, "network.link.read")
            interface = params.get("interface")
            if interface is not None:
                interface = text(interface, "interface", 64)
            return self.router["hardware"].call(
                "network", "status", interface,
                timeout_ms=OPERATIONS[method]["timeout_ms"])
        self._permit(app, "network.request")
        if method == "network.status":
            return self.network.status(app)
        if method == "network.request":
            return self.network.submit(app, params)
        require(method in ("network.get", "network.cancel", "network.forget"), "METHOD_NOT_FOUND", "unknown method")
        return getattr(self.network, method.split(".")[1])(app, params.get("request_id"))

"""What happens to a running installation when its lifecycle state changes.

Moving an installation between foreground, background, suspended and stopped is the one
place where every subsystem has to be told at once: runs are suspended or dropped, network
requests are cancelled, the supervised process is stopped, model work is abandoned and
resource leases are rewritten. That coordination is a lifecycle rule, not a Core
mechanism, so it lives here with the transitions it allows rather than in the middle of
the dispatch table.

`Core` keeps a thin `_transition` that delegates, because the lifecycle router also needs
to suspend an installation from inside the vehicle router.
"""
from ..infra.errors import require
from ..infra.trace import trace

__all__ = ["Lifecycle"]

# Which state may follow which. A transition that is not listed is refused rather than
# ignored: an application that asks to go from `installed` straight to `background` has
# misunderstood what its lifecycle means, and silently correcting it would hide that.
TRANSITIONS = {
    "installed": {"foreground", "stopped"}, "stopped": {"foreground"},
    "foreground": {"background", "suspended", "stopped"},
    "background": {"foreground", "suspended", "stopped"},
    "suspended": {"foreground", "stopped"},
}


class Lifecycle:
    """The lifecycle state machine, and everything a transition has to settle."""

    def __init__(self, core):
        self.core = core

    def __getattr__(self, name):
        # Forward on lookup: Core wires its subsystems in __init__ and this is built with
        # it, so a copy taken now would be a snapshot of a half-built Core.
        return getattr(self.core, name)

    def transition(self, app, target):
        # Each settle step is traced because a transition touches every subsystem at once,
        # and "which of the six refused" is the question a stuck app always asks.
        trace("lifecycle", "transition.enter", app=app["id"], state=app["state"], target=target)
        require(isinstance(target, str) and target in TRANSITIONS.get(app["state"], set()),
                "INVALID_STATE", "invalid lifecycle transition")
        if target == "background":
            require(app["manifest"]["lifecycle"].get("background_allowed", False),
                    "PERMISSION_DENIED", "background execution not granted")
        if target in ("foreground", "background"):
            require(app["user_id"] in self.active_users, "PERMISSION_DENIED", "inactive user")
            self.router["vehicle"].admit(None, target)
        # Workflow checkpoints belong to the platform, not arbitrary process heap snapshots.
        checkpoint = target == "suspended" and app["manifest"]["lifecycle"].get("suspend_policy") == "checkpoint"
        if target in ("suspended", "stopped"):
            self.platform.runs.suspend_owner(app["id"], checkpoint)
            self.network.cancel_app(app["id"])
            self.supervisor.stop(app["id"])
            self.runtime.cancel_app(app["id"], "lifecycle transition")
            self.broker.revoke_app(app["id"], "lifecycle transition")
        elif app["state"] in ("foreground", "background"):
            for lease in self.broker.leases.values():
                if lease.app_id == app["id"]:
                    lease.profile = target
        release = self.releases.active(app["id"])
        if target in ("foreground", "background") and release:
            require(self.store.db.execute("SELECT 1 FROM meta WHERE key=?", ("android.pending." + app["id"],)).fetchone() is None,
                    "ANDROID_RECONCILIATION_REQUIRED", "Android install intent pending; retry exact signed package")
            trusted = self.store.db.execute("SELECT revoked FROM trust_keys WHERE id=?", (release["publisher"],)).fetchone()
            require(trusted is not None and not trusted[0], "UNTRUSTED_PUBLISHER", "publisher revoked")
            self.supervisor.start(app, release)
        self.store.db.execute("UPDATE apps SET state=? WHERE id=?", (target, app["id"]))
        self.store.event("app.state", {"state": target}, app["id"], app["user_id"])
        trace("lifecycle", "transition.settled", app=app["id"], target=target,
              runs_suspended=target in ("suspended", "stopped"),
              supervisor_started=bool(target in ("foreground", "background") and release))
        return {"state": target}
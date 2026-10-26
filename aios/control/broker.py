import time
import uuid
from dataclasses import asdict, dataclass

from ..infra.errors import require, integer
from ..infra.manifest import RESOURCES, resource_grants


@dataclass
class Lease:
    id: str
    app_id: str
    user_id: str
    resource: str
    expires_at: float
    profile: str
    granted_service_level: str = "best_effort"
    generation: int = 0


class ResourceBroker:
    def __init__(self, emit, clock=time.monotonic, store=None):
        self.leases = {}
        self.deadlines = {}
        self.emit = emit
        self.clock = clock
        self.store = store

    def _next_generation(self):
        """Allocate a durable, monotonically increasing lease generation.

        The counter must outlive the process even though leases do not: a buffer captured
        under generation N has to become detectably stale after a restart re-acquires the
        same resource. If the counter reset to zero on every boot, a new lease could reuse
        an old generation and a revoked capture would look valid again.
        """
        if self.store is None:
            return len(self.leases) + 1
        with self.store.lock:
            self.store.db.execute("INSERT OR IGNORE INTO meta VALUES('lease.generation','0')")
            self.store.db.execute("UPDATE meta SET value=CAST(value AS INTEGER)+1 WHERE key='lease.generation'")
            # `meta.value` is TEXT, so it comes back as a string. Without the cast a lease
            # would carry "1" while a stored blob carries 1, and every bound capture would
            # be misreported as a superseded generation.
            return int(self.store.db.execute(
                "SELECT value FROM meta WHERE key='lease.generation'").fetchone()[0])

    def sweep(self):
        for lease in list(self.leases.values()):
            if self.deadlines[lease.id] <= self.clock():
                self._remove(lease, "expired")

    def _remove(self, lease, reason):
        self.leases.pop(lease.id, None)
        self.deadlines.pop(lease.id, None)
        self.emit("resource.revoked", {"lease_id": lease.id, "reason": reason},
                  lease.app_id, lease.user_id)

    def acquire(self, app, resource, ttl_ms=30000, profile="foreground", permission=None):
        self.sweep()
        require(isinstance(resource, str) and resource in RESOURCES,
                "INVALID_ARGUMENT", "unknown resource")
        allowed = {permission} if permission else resource_grants(resource)
        require(bool(allowed & set(app["grants"])), "PERMISSION_DENIED",
                "resource permission denied")
        # A lease must outlive the work it authorises, so it accepts the same ceiling as a
        # model call (300s); a long reasoning call is not bounded by 60s.
        integer(ttl_ms, "ttl_ms", 100, 300000)
        require(profile in ("interactive", "foreground", "background", "idle"),
                "INVALID_ARGUMENT", "unknown profile")
        # The quota check and the lease that satisfies it have to be one step.
        #
        # They were not. Two threads could both count the leases, both see room, and both
        # take one - so an application was issued more leases than its manifest allowed,
        # and the `max_leases` ceiling was advisory rather than enforced. The same race
        # let two threads both take the last unit of a globally finite resource.
        #
        # The store lock is held across the check and the insert. It is the same lock
        # the platform serializes data access on, so the lease table and the resource
        # counters are read and written under one rule.
        with self.store.lock:
            own = [x for x in self.leases.values() if x.app_id == app["id"]]
            require(len(own) < app["manifest"]["resources"].get("max_leases", 2),
                    "QUOTA_EXCEEDED", "application lease quota exceeded")
            require(sum(x.resource == resource for x in self.leases.values()) < RESOURCES[resource][1],
                    "RESOURCE_BUSY", "resource capacity exhausted; retry after release")
            lease = Lease(uuid.uuid4().hex, app["id"], app["user_id"], resource,
                          time.time() + ttl_ms / 1000, profile, generation=self._next_generation())
            self.leases[lease.id] = lease
            self.deadlines[lease.id] = self.clock() + ttl_ms / 1000
        self.emit("resource.acquired", asdict(lease), app["id"], app["user_id"])
        return asdict(lease)

    def get(self, app, lease_id, resource=None):
        self.sweep()
        require(isinstance(lease_id, str), "INVALID_ARGUMENT", "lease_id must be a string")
        lease = self.leases.get(lease_id)
        require(lease is not None and lease.app_id == app["id"] and lease.user_id == app["user_id"],
                "LEASE_INVALID", "lease unavailable")
        require(resource is None or lease.resource == resource, "LEASE_INVALID", "wrong resource")
        return lease

    def renew(self, app, lease_id, ttl_ms):
        integer(ttl_ms, "ttl_ms", 100, 60000)
        lease = self.get(app, lease_id)
        lease.expires_at = time.time() + ttl_ms / 1000
        self.deadlines[lease.id] = self.clock() + ttl_ms / 1000
        return asdict(lease)

    def release(self, app, lease_id):
        self._remove(self.get(app, lease_id), "released")
        return {"released": True}

    def revoke_app(self, app_id, reason):
        for lease in list(self.leases.values()):
            if lease.app_id == app_id:
                self._remove(lease, reason)

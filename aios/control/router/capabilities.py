"""Discovery of callable capabilities, and invocation through an export.

Reached from `Core._app_call`, which decides only which router owns a method. The body is
what it always was; what changed is that it is no longer sitting in the middle of the
control plane's method table.
"""

import copy
import json
import uuid

from ...infra.catalog import describe
from ...infra.errors import require, text
from ...policy import schema_validate


class CapabilitiesRouter:
    """Discovery of callable capabilities, and invocation through an export."""

    def __init__(self, core):
        self.core = core

    def __getattr__(self, name):
        # Forward on lookup: Core wires its subsystems in __init__ and these routers are
        # built with it, so a copy taken now would be a snapshot of a half-built Core.
        return getattr(self.core, name)

    def handle(self, app, method, params):
        """Discovery of callable capabilities, and invocation through an export."""
        if method == "capabilities.list":
            builtins = describe(app["grants"])
            signals = [signal for signal, permission in self.vehicle.SIGNAL_PERMISSIONS.items() if permission in app["grants"]]
            for item in builtins:
                if item["name"] in ("vehicle.read", "vehicle.subscribe", "vehicle.unsubscribe"):
                    item["signals"] = signals
            return builtins + [{k: v for k, v in export.items() if k not in ("definition", "provider_grants")}
                               for export in self._exports(app) if export["permission"] in app["grants"]]
        require(method == "capability.invoke", "METHOD_NOT_FOUND", "unknown method")
        name = text(params.get("name"), "name", 100)
        provider = text(params.get("provider_id"), "provider_id", 128)
        matches = [e for e in self._exports(app) if e["name"] == name and e["provider_id"] == provider]
        require(bool(matches), "NOT_FOUND", "exported capability not available")
        export = matches[0]
        role = self._export_authority(app, export)
        inputs = params.get("inputs", params.get("input", {}))
        schema_validate(inputs, export["schemas"]["input"])
        # A capability is an exported Workflow, so it runs as one: a DAG on the shared run
        # harness, which means it gets a budget, a checkpoint, provenance revalidation and
        # cancellation for free. It used to run on a second engine with none of those.
        return self.platform.dispatch(role, "workflow.run", {
            "definition": export["definition"], "input": inputs,
            # Defaulted rather than required: a DAG node calls this without thinking about
            # idempotency, and the parent child-run key already makes a node's own
            # re-submission a no-op.
            "idempotency_key": params.get("idempotency_key") or uuid.uuid4().hex})

    def _exports(self, caller):
        exports = []
        rows = self.store.db.execute("SELECT a.*,r.exports,r.digest FROM apps a JOIN deployments d ON a.id=d.app_id JOIN releases r ON d.active=r.digest JOIN trust_keys t ON r.publisher=t.id WHERE a.user_id=? AND t.revoked=0 AND a.state IN ('foreground','background')", (caller["user_id"],)).fetchall()
        for row in rows:
            for export in json.loads(row["exports"]):
                exports.append({**export, "provider_id": row["id"], "provider_grants": json.loads(row["grants"]), "digest": row["digest"]})
        return exports

    def _export_authority(self, caller, export):
        """The provider installation, narrowed to what this caller may reach.

        The provider is not the caller and never fully trusts itself here: its grants are
        intersected with the caller's and with the grants the publisher declared, and its
        network service list with the caller's. The result must still match the digest
        that was signed, so swapping or revoking a release cuts the capability off.
        """
        self._permit(caller, export["permission"])
        provider = self._resolve_app(export["provider_id"], caller["user_id"])
        active = self.releases.active(provider["id"])
        require(active is not None and active["digest"] == export["digest"],
                "REVOKED", "provider version changed")
        trusted = self.store.db.execute(
            "SELECT revoked FROM trust_keys WHERE id=?", (active["publisher"],)).fetchone()
        require(trusted is not None and not trusted[0], "REVOKED", "publisher revoked")
        grants = sorted(set(provider["grants"]) & set(caller["grants"]) & set(export["provider_grants"]))
        # The caller reaches the capability through `capability.invoke`, not through
        # `workflow.execute`, so it is not expected to hold that permission. It is added
        # back for exactly one reason: the DAG has to be runnable. The export's own
        # permission is deliberately *not* re-added - that would let a capability invoke
        # itself.
        grants = sorted(set(grants) | {"workflow.execute"})
        services = (set(provider["manifest"]["resources"].get("network", {}).get("services", []))
                    & set(caller["manifest"]["resources"].get("network", {}).get("services", [])))
        provider = copy.deepcopy(provider)
        provider["grants"] = grants
        provider["manifest"]["resources"].setdefault("network", {})["services"] = sorted(services)
        return self._invoked_by(provider, caller)

    def _invoked_by(self, role, caller):
        """Let the caller observe a run it triggered but does not own.

        A capability runs under the provider's identity, so the caller cannot poll it by
        owner. This is read authority only: it is recorded in the run's frozen authority
        and checked when the row is read, so it cannot widen what the run may do.
        """
        role = copy.deepcopy(role)
        role["_requester_id"] = caller["id"]
        return role

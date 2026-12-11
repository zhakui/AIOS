"""The administrative and simulator control surface.

Split out of ``core.py`` so that identity/authentication/dispatch (the data path
an application sees) and the operator-facing control plane can be read, reviewed
and changed independently.

``Admin`` is composed by ``Core`` and reaches back through ``self.core`` for the
shared services (store, runtime, network, supervisor, releases, platform). Every
handler here is reachable only after ``Core.dispatch`` has verified an
administrator credential against the admin token hash.

Each RPC method is one small handler registered in ``ROUTES``; ``handle`` only
resolves the name, so adding a method means adding a route and a function rather
than growing one conditional.
"""
import json
import secrets
import time

from ..infra.errors import AiosError, require, text
from ..policy import Approvals, state_bytes
from ..infra.manifest import validate_manifest
from ..models import backend_from_profile_config
from ..models import category_of
from ..models.manager import LEVELS
from ..models.packages import read_model_package
from ..infra.package.bundle import MAX_MODEL_PACKAGE
from ..infra.database.store import encode, token_hash
from ..simulator.vehicle import SimulatedVehicle


class Admin:
    """Handlers for the ``admin.*`` and ``simulator.*`` RPC namespaces."""

    ROUTES = {
        "admin.extensions.status": "_extensions_status",
        "admin.extensions.load": "_extensions_load",
        "admin.mcp.configure": "_mcp_configure",
        "admin.model.list": "_model_list",
        "admin.model.configure": "_model_configure",
        "admin.model.remove": "_model_remove",
        "admin.model.package.install": "_model_package_install",
        "admin.model.package.list": "_model_package_list",
        "admin.model.package.remove": "_model_package_remove",
        "admin.model.instance.load": "_model_instance_load",
        "admin.model.instance.unload": "_model_instance_unload",
        "admin.model.instance.status": "_model_instance_status",
        "admin.user.activate": "_user_activate",
        "admin.user.switch": "_user_switch",
        "admin.installations.list": "_installations_list",
        "admin.approvals.list": "_approvals_list",
        "admin.approvals.get": "_approvals_get",
        "admin.approvals.decide": "_approvals_decide",
        "admin.android.probe": "_android_probe",
        "admin.android.pending": "_android_pending",
        "admin.system.metrics": "_system_metrics",
        "admin.manifest.validate": "_manifest_validate",
        "admin.publisher.trust": "_publisher_trust",
        "admin.publisher.revoke": "_publisher_revoke",
        "admin.network.configure": "_network_configure",
        "admin.network.set_online": "_network_set_online",
        "admin.network.reset_usage": "_network_reset_usage",
        "admin.apps.install": "_apps_install",
        "admin.apps.list": "_apps_list",
        "admin.apps.releases": "_apps_releases",
        "admin.apps.rollback": "_apps_rollback",
        "admin.apps.grant": "_apps_grant",
        "admin.apps.transition": "_apps_transition",
        "admin.apps.rotate_token": "_apps_rotate_token",
        "admin.apps.uninstall": "_apps_uninstall",
        "simulator.vehicle.set": "_simulator_vehicle_set",
        "simulator.command.confirm": "_simulator_command_confirm",
        "simulator.media.set": "_simulator_media_set",
    }

    def __init__(self, core):
        self.core = core

    def handle(self, method, params):
        if method.startswith("simulator."):
            require(isinstance(self.core.vehicle, SimulatedVehicle), "NOT_SUPPORTED",
                    "simulator API disabled for real adapter")
        handler = self.ROUTES.get(method)
        if handler is None:
            raise AiosError("METHOD_NOT_FOUND", "unknown administrative method")
        return getattr(self, handler)(params)

    # ------------------------------------------------------------- extensions / mcp
    def _extensions_status(self, params):
        return self.core.platform.extensions.status()

    def _extensions_load(self, params):
        return self.core.platform.extensions.load(text(params.get("name"), "name", 64))

    def _mcp_configure(self, params):
        return self.core.platform.mcp.configure(params)

    # -------------------------------------------------------------------- models
    def _model_list(self, params):
        return {"categories": self.core.runtime.profiles.view(),
                "boot_backend": getattr(self.core.runtime.backend, "name", "fixture"),
                "profiles": [self.core.runtime.profiles.view_one(name) for name in sorted(self.core.runtime.backends)]}

    def _model_remove(self, params):
        result = self.core.runtime.profiles.remove(text(params.get("profile"), "profile", 128))
        self.core.runtime.profiles.persist()
        return result

    # ---- packaged models (contracts/05 "模型包与 OTA") -------------------------
    def _model_package_install(self, params):
        """Install a model package: validate, verify the publisher, stage it.

        `target_soc` mismatch installs as staged rather than refusing - a fleet's
        artifacts are distributed before the vehicles they target are built, and the
        gate that matters is at load time, where the SoC that will actually serve
        the model is known.
        """
        require(isinstance(params.get("data"), str) and params["data"],
                "INVALID_ARGUMENT", "package data required")
        import base64
        from ..infra.errors import AiosError
        try:
            raw = base64.b64decode(params["data"], validate=True)
        except (ValueError, TypeError) as error:
            raise AiosError("INVALID_ARGUMENT", "package data must be base64") from error
        require(len(raw) <= MAX_MODEL_PACKAGE + 1048576, "INVALID_PACKAGE", "package too large")
        package = read_model_package(raw)
        signature = package["signature"]
        require(isinstance(signature, dict), "SIGNATURE_REQUIRED",
                "model package requires publisher signature")
        key = self.core.store.db.execute(
            "SELECT * FROM trust_keys WHERE id=? AND revoked=0", (signature.get("key_id"),)).fetchone()
        require(key is not None, "UNTRUSTED_PUBLISHER", "publisher is not trusted")
        from ..infra.signing import verify
        verify(package["inventory"], signature, key["public_key"])
        manifest = package["model"]
        from pathlib import Path
        require(self.core.app_root is not None or self.core.supervisor.root is not None,
                "NOT_SUPPORTED", "package deployment requires app_root")
        root = Path(self.core.supervisor.root or self.core.app_root) / "model_packages"
        root.mkdir(parents=True, exist_ok=True)
        target = root / package["digest"]
        if not target.exists():
            target.mkdir()
            for name, content in package["files"].items():
                path = target / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(content)
        db = self.core.store.db
        existing = db.execute("SELECT digest,state FROM model_packages WHERE name=? AND version=?",
                              (manifest["name"], manifest.get("version", "1.0.0"))).fetchone()
        require(existing is None or existing["digest"] == package["digest"],
                "VERSION_CONFLICT", "model package version is immutable")
        db.execute("INSERT OR REPLACE INTO model_packages VALUES(?,?,?,?,?,?,?,?,?)",
                   (package["digest"], manifest["name"], manifest.get("version", "1.0.0"),
                    encode(manifest), key["id"], str(target), sum(b["bytes"] for b in manifest["blobs"]),
                    "staged", time.time()))
        self.core.store.event("model.package.installed",
                              {"name": manifest["name"], "digest": package["digest"],
                               "staged": manifest.get("target_soc") != self.core._local_soc()})
        return self._package_view(db, package["digest"])

    def _model_package_list(self, params):
        db = self.core.store.db
        return {"packages": [self._row_package_view(row) for row in
                             db.execute("SELECT * FROM model_packages ORDER BY created")],
                "residency": self.core.model_manager.residency()}

    def _model_package_remove(self, params):
        db = self.core.store.db
        name = text(params.get("name"), "name", 128)
        version = text(params.get("version", "1.0.0"), "version", 64)
        row = db.execute("SELECT * FROM model_packages WHERE name=? AND version=?", (name, version)).fetchone()
        require(row is not None, "NOT_FOUND", "model package not found")
        require(self.core.model_manager.instances.get(name, {}).get("state") != "loaded",
                "INVALID_STATE", "unload the model before removing its package")
        db.execute("DELETE FROM model_packages WHERE digest=?", (row["digest"],))
        return {"removed": name}

    def _model_instance_load(self, params):
        model = text(params.get("model"), "model", 128)
        version = text(params.get("version", "1.0.0"), "version", 64)
        db = self.core.store.db
        row = db.execute("SELECT * FROM model_packages WHERE name=? AND version=?", (model, version)).fetchone()
        require(row is not None, "NOT_FOUND", "model package not found")
        manifest = json.loads(row["manifest"])
        target_soc = manifest.get("target_soc")
        require(target_soc is None or target_soc == self.core._local_soc(),
                "NOT_SUPPORTED", "model package targets %r, not this platform" % target_soc)
        backend = backend_from_profile_config({"kind": "local", "revision": "%s-%s" % (model, row["digest"][:12])})
        level = params.get("level", "background")
        require(level in LEVELS and level != "unloaded", "INVALID_ARGUMENT", "unknown residency level")
        db.execute("UPDATE model_packages SET state='loaded' WHERE digest=?", (row["digest"],))
        result = self.core.model_manager.load(model, backend, level=level)
        # The load path registers the engine as a profile named after the model (DDS-056):
        # without this, a resident package could not be called at all - the presence
        # chain and the supply chain were two systems with no join. `model_manager.load`
        # stamps `instance_of` on the engine first, so the registration is residency-bound.
        self.core.runtime.profiles.register(model, backend, "generation", config={
            "kind": "local", "provider": "", "base_url": "", "model": model,
            "revision": backend.revision, "credential_env": ""})
        self.core.runtime.profiles.persist()
        return result

    def _model_instance_unload(self, params):
        result = self.core.model_manager.unload(text(params.get("model"), "model", 128),
                                                force=bool(params.get("force")))
        return result

    def _model_instance_status(self, params):
        return self.core.model_manager.status(params.get("model"))

    @staticmethod
    def _row_package_view(row):
        return {"digest": row["digest"], "name": row["name"], "version": row["version"],
                "manifest": json.loads(row["manifest"]), "publisher": row["publisher"],
                "blob_bytes": row["blob_bytes"], "state": row["state"], "created": row["created"]}

    def _package_view(self, db, digest):
        row = db.execute("SELECT * FROM model_packages WHERE digest=?", (digest,)).fetchone()
        return self._row_package_view(row)

    def _model_configure(self, params):
        profile = text(params.get("profile"), "profile", 128)
        revision = text(params.get("revision", "unversioned"), "revision", 128)
        provider = params.get("provider") or None
        kind = params.get("kind") or ("openai" if not provider else provider)
        base_url = params.get("base_url")
        model = params.get("model")
        credential_env = params.get("credential_env", "")
        require(isinstance(credential_env, str), "INVALID_ARGUMENT", "credential_env must be a string")
        category = category_of(params.get("category") or ("embedding" if model and "embed" in str(model).lower() else "generation"))
        make_default = params.get("default")
        require(make_default is None or type(make_default) is bool, "INVALID_ARGUMENT", "default must be boolean")
        capabilities = params.get("capabilities")
        require(capabilities is None or (isinstance(capabilities, list) and all(isinstance(c, str) for c in capabilities)),
                "INVALID_ARGUMENT", "capabilities must be a list of strings")
        backend = backend_from_profile_config({
            "kind": kind, "provider": provider or None, "base_url": base_url, "model": model,
            "credential_env": credential_env, "revision": revision, "capabilities": capabilities})
        config = {
            "kind": kind,
            "provider": provider or "",
            "base_url": getattr(backend, "url", "").removesuffix("/chat/completions") or base_url or "",
            "model": getattr(backend, "model", model or ""),
            "revision": revision,
            "credential_env": credential_env,
        }
        if capabilities:
            config["capabilities"] = list(capabilities)
        view = self.core.runtime.profiles.register(profile, backend, category, default=bool(make_default), config=config)
        self.core.runtime.profiles.persist()
        return view

    # --------------------------------------------------------------------- users
    def _user_activate(self, params):
        user = text(params.get("user_id"), "user_id", 128)
        self.core.active_users.add(user)
        return {"active_users": sorted(self.core.active_users)}

    def _user_switch(self, params):
        user = text(params.get("user_id"), "user_id", 128)
        self.suspend_all("user switched")
        self.core.active_user = user
        self.core.active_users = {user}
        self.core.store.db.execute("INSERT OR REPLACE INTO meta VALUES('active_user',?)", (user,))
        # Cached media samples and unconfirmed commands belong to the prior user.
        self.core.media_device.set("", {})
        self.core.command_owners.clear()
        if isinstance(self.core.vehicle, SimulatedVehicle):
            self.core.vehicle.commands.clear()
        return {"active_user": user}

    def _installations_list(self, params):
        return [dict(row) for row in self.core.store.db.execute(
            "SELECT * FROM installations ORDER BY application_id,user_id")]

    def _approvals_list(self, params):
        """List approval gates, newest first. Decided gates are retained for audit."""
        state = params.get("state", "pending")
        require(state in ("pending", "approved", "rejected", "all"), "INVALID_ARGUMENT", "unknown approval state")
        if state == "all":
            rows = self.core.store.db.execute("SELECT * FROM approvals ORDER BY requested DESC LIMIT 200")
        else:
            rows = self.core.store.db.execute(
                "SELECT * FROM approvals WHERE state=? ORDER BY requested DESC LIMIT 200", (state,))
        return [Approvals._view(row) for row in rows]

    def _approvals_get(self, params):
        approval = self.core.approvals.get(text(params.get("approval_id"), "approval_id", 128))
        require(approval is not None, "NOT_FOUND", "approval not found")
        return approval

    def _approvals_decide(self, params):
        """Approve or reject a gate, then release or terminate the parked run.

        The approver is the administrator credential that authenticated this call, never
        a parameter, so a decision can always be attributed.
        """
        decision = text(params.get("decision"), "decision", 16)
        note = params.get("note") or None
        approval = self.core.approvals.decide(
            self.core._admin_identity(), text(params.get("approval_id"), "approval_id", 128),
            decision, text(note, "note", 512) if note else None)
        gate = self.core.store.db.execute("SELECT * FROM runs WHERE id=?", (approval["run_id"],)).fetchone()
        if gate is not None and gate["state"] == "waiting_approval":
            # Release the run as its owning installation. Runs.context still re-checks the
            # owner's credential against the run's authority snapshot, so a rotated
            # credential blocks the release even though the administrator decided.
            owner = self.core._resolve_app(gate["owner"], gate["user_id"])
            if decision == "approved":
                self.core.platform.runs.resume(owner, gate["id"])
            else:
                # A cancelled run still has to say *why*: the operator's rejection is the
                # reason, and an SDK caller reading only run.error must be able to tell it
                # from a client-side cancel.
                self.core.platform.runs.cancel(
                    owner, gate["id"], error={"code": "APPROVAL_REJECTED",
                                              "message": "the approval gate was rejected"})
        return approval

    # ------------------------------------------------------------------- android
    def _android_probe(self, params):
        require(self.core.supervisor.android is not None, "NOT_SUPPORTED", "Android host not configured")
        return self.core.supervisor.android.probe()

    def _android_pending(self, params):
        return [{"app_id": row["key"].removeprefix("android.pending."), **json.loads(row["value"])}
                for row in self.core.store.db.execute("SELECT * FROM meta WHERE key LIKE 'android.pending.%'")]

    # ------------------------------------------------------------ system / manifest
    def _system_metrics(self, params):
        states = {}
        # `runs` is here for one reason: a restart pauses in-flight work on purpose
        # (`store._recover`), because replaying it blindly could repeat a tool call that
        # already had its side effect. That decision is only safe if the pause is
        # *visible*. Without this row the operator's health call reported apps, tasks,
        # workflows and transfers, and a vehicle that came back up with half its work
        # parked looked identical to one that had finished cleanly.
        for table in ("apps", "tasks", "runs", "workflows", "transfers"):
            states[table] = {row[0]: row[1] for row in self.core.store.db.execute(
                f"SELECT state,COUNT(*) FROM {table} GROUP BY state")}
        metrics = {"uptime_seconds": time.monotonic() - self.core.started, "states": states,
                   "active_model_workers": len(self.core.runtime.active),
                   "active_network_workers": len(self.core.network.active),
                   "leases": len(self.core.broker.leases), "managed_processes": len(self.core.supervisor.processes),
                   # Per-process budget enforcement source (systemd/rlimit/unavailable, DDS-047):
                   # "a cap was requested" must not read as "a cap is in force".
                   "process_budgets": {app_id: info.get("budget_source")
                                       for app_id, info in sorted(self.core.supervisor.processes.items())
                                       if info.get("budget_source")},
                   # Crossing the run-history cap now evicts the oldest terminal work rather
                   # than refusing, so the cap is still a bound but not a denial of service.
                   # That makes deletion an ordinary, invisible event unless it is counted.
                   "history_evicted": {
                       row[0][len("history.evicted."):]: int(row[1] or 0)
                       for row in self.core.store.db.execute(
                           "SELECT key,value FROM meta WHERE key LIKE 'history.evicted.%'")}}
        owner = params.get("owner")
        if owner:
            # The state ceiling is otherwise invisible until a write is refused, and the
            # refusal names neither the table nor the numbers - see quotas.state_budget.
            app = self.core.store.db.execute(
                "SELECT id,manifest FROM apps WHERE id=?", (owner,)).fetchone()
            if app is not None:
                used, limit = state_bytes(self.core.store, {"id": app[0], "manifest": json.loads(app[1])})
                metrics["state_bytes"] = {"owner": owner, "used": used, "limit": limit,
                                          "remaining": max(0, limit - used)}
        return metrics

    def _manifest_validate(self, params):
        manifest = validate_manifest(params.get("manifest"))
        self.core.supervisor.support(manifest)
        return {"manifest": manifest, "deployment_required": bool(manifest.get("exports")) or
                any(k in manifest["resources"] for k in ("memory_limit_mb", "cpu_quota_percent", "tasks_limit"))}

    # ----------------------------------------------------------------- publishers
    def _publisher_trust(self, params):
        return self.core.releases.trust(params.get("public_key"), params.get("app_prefix"))

    def _publisher_revoke(self, params):
        key_id = text(params.get("key_id"), "key_id", 128)
        self.core.store.db.execute("UPDATE trust_keys SET revoked=1 WHERE id=?", (key_id,))
        rows = self.core.store.db.execute(
            "SELECT a.* FROM apps a JOIN deployments d ON a.id=d.app_id JOIN releases r "
            "ON d.active=r.digest WHERE r.publisher=?", (key_id,)).fetchall()
        for row in rows:
            self.revoke(row["id"], "publisher revoked")
            self.core.supervisor.stop(row["id"])
            self.core.store.db.execute("UPDATE apps SET state='stopped' WHERE id=?", (row["id"],))
        return {"revoked": True}

    # -------------------------------------------------------------------- network
    def _network_configure(self, params):
        return self.core.network.configure(params.get("service"), params.get("config"))

    def _network_set_online(self, params):
        require(type(params.get("online")) is bool, "INVALID_ARGUMENT", "online must be boolean")
        self.core.network.online = params["online"]
        return {"online": self.core.network.online}

    def _network_reset_usage(self, params):
        """Clear an installation's network tally for the current period.

        The period boundary is a UTC calendar day, which is a poor fit for a car that is
        driven at all hours: an operator otherwise has no recourse until midnight. This
        clears *usage* only - the manifest's budget_bytes remains the ceiling, so no
        application can end up with more than it declared.
        """
        app_id, app = self._installation(params)
        if not params.get("all_users"):
            return {"app_id": app_id, **self.core.network.reset_usage(app)}
        cleared = 0
        for row in self.core.store.db.execute("SELECT id,user_id FROM apps WHERE id=?", (app_id,)):
            cleared += self.core.store.db.execute(
                "DELETE FROM network_usage WHERE app_id=? AND user_id=?",
                (row["id"], row["user_id"])).rowcount
        return {"app_id": app_id, "cleared_periods": cleared}

    # ----------------------------------------------------------------------- apps
    def _installation(self, params):
        """Resolve `app_id` (an application id or an installation id) to a live app row."""
        app_id = text(params.get("app_id"), "app_id", 128)
        app_id = self.core.store.installation(app_id, params.get("user_id", self.core.active_user)) or app_id
        row = self.core.store.db.execute("SELECT * FROM apps WHERE id=?", (app_id,)).fetchone()
        require(row is not None, "NOT_FOUND", "application not found")
        return app_id, self.core._app(row)

    def _apps_install(self, params):
        manifest = validate_manifest(params.get("manifest"))
        self.core.supervisor.support(manifest)
        require(not manifest.get("exports") and not any(k in manifest["resources"] for k in
                ("memory_limit_mb", "cpu_quota_percent", "tasks_limit")), "DEPLOYMENT_REQUIRED",
                "exports and process budgets require signed package deployment")
        application_id = manifest["app"]["id"]
        grants = params.get("grants", [])
        require(isinstance(grants, list) and all(isinstance(p, str) for p in grants),
                "INVALID_ARGUMENT", "grants must be strings")
        require(set(grants) <= set(manifest["permissions"]), "INVALID_ARGUMENT", "grants exceed requested permissions")
        user = text(params.get("user_id", self.core.active_user), "user_id", 128)
        require(self.core.store.installation(application_id, user) is None,
                "CONFLICT", "application already installed")
        app_id = self.core.store.choose_installation(application_id, user)
        token = secrets.token_urlsafe(32)
        self.core.store.db.execute("INSERT INTO apps VALUES(?,?,?,?,?,?)",
                                  (app_id, encode(manifest), encode(sorted(set(grants))), token_hash(token), user, "installed"))
        self.core.store.register_installation(app_id, application_id, user)
        self.core.store.event("app.installed", {"app_id": app_id}, app_id, user)
        return {"app_id": app_id, "installation_id": app_id, "application_id": application_id,
                "token": token, "state": "installed"}

    def _apps_list(self, params):
        return [{k: row[k] for k in ("id", "user_id", "state")}
                for row in self.core.store.db.execute("SELECT * FROM apps")]

    def _apps_releases(self, params):
        app_id = text(params.get("app_id"), "app_id", 128)
        return [dict(row) for row in self.core.store.db.execute(
            "SELECT digest,version,publisher,created FROM releases WHERE app_id=? ORDER BY created", (app_id,))]

    def _apps_rollback(self, params):
        app_id, app = self._installation(params)
        require(app["state"] in ("stopped", "suspended"), "INVALID_STATE", "stop before rollback")
        self.revoke(app_id, "rollback")
        return self.core.releases.rollback(app, params.get("restore_data", False))

    def _apps_transition(self, params):
        _, app = self._installation(params)
        return self.core._transition(app, params.get("state"))

    def _apps_grant(self, params):
        app_id, app = self._installation(params)
        grants = params.get("grants")
        require(isinstance(grants, list) and all(isinstance(p, str) for p in grants),
                "INVALID_ARGUMENT", "grants must be strings")
        require(set(grants) <= set(app["manifest"]["permissions"]), "INVALID_ARGUMENT", "grants exceed manifest")
        self.core.store.db.execute("UPDATE apps SET grants=? WHERE id=?", (encode(sorted(set(grants))), app_id))
        self.revoke(app_id, "grants changed")
        return {"grants": sorted(set(grants))}

    def _apps_rotate_token(self, params):
        app_id, _ = self._installation(params)
        self.revoke(app_id, "credential invalidated")
        self.core.supervisor.stop(app_id)
        token = secrets.token_urlsafe(32)
        self.core.store.db.execute("UPDATE apps SET token_hash=? WHERE id=?", (token_hash(token), app_id))
        if self.core.releases.active(app_id):
            self.core.supervisor.credential(app_id, token)
            self.core.store.db.execute("UPDATE apps SET state='stopped' WHERE id=?", (app_id,))
        return {"token": token}

    def _apps_uninstall(self, params):
        app_id, app = self._installation(params)
        self.revoke(app_id, "credential invalidated")
        self.core.supervisor.stop(app_id)
        if self.core.releases.active(app_id) and app["manifest"]["runtime"]["type"] == "android":
            require(self.core.supervisor.android is not None, "NOT_SUPPORTED", "Android host not configured")
            self.core.supervisor.android.uninstall(app["application_id"])
        last_installation = self.core.store.db.execute(
            "SELECT COUNT(*) FROM installations WHERE application_id=?", (app["application_id"],)).fetchone()[0] == 1
        paths = [r[0] for r in self.core.store.db.execute(
            "SELECT path FROM releases WHERE app_id=?", (app["application_id"],))] if last_installation else []
        # One transaction for application and user-derived data deletion.
        with self.core.store.transaction():
            self.core.platform.uninstall(app_id)
            self.core.store.db.execute("DELETE FROM network_requests WHERE id IN (SELECT id FROM transfers WHERE app_id=?)", (app_id,))
            self.core.store.db.execute("DELETE FROM task_context WHERE task_id IN (SELECT id FROM tasks WHERE app_id=?)", (app_id,))
            if last_installation:
                self.core.store.db.execute("DELETE FROM release_integrity WHERE digest IN (SELECT digest FROM releases WHERE app_id=?)", (app["application_id"],))
                self.core.store.db.execute("DELETE FROM releases WHERE app_id=?", (app["application_id"],))
            self.core.store.db.execute("DELETE FROM session_state WHERE id IN (SELECT id FROM sessions WHERE app_id=?)", (app_id,))
            self.core.store.db.execute("DELETE FROM session_summary_refs WHERE id IN (SELECT id FROM sessions WHERE app_id=?)", (app_id,))
            for table in ("objects", "tasks", "events", "sessions", "workflows", "transfers",
                          "network_usage", "subscriptions", "snapshots", "deployments", "vectors", "index_jobs",
                          # reason_notes keys on owner, not app_id - it was left out of this
                          # list, so an uninstalled installation kept its operator notes
                          # forever and they counted against nobody's quota.
                          "reason_notes",
                          # approvals too. A run that asked for an approval and never got
                          # one left a `pending` row behind, and the row was still there
                          # after the installation was gone - so `admin.approvals.list`
                          # showed a request for an application that no longer existed,
                          # and an operator could decide it.
                          "approvals"):
                # These three key on the installation's owner rather than on its app_id.
                column = "owner" if table in ("reason_notes", "approvals") else "app_id"
                self.core.store.db.execute(f"DELETE FROM {table} WHERE {column}=?", (app_id,))
            # media_blobs keys on owner/user_id, the same as runs and platform_assets.
            self.core.store.db.execute("DELETE FROM media_blobs WHERE owner=?", (app_id,))
            self.core.store.db.execute("DELETE FROM apps WHERE id=?", (app_id,))
            self.core.store.db.execute("DELETE FROM installations WHERE id=?", (app_id,))
            self.core.store.db.execute("INSERT OR IGNORE INTO installation_tombstones VALUES(?)", (app_id,))
            self.core.store.db.execute("DELETE FROM meta WHERE key=?", ("android.pending." + app_id,))
        if self.core.supervisor.root:
            self.core.supervisor.token_path(app_id).unlink(missing_ok=True)
            self.core.releases.remove_files(paths)
        for command_id, owner in list(self.core.command_owners.items()):
            if owner[0] == app_id:
                self.core.command_owners.pop(command_id)
                if isinstance(self.core.vehicle, SimulatedVehicle):
                    self.core.vehicle.commands.pop(command_id, None)
        return {"uninstalled": True}

    # ------------------------------------------------------------------ simulator
    def _simulator_vehicle_set(self, params):
        signal = text(params.get("signal"), "signal", 128)
        result = self.core.vehicle.update(signal, params.get("value"))
        if not self.core.router["vehicle"].vehicle_value("vehicle.state.ignition"):
            self.suspend_all("ignition off")
        else:
            self.core.router["vehicle"].enforce()
        # Vehicle data is read under per-signal permissions, not broadcast globally.
        return result

    def _simulator_command_confirm(self, params):
        command_id = text(params.get("command_id"), "command_id", 128)
        require(type(params.get("success")) is bool, "INVALID_ARGUMENT", "success must be boolean")
        result = self.core.vehicle.confirm(command_id, params["success"])
        owner = self.core.command_owners.get(command_id)
        if owner:
            self.core.store.event("vehicle.command." + result["state"], result, *owner)
        return result

    def _simulator_media_set(self, params):
        device = self.core.media_device
        transcript = text(params["transcript"], "transcript", 4096) if "transcript" in params else None
        occupancy = params.get("occupancy", dict(device.occupancy))
        return device.set(transcript, occupancy)

    # ------------------------------------------------------- authority revocation
    def suspend_all(self, reason):
        for row in self.core.store.db.execute("SELECT id,user_id FROM apps").fetchall():
            app_row = self.core.store.db.execute("SELECT * FROM apps WHERE id=?", (row["id"],)).fetchone()
            checkpoint = self.core._app(app_row)["manifest"]["lifecycle"].get("suspend_policy") == "checkpoint"
            self.core.platform.runs.suspend_owner(row["id"], checkpoint)
            self.core.platform.mcp.disconnect(owner=row["id"])
            self.core.network.cancel_app(row["id"])
            self.core.supervisor.stop(row["id"])
            self.core.runtime.cancel_app(row["id"], reason)
            self.core.broker.revoke_app(row["id"], reason)
            self.core.store.event("app.suspended", {"reason": reason}, row["id"], row["user_id"])
        self.core.store.db.execute("UPDATE apps SET state='suspended' WHERE state IN ('foreground','background')")

    def revoke(self, app_id, reason):
        self.core.platform.runs.suspend_owner(app_id, False)
        self.core.platform.mcp.disconnect(owner=app_id)
        self.core.network.cancel_app(app_id)
        self.core.runtime.cancel_app(app_id, reason)
        self.core.broker.revoke_app(app_id, reason)

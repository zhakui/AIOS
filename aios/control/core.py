import hmac
import json
import time
import copy
import os
import uuid
from pathlib import Path
from .adapters import SimulatedVehicle, UnavailableVehicle
from .admin import Admin
from .broker import ResourceBroker
from ..infra.errors import AiosError, integer, require, text
from ..models import FixtureBackend, backend_from_profile_config
from ..models import AIRuntime
from ..infra.database.store import Store, encode, token_hash
from .supervisor import Supervisor
from .releases import Releases
from ..services.session.sessions import Sessions
from ..services.network.network import Network
from ..policy import Approvals, Hooks, schema_validate
from ..prompt.documents import PromptDocuments
from ..services.objects.index import VectorIndex
from ..infra.catalog import METHOD_INDEX, OPERATOR_PREFIXES, contract_info, describe
from ..services.platform import Platform
from ..services.media.media import Media
from ..workflows.root import WorkflowRoot





class Core:
    """Control plane. Identity is resolved from credentials, never RPC parameters."""

    def __init__(self, db_path, admin_token, backend=None, vehicle=None,
                 app_root=None, process_mode="disabled", endpoint="http://127.0.0.1:8765", android_host=None,
                 extension_root=None, model_config=None, prompt_root=None, workflow_root=None,
                 simulate_vehicle=False):
        require(isinstance(admin_token, str) and len(admin_token) >= 32,
                "INVALID_ARGUMENT", "admin token must contain at least 32 characters")
        self.store = Store(db_path)
        self.admin_hash = token_hash(admin_token)
        self.broker = ResourceBroker(self.store.event, store=self.store)
        self.runtime = AIRuntime(self.store, self.broker, backend or FixtureBackend())
        for category, entry in ((model_config or {}).get("categories") or {}).items():
            for profile_name, config in entry.get("profiles", {}).items():
                self.runtime.profiles.register(
                    profile_name, backend_from_profile_config(config),
                    category, default=(entry.get("default") == profile_name), config=config)
        profiles = self.store.db.execute("SELECT value FROM meta WHERE key='model.profiles'").fetchone()
        self.runtime.profiles.restore(json.loads(profiles[0]) if profiles else {})
        self.vehicle = vehicle or (SimulatedVehicle() if simulate_vehicle else UnavailableVehicle())
        self.media = Media(self)
        # Media resolution crosses layers, so the runtime receives it as a callback rather
        # than importing the blob store itself.
        self.runtime.media_resolve = self.media.resolve
        row = self.store.db.execute("SELECT value FROM meta WHERE key='active_user'").fetchone()
        self.active_user = row[0] if row else "driver"
        self.active_users = {self.active_user}
        self.command_owners = {}
        # Simulated media samples start empty: a fresh Core has heard nothing until an
        # operator (or a simulator client) sets them via simulator.media.set. Seeding a
        # sample utterance here would put demo content into the control plane.
        self.transcript = ""
        self.occupancy = {"driver": True, "front_passenger": False}
        self.supervisor = Supervisor(app_root, process_mode, endpoint, android_host)
        self.releases = Releases(self.store, self.supervisor)
        self.sessions = Sessions(self.store)
        self.runtime.sessions = self.sessions
        self.sessions.cancel_pending = lambda app, task_id: self.runtime.cancel(app, task_id)
        self.vector_index = VectorIndex(self.store, self.runtime)
        self.network = Network(self.store, self._resolve_app)
        self.supervisor.reconcile([row[0] for row in self.store.db.execute("SELECT app_id FROM deployments")])
        self.releases.recover_credentials()
        if self.supervisor.android:
            for row in self.store.db.execute("SELECT a.id,a.manifest FROM apps a JOIN deployments d ON a.id=d.app_id"):
                if json.loads(row["manifest"])["runtime"]["type"] == "android":
                    self.supervisor.android.stop(json.loads(row["manifest"])["app"]["id"])
        self.last_process_poll = 0.0
        self.closing = False
        self.started = time.monotonic()
        state_dir = os.path.dirname(os.path.abspath(db_path))
        self.extension_root = Path(extension_root or os.path.join(state_dir, "extensions"))
        self.prompt_root = Path(prompt_root or os.path.join(state_dir, "prompts"))
        self.prompts = PromptDocuments(self.prompt_root, self._release_dir)
        # Governance (contracts/09): approvals are durable, hooks resolve from the
        # extension root and never receive credential material.
        self.approvals = Approvals(self.store)
        self.hooks = Hooks(self._resolve_hook)
        # Tool hooks are administrator-configured so every tool call is observed, not
        # just the ones an agent opted into.
        self.tool_hooks = []
        self.platform = Platform(self)
        # External DAG workflows: data files, not shipped-in-code Skills. Loaded after the
        # platform exists because it validates through the platform's DAG validator.
        self.workflow_root = WorkflowRoot(workflow_root or os.path.join(state_dir, "workflows"),
                                          self.platform.workflow_validator)
        self.workflows_loaded = self.workflow_root.load_all()
        # Extensions may declare Workflows; the root must exist before they are loaded.
        self.platform.extensions.workflows = self.workflow_root
        self.platform.extensions.load_all()
        self.admin = Admin(self)
        self.platform.extensions.status()

    def close(self):
        self.closing = True
        self.platform.close()
        self.supervisor.close()
        self.network.close()
        self.runtime.close()
        self.store.close()

    @staticmethod
    def _app(row):
        app = dict(row)
        app["manifest"] = json.loads(app["manifest"])
        app["grants"] = json.loads(app["grants"])
        app["installation_id"] = app["id"]
        app["application_id"] = app["manifest"]["app"]["id"]
        return app

    def _authenticate(self, token):
        require(isinstance(token, str), "UNAUTHENTICATED", "credential required")
        digest = token_hash(token)
        if hmac.compare_digest(digest, self.admin_hash):
            return None
        row = self.store.db.execute("SELECT * FROM apps WHERE token_hash=?", (digest,)).fetchone()
        require(row is not None, "UNAUTHENTICATED", "invalid credential")
        app = self._app(row)
        require(app["user_id"] in self.active_users, "PERMISSION_DENIED", "inactive user")
        return app

    @staticmethod
    def _permit(app, permission):
        require(permission in app["grants"], "PERMISSION_DENIED", f"missing grant: {permission}")

    def dispatch(self, token, method, params):
        require(isinstance(method, str), "INVALID_ARGUMENT", "method must be a string")
        require(isinstance(params, dict), "INVALID_ARGUMENT", "params must be an object")
        # The catalog is the source of truth for what exists. Without this check a typo'd
        # method 404s through several routing tables while a catalogued method can be
        # advertised and never routed - the two failure modes that kept the four routing
        # tables from agreeing for so long.
        require(method in METHOD_INDEX, "METHOD_NOT_FOUND", "unknown method: " + method)
        with self.store.lock:
            self.tick()
            app = self._authenticate(token)
            if method.startswith(OPERATOR_PREFIXES):
                require(app is None, "PERMISSION_DENIED", "administrator credential required")
                return self.admin.handle(method, params)
            if method == "system.info":
                return {"api_version": "1", "version": "0.3.0", "backend": self.runtime.backend.name,
                        "vehicle_adapter": self.vehicle.name, "isolation": self.supervisor.mode,
                        "service_level": "best_effort"}
            if method == "system.support":
                return {"api_versions": ["1"], "schema_version": 3,
                        "platform_services": ["memory", "knowledge", "rag", "tool", "skill", "agent", "team", "workflow", "mcp", "run", "context"],
                        "process_host": self.supervisor.mode, "process_budgets": self.supervisor.mode == "systemd",
                        "android_apk_host": "existing-guest-adb" if self.supervisor.android else None,
                        "package_signing": "Ed25519", "sessions": "text-history",
                        "generation_streaming": hasattr(self.runtime.backend, "stream_generate"),
                        "embeddings": hasattr(self.runtime.backend, "embed"), "vector_search": "cosine-private",
                        "workflows": "checkpointed-declarative", "network": "service-scoped-GET-proxy",
                        "media": "simulator", "hardware_adapter": self.vehicle.name,
                        "scheduling": "bounded-best-effort", "system_ota": False,
                        "skills": "builtin-catalog-and-extensions",
                        "model_profiles": self._model_profile_view(),
                        "extensions": {"root": str(self.extension_root),
                                       "builtin_skills": sorted(self.platform.skills.builtins),
                                       "sdk_tools": sorted(self.platform.tools.external)},
                        "prompts": {"root": str(self.prompt_root),
                                    "documents": sorted(self._prompt_documents())}}
            if method == "system.contracts":
                return contract_info()
            require(app is not None, "PERMISSION_DENIED", "application credential required")
            return self._app_call(app, method, params)

    def _model_profile_view(self):
        """Report which model each category actually resolves to (no credentials)."""
        view = {"boot_backend": getattr(self.runtime.backend, "name", "fixture"),
                "boot_model": getattr(self.runtime.backend, "model", ""), "categories": {}}
        for category in self.runtime.profiles.categories:
            try:
                profile = self.runtime.profiles.resolve(category)
            except AiosError:
                view["categories"][category] = None
                continue
            backend = self.runtime.backends.get(profile, self.runtime.backend)
            view["categories"][category] = {"profile": profile,
                                            "backend": getattr(backend, "name", "unknown"),
                                            "model": getattr(backend, "model", "")}
        return view

    def _app_call(self, app, method, params):
        """Route one application RPC. Invoked only with a server-resolved identity
        or a narrowed workflow authority - never with identity taken from params."""
        with self.store.lock:
            if method == "app.self":
                return {**{k: app[k] for k in ("id", "application_id", "installation_id", "manifest", "grants", "user_id", "state")},
                        "process": self.supervisor.status(app["id"])}
            if method == "app.transition":
                return self._transition(app, params.get("state"))
            require(app["state"] in ("foreground", "background"), "INVALID_STATE", "application is not running")
            if self.platform.handles(method):
                return self.platform.dispatch(app, method, params)
            if method.startswith("capabilit"):
                return self._capabilities(app, method, params)
            if method.startswith("session."):
                return self._session(app, method, params)
            if method.startswith("workflow."):
                # Every workflow method is served by the platform's Workflow service now.
                # The sequential `workflow.submit` engine is gone.
                require(self.platform.handles(method), "METHOD_NOT_FOUND", "unknown workflow method")
            if method.startswith("network."):
                return self._network(app, method, params)
            if method.startswith("vehicle."):
                return self._vehicle(app, method, params)
            if method.startswith("resource."):
                return self._resource(app, method, params)
            if method.startswith(("ai.", "task.")):
                return self._ai(app, method, params)
            if method.startswith("storage.") or method.startswith("object."):
                return self._storage(app, method, params)
            if method in ("audio.recognize", "audio.speak", "camera.analyze"):
                return self._media(app, method, params)
            if method == "artifact.get":
                # Paging a spilled tool result back into the model context. Scoped to runs
                # the caller owns, so tool.invoke is the only permission that applies.
                return self._artifact_get(app, params)
            if method.startswith("media."):
                action = method.split(".")[1]
                require(action in ("put", "get", "list", "delete"), "METHOD_NOT_FOUND", "unknown media method")
                return getattr(self.media, action)(app, params)
            if method == "events.poll":
                return self._events(app, params)
            raise AiosError("METHOD_NOT_FOUND", "unknown method")

    def _artifact_get(self, app, params):
        artifact_id = text(params.get("artifact_id"), "artifact_id", 128)
        offset = integer(params.get("offset", 0), "offset", 0, 1048576)
        limit = integer(params.get("limit", 32768), "limit", 1, 65536)
        rows = self.store.db.execute(
            "SELECT a.id, a.name, a.content, a.refs FROM artifacts a "
            "JOIN runs r ON a.run_id = r.id "
            "WHERE a.id=? AND r.owner=? AND r.user_id=?",
            (artifact_id, app["id"], app["user_id"])).fetchall()
        require(rows, "NOT_FOUND", "artifact not found")
        row = rows[0]
        require(self.platform.refs_valid(app, json.loads(row["refs"])),
                "SOURCE_REVOKED", "artifact source invalidated")
        body = row["content"]
        return {"artifact_id": row["id"], "name": row["name"], "total_bytes": len(body),
                "offset": offset, "limit": limit, "content": body[offset:offset + limit]}

    def _capabilities(self, app, method, params):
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

    def _invoked_by(self, role, caller):
        """Let the caller observe a run it triggered but does not own.

        A capability runs under the provider's identity, so the caller cannot poll it by
        owner. This is read authority only: it is recorded in the run's frozen authority
        and checked when the row is read, so it cannot widen what the run may do.
        """
        role = copy.deepcopy(role)
        role["_requester_id"] = caller["id"]
        return role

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

    def _session(self, app, method, params):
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

    def _network(self, app, method, params):
        self._permit(app, "network.request")
        if method == "network.status":
            return self.network.status(app)
        if method == "network.request":
            return self.network.submit(app, params)
        require(method in ("network.get", "network.cancel", "network.forget"), "METHOD_NOT_FOUND", "unknown method")
        return getattr(self.network, method.split(".")[1])(app, params.get("request_id"))

    def _vehicle(self, app, method, params):
        if method in ("vehicle.subscribe", "vehicle.unsubscribe"):
            signal = text(params.get("signal"), "signal", 128)
            permission = self.vehicle.SIGNAL_PERMISSIONS.get(signal)
            require(permission is not None, "NOT_FOUND", "unknown signal")
            self._permit(app, permission)
            if method == "vehicle.unsubscribe":
                self.store.db.execute("DELETE FROM subscriptions WHERE app_id=? AND user_id=? AND signal=?", (app["id"], app["user_id"], signal))
                return {"unsubscribed": True}
            value = self.vehicle.read(signal)
            self.store.db.execute("INSERT OR REPLACE INTO subscriptions VALUES(?,?,?,?)", (app["id"], app["user_id"], signal, encode(value["value"])))
            return {"subscribed": True, "initial": value}
        if method == "vehicle.read":
            signal = text(params.get("signal"), "signal", 128)
            permission = self.vehicle.SIGNAL_PERMISSIONS.get(signal)
            require(permission is not None, "NOT_FOUND", "unknown signal")
            self._permit(app, permission)
            return self.vehicle.read(signal)
        if method == "vehicle.climate.submit":
            self._permit(app, "vehicle.climate.write")
            require(self._vehicle_value("vehicle.state.ignition"), "STATE_RESTRICTED", "ignition is off")
            result = self.vehicle.submit_climate(params.get("temperature"))
            self.command_owners[result["id"]] = (app["id"], app["user_id"])
            self.store.event("vehicle.command.accepted", result, app["id"], app["user_id"])
            return result
        require(method == "vehicle.command.get", "METHOD_NOT_FOUND", "unknown vehicle method")
        self._permit(app, "vehicle.climate.write")
        command_id = text(params.get("command_id"), "command_id", 128)
        require(self.command_owners.get(command_id) == (app["id"], app["user_id"]),
                "NOT_FOUND", "command not found")
        return self.vehicle.command(command_id)

    def _resource(self, app, method, params):
        """Resource leases are admitted against live vehicle state before every operation."""
        if method == "resource.acquire":
            profile = params.get("profile", "foreground")
            require(app["state"] != "background" or profile in ("background", "idle"),
                    "INVALID_ARGUMENT", "background app must request background/idle profile")
            self._admit(params.get("resource"), profile)
            return self.broker.acquire(app, params.get("resource"), params.get("ttl_ms", 30000), profile)
        if method == "resource.renew":
            lease = self.broker.get(app, params.get("lease_id"))
            self._admit(lease.resource, lease.profile)
            return self.broker.renew(app, lease.id, params.get("ttl_ms", 30000))
        require(method == "resource.release", "METHOD_NOT_FOUND", "unknown resource method")
        return self.broker.release(app, params.get("lease_id"))

    def _ai(self, app, method, params):
        if method in ("ai.generate", "ai.embed"):
            self._permit(app, method)
            self._admit("compute.inference", "background" if app["state"] == "background" else "foreground")
            return self.runtime.submit(app, params, method.split(".")[1])
        require(method in ("task.get", "task.cancel", "task.forget"), "METHOD_NOT_FOUND", "unknown method")
        require(bool({"ai.generate", "ai.embed"} & set(app["grants"])), "PERMISSION_DENIED", "AI task permission required")
        self.platform.guard_task(app, params.get("task_id"))
        handler = {"task.get": self.runtime.get, "task.cancel": self.runtime.cancel,
                   "task.forget": self.runtime.forget}[method]
        return handler(app, params.get("task_id"))

    def _admin_identity(self):
        """Identity recorded for an administrative decision.

        Derived from the administrator credential that authenticated the call, so a
        recorded decision stays attributable after that credential is rotated. Only a
        short fingerprint is kept: the full digest never leaves the credential store.
        """
        return {"id": "admin:" + self.admin_hash[:12], "role": "admin"}

    def _resolve_hook(self, name):
        """Look up a declared hook by name. Returns None when unavailable, so the
        caller fails closed at fire time rather than at registration."""
        try:
            modules = self.platform.extensions.modules
        except AttributeError:  # pragma: no cover - platform not built yet
            return None
        for module in modules.values():
            handler = getattr(module, name, None)
            if callable(handler) and getattr(handler, "aios_hook", False):
                return handler
        return None

    def _prompt_documents(self):
        """Relative paths of the prompt documents available in the platform root."""
        if not self.prompt_root.is_dir():
            return []
        return [path.relative_to(self.prompt_root).as_posix()
                for path in sorted(self.prompt_root.rglob("*.md")) if path.is_file()]

    def _release_dir(self, app):
        """The app's active signed release directory, or None if it is not deployed.

        This is what makes an app-level prompt override safe: files only exist here for
        applications installed from a signed package, so prompt content always comes from
        code the operator signed (or from the platform root).
        """
        if self.supervisor.root is None or app is None:
            return None
        active = self.releases.active(app["id"])
        if active is None:
            return None
        candidate = self.supervisor.root / "releases" / active["digest"]
        return candidate if candidate.is_dir() else None

    def _resolve_app(self, app_id, user_id):
        row = self.store.db.execute("SELECT * FROM apps WHERE id=? AND user_id=?", (app_id, user_id)).fetchone()
        require(row is not None and user_id in self.active_users, "REVOKED", "application/user unavailable")
        app = self._app(row)
        require(app["state"] in ("foreground", "background"), "INVALID_STATE", "application is not running")
        return app

    def _exports(self, caller):
        exports = []
        rows = self.store.db.execute("SELECT a.*,r.exports,r.digest FROM apps a JOIN deployments d ON a.id=d.app_id JOIN releases r ON d.active=r.digest JOIN trust_keys t ON r.publisher=t.id WHERE a.user_id=? AND t.revoked=0 AND a.state IN ('foreground','background')", (caller["user_id"],)).fetchall()
        for row in rows:
            for export in json.loads(row["exports"]):
                exports.append({**export, "provider_id": row["id"], "provider_grants": json.loads(row["grants"]), "digest": row["digest"]})
        return exports

    def tick(self):
        if self.closing:
            return
        self.runtime.tick()
        self.sessions.tick()
        self.vector_index.tick()
        self.network.tick()
        self.platform.tick()
        if time.monotonic() - self.last_process_poll >= 0.5:
            self.last_process_poll = time.monotonic()
            for app_id, code in self.supervisor.exited():
                row = self.store.db.execute("SELECT * FROM apps WHERE id=?", (app_id,)).fetchone()
                if row:
                    self.runtime.cancel_app(app_id, "process exited")
                    self.network.cancel_app(app_id)
                    self.platform.runs.suspend_owner(app_id, True)
                    self.broker.revoke_app(app_id, "process exited")
                    self.store.db.execute("UPDATE apps SET state='stopped' WHERE id=?", (app_id,))
                    self.store.event("app.process.exited", {"exit_code": code}, app_id, row["user_id"])
            self._poll_vehicle()

    def _poll_vehicle(self):
        rows = self.store.db.execute("SELECT * FROM subscriptions").fetchall()
        for row in rows:
            try:
                app = self._resolve_app(row["app_id"], row["user_id"])
                self._permit(app, self.vehicle.SIGNAL_PERMISSIONS[row["signal"]])
                value = self.vehicle.read(row["signal"])
                encoded = encode(value["value"])
                if encoded != row["last_value"]:
                    self.store.event("vehicle.signal", value, app["id"], app["user_id"])
                    self.store.db.execute("UPDATE subscriptions SET last_value=? WHERE app_id=? AND user_id=? AND signal=?",
                                          (encoded, app["id"], app["user_id"], row["signal"]))
            except AiosError:
                continue

    def _admit(self, resource, profile):
        require(self._vehicle_value("vehicle.state.ignition"), "STATE_RESTRICTED", "vehicle is sleeping")
        require(not (resource == "camera.semantic" and self._vehicle_value("vehicle.state.speed_kph") > 0),
                "STATE_RESTRICTED", "reference camera policy requires parked vehicle")
        require(not (profile in ("background", "idle") and self._vehicle_value("vehicle.energy.battery_percent") < 20),
                "STATE_RESTRICTED", "background work disabled at low battery")

    def _vehicle_value(self, signal):
        reading = self.vehicle.read(signal)
        require(reading.get("quality") in ("valid", "simulated"), "STATE_UNAVAILABLE", "vehicle policy state unavailable")
        return reading["value"]

    def _transition(self, app, target):
        transitions = {
            "installed": {"foreground", "stopped"}, "stopped": {"foreground"},
            "foreground": {"background", "suspended", "stopped"},
            "background": {"foreground", "suspended", "stopped"},
            "suspended": {"foreground", "stopped"},
        }
        require(isinstance(target, str) and target in transitions.get(app["state"], set()),
                "INVALID_STATE", "invalid lifecycle transition")
        if target == "background":
            require(app["manifest"]["lifecycle"].get("background_allowed", False),
                    "PERMISSION_DENIED", "background execution not granted")
        if target in ("foreground", "background"):
            require(app["user_id"] in self.active_users, "PERMISSION_DENIED", "inactive user")
            self._admit(None, target)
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
        return {"state": target}

    def deploy(self, token, data, grants=None, grant_requested=False, user_id=None):
        with self.store.lock:
            require(self._authenticate(token) is None, "PERMISSION_DENIED", "administrator required")
            package = self.releases.prepare(data)
            app_id = self.store.installation(package["manifest"]["app"]["id"], user_id or self.active_user)
            existing = self.store.db.execute("SELECT * FROM apps WHERE id=?", (app_id,)).fetchone()
            if existing:
                require(existing["state"] in ("installed", "stopped", "suspended"), "INVALID_STATE", "stop application before upgrade")
                self.admin.revoke(app_id, "package activation")
            return self.releases.deploy(package, package["manifest"]["permissions"] if grant_requested else (grants or []), user_id or self.active_user)

    def _enforce_vehicle_policy(self):
        for lease in list(self.broker.leases.values()):
            try:
                self._admit(lease.resource, lease.profile)
            except AiosError:
                self.broker._remove(lease, "vehicle state changed")
        if self._vehicle_value("vehicle.energy.battery_percent") < 20:
            for row in self.store.db.execute("SELECT * FROM apps WHERE state='background'").fetchall():
                self._transition(self._app(row), "suspended")
        self.runtime.tick()

    def _media(self, app, method, params):
        resource, permission = {
            "audio.recognize": ("audio.input", "audio.speech.input"),
            "audio.speak": ("audio.output", "audio.speech.output"),
            "camera.analyze": ("camera.semantic", "camera.semantic.read"),
        }[method]
        self._permit(app, permission)
        lease = self.broker.get(app, params.get("lease_id"), resource)
        self._admit(resource, lease.profile)
        if method == "audio.recognize":
            return {"text": self.transcript, "seat": "driver", "simulated": True}
        if method == "audio.speak":
            utterance = text(params.get("text"), "text", 4096)
            return {"state": "simulated", "text": utterance, "audio_emitted": False}
        return {"occupancy": dict(self.occupancy), "simulated": True}

    def _storage(self, app, method, params):
        self._permit(app, "storage.private")
        if method.startswith("knowledge."):
            self._permit(app, "knowledge.read" if method in ("object.search", "object.vector_search") else "knowledge.write")
        owner = (app["id"], app["user_id"])
        db = self.store.db
        if method == "object.index":
            self._permit(app, "ai.embed")
            self._admit("compute.inference", "background" if app["state"] == "background" else "foreground")
            return self.vector_index.index(app, params)
        if method == "object.vector_search":
            return self.vector_index.search(app, params)
        if method == "object.search":
            query = text(params.get("query"), "query", 256).casefold()
            rows = db.execute("SELECT key,value,source_key FROM objects WHERE app_id=? AND user_id=? ORDER BY key", owner)
            matches = []
            response_bytes = 0
            truncated = False
            for row in rows:
                if query in row["value"].casefold():
                    response_bytes += len(row["value"].encode()) + 512
                    if len(matches) == 20 or response_bytes > 2097152:
                        truncated = True
                        break
                    matches.append({"key": row["key"], "value": json.loads(row["value"]), "source_key": row["source_key"]})
            return {"matches": matches, "retrieval": "lexical", "truncated": truncated}
        require(method in ("storage.put", "storage.get", "storage.delete", "object.derive"),
                "METHOD_NOT_FOUND", "unknown storage method")
        key = text(params.get("key"), "key", 128)
        if method in ("storage.put", "object.derive"):
            require("value" in params, "INVALID_ARGUMENT", "value required")
            value = encode(params["value"])
            size = len(key.encode()) + len(value.encode())
            require(size <= 1048576, "QUOTA_EXCEEDED", "single object exceeds 1 MiB")
            source = None
            if method == "object.derive":
                source = text(params.get("source_key"), "source_key", 128)
                require(source != key, "INVALID_ARGUMENT", "source cannot equal target")
                row = db.execute("SELECT source_key FROM objects WHERE app_id=? AND user_id=? AND key=?", (*owner, source)).fetchone()
                require(row is not None and row["source_key"] is None, "NOT_FOUND", "root source required")
                size += len(source.encode())
            # Replacing a source invalidates every derived artifact, including old summaries.
            used = db.execute("SELECT COALESCE(SUM(bytes),0) FROM objects WHERE app_id=? AND user_id=? AND key!=? AND (source_key IS NULL OR source_key!=?)",
                              (*owner, key, key)).fetchone()[0]
            require(used + size <= app["manifest"]["resources"].get("storage_quota_bytes", 1048576),
                    "QUOTA_EXCEEDED", "storage quota exceeded")
            db.execute("BEGIN IMMEDIATE")
            try:
                self.vector_index.invalidate(app, key)
                db.execute("DELETE FROM objects WHERE app_id=? AND user_id=? AND source_key=?", (*owner, key))
                db.execute("INSERT OR REPLACE INTO objects VALUES(?,?,?,?,?,?)", (*owner, key, value, size, source))
                db.execute("COMMIT")
            except Exception:
                db.execute("ROLLBACK")
                raise
            return {"key": key, "bytes": size}
        if method == "storage.get":
            row = db.execute("SELECT value FROM objects WHERE app_id=? AND user_id=? AND key=?", (*owner, key)).fetchone()
            require(row is not None, "NOT_FOUND", "object not found")
            return {"key": key, "value": json.loads(row[0])}
        self.vector_index.invalidate(app, key)
        deleted = db.execute("DELETE FROM objects WHERE app_id=? AND user_id=? AND (key=? OR source_key=?)", (*owner, key, key)).rowcount
        return {"deleted": deleted}

    def _events(self, app, params):
        cursor = integer(params.get("cursor", 0), "cursor", 0, 2**63 - 1)
        limit = integer(params.get("limit", 100), "limit", 1, 100)
        rows = self.store.db.execute("SELECT * FROM events WHERE app_id=? AND user_id=? AND seq>? ORDER BY seq LIMIT ?",
                                    (app["id"], app["user_id"], cursor, limit)).fetchall()
        def visible(row):
            if row["type"] == "task.delta":
                try:
                    self.platform.guard_task(app, json.loads(row["data"])["task_id"])
                except AiosError:
                    return False
                return "ai.generate" in app["grants"]
            if row["type"].startswith("vehicle.command."):
                return "vehicle.climate.write" in app["grants"]
            if row["type"] == "vehicle.signal":
                signal = json.loads(row["data"])["signal"]
                return self.vehicle.SIGNAL_PERMISSIONS.get(signal) in app["grants"]
            return True
        events = [{"cursor": r["seq"], "type": r["type"], "data": json.loads(r["data"]), "timestamp": r["created"]}
                  for r in rows if visible(r)]
        oldest = self.store.db.execute("SELECT MIN(seq) FROM events").fetchone()[0] or 0
        return {"events": events, "cursor": rows[-1]["seq"] if rows else cursor,
                "oldest_cursor": oldest, "gap": cursor > 0 and cursor < oldest - 1}

"""The control plane: authenticate, assemble, dispatch.

`Core` is the composition root and the single door. It builds every subsystem once, turns a
credential into an identity, and routes a method to whichever router or service owns it.
Identity comes from the credential and nowhere else - never from `params` - and that rule
is why `_app_call` takes an app object rather than an app id.

What it deliberately does *not* do any more:

* it does not implement the subsystems it constructs (`control/router/*`,
  `control/lifecycle.py`, `aios/services/*` each own their own rules),
* it does not decide what a lifecycle transition means (`control/lifecycle.py`),
* it does not decide what a method means (`control/router/*`, `services/bus.py`),
* it does not decide what the vehicle says (`aios/simulator/`),
* it does not own process state it merely drives (`supervisor`, `releases`).

What is left here is the part that has no other home: construction, authentication, the
dispatch tables, and the scheduler loop that ticks every subsystem.
"""
import hmac
import json
import threading
import time
import copy
import os
import uuid
from pathlib import Path
from ..simulator.media import SimulatedMedia
from ..infra.trace import enable as trace_enable, environment_sink, trace
from ..simulator.vehicle import SimulatedVehicle, UnavailableVehicle
from .router import (AIRouter, ArtifactsRouter, CapabilitiesRouter, EventsRouter, NetworkRouter,
                     ObjectsRouter, ResourceRouter, SensingRouter, SessionRouter, VehicleRouter)
from .lifecycle import Lifecycle
from .admin import Admin
from .broker import ResourceBroker
from ..infra.errors import AiosError, integer, require, text
from ..models import FixtureBackend, backend_from_profile_config
from ..models import AIRuntime
from ..infra.database.store import Store, token_hash
from .supervisor import Supervisor
from .releases import Releases
from ..agent.sessions.sessions import Sessions
from ..services.network.network import Network
from ..policy import Approvals, Hooks, schema_validate
from ..agent.prompts import PromptDocuments
from ..services.objects.index import VectorIndex
from ..infra.catalog import METHOD_INDEX, OPERATOR_PREFIXES, contract_info, describe
from ..services.bus import Bus
from ..services.media.media import Media
from ..agent.workflow.root import WorkflowRoot





class Core:
    """Control plane. Identity is resolved from credentials, never RPC parameters."""

    def __init__(self, db_path, admin_token, backend=None, vehicle=None,
                 app_root=None, process_mode="disabled", endpoint="http://127.0.0.1:8765", android_host=None,
                 extension_root=None, model_config=None, prompt_root=None, workflow_root=None,
                 simulate_vehicle=False, debug=False):
        require(isinstance(admin_token, str) and len(admin_token) >= 32,
                "INVALID_ARGUMENT", "admin token must contain at least 32 characters")
        if debug:
            # A sink is what `--debug` attaches; without one the ring still records, which
            # is what makes a failure dumpable after the fact rather than only live.
            trace_enable(environment_sink() if debug == "environment" else None)
        self.debug = bool(debug)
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
        self.media_device = SimulatedMedia()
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
        self._scheduler = None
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
        self.platform = Bus(self)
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
        # Everything Core used to do inline that is not composition, identity or dispatch.
        self.router = {
            "ai": AIRouter(self), "artifacts": ArtifactsRouter(self),
            "capabilities": CapabilitiesRouter(self), "events": EventsRouter(self),
            "network": NetworkRouter(self), "objects": ObjectsRouter(self),
            "resource": ResourceRouter(self), "sensing": SensingRouter(self),
            "session": SessionRouter(self), "vehicle": VehicleRouter(self),
        }
        self.lifecycle = Lifecycle(self)

    def close(self):
        try:
            pending = self.store.db.execute(
                "SELECT COUNT(*) FROM runs WHERE state NOT IN "
                "('succeeded','failed','cancelled','timed_out','interrupted')").fetchone()[0]
        except Exception:
            pending = -1          # a second close, or a store already gone
        trace("lifecycle", "core.closed", runs=pending)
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
        trace("dispatch", "dispatch.enter", method=method,
              param_names=sorted(params)[:12])
        try:
            return self._dispatch(token, method, params)
        except BaseException as error:
            # Every failure is traced, with the code and not the message: a message may
            # quote a caller's input, and the code is what a caller branches on.
            trace("error", "dispatch.failed", method=method,
                  code=getattr(error, "code", type(error).__name__))
            raise

    def _forwarder(self, method):
        """Which subsystem answers a method, named for the trace only.

        Kept as data rather than logging each branch, so the routing table stays the single
        place a new method is wired and the trace never disagrees with it.
        """
        if self.platform.handles(method):
            return "services.bus"
        for name in ("capabilities", "session", "network", "vehicle", "resource", "ai",
                     "objects", "sensing", "artifacts", "events", "media"):
            prefix = name + "." if name != "ai" else "ai."
            if method.startswith(prefix) and name in self.router:
                return "control.router." + name
        return "control.core"

    def _dispatch(self, token, method, params):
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
                trace("dispatch", "dispatch.operator", method=method)
                return self.admin.handle(method, params)
            trace("dispatch", "dispatch.app", method=method, app=app["id"],
                  user=app["user_id"], state=app["state"])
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
        owner = "control.router" if self.router else "services.bus"
        trace("dispatch", "route.app_call", method=method, app=app["id"],
              forwarded_to=self._forwarder(method))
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
                return self.router["capabilities"].handle(app, method, params)
            if method.startswith("session."):
                return self.router["session"].handle(app, method, params)
            if method.startswith("workflow."):
                # Every workflow method is served by the platform's Workflow service now.
                # The sequential `workflow.submit` engine is gone.
                require(self.platform.handles(method), "METHOD_NOT_FOUND", "unknown workflow method")
            if method.startswith("network."):
                return self.router["network"].handle(app, method, params)
            if method.startswith("vehicle."):
                return self.router["vehicle"].handle(app, method, params)
            if method.startswith("resource."):
                return self.router["resource"].handle(app, method, params)
            if method.startswith(("ai.", "task.")):
                return self.router["ai"].handle(app, method, params)
            if method.startswith("storage.") or method.startswith("object."):
                return self.router["objects"].handle(app, method, params)
            if method in ("audio.recognize", "audio.speak", "camera.analyze"):
                return self.router["sensing"].handle(app, method, params)
            if method == "artifact.get":
                # Paging a spilled tool result back into the model context. Scoped to runs
                # the caller owns, so tool.invoke is the only permission that applies.
                return self.router["artifacts"].get(app, params)
            if method.startswith("media."):
                action = method.split(".")[1]
                require(action in ("put", "get", "list", "delete"), "METHOD_NOT_FOUND", "unknown media method")
                return getattr(self.media, action)(app, params)
            if method == "events.poll":
                return self.router["events"].poll(app, params)
            raise AiosError("METHOD_NOT_FOUND", "unknown method")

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
            self.router["vehicle"].poll()

    def start(self):
        """Own the scheduler loop.

        This used to live in `interface/http.py`, which meant a Core had no scheduler at all
        unless it happened to be served over HTTP - a Core driven by a CLI, a test or an
        embedded host simply never ticked. Liveness is the kernel's decision; an adapter
        now asks for it (`core.start()` from the serve path) instead of providing it.
        """
        self.closing = False
        if self._scheduler is None:
            self._scheduler = threading.Thread(target=self._loop, name="aios-scheduler", daemon=True)
            self._scheduler.start()

    def _loop(self):
        while not self.closing:
            with self.store.lock:
                self.tick()
            time.sleep(0.1)

    def stop(self):
        self.closing = True
        if self._scheduler is not None:
            self._scheduler.join(timeout=2.0)
            self._scheduler = None

    def _transition(self, app, target):
        """Move an installation between lifecycle states.

        The rule itself - which transitions are legal, and what each one has to settle
        across runs, network, processes, the runtime and resource leases - is in
        `control/lifecycle.py`. This stays as the entry point because the vehicle router
        reaches a transition from inside a session event.
        """
        return self.lifecycle.transition(app, target)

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
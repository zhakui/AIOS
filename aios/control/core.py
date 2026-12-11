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
import logging
import sqlite3
import threading
import time
import os
from pathlib import Path
from ..simulator.media import SimulatedMedia
from ..simulator.providers import SimulatedVehicleBus, simulated_providers
from ..hal import HardwareManager
from ..infra.perception import Perception
from ..infra.trace import enable as trace_enable, environment_sink, trace
from ..simulator.vehicle import SimulatedVehicle, UnavailableVehicle
from .router import (AIRouter, Deferred, ArtifactsRouter, CapabilitiesRouter,
                     EventsRouter, HardwareRouter, NetworkRouter, ObjectsRouter,
                     ResourceRouter, SensingRouter, SessionRouter, VehicleRouter)
from .streams import StreamRegistry
from .lifecycle import Lifecycle
from .admin import Admin
from .broker import ResourceBroker
from ..infra.errors import AiosError, require
from ..models import FixtureBackend, backend_from_profile_config
from ..models import AIRuntime
from ..models.chat import (chunk as chat_chunk, completion as chat_completion,
                           usage_object)
from ..models.manager import ModelManager
from ..infra.database.store import Store, token_hash
from .supervisor import Supervisor
from .releases import Releases
from ..agent.sessions.sessions import Sessions
from ..services.network.network import Network
from ..policy import Approvals, Hooks
from ..agent.prompts import PromptDocuments
from ..services.objects.index import VectorIndex
from ..infra.catalog import (METHOD_INDEX, OPERATOR_ONLY, OPERATOR_PREFIXES,
                             contract_info)
from ..infra.idl import build_idl
from ..services.bus import Bus
from ..services.media.media import Media
from ..agent.workflow.root import WorkflowRoot

LOG = logging.getLogger("aios.core")



class Core:
    """Control plane. Identity is resolved from credentials, never RPC parameters."""

    def __init__(self, db_path, admin_token, backend=None, vehicle=None,
                 app_root=None, process_mode="disabled", endpoint="http://127.0.0.1:8765", android_host=None,
                 extension_root=None, model_config=None, prompt_root=None, workflow_root=None,
                 simulate_vehicle=False, debug=False, audio=None, soc=None,
                 simulate_hardware=False, hardware=None):
        require(isinstance(admin_token, str) and len(admin_token) >= 32,
                "INVALID_ARGUMENT", "admin token must contain at least 32 characters")
        # When the platform started.
        #
        # It is stamped *first*, before the store is opened and the schema is migrated.
        # It used to be stamped near the end of `__init__`, so the time spent opening
        # the database and recovering credentials was counted as uptime - and that is
        # the part of the life of a platform an operator most wants to see excluded.
        # A platform that took forty seconds to start reported a uptime of forty
        # seconds before it had served a single request.
        self.started = time.monotonic()
        if debug:
            # A sink is what `--debug` attaches; without one the ring still records, which
            # is what makes a failure dumpable after the fact rather than only live.
            trace_enable(environment_sink() if debug == "environment" else None)
        self.debug = bool(debug)
        self.store = Store(db_path)
        # The scheduler's own lock, separate from the store's.
        #
        # The store lock serializes *data* access: it is what makes a read-modify-write
        # on the shared connection safe. The scheduler lock serializes *ticks*: two
        # threads must not advance the same runs at the same time, or a run would be
        # stepped twice from the same checkpoint.
        #
        # They used to be the same lock, and that was the whole problem. A tick is a full
        # pass over the run engine, the session store, the vector index, the network
        # service and the platform bus, and it holds the store lock for its entire
        # duration. Every RPC therefore queued behind it, and the queue was as long as
        # the number of waiting threads. A `run.get` that costs 0.4 ms of SQL measured
        # 10-17 ms, because the caller was waiting for somebody else's scheduler pass.
        self._tick_lock = threading.Lock()
        # Set by `wake()` when a run's dependency has finished. The scheduler waits on it
        # instead of on the clock, so a completed call is picked up at once rather than
        # at the next interval.
        self._wake = threading.Event()
        # How many wake-ups are outstanding. The event alone cannot carry that: a
        # `set()` that arrives while the scheduler is busy is not lost as long as the
        # count is read after the tick rather than cleared during it.
        self._wake_count = 0
        self._wake_lock = threading.Lock()
        self._scheduler = None
        # Dispatch depth for this thread. A synchronous model call may only be resolved
        # from the outermost dispatch: an inner dispatch still holds the lock (the RLock
        # is re-entrant), and waiting there would wait for the model worker that needs
        # the same lock.
        self._dispatch_local = threading.local()
        self.closing = False
        self.admin_hash = token_hash(admin_token)
        self.broker = ResourceBroker(self.store.event, store=self.store)
        self.runtime = AIRuntime(self.store, self.broker, backend or FixtureBackend())
        # Model instances: presence and tenancy for packaged models (ARC-023). Wired
        # beside the runtime, not inside it, because the runtime resolves *profiles*
        # and the manager tracks *resident instances* - the two would otherwise share
        # a state dictionary and neither would own its own invariants.
        self.model_manager = ModelManager(self.store, emit=self.store.event)
        # The chains hand each other exactly one hook each (DDS-056): the manager
        # learns how many tasks are in flight per model (unload protection), and the
        # runtime learns the manager's residency verdict (supply gate). The manager
        # also gets the broker: an `npu.session` lease per resident instance is what
        # makes the accelerator tenancy real (DDS-057).
        self.model_manager.in_flight = lambda model: sum(
            1 for task in self.runtime.active.values()
            if getattr(task.get("backend"), "instance_of", None) == model)
        self.model_manager.broker = self.broker
        self.runtime.model_manager = self.model_manager
        for category, entry in ((model_config or {}).get("categories") or {}).items():
            for profile_name, config in entry.get("profiles", {}).items():
                self.runtime.profiles.register(
                    profile_name, backend_from_profile_config(config),
                    category, default=(entry.get("default") == profile_name), config=config)
        profiles = self.store.db.execute("SELECT value FROM meta WHERE key='model.profiles'").fetchone()
        self.runtime.profiles.restore(json.loads(profiles[0]) if profiles else {})
        # The HAL owns provider selection and health; the legacy `vehicle` attribute keeps
        # pointing at the same adapter the routers already use, so this wiring changes no
        # RPC behavior. A supplied manager is fully caller-owned; otherwise Core registers
        # the injected/simulated providers it was asked to construct.
        if isinstance(hardware, HardwareManager):
            require(vehicle is None and not simulate_vehicle and not simulate_hardware,
                    "INVALID_ARGUMENT",
                    "a supplied hardware manager cannot be combined with vehicle providers")
            self.hal = hardware
            self.vehicle = self.hal.provider("vehicle") or UnavailableVehicle()
        else:
            config = None
            if hardware is not None:
                require(isinstance(hardware, dict), "INVALID_ARGUMENT",
                        "hardware must be a manager or a config object")
                config = hardware
            self.hal = HardwareManager(config=config,
                                       allow_simulator=bool(simulate_vehicle or
                                                            simulate_hardware))
            simulated = simulated_providers() if simulate_hardware else []
            vehicle_provider = vehicle
            if vehicle_provider is None and (simulate_vehicle or simulate_hardware):
                vehicle_provider = next((provider for provider in simulated
                                         if getattr(provider, "component", None) == "vehicle"),
                                        None)
            if vehicle_provider is None and (simulate_vehicle or simulate_hardware):
                vehicle_provider = SimulatedVehicleBus()
            if vehicle_provider is not None:
                self.hal.register("vehicle", vehicle_provider)
            if simulate_hardware:
                for provider in simulated:
                    if getattr(provider, "component", None) != "vehicle":
                        self.hal.register(provider.component, provider)
            self.vehicle = vehicle_provider or UnavailableVehicle()
        self.media = Media(self)
        # Media resolution crosses layers, so the runtime receives it as a callback rather
        # than importing the blob store itself.
        self.runtime.media_resolve = self.media.resolve
        # The same for the scheduler: the model layer tells the kernel that a call
        # finished, and the kernel tells the scheduler there is something to advance.
        self.runtime.on_complete = lambda task_id, state: self.wake()
        row = self.store.db.execute("SELECT value FROM meta WHERE key='active_user'").fetchone()
        self.active_user = row[0] if row else "driver"
        self.active_users = {self.active_user}
        self.command_owners = {}
        self.media_device = SimulatedMedia()
        # The audio engine behind `audio.recognize`/`audio.speak`. Injected, not
        # constructed: the gate lives in SensingRouter and does not change when the
        # reading does, and a Core without an engine says so on every answer instead
        # of pretending one is present.
        self.audio_device = audio
        # One seam for "who answers this modality". The gate stays in SensingRouter; the
        # injected engine is the default and a vendor may register a narrower adapter.
        self.perception = Perception(audio=self.audio_device, media=self.media_device)
        self.supervisor = Supervisor(app_root, process_mode, endpoint, android_host)
        self.app_root = app_root
        # The SoC this platform serves inference on. None until an operator (or an OEM
        # integration) declares it; a model package whose manifest names a target SoC
        # is checked against this at load time, not at install time - a fleet stages
        # artifacts before the vehicles that run them exist.
        self._soc = None
        if soc is not None:
            self._soc = str(soc)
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
            "hardware": HardwareRouter(self), "network": NetworkRouter(self),
            "objects": ObjectsRouter(self), "resource": ResourceRouter(self),
            "sensing": SensingRouter(self), "session": SessionRouter(self),
            "vehicle": VehicleRouter(self),
        }
        # Long-lived streams are control-plane state, not database rows. The registry
        # owns provider handles and bounded queues; the routers own the gates.
        self.streams = StreamRegistry(self)
        self.lifecycle = Lifecycle(self)
        # The scheduler starts with the Core. Everything the platform has promised to do
        # on a caller's behalf - a run advancing, a session expiring, a schedule firing -
        # depends on somebody ticking, and the one place that can be guaranteed is here.
        # A host that also wants to drive the scheduler by hand can still call `tick()`;
        # the tick lock makes sure the two never step the same run at the same time.
        self.start()
        # A dead scheduler thread must not stay dead (DDS-048).
        #
        # The loop guards every iteration, but `BaseException` outside a pass - a
        # thread killed at interpreter teardown, or memory exhaustion that unwinds
        # between passes - is not an `Exception`. `start()` refuses to start a second
        # thread while `self._scheduler` holds the dead one, so the platform stops
        # progressing while the HTTP server keeps answering. The watchdog is the third
        # line: it only acts when `is_alive()` says the thread is gone, so it cannot
        # race the tick (it takes no lock the loop holds).
        self._watchdog = threading.Thread(target=self._watchdog_loop, name="aios-watchdog", daemon=True)
        self._watchdog.start()

    def _watchdog_loop(self):
        while not self.closing:
            time.sleep(1.0)
            scheduler = self._scheduler
            if self.closing or scheduler is None or scheduler.is_alive():
                continue
            LOG.error("scheduler thread died; restarting (watchdog)")
            trace("lifecycle", "scheduler.restart", pid=scheduler.ident)
            self._scheduler = None
            self.start()

    def close(self):
        # How many runs were still in flight when the platform stopped.
        #
        # The count is for the trace, and the trace is not worth failing a shutdown
        # over - so a store that has already gone (a second close, or a close after a
        # failed startup) is reported as "unknown" rather than raised.
        #
        # The exception is caught *narrowly* on purpose. It used to be a bare
        # `except Exception`, which swallowed every error the query could raise -
        # including the ones that mean the database is corrupt or the schema is not
        # what this code expects. Those are exactly the errors a shutdown should not
        # hide, and hiding them made a broken platform look like a clean one.
        try:
            pending = self.store.db.execute(
                "SELECT COUNT(*) FROM runs WHERE state NOT IN "
                "('succeeded','failed','cancelled','timed_out','interrupted')").fetchone()[0]
        except sqlite3.Error:
            pending = -1          # a second close, or a store already gone
        trace("lifecycle", "core.closed", runs=pending)
        self.closing = True
        # The watchdog is stopped before the scheduler: it would otherwise see the
        # joined thread still in `self._scheduler` and rebuild what close is tearing down.
        if getattr(self, "_watchdog", None) is not None and self._watchdog.is_alive():
            self._watchdog.join(timeout=2.0)
        # The scheduler is stopped before the subsystems it drives are closed, so it
        # cannot be half way through a tick when the store goes away.
        if self._scheduler is not None:
            self._scheduler.join(timeout=2.0)
            self._scheduler = None
        # Streams close before the providers and the store they depend on. A producer
        # still reading a camera would otherwise touch a closed HAL or database.
        self.streams.close()
        self.platform.close()
        self.supervisor.close()
        self.network.close()
        self.runtime.close()
        self.hal.close()
        self.store.close()

    def _local_soc(self):
        """The SoC identity this platform serves inference on, or None if undeclared."""
        return self._soc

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

    def open_hardware_stream(self, token, body):
        """Authenticate and bind one ``/v1/hardware/stream`` consumer.

        This is not an RPC method: it is the upgrade half of the data plane. It runs the
        same identity and lease checks as dispatch, then hands back a session whose
        frames are read outside the store lock. A failure here is still reported as a
        normal JSON error, before the 200 and before the first chunk.
        """
        with self.store.lock:
            app = self._authenticate(token)
            require(app is not None, "PERMISSION_DENIED",
                    "an application credential is required")
            require(app["state"] in ("foreground", "background"), "INVALID_STATE",
                    "application is not running")
            return self.streams.attach(app, body)

    def dispatch(self, token, method, params):
        trace("dispatch", "dispatch.enter", method=method,
              param_names=sorted(params)[:12])
        depth = getattr(self._dispatch_local, "depth", 0)
        self._dispatch_local.depth = depth + 1
        try:
            result = self._dispatch(token, method, params)
            if isinstance(result, Deferred):
                # `_dispatch` has returned, so its `with self.store.lock` block has
                # exited and the model worker can take the lock. Resolving here is what
                # makes the sync call possible without changing the lock discipline.
                result = self._resolve_deferred(result)
            return result
        except BaseException as error:
            # Every failure is traced, with the code and not the message: a message may
            # quote a caller's input, and the code is what a caller branches on.
            trace("error", "dispatch.failed", method=method,
                  code=getattr(error, "code", type(error).__name__))
            raise
        finally:
            self._dispatch_local.depth = depth

    def _resolve_deferred(self, deferred):
        """Wait for a model task with the store lock released.

        The `_is_owned` check is the belt to the depth check's braces: a host may wrap
        `dispatch` in `with core.store.lock` itself, in which case no nested dispatch
        depth is recorded but the RLock is still held. CPython's RLock exposes the
        owner; when it does not, the depth check still covers the dispatch-in-dispatch
        case.
        """
        owned = getattr(self.store.lock, "_is_owned", None)
        held = bool(owned()) if owned is not None else False
        require(not held, "INVALID_STATE",
                "synchronous model calls cannot be resolved while the store lock is "
                "held; call dispatch from a thread that does not hold it")
        return deferred.resolve()

    def submit_chat(self, token, params):
        """Authenticate and admit a chat request, returning `(app, task)`.

        This is the submit half of the synchronous path, exposed for the HTTP adapter
        (which must follow `task.delta` events for `stream=true`) and for tests that
        need the task id for cancellation or deadline assertions. It deliberately does
        not wait: the caller owns the waiting policy.
        """
        with self.store.lock:
            app = self._authenticate(token)
            require(app is not None, "PERMISSION_DENIED",
                    "application credential required")
            require(app["state"] in ("foreground", "background"), "INVALID_STATE",
                    "application is not running")
            task = self.router["ai"].submit_chat(app, params)
        return app, task

    CHAT_POLL_SECONDS = 0.01

    def wait_chat(self, app, task_id, requested_model=None, timeout_ms=30000):
        """Poll a model task outside the store lock and return a chat completion.

        Each poll takes and releases the lock, so the model worker is never blocked by
        the waiting caller. The task's own deadline (enforced by the scheduler) is the
        normal exit for a slow call; the local deadline below is the backstop for a
        scheduler that is not running, and cancels the task rather than leaking its
        slot.
        """
        give_up = time.monotonic() + max(1.0, timeout_ms / 1000.0) + 1.0
        while not self.closing:
            with self.store.lock:
                task = self.runtime.get(app, task_id)
            state = task["state"]
            if state == "succeeded":
                return chat_completion(task, requested_model)
            if state == "failed":
                error = task.get("error") or {}
                raise AiosError(error.get("code", "BACKEND_ERROR"),
                                error.get("message", "model call failed"),
                                error.get("details"))
            if state in ("cancelled", "timed_out", "interrupted"):
                error = task.get("error") or {}
                code = {"cancelled": "CANCELLED",
                        "timed_out": "DEADLINE_EXCEEDED",
                        "interrupted": "RUNTIME_SHUTDOWN"}[state]
                raise AiosError(code,
                                error.get("message") or "model call " + state,
                                error.get("details"))
            if time.monotonic() >= give_up:
                try:
                    self.runtime.cancel(app, task_id)
                except AiosError:
                    pass
                raise AiosError("DEADLINE_EXCEEDED",
                                "model call did not finish before its deadline")
            time.sleep(self.CHAT_POLL_SECONDS)
        raise AiosError("RUNTIME_SHUTDOWN", "platform is shutting down")

    def chat_chunk(self, task_id, model, created, **fields):
        """One OpenAI SSE chunk, shaped by the model layer.

        The interface package is a protocol adapter: the layering test forbids it from
        importing `models`, so the two shapers it needs are exposed here instead of
        being duplicated in the adapter, where they would drift.
        """
        return chat_chunk(task_id, model, created, **fields)

    @staticmethod
    def chat_usage(value):
        return usage_object(value)

    def _forwarder(self, method):
        """Which subsystem answers a method, named for the trace only.

        Kept as data rather than logging each branch, so the routing table stays the single
        place a new method is wired and the trace never disagrees with it.
        """
        if self.platform.handles(method):
            return "services.bus"
        for name in ("capabilities", "session", "network", "vehicle", "hardware",
                     "resource", "ai", "objects", "sensing", "artifacts", "events",
                     "media"):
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
        # The scheduler runs on its own thread, not inside the dispatch lock.
        #
        # It used to run here, under the same lock every RPC takes. A tick is a full pass
        # over the run engine, the session store, the vector index, the network service
        # and the platform bus, and with a queue of runs in flight it costs tens of
        # milliseconds. Every concurrent caller then queued behind it, so the lock's
        # hold time was the tick's cost multiplied by the number of waiting threads: one
        # run.get measured 10-17 ms for a query that takes under a millisecond.
        #
        # It was not just slow. Because the tick was inside the lock, a caller that also
        # ticked - the test harness, and any host that drives the scheduler itself -
        # could hold the lock and then re-enter the scheduler inside it, and the run
        # engine's own re-entry into the same lock turned a slow path into a convoy
        # that never drained.
        #
        # The scheduler is a background concern, so it is started as one. `Core.start()`
        # runs it, the HTTP server runs it, and a host that drives the scheduler by hand
        # calls `tick()` directly - which is why `tick()` takes the lock itself.
        with self.store.lock:
            app = self._authenticate(token)
            if method.startswith(OPERATOR_PREFIXES) or method in OPERATOR_ONLY:
                require(app is None, "PERMISSION_DENIED", "administrator credential required")
                trace("dispatch", "dispatch.operator", method=method)
                if method in OPERATOR_ONLY:
                    return self.router["hardware"].health()
                return self.admin.handle(method, params)
            trace("dispatch", "dispatch.app", method=method,
                  app=(app or {}).get("id"), user=(app or {}).get("user_id"),
                  state=(app or {}).get("state"))
            if method == "system.info":
                return {"api_version": "1", "version": "0.3.0", "backend": self.runtime.backend.name,
                        "vehicle_adapter": self.vehicle.name, "isolation": self.supervisor.mode,
                        "service_level": "best_effort"}
            if method == "system.support":
                return {"api_versions": ["1"], "schema_version": 3,
                        "platform_services": ["memory", "knowledge", "rag", "tool", "skill", "agent", "team", "workflow", "orchestrator", "mcp", "run", "context"],
                        "process_host": self.supervisor.mode, "process_budgets": self.supervisor.mode == "systemd",
                        "android_apk_host": "existing-guest-adb" if self.supervisor.android else None,
                        "package_signing": "Ed25519", "sessions": "text-history",
                        "generation_streaming": hasattr(self.runtime.backend, "stream_generate"),
                        "embeddings": hasattr(self.runtime.backend, "embed"), "vector_search": "cosine-private",
                        "workflows": "checkpointed-declarative", "network": "service-scoped-GET-proxy",
                        "media": "simulator", "hardware_adapter": self.vehicle.name,
                        "hardware": self._hardware_support(),
                        "audio_engine": self.perception.describe().get("audio.input") or "unavailable",
                        "model_packages": "install-load-unload-remove",
                        "npu_sessions": "lease-based",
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
            if method == "system.idl":
                # Machine-consumable method input schemas, generated from the same
                # catalog `system.contracts` describes in prose (DDS-052).
                return build_idl()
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

    def _hardware_support(self):
        """Component availability for `system.support`; health counters stay admin-only."""
        health = self.hal.health()
        return {"protocol": health["protocol"], "profile": health["profile"],
                "os": health["os"],
                "components": {name: {key: value[key]
                                      for key in ("provider", "status", "simulated")}
                               for name, value in health["components"].items()}}

    def _app_call(self, app, method, params):
        """Route one application RPC. Invoked only with a server-resolved identity
        or a narrowed workflow authority - never with identity taken from params."""
        owner = "control.router" if self.router else "services.bus"
        trace("dispatch", "route.app_call", method=method, app=app["id"],
              forwarded_to=self._forwarder(method))
        with self.store.lock:
            if method == "app.self":
                # The state being reported is only true if the process is still there.
                # A caller that asks an app how it is doing must not be told "running"
                # about a process that has already exited - so the sweep runs before
                # the state is read, not only on the scheduler's schedule.
                self._reap_exited()
                # The row is read again: the sweep may have stopped this very app, and
                # the copy authenticated a moment ago still says `foreground`.
                row = self.store.db.execute("SELECT * FROM apps WHERE id=?", (app["id"],)).fetchone()
                app = self._app(row) if row is not None else app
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
            if method.startswith("hardware.") or method.startswith(
                    ("gnss.", "map.", "motion.", "stream.")):
                return self.router["hardware"].handle(app, method, params)
            if method.startswith("resource."):
                return self.router["resource"].handle(app, method, params)
            if method.startswith(("ai.", "task.")):
                return self.router["ai"].handle(app, method, params)
            if method.startswith("storage.") or method.startswith("object."):
                return self.router["objects"].handle(app, method, params)
            if method.startswith(("audio.", "camera.")):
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

    def _reap_exited(self):
        """Notice that a supervised process is gone, and revoke what it held.

        A process that has exited - or an Android guest whose user changed under it -
        still holds leases, run slots and a row saying it is running. This is where
        that is undone.

        It used to run only on the scheduler's schedule, and the scheduler's schedule
        is the wrong trigger for the thing it detects. The detection is a question
        about *the world* ("has this process gone?"), and the answer is needed by
        whoever asks about that process - which is the caller reading the app's state.
        The scheduler happens to ask it every 0.5 seconds, so a caller that read the
        state in between saw a process that had already exited still reported as
        running. The android guest made this concrete: switch the guest user and the
        app must stop, and the test read the state straight after the switch.

        So the sweep is also called from the path that *reports* the state. It is
        idempotent - an app that is still running is left alone - so calling it twice
        costs one check and changes nothing.
        """
        for app_id, code in self.supervisor.exited():
            row = self.store.db.execute("SELECT * FROM apps WHERE id=?", (app_id,)).fetchone()
            if not row:
                continue
            self.runtime.cancel_app(app_id, "process exited")
            self.network.cancel_app(app_id)
            self.platform.runs.suspend_owner(app_id, True)
            self.broker.revoke_app(app_id, "process exited")
            self.store.db.execute("UPDATE apps SET state='stopped' WHERE id=?", (app_id,))
            self.store.event("app.process.exited", {"exit_code": code}, app_id, row["user_id"])

    def tick(self, wait=True):
        """Advance every subsystem by one step.

        Two locks are involved, and they are not interchangeable.

        The *tick* lock makes sure one pass happens at a time. Two threads stepping the
        same run from the same checkpoint would each persist a result, and the second
        write would silently discard the first.

        The *store* lock makes the reads and writes inside a pass safe against the RPC
        threads. Each subsystem takes it for the read-decide-write it performs, and the
        run engine takes it for the whole of one run's step - because that step reads a
        run, decides what to do with it, and writes the result back, and the three have
        to be atomic against anything else touching the same rows.

        The order is tick lock, then store lock, and never the other way round. An RPC
        takes only the store lock, so it can never be waiting for a tick lock, and a
        tick can never be waiting for an RPC that is waiting for a tick. That is what
        keeps the two from deadlocking against each other.
        """
        if self.closing:
            return
        # Waiting for the tick lock, not skipping it.
        #
        # A caller that asked for a pass and got none has no way to tell the difference
        # between "there was nothing to do" and "somebody else was already doing it". That
        # is not a harmless difference: a host that ticks to start a run, then reads the
        # run back, would find it still `queued` and conclude the platform had lost it.
        #
        # The scheduler thread takes the same lock, so at most one pass runs at a time and
        # the wait is bounded by a single pass. The cost that used to matter - a queue of
        # RPC callers each wanting a pass - is gone, because the RPC path does not tick.
        # `wait=False` is for the scheduler loop itself, which must never wait behind
        # another pass: it would then run a pass immediately after the one it waited for
        # and find the same work done.
        if not self._tick_lock.acquire(blocking=wait):
            return
        try:
            # The store lock is NOT held for the whole pass.
            #
            # It used to be, and that was the platform's latency floor for everything that
            # finished on a worker thread. A model worker records its result by taking the
            # store lock, and the tick held that lock across every subsystem - so the
            # worker waited for the entire pass to end before it could record that the
            # call had finished. The run that was waiting for that call therefore could
            # not be advanced until the *next* pass, and a caller that ticked and then
            # read the run back saw `waiting` for work that had already been done.
            #
            # It is measurable: the worker waited 12-19 ms for a lock whose individual
            # holds were 1-4 ms, because it was queued behind one pass and then the next.
            # Removing the outer hold took the stall from 4 runs in 40 to none in 60.
            #
            # The subsystems take the lock themselves for the writes they perform, and
            # the run engine holds it across one run's whole step - so the read-decide-
            # write that has to be atomic still is.
            if self.closing:
                return
            # Each subsystem's tick is swept separately.
            #
            # They were called in sequence with no guard between them, so an exception
            # from any one of them ended the pass - and every subsystem *after* it in
            # the sequence was simply not reached. A session the sweeper could not
            # record did not just stop the session sweeper; it stopped the platform bus
            # as well, so runs stopped advancing too, and the platform's failure in one
            # subsystem presented as a platform that had stopped doing anything at all.
            #
            # The subsystems are independent: the run engine does not need the session
            # sweeper to have run, and the platform bus does not need the network
            # service. So one of them failing must not cost the others their turn.
            for sweep in (self.runtime.tick, self.sessions.tick, self.vector_index.tick,
                          self.network.tick, self.platform.tick,
                          self.model_manager.evict_to_budget):
                try:
                    sweep()
                except Exception as error:
                    self._scheduler_failed(error)
            if time.monotonic() - self.last_process_poll >= 0.5:
                self.last_process_poll = time.monotonic()
                try:
                    self._reap_exited()
                    self.router["vehicle"].poll()
                except Exception as error:
                    self._scheduler_failed(error)
            # One pass. Not several.
            #
            # A pass that repeats while it is "making progress" was tried here, and it
            # was wrong in a way that only showed up once the Core owned its own
            # scheduler. The scheduler thread is already ticking, so an explicit
            # `core.tick()` that looped until the platform went quiet ran the whole
            # workload to completion inside a single call: forty queued runs came back
            # `succeeded` from one tick, and a restart that was supposed to find work
            # parked in flight found nothing parked at all.
            #
            # A pass is a *step*, not a settle. What one pass cannot know is whether the
            # work it released has finished - a model call runs on a worker thread and
            # finishes later - so a pass that waits for that would block the scheduler
            # on a worker. The signal that a dependency became terminal is delivered to
            # the scheduler instead, which is where it belongs: the scheduler owns the
            # timing, and a caller that wants to wait has a run to wait on.
        finally:
            self._tick_lock.release()

    def start(self):
        """Own the scheduler loop.

        The scheduler used to live in `interface/http.py`, which meant a Core had no
        scheduler at all unless it happened to be served over HTTP - a Core driven by a
        CLI, a test or an embedded host simply never ticked, and a run submitted to it
        stayed `queued` forever.

        It is started by the Core itself now, and `start()` is kept for the hosts that
        want to be explicit about it. The scheduler is a background concern of the
        platform, not a service the adapter provides, and a platform whose work only
        progresses when somebody remembers to call it is not a platform.
        """
        self.closing = False
        if self._scheduler is None:
            self._scheduler = threading.Thread(target=self._loop, name="aios-scheduler", daemon=True)
            self._scheduler.start()

    def _loop(self):
        # The scheduler waits for a reason to run, not for the clock.
        #
        # It used to sleep for a fixed interval between passes, and that interval was the
        # platform's latency floor: a call that finished just after a pass began waited
        # a whole interval before the run that depended on it moved. A caller that
        # polled for the result in a tight loop made it worse - the polls held the store
        # lock the next pass needed, so the pass could not start until the polling
        # stopped, and the polling stopped when the run finished. The run therefore
        # never finished, and the caller waited out the whole loop before failing.
        #
        # `wake()` is called whenever something completes that a run might be waiting
        # for. The interval is still there - it is what expires sessions, times out
        # transfers and sweeps expired leases - but it is a backstop, not the trigger.
        while not self.closing:
            # The pending wake-ups are *taken* before the tick, not cleared after it.
            # A counter, rather than a flag, because a flag cannot tell "nothing has
            # happened" from "something happened while I was busy": clearing a flag
            # after the tick discards a wake-up that arrived during it, and the
            # scheduler then sleeps a whole interval although something finished
            # inside it.
            with self._wake_lock:
                pending = self._wake_count
                self._wake_count = 0
            # One iteration of this loop must not end the thread.
            #
            # There was no `try` at all, so any exception from a pass - a session whose
            # expiry could not be recorded, a malformed row, a backend that threw - ended
            # the thread. Nothing restarts it: `start()` only starts a scheduler when
            # there is none, and `self._scheduler` still holds the object whose thread
            # has died. The platform then silently stopped progressing - runs stayed
            # queued, sessions never expired, timeouts never fired - while the HTTP
            # server kept answering, so every symptom looked like a healthy server that
            # had lost one run.
            #
            # A background thread that dies is the worst failure shape there is: nothing
            # reports it, and the absence is mistaken for "nothing to do". So the whole
            # iteration is guarded, the failure is recorded, and the loop carries on.
            #
            # The tick is guarded *again* inside, one subsystem at a time, because a
            # single failing subsystem must not cost the others their turn - see
            # `Core.tick`.
            try:
                self.tick(wait=False)
                if pending:
                    continue
                # Sleep until something is due, rather than for a fixed interval.
                #
                # The interval was the coarseness of every deadline the platform
                # enforces: a task with a 100ms timeout was found by the sweep up to a
                # full interval later, and reported as `running` for that whole time even
                # though it had already overrun. The nearest deadline is the soonest
                # thing worth waking for, so the sleep is bounded by it.
                delay = self.runtime.next_deadline()
                if delay is None:
                    delay = 0.1
                else:
                    delay = min(delay, 0.1)
                self._wake.wait(timeout=delay)
            except Exception as error:
                self._scheduler_failed(error)
            # The counter is cleared *before* the event, never after it.
            #
            # Clearing the event last opens a window in which a completion is lost: the
            # wait has returned because the event was set, and a `wake()` that arrives in
            # that window sets the event and bumps the counter - and then the clear wipes
            # both. The scheduler sleeps for a whole interval with work pending, and the
            # run that was waiting for the completion never advances. The counter was
            # already consumed above, so it is only the *event* that needs clearing here,
            # and clearing it before taking the counter cannot lose a wake-up: a `wake()`
            # that lands after the clear sets the event again, and one that lands before
            # it has already bumped the counter this loop reads.
            with self._wake_lock:
                self._wake.clear()
                pending = self._wake_count
                self._wake_count = 0
            if pending:
                continue

    def _scheduler_failed(self, error):
        """Record a pass that raised, and keep the scheduler alive.

        The point is that the failure is *visible*. A pass that raises takes one
        subsystem out of that pass - the session sweeper, say - and the rest of the
        platform still has work to do. Letting the exception end the thread would make
        every subsystem stop at once, silently.

        So the error is logged with its type and code, and traced. The code is what a
        caller branches on, so it is the code that goes in the record; the message may
        quote a caller's input, so it does not.
        """
        code = getattr(error, "code", type(error).__name__)
        LOG.error("scheduler pass failed: %s: %s", type(error).__name__, error)
        trace("error", "scheduler.pass_failed", code=code)

    def wake(self):
        """Tell the scheduler that something it might be waiting for has finished."""
        with self._wake_lock:
            self._wake_count += 1
        self._wake.set()

    def stop(self):
        self.closing = True
        self._wake.set()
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
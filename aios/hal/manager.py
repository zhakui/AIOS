"""Provider lifecycle, deadlines, health and capability discovery.

`HardwareManager` is the only object the control plane talks to. It resolves the provider
for a component from the operator profile, refuses when none is available, runs the call
with a deadline, and records enough health to fail fast after repeated faults. It does not
authorize anything: permissions, leases and vehicle admission stay in `control/`.

A timed-out Python call cannot be killed. The worker thread is a daemon and its result is
discarded, so the caller's deadline is real even though the provider may still be doing
work. External providers (P4) get a real cancel because they run in their own process.
"""
import threading
import time

from ..infra.errors import AiosError, require, text
from ..infra.hardware import COMPONENTS, OPERATIONS, describe as describe_operations
from .config import DEFAULT_TIMEOUT_MS, validate_config
from .health import CircuitBreaker, HALF_OPEN, OPEN
from .registry import ProviderRegistry

# Refusals that mean the request was wrong, not that the device is unhealthy.
_CALLER_CODES = frozenset({
    "API_VERSION_UNSUPPORTED", "INVALID_ARGUMENT", "INVALID_STATE", "LEASE_INVALID",
    "METHOD_NOT_FOUND", "NOT_FOUND", "NOT_SUPPORTED", "PERMISSION_DENIED",
    "QUOTA_EXCEEDED", "RESOURCE_BUSY", "STATE_RESTRICTED", "UNSUPPORTED_FIELD",
})


class HardwareManager:
    def __init__(self, registry=None, config=None, allow_simulator=False,
                 failure_threshold=3, cooldown_s=2.0, clock=None):
        self.registry = registry or ProviderRegistry()
        self.config = validate_config(config) if config is not None else None
        require(type(allow_simulator) is bool, "INVALID_ARGUMENT",
                "allow_simulator must be boolean")
        self.allow_simulator = allow_simulator
        self._failure_threshold = failure_threshold
        self._cooldown_s = cooldown_s
        self._clock = clock or time.monotonic
        self._lock = threading.Lock()
        self._selected = {}
        self._breakers = {}
        self._closed = False

    def register(self, component, provider, **options):
        entry = self.registry.register(component, provider, **options)
        with self._lock:
            self._selected.pop(component, None)
            self._breakers[component] = CircuitBreaker(
                failure_threshold=self._failure_threshold, cooldown_s=self._cooldown_s,
                clock=self._clock)
        return entry

    def _breaker(self, component):
        with self._lock:
            return self._breakers.setdefault(
                component, CircuitBreaker(failure_threshold=self._failure_threshold,
                                           cooldown_s=self._cooldown_s, clock=self._clock))

    def _resolve(self, component):
        require(component in COMPONENTS, "INVALID_ARGUMENT",
                "unknown hardware component: " + str(component))
        with self._lock:
            if self._closed:
                raise AiosError("COMPONENT_UNAVAILABLE", "hardware manager is closed")
            if component in self._selected:
                return self._selected[component]
        configured = (self.config or {}).get("components", {}).get(component)
        name = configured["provider"] if configured else None
        os_name = (self.config or {}).get("os")
        arch = (self.config or {}).get("arch")
        allow_simulator = bool(self.allow_simulator or
                               (self.config or {}).get("fallback", {}).get(
                                   "allow_simulator", False))
        entry = self.registry.select(component, name=name, os=os_name, arch=arch,
                                     allow_simulator=allow_simulator)
        with self._lock:
            if entry is not None:
                self._selected[component] = entry
            return entry

    def provider(self, component):
        """The selected provider, or None. Availability is an expected answer."""
        entry = self._resolve(component)
        return None if entry is None else entry.provider

    def require_provider(self, component):
        entry = self._resolve(component)
        if entry is None:
            configured = (self.config or {}).get("components", {}).get(component)
            reason = ("provider %s is not registered" % configured["provider"]
                      if configured else "no provider is registered")
            raise AiosError("COMPONENT_UNAVAILABLE",
                            "%s unavailable: %s" % (component, reason))
        return entry.provider

    def call(self, component, method, *args, timeout_ms=None, **kwargs):
        """Invoke one provider method with a deadline and health accounting."""
        entry = self._resolve(component)
        if entry is None:
            return self.require_provider(component)
        provider = entry.provider
        name = text(method, "provider method", 128)
        operation = getattr(provider, name, None)
        require(callable(operation), "NOT_SUPPORTED",
                "%s provider does not implement %s" % (component, name))
        configured = (self.config or {}).get("components", {}).get(component)
        deadline = timeout_ms if timeout_ms is not None else \
            (configured or {}).get("timeout_ms", DEFAULT_TIMEOUT_MS)
        require(type(deadline) is int and 100 <= deadline <= 60000,
                "INVALID_ARGUMENT", "provider deadline must be 100..60000 ms")
        breaker = self._breaker(component)
        if not breaker.allow():
            raise AiosError("COMPONENT_UNAVAILABLE",
                            "%s provider %s circuit is open" % (component, entry.name))

        outcome = {}
        done = threading.Event()

        def invoke():
            try:
                outcome["value"] = operation(*args, **kwargs)
            except BaseException as error:  # handed back to the caller's thread
                outcome["error"] = error
            finally:
                done.set()

        threading.Thread(target=invoke, name="aios-hal-call", daemon=True).start()
        if not done.wait(deadline / 1000.0):
            breaker.failure("PROVIDER_TIMEOUT", timeout=True)
            raise AiosError("PROVIDER_TIMEOUT",
                            "%s provider %s exceeded %d ms"
                            % (component, entry.name, deadline))
        error = outcome.get("error")
        if error is not None:
            if isinstance(error, AiosError) and error.code in _CALLER_CODES:
                breaker.caller_error()
                raise error
            code = getattr(error, "code", "PROVIDER_FAILED")
            breaker.failure(code, timeout=code == "PROVIDER_TIMEOUT")
            if isinstance(error, AiosError):
                raise error
            raise AiosError("PROVIDER_FAILED", "%s provider %s failed: %s"
                            % (component, entry.name, type(error).__name__)) from error
        breaker.success()
        return outcome.get("value")

    def _status(self, component, entry):
        if entry is None:
            return "unavailable"
        state = self._breaker(component).snapshot()["state"]
        return "ready" if state == "closed" else ("degraded" if state == HALF_OPEN else "open")

    def describe(self):
        """Capability and health view; the source of a later `hardware.capabilities`."""
        result = {}
        for component in COMPONENTS:
            entry = self._resolve(component)
            operations = sorted(name.split(".", 1)[1]
                                for name, spec in describe_operations(component).items()
                                if spec["component"] == component)
            result[component] = {
                "provider": None if entry is None else entry.name,
                "status": self._status(component, entry),
                "simulated": bool(entry and entry.simulated),
                "operations": operations,
                "health": self._breaker(component).snapshot(),
            }
        return {"protocol": 1, "profile": (self.config or {}).get("profile"),
                "os": (self.config or {}).get("os"), "components": result}

    def health(self):
        described = self.describe()
        return {"protocol": described["protocol"], "profile": described["profile"],
                "os": described["os"],
                "components": {name: {"provider": value["provider"],
                                      "status": value["status"],
                                      "simulated": value["simulated"],
                                      "health": value["health"]}
                               for name, value in described["components"].items()}}

    def capability_table(self):
        """The declared operations, so a qnx read-only profile can still be checked."""
        return {name: dict(spec) for name, spec in OPERATIONS.items()}

    def close(self):
        with self._lock:
            if self._closed:
                return
            self._closed = True
            self._selected.clear()
        entries = [entry for component in COMPONENTS
                   for entry in self.registry.providers(component)]
        seen = set()
        for entry in entries:
            provider = entry.provider
            if id(provider) in seen:
                continue
            seen.add(id(provider))
            close = getattr(provider, "close", None)
            if callable(close):
                try:
                    close()
                except Exception:
                    # Shutdown is best effort; a provider that cannot close must not
                    # keep the platform's other resources open.
                    pass


__all__ = ["HardwareManager"]

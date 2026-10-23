"""Model instances: the load/unload state machine and the residency budget.

"Model as a first-class resource" has three concrete meanings. The package (packages.py)
is the *identity* chain. The instance (here) is the *presence* chain: a model is either
unloaded (nothing resident), loading, loaded (resident, serving), or unloading. And the
budget is the *tenancy* chain: what is resident has to fit, and what does not fit gets
evicted by priority, not by luck.

The states are recorded in the store, not in memory, because presence outlives neither
restarts nor crashes - and a restart that reports a model `loaded` when its process
never came back is exactly the lie this module exists to prevent.
"""
import json
import time

from ..infra.database.store import encode
from ..infra.errors import AiosError, integer, require, text
from ..infra.trace import trace

STATES = ("unloaded", "loading", "loaded", "unloading")

# Eviction priority: the lowest number is evicted first. `foreground` cannot be evicted
# without an explicit force - the instance is serving a foreground application, and
# reclaiming it silently would answer a request with silence.
LEVELS = {"unloaded": 0, "idle": 1, "background": 2, "foreground": 3, "interactive": 3}

DEFAULT_RESIDENCY_BUDGET = 8589934592  # 8 GiB

# How many instances one platform may track. A ceiling is not a feature; it is the
# thing that keeps a broken loader from accumulating unbounded rows.
MAX_INSTANCES = 64


class ModelManager:
    def __init__(self, store, emit=None):
        self.store = store
        self.emit = emit or (lambda *args, **kwargs: None)
        # instances: model name -> {"state", "package", "level", "resident_bytes",
        #                           "backend", "error", "updated"}
        self.instances = self._restore()

    def _restore(self):
        row = self.store.db.execute("SELECT value FROM meta WHERE key='model.instances'").fetchone()
        if row is None:
            return {}
        try:
            data = json.loads(row[0])
        except ValueError:
            return {}
        # A restart cannot trust "loaded": the serving process may not have come back.
        # Everything that was not terminal is back to unloaded, with the error visible.
        return {name: {**state, "state": "unloaded", "error": state.get("error")}
                for name, state in data.items() if isinstance(state, dict)}

    def _persist(self):
        self.store.db.execute("INSERT OR REPLACE INTO meta VALUES('model.instances',?)",
                              (encode(self.instances),))

    def budget(self):
        row = self.store.db.execute("SELECT value FROM meta WHERE key='model.residency_budget_bytes'").fetchone()
        return int(row[0]) if row else DEFAULT_RESIDENCY_BUDGET

    def set_budget(self, value):
        integer(value, "residency_budget_bytes", 0, 2**43)
        self.store.db.execute("INSERT OR REPLACE INTO meta VALUES('model.residency_budget_bytes',?)", (str(value),))
        return {"residency_budget_bytes": value}

    def residency(self):
        resident = sum(state.get("resident_bytes", 0) for state in self.instances.values()
                       if state["state"] == "loaded")
        return {"resident_bytes": resident, "budget_bytes": self.budget()}

    def _transition(self, model, state, **extra):
        instance = dict(self.instances.get(model, {"resident_bytes": 0}), state=state,
                        updated=time.time(), **extra)
        self.instances[model] = instance
        self._persist()
        trace("model", "model.instance", model=model, state=state,
              resident_bytes=instance.get("resident_bytes", 0))
        return instance

    def load(self, model, backend, level="background"):
        """Register an instance as loaded (resident).

        The caller builds the backend object (packages.py provides the package;
        backends.py provides the engine); the manager records presence and enforces
        the budget. `loading`/`unloading` are recorded even though the inline path
        is instantaneous, because a real engine's load is not - and the state machine
        has to have the states before the engine that needs them arrives.
        """
        require(isinstance(model, str) and model, "INVALID_ARGUMENT", "model name required")
        require(level in LEVELS, "INVALID_ARGUMENT", "unknown residency level")
        require(len(self.instances) < MAX_INSTANCES, "QUOTA_EXCEEDED", "model instance limit reached")
        existing = self.instances.get(model, {})
        if existing.get("state") == "loaded":
            # Idempotent: the same model asked for twice is one resident instance.
            return self.status(model)
        resident = int(getattr(backend, "resident_bytes", 0))
        self._transition(model, "loading", package=None)
        try:
            self._enforce_budget(model, resident, level)
        except AiosError:
            self._transition(model, "unloaded", error="load evicted by residency budget")
            raise
        instance = self._transition(model, "loaded", resident_bytes=resident,
                                    backend=getattr(backend, "name", "unknown"), level=level)
        self.emit("model.loaded", {"model": model, "resident_bytes": resident})
        return self._view(model, instance)

    def unload(self, model, force=False):
        require(model in self.instances, "NOT_FOUND", "model instance not found")
        state = self.instances[model]
        if state["state"] == "unloaded":
            return self._view(model, state)
        if state["state"] == "loading":
            raise AiosError("INVALID_STATE", "model is loading; retry after it settles")
        if state["state"] == "loaded" and state.get("level") in ("interactive", "foreground") and not force:
            raise AiosError("INVALID_STATE", "foreground model requires force=true to unload")
        self._transition(model, "unloading")
        instance = self._transition(model, "unloaded", resident_bytes=0)
        self.emit("model.unloaded", {"model": model})
        return self._view(model, instance)

    def _enforce_budget(self, incoming, incoming_bytes, incoming_level):
        """Evict lower-priority instances until the incoming model fits.

        A model that cannot fit after every evictable instance is gone is refused -
        loading a model that would push out a serving foreground instance is not the
        caller's intent, and silently overrunning the budget would make the budget
        a decorative number.
        """
        budget = self.budget()
        current = sum(s.get("resident_bytes", 0) for s in self.instances.values()
                      if s["state"] == "loaded")
        if current + incoming_bytes <= budget:
            return
        candidates = sorted(
            (name for name, s in self.instances.items()
             if s["state"] == "loaded" and LEVELS.get(s.get("level"), 0) < LEVELS[incoming_level]),
            key=lambda name: (LEVELS.get(self.instances[name].get("level"), 0),
                              self.instances[name].get("resident_bytes", 0)))
        for name in candidates:
            if current + incoming_bytes <= budget:
                break
            freed = self.instances[name].get("resident_bytes", 0)
            self._transition(name, "unloading")
            self._transition(name, "unloaded", resident_bytes=0,
                             error="evicted by residency budget")
            current -= freed
            self.emit("model.evicted", {"model": name, "freed_bytes": freed,
                                        "reason": "residency budget"})
        require(current + incoming_bytes <= budget, "RESOURCE_BUSY",
                "residency budget exhausted; evict explicitly or raise the budget")

    def evict_to_budget(self):
        """One eviction pass, callable from the tick. Returns the count evicted."""
        budget = self.budget()
        current = sum(s.get("resident_bytes", 0) for s in self.instances.values()
                      if s["state"] == "loaded")
        if current <= budget:
            return 0
        candidates = sorted(
            (name for name, s in self.instances.items() if s["state"] == "loaded"),
            key=lambda name: (LEVELS.get(self.instances[name].get("level"), 0),
                              self.instances[name].get("resident_bytes", 0)))
        evicted = 0
        for name in candidates:
            if current <= budget:
                break
            # The tick pass never force-evicts: the budget being over is pressure, not
            # an emergency, and silently dropping a foreground instance's weights is a
            # worse failure than staying over budget until an operator decides.
            if self.instances[name].get("level") in ("interactive", "foreground"):
                continue
            freed = self.instances[name].get("resident_bytes", 0)
            self._transition(name, "unloading")
            self._transition(name, "unloaded", resident_bytes=0, error="evicted by residency budget")
            current -= freed
            evicted += 1
            self.emit("model.evicted", {"model": name, "freed_bytes": freed, "reason": "residency budget"})
        return evicted

    def status(self, model=None):
        if model is None:
            return {"instances": [self._view(name, state) for name, state in sorted(self.instances.items())],
                    "residency": self.residency()}
        require(model in self.instances, "NOT_FOUND", "model instance not found")
        return self._view(model, self.instances[model])

    def _view(self, model, state):
        return {"model": model, "state": state["state"], "level": state.get("level"),
                "resident_bytes": state.get("resident_bytes", 0),
                "backend": state.get("backend"), "error": state.get("error"),
                "updated": state["updated"]}

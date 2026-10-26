"""Bounded access to the hardware providers, and the capability projection.

This router owns the operations an application may call directly: GNSS, map, motion and
the one-shot capture pair that do not need a data plane. Vehicle signals stay in
`vehicle.py` (they have their own per-signal authority and safety gate), the camera/audio
gates stay in `sensing.py`, and the managed network proxy stays in `network.py`.

The provider never authorizes anything. Every call re-checks the caller's grants, every
provider answer is validated as a reading, and a simulated provider must say so in the
answer. A malformed or unmarked answer becomes `PROVIDER_FAILED`; it is not passed
through to an application as if it were device data.
"""
import math
import time

from ...infra.catalog import (METHOD_INDEX, VEHICLE_READ_GRANTS, VEHICLE_READ_METHODS,
                              VEHICLE_WRITE_GRANTS, VEHICLE_WRITE_METHODS)
from ...infra.errors import AiosError, integer, require, text
from ...infra.hardware import OPERATIONS, validate_reading
from ...infra.manifest import resource_grants
from ...infra.trace import trace
from ...infra.vehicle import WRITABLE_SIGNALS

_COORDINATES = {"latitude", "longitude", "lat", "lon"}


def _number(value, name, minimum, maximum):
    require(type(value) in (int, float) and math.isfinite(value) and
            minimum <= value <= maximum, "INVALID_ARGUMENT",
            "%s must be a number in [%s, %s]" % (name, minimum, maximum))
    return float(value)


def _coordinate(value, name):
    """Normalize a coordinate object, accepting the two common field spellings."""
    require(isinstance(value, dict) and set(value) <= _COORDINATES, "INVALID_ARGUMENT",
            "%s must be an object with latitude/longitude" % name)
    require(not ("latitude" in value and "lat" in value) and
            not ("longitude" in value and "lon" in value), "INVALID_ARGUMENT",
            "%s must not give both latitude and lat, or both longitude and lon" % name)
    latitude = value.get("latitude", value.get("lat"))
    longitude = value.get("longitude", value.get("lon"))
    return {"latitude": _number(latitude, name + ".latitude", -90, 90),
            "longitude": _number(longitude, name + ".longitude", -180, 180)}


def _limit(params):
    return integer(params.get("limit", 10), "limit", 1, 20)


class HardwareRouter:
    def __init__(self, core):
        self.core = core

    def __getattr__(self, name):
        # Core wires its subsystems in __init__ and this router is built with it, so a
        # copy taken now would be a snapshot of a half-built Core.
        return getattr(self.core, name)

    # ---- provider invocation ---------------------------------------------
    def call(self, component, operation, *args, timeout_ms=None):
        """Call one provider method, validate the answer, and trace the attempt."""
        provider = self.hal.provider(component)
        require(provider is not None, "COMPONENT_UNAVAILABLE",
                "%s unavailable: no provider is registered" % component)
        started = time.monotonic()
        try:
            value = self.hal.call(component, operation, *args, timeout_ms=timeout_ms)
        except AiosError as error:
            trace("hardware", "provider.call", component=component,
                  operation=operation, provider=getattr(provider, "name", "unknown"),
                  status="error", code=error.code)
            raise
        trace("hardware", "provider.call", component=component, operation=operation,
              provider=getattr(provider, "name", "unknown"), status="ok",
              simulated=bool(getattr(provider, "simulated", False)),
              latency_ms=round((time.monotonic() - started) * 1000, 3))
        return self.checked(component, provider, value)

    @staticmethod
    def checked(component, provider, value):
        """Validate a provider answer and enforce its simulation marker.

        A provider that returns an envelope the platform cannot interpret is a provider
        fault, not a caller error. The details stay in the trace; the application gets a
        code it can retry or report.
        """
        try:
            validate_reading(value)
        except AiosError as error:
            trace("hardware", "provider.invalid", component=component,
                  provider=getattr(provider, "name", "unknown"), code=error.code)
            raise AiosError("PROVIDER_FAILED",
                            "%s provider returned an invalid reading" % component) from error
        if value["component"] != component:
            trace("hardware", "provider.invalid", component=component,
                  provider=getattr(provider, "name", "unknown"), code="COMPONENT_MISMATCH")
            raise AiosError("PROVIDER_FAILED",
                            "%s provider returned a reading for another component" % component)
        simulated = bool(getattr(provider, "simulated", False))
        if value["simulated"] != simulated:
            # The one invariant an application must be able to trust: a fake device says
            # it is fake, and a real one cannot hide behind the simulator marker.
            trace("hardware", "provider.invalid", component=component,
                  provider=getattr(provider, "name", "unknown"), code="SIMULATION_MISMATCH")
            raise AiosError("PROVIDER_FAILED",
                            "%s provider reported an inconsistent simulation marker" % component)
        return value

    def authorize(self, app, method):
        """Check the static grants for one capability-table operation."""
        spec = OPERATIONS[method]
        for permission in spec["permission"]:
            self.core._permit(app, permission)
        return spec

    def lease(self, app, params, resource):
        """Resolve a live lease owned by the caller."""
        lease = self.broker.get(app, text(params.get("lease_id"), "lease_id", 128), resource)
        self.router["vehicle"].admit(resource, lease.profile)
        return lease

    # ---- discovery --------------------------------------------------------
    def _visible(self, app, method, spec):
        if method not in METHOD_INDEX:
            # Declared for a later phase, but no route exists yet: advertising it would
            # send an application after a method that can only fail.
            return False
        required = spec["permission"]
        if required:
            if not set(required) <= set(app["grants"]):
                return False
        elif method in VEHICLE_READ_METHODS:
            if not (set(app["grants"]) & VEHICLE_READ_GRANTS):
                return False
        elif method in VEHICLE_WRITE_METHODS:
            if not (set(app["grants"]) & VEHICLE_WRITE_GRANTS):
                return False
        if spec["lease"] is not None and \
                not (resource_grants(spec["lease"]) & set(app["grants"])):
            return False
        return True

    def capabilities(self, app):
        """The operations this installation may actually call.

        Only routes that exist are listed. Provider status and the simulation marker are
        included so a caller can tell "the code exists" from "a device is attached"; the
        per-provider fault counters in `hardware.health` stay operator-only.
        """
        described = self.hal.describe()
        signals = sorted(signal for signal, permission in
                         self.core.vehicle.SIGNAL_PERMISSIONS.items()
                         if permission in app["grants"])
        writable = sorted(signal for signal, spec in WRITABLE_SIGNALS.items()
                          if spec["permission"] in app["grants"])
        components = {}
        for component, state in described["components"].items():
            operations = []
            for method, spec in sorted(OPERATIONS.items()):
                if spec["component"] != component or not self._visible(app, method, spec):
                    continue
                item = {"method": method, "side_effect": spec["side_effect"],
                        "bounded": spec["bounded"], "stream": spec["stream"],
                        "lease": spec["lease"], "timeout_ms": spec["timeout_ms"]}
                if method in VEHICLE_READ_METHODS:
                    item["signals"] = signals
                elif method in VEHICLE_WRITE_METHODS:
                    item["signals"] = writable
                operations.append(item)
            components[component] = {"provider": state["provider"],
                                     "status": state["status"],
                                     "simulated": state["simulated"],
                                     "operations": operations}
        return {"protocol": described["protocol"], "profile": described["profile"],
                "os": described["os"], "components": components}

    def health(self):
        """Operator-only diagnostics. Core calls this only after admin authentication."""
        return self.hal.health()

    # ---- bounded component operations ------------------------------------
    def handle(self, app, method, params):
        if method == "hardware.capabilities":
            return self.capabilities(app)
        if method == "gnss.get":
            self.authorize(app, method)
            return self.call("gnss", "get_fix",
                             timeout_ms=OPERATIONS[method]["timeout_ms"])
        if method == "map.route":
            self.authorize(app, method)
            return self.call("map", "route", _route_options(params),
                             timeout_ms=OPERATIONS[method]["timeout_ms"])
        if method == "map.search":
            self.authorize(app, method)
            options = {"query": text(params.get("query"), "query", 256),
                       "limit": _limit(params)}
            if "near" in params:
                options["near"] = _coordinate(params["near"], "near")
            return self.call("map", "search", options,
                             timeout_ms=OPERATIONS[method]["timeout_ms"])
        if method == "map.geocode":
            self.authorize(app, method)
            return self.call("map", "geocode",
                             {"address": text(params.get("address"), "address", 512),
                              "limit": _limit(params)},
                             timeout_ms=OPERATIONS[method]["timeout_ms"])
        if method == "map.reverse_geocode":
            self.authorize(app, method)
            return self.call("map", "reverse_geocode",
                             {"latitude": _number(params.get("latitude"),
                                                  "latitude", -90, 90),
                              "longitude": _number(params.get("longitude"),
                                                   "longitude", -180, 180)},
                             timeout_ms=OPERATIONS[method]["timeout_ms"])
        if method == "motion.snapshot":
            self.authorize(app, method)
            options = {
                "window_ms": integer(params.get("window_ms", 1000),
                                     "window_ms", 0, 60000),
                "max_samples": integer(params.get("max_samples", 16),
                                       "max_samples", 1, 100),
            }
            if "events" in params:
                events = params["events"]
                require(isinstance(events, list) and len(events) <= 32 and
                        all(isinstance(event, str) and 0 < len(event) <= 64
                            for event in events), "INVALID_ARGUMENT",
                        "events must be at most 32 short strings")
                options["events"] = list(events)
            return self.call("motion", "snapshot", options,
                             timeout_ms=OPERATIONS[method]["timeout_ms"])
        if method in ("gnss.subscribe", "gnss.unsubscribe", "motion.subscribe",
                      "motion.unsubscribe", "network.link.subscribe",
                      "network.link.unsubscribe"):
            return self.streams.handle(app, method, params)
        if method == "stream.stats":
            return self.streams.stats(app, params)
        raise AiosError("METHOD_NOT_FOUND", "unknown hardware method")


def _route_options(params):
    options = {"destination": _coordinate(params.get("destination"), "destination")}
    if "origin" in params:
        options["origin"] = _coordinate(params["origin"], "origin")
    if "waypoints" in params:
        waypoints = params["waypoints"]
        require(isinstance(waypoints, list) and len(waypoints) <= 8, "INVALID_ARGUMENT",
                "waypoints must be at most 8 coordinates")
        options["waypoints"] = [_coordinate(item, "waypoint") for item in waypoints]
    if "mode" in params:
        mode = text(params["mode"], "mode", 16)
        require(mode in ("driving", "walking", "cycling"), "INVALID_ARGUMENT",
                "mode must be driving, walking or cycling")
        options["mode"] = mode
    return options


__all__ = ["HardwareRouter"]

"""The component/operation table that later stages project into RPC, tools and SDKs.

One declaration per operation answers the questions every surface needs: who may call it,
whether it changes the world, whether it is bounded, and whether an Agent or Workflow may
see it. Keeping those answers here is what prevents the catalog, the builtin tool table and
the four SDKs from each growing their own copy.
"""
from .types import COMPONENTS

_ALLOWED = {"component", "permission", "side_effect", "bounded", "agent", "workflow",
            "stream", "lease", "timeout_ms"}


def _op(component, permission=(), side_effect="read", bounded=True, agent=True,
        workflow=True, stream=False, lease=None, timeout_ms=5000):
    return {"component": component, "permission": tuple(permission),
            "side_effect": side_effect, "bounded": bounded, "agent": agent,
            "workflow": workflow, "stream": stream, "lease": lease,
            "timeout_ms": timeout_ms}


# Vehicle read/write/subscribe permissions are resolved per signal by the router, so their
# static permission tuple is empty; the vehicle table remains the authority (`vehicle.py`).
OPERATIONS = {
    # vehicle
    "vehicle.read": _op("vehicle", side_effect="read"),
    "vehicle.write": _op("vehicle", side_effect="write", timeout_ms=10000),
    "vehicle.subscribe": _op("vehicle", bounded=False, agent=False, workflow=False,
                             stream=True),
    "vehicle.unsubscribe": _op("vehicle", bounded=False, agent=False, workflow=False,
                               stream=True),
    "vehicle.climate.submit": _op("vehicle", ("vehicle.climate.write",), "write",
                                  timeout_ms=10000),
    "vehicle.vss_map": _op("vehicle", ("vehicle.state.read", "vehicle.energy.read")),

    # camera
    "camera.capture": _op("camera", ("camera.frame.read",), lease="camera.frame",
                          timeout_ms=10000),
    "camera.analyze": _op("camera", ("camera.semantic.read",), lease="camera.semantic",
                          timeout_ms=15000),
    "camera.stream.start": _op("camera", ("camera.frame.read",), bounded=False,
                               agent=False, workflow=False, stream=True,
                               lease="camera.frame"),
    # Stopping must keep working after the lease ended: that is exactly when a
    # caller needs to release the provider handle. The lease is bound at start.
    "camera.stream.stop": _op("camera", ("camera.frame.read",), bounded=False,
                              agent=False, workflow=False, stream=True),

    # audio
    "audio.recognize": _op("audio", ("audio.speech.input",), lease="audio.input",
                           timeout_ms=15000),
    "audio.speak": _op("audio", ("audio.speech.output",), "write", lease="audio.output",
                       timeout_ms=10000),
    "audio.capture": _op("audio", ("audio.record",), lease="audio.input",
                         timeout_ms=10000),
    # P3 exposes only the bounded capture/playback pair. Player and recorder handles, and
    # raw camera/audio streams, arrive with the P4 data plane and stay app-only.
    # A media blob is read from the caller's own media store, so playback names both the
    # speaker grant and the grant that makes the source readable.
    "audio.play_media": _op("audio", ("audio.play", "media.read"), "write",
                            lease="audio.output", timeout_ms=10000),
    # The output lease is bound when the player opens. Controls act on that bound
    # player, and close must still be able to release a player whose lease expired.
    "audio.player.open": _op("audio", ("audio.play",), "write", bounded=False,
                             agent=False, workflow=False, lease="audio.output"),
    "audio.player.play": _op("audio", ("audio.play",), "write", bounded=False,
                             agent=False, workflow=False),
    "audio.player.pause": _op("audio", ("audio.play",), "write", bounded=False,
                              agent=False, workflow=False),
    "audio.player.stop": _op("audio", ("audio.play",), "write", bounded=False,
                             agent=False, workflow=False),
    "audio.player.seek": _op("audio", ("audio.play",), "write", bounded=False,
                             agent=False, workflow=False),
    "audio.player.volume": _op("audio", ("audio.play",), "write", bounded=False,
                               agent=False, workflow=False),
    "audio.player.close": _op("audio", ("audio.play",), "write", bounded=False,
                              agent=False, workflow=False),
    "audio.recorder.start": _op("audio", ("audio.record",), "write", bounded=False,
                                agent=False, workflow=False, stream=True,
                                lease="audio.input"),
    "audio.recorder.stop": _op("audio", ("audio.record",), "write", bounded=False,
                               agent=False, workflow=False, stream=True),

    # gnss
    "gnss.get": _op("gnss", ("gnss.read",)),
    "gnss.subscribe": _op("gnss", ("gnss.read",), bounded=False, agent=False,
                          workflow=False, stream=True),
    "gnss.unsubscribe": _op("gnss", ("gnss.read",), bounded=False, agent=False,
                            workflow=False, stream=True),

    # map
    "map.route": _op("map", ("map.route",), timeout_ms=15000),
    "map.search": _op("map", ("map.read",), timeout_ms=10000),
    "map.geocode": _op("map", ("map.read",), timeout_ms=10000),
    "map.reverse_geocode": _op("map", ("map.read",), timeout_ms=10000),

    # motion
    "motion.snapshot": _op("motion", ("motion.read",), timeout_ms=5000),
    "motion.subscribe": _op("motion", ("motion.read",), bounded=False, agent=False,
                            workflow=False, stream=True),
    "motion.unsubscribe": _op("motion", ("motion.read",), bounded=False, agent=False,
                              workflow=False, stream=True),

    # network
    "network.status": _op("network", ("network.request",)),
    "network.request": _op("network", ("network.request",), timeout_ms=30000),
    "network.link": _op("network", ("network.link.read",)),
    "network.link.subscribe": _op("network", ("network.link.read",), bounded=False,
                                  agent=False, workflow=False, stream=True),
    "network.link.unsubscribe": _op("network", ("network.link.read",), bounded=False,
                                    agent=False, workflow=False, stream=True),
}

__all__ = ["COMPONENTS", "OPERATIONS", "describe", "validate_operations"]


def validate_operations(operations=None):
    """Reject a capability table that cannot be projected consistently everywhere."""
    from ..errors import require
    from ..manifest import RESOURCES, permission_name

    operations = OPERATIONS if operations is None else operations
    for method, spec in operations.items():
        require(isinstance(spec, dict) and set(spec) == _ALLOWED, "INVALID_SCHEMA",
                "invalid capability fields for " + method)
        require(method.split(".")[0] == spec["component"], "INVALID_SCHEMA",
                "capability component does not match its method: " + method)
        require(spec["component"] in COMPONENTS, "INVALID_SCHEMA",
                "unknown capability component: " + method)
        require(isinstance(spec["permission"], tuple) and
                all(permission_name(p) for p in spec["permission"]), "INVALID_SCHEMA",
                "invalid capability permission: " + method)
        require(spec["side_effect"] in ("read", "write", "none"), "INVALID_SCHEMA",
                "invalid capability side effect: " + method)
        for name in ("bounded", "agent", "workflow", "stream"):
            require(type(spec[name]) is bool, "INVALID_SCHEMA",
                    "capability %s must be boolean: %s" % (name, method))
        require(type(spec["timeout_ms"]) is int and 100 <= spec["timeout_ms"] <= 60000,
                "INVALID_SCHEMA", "invalid capability timeout: " + method)
        if spec["lease"] is not None:
            require(spec["lease"] in RESOURCES, "INVALID_SCHEMA",
                    "capability names an unknown lease: " + method)
        # A stream is for an application's long-lived consumer. A bounded Agent tool or
        # Workflow node must never become a hidden stream that pins a run open.
        require(not (spec["agent"] or spec["workflow"]) or
                (spec["bounded"] and not spec["stream"]), "INVALID_SCHEMA",
                "streaming capability exposed to Agent/Workflow: " + method)
    return operations


def describe(component=None):
    """The capability table, optionally narrowed to one component."""
    validate_operations()
    return {method: dict(spec) for method, spec in OPERATIONS.items()
            if component is None or spec["component"] == component}

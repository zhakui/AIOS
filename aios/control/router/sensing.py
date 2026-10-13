"""Microphone and camera. The readings are simulated; the gate around them is not.

Reached from `Core._app_call`, which decides only which router owns a method. The body is
what it always was; what changed is that it is no longer sitting in the middle of the
control plane's method table.
"""

from ...infra.errors import text


class SensingRouter:
    """Microphone and camera. The readings are simulated; the gate around them is not."""

    def __init__(self, core):
        self.core = core

    def __getattr__(self, name):
        # Forward on lookup: Core wires its subsystems in __init__ and these routers are
        # built with it, so a copy taken now would be a snapshot of a half-built Core.
        return getattr(self.core, name)

    def handle(self, app, method, params):
        resource, permission = {
            "audio.recognize": ("audio.input", "audio.speech.input"),
            "audio.speak": ("audio.output", "audio.speech.output"),
            "camera.analyze": ("camera.semantic", "camera.semantic.read"),
        }[method]
        self._permit(app, permission)
        lease = self.broker.get(app, params.get("lease_id"), resource)
        self.router["vehicle"].admit(resource, lease.profile)
        if method == "audio.recognize":
            return {"text": self.transcript, "seat": "driver", "simulated": True}
        if method == "audio.speak":
            utterance = text(params.get("text"), "text", 4096)
            return {"state": "simulated", "text": utterance, "audio_emitted": False}
        return {"occupancy": dict(self.occupancy), "simulated": True}

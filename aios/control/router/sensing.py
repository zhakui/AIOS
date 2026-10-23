"""Microphone and camera: the gate, not the reading.

What an application must hold to use the microphone or the camera, and which resource lease
must be admitted against live vehicle state before it is used, are decisions this router
owns. What the device actually heard or saw is not a decision at all - it comes from the
injected audio engine when one is present, and otherwise from the simulated media device
in `aios/simulator/media.py`, which says so on every answer.

Reached from `Core._app_call`, which decides only which router owns a method.
"""
from ...infra.errors import AiosError, text

# Which resource each method draws on, and the grant it needs to draw on it.
METHODS = {
    "audio.recognize": ("audio.input", "audio.speech.input"),
    "audio.speak": ("audio.output", "audio.speech.output"),
    "camera.analyze": ("camera.semantic", "camera.semantic.read"),
}


class SensingRouter:
    """Microphone and camera. The readings are simulated; the gate around them is not."""

    def __init__(self, core):
        self.core = core

    def __getattr__(self, name):
        # Forward on lookup: Core wires its subsystems in __init__ and these routers are
        # built with it, so a copy taken now would be a snapshot of a half-built Core.
        return getattr(self.core, name)

    def handle(self, app, method, params):
        resource, permission = METHODS[method]
        self._permit(app, permission)
        lease = self.broker.get(app, params.get("lease_id"), resource)
        self.router["vehicle"].admit(resource, lease.profile)
        device = self.media_device
        if method == "audio.recognize":
            engine = self.audio_device
            if engine is not None:
                # An injected engine answers with what it heard; the reading carries
                # no `simulated` marker because nothing here is one.
                try:
                    heard = engine.transcribe(params.get("content_base64") or b"", params.get("mime") or "audio/wav")
                except AiosError:
                    raise
                except Exception as error:
                    raise AiosError("AUDIO_BACKEND_FAILED",
                                    "audio engine %s failed: %s" % (engine.name, type(error).__name__)) from error
                return {"text": text(heard.get("text", ""), "transcript", 65536), "engine": engine.name,
                        "quality": "valid"}
            return device.recognize()
        if method == "audio.speak":
            utterance = text(params.get("text"), "text", 4096)
            engine = self.audio_device
            if engine is not None:
                try:
                    spoken = engine.synthesize(utterance)
                except AiosError:
                    raise
                except Exception as error:
                    raise AiosError("AUDIO_BACKEND_FAILED",
                                    "audio engine %s failed: %s" % (engine.name, type(error).__name__)) from error
                return {"state": "synthesized", "engine": engine.name,
                        "bytes": len(spoken.get("content_bytes", b"")), "audio_emitted": True}
            return device.speak(utterance)
        return device.analyze()

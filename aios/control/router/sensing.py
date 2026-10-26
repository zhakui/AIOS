"""Microphone and camera: the gate, not the reading.

What an application must hold to use the microphone or the camera, and which resource lease
must be admitted against live vehicle state before it is used, are decisions this router
owns. What the device actually heard or saw is not a decision at all - it comes from the
perception seam: a registered vendor adapter when one is present, otherwise the injected
media device, which says so on every answer.

The adapter choice lives in `infra.perception`; this router keeps the permission/lease
mapping so adding a modality means registering an adapter and adding one entry here, not
editing every service that happens to touch a camera.
"""
import base64

from ...infra.errors import AiosError, integer, require, text
from ...infra.hardware import OPERATIONS, validate_media_ref

# Which resource each method draws on, and the grant it needs to draw on it.
METHODS = {
    "audio.recognize": ("audio.input", "audio.speech.input"),
    "audio.speak": ("audio.output", "audio.speech.output"),
    "camera.analyze": ("camera.semantic", "camera.semantic.read"),
}
# Bounded hardware operations added in P3. Each needs a live lease; the permission comes
# from the capability table, and the vehicle policy runs before the provider is reached.
LEASE_METHODS = {
    "camera.capture": "camera.frame",
    "audio.capture": "audio.input",
    "audio.play_media": "audio.output",
}
MAX_INLINE_AUDIO = 5592408  # the same base64 ceiling media.put publishes


class SensingRouter:
    """Microphone and camera. The readings are simulated; the gate around them is not."""

    def __init__(self, core):
        self.core = core

    def __getattr__(self, name):
        # Forward on lookup: Core wires its subsystems in __init__ and these routers are
        # built with it, so a copy taken now would be a snapshot of a half-built Core.
        return getattr(self.core, name)

    def _engine(self, modality):
        """A real adapter for this modality, or None when only the fallback answers."""
        perception = getattr(self.core, "perception", None)
        if perception is not None:
            return perception.engine(modality)
        # A router constructed without the seam (isolated tests) still honours the engine
        # that was injected into Core before the seam existed.
        if modality.startswith("audio."):
            return getattr(self.core, "audio_device", None)
        return None

    def _device(self):
        """The injected fallback device, used when no real adapter is registered."""
        perception = getattr(self.core, "perception", None)
        if perception is not None:
            return perception.fallback("vision")
        device = getattr(self.core, "media_device", None)
        require(device is not None, "NOT_SUPPORTED", "no media device is configured")
        return device

    def handle(self, app, method, params):
        if method.startswith(("camera.stream.", "audio.recorder.", "audio.player.")):
            return self.streams.handle(app, method, params)
        if method in LEASE_METHODS:
            return self._bounded(app, method, params)
        resource, permission = METHODS[method]
        self._permit(app, permission)
        lease = self.broker.get(app, params.get("lease_id"), resource)
        self.router["vehicle"].admit(resource, lease.profile)
        if method == "audio.recognize":
            if self.hal.provider("audio") is not None:
                content, mime = self._recognize_input(app, params)
                return self.router["hardware"].call(
                    "audio", "transcribe", content, mime,
                    timeout_ms=OPERATIONS[method]["timeout_ms"])
            engine = self._engine("audio.input")
            if engine is not None:
                # An injected engine answers with what it heard; the reading carries
                # no `simulated` marker because nothing here is one.
                try:
                    heard = engine.transcribe(params.get("content_base64") or b"",
                                              params.get("mime") or "audio/wav")
                except AiosError:
                    raise
                except Exception as error:
                    raise AiosError("AUDIO_BACKEND_FAILED",
                                    "audio engine %s failed: %s"
                                    % (getattr(engine, "name", "unknown"), type(error).__name__)) from error
                return {"text": text(heard.get("text", ""), "transcript", 65536),
                        "engine": getattr(engine, "name", "unknown"), "quality": "valid"}
            return self._device().recognize()
        if method == "audio.speak":
            utterance = text(params.get("text"), "text", 4096)
            if self.hal.provider("audio") is not None:
                return self.router["hardware"].call(
                    "audio", "synthesize", utterance,
                    timeout_ms=OPERATIONS[method]["timeout_ms"])
            engine = self._engine("audio.output")
            if engine is not None:
                try:
                    spoken = engine.synthesize(utterance)
                except AiosError:
                    raise
                except Exception as error:
                    raise AiosError("AUDIO_BACKEND_FAILED",
                                    "audio engine %s failed: %s"
                                    % (getattr(engine, "name", "unknown"), type(error).__name__)) from error
                return {"state": "synthesized", "engine": getattr(engine, "name", "unknown"),
                        "bytes": len(spoken.get("content_bytes", b"")), "audio_emitted": True}
            return self._device().speak(utterance)
        if self.hal.provider("camera") is not None:
            options = {}
            if "blob_id" in params:
                options["blob_id"] = text(params["blob_id"], "blob_id", 128)
            return self.router["hardware"].call(
                "camera", "analyze", options,
                timeout_ms=OPERATIONS[method]["timeout_ms"])
        require("blob_id" not in params, "NOT_SUPPORTED",
                "analysis by blob id requires a hardware provider")
        vision = self._engine("vision")
        if vision is not None:
            return vision.analyze()
        return self._device().analyze()

    def _bounded(self, app, method, params):
        """Camera/audio one-shot operations added in P3, still behind the old gate."""
        self.router["hardware"].authorize(app, method)
        resource = LEASE_METHODS[method]
        lease = self.broker.get(app, params.get("lease_id"), resource)
        self.router["vehicle"].admit(resource, lease.profile)
        if method in ("camera.capture", "audio.capture"):
            # The microphone and camera are foreground capabilities in this phase.
            # A background installation may keep a lease it already holds, but it cannot
            # start a new capture; the existing semantic/speech methods keep their old
            # policy so the P3 change does not silently widen or narrow them.
            require(app["state"] == "foreground", "INVALID_STATE",
                    "%s requires a foreground application"
                    % ("camera capture" if method == "camera.capture" else "audio capture"))
        if method == "camera.capture":
            options = {"format": self._format(params, ("jpeg", "png", "nv12"))}
            for dimension in ("width", "height"):
                if dimension in params:
                    options[dimension] = integer(params[dimension], dimension, 1, 8192)
            result = self.router["hardware"].call(
                "camera", "capture", options,
                timeout_ms=OPERATIONS[method]["timeout_ms"])
            self._media(result, "camera")
            self.store.event("hardware.camera.capture",
                             {"simulated": result["simulated"],
                              "bytes": result["data"]["media"]["bytes"]},
                             app["id"], app["user_id"])
            return result
        if method == "audio.capture":
            options = {"format": self._format(params, ("pcm16", "opus")),
                       "duration_ms": integer(params.get("duration_ms", 1000),
                                              "duration_ms", 1, 10000)}
            result = self.router["hardware"].call(
                "audio", "capture", options,
                timeout_ms=OPERATIONS[method]["timeout_ms"])
            self._media(result, "audio")
            self.store.event("hardware.audio.capture",
                             {"simulated": result["simulated"],
                              "bytes": result["data"]["media"]["bytes"]},
                             app["id"], app["user_id"])
            return result
        # Playback names an owned media blob; the provider never receives a URL or a
        # filesystem path, and the media store's own ownership check runs first.
        media = self.media.get(app, {"media_id": text(params.get("media_id"),
                                                       "media_id", 128)})
        return self.router["hardware"].call(
            "audio", "play_media",
            {"media_id": media["media_id"], "mime": media["mime"],
             "bytes": media["bytes"]},
            timeout_ms=OPERATIONS[method]["timeout_ms"])

    @staticmethod
    def _format(params, allowed):
        value = params.get("format", allowed[0])
        require(value in allowed, "INVALID_ARGUMENT",
                "format must be one of " + ", ".join(allowed))
        return value

    @staticmethod
    def _media(result, component):
        reference = (result.get("data") or {}).get("media")
        try:
            require(isinstance(reference, dict), "INVALID_ARGUMENT", "missing media")
            validate_media_ref(reference)
        except AiosError as error:
            raise AiosError("PROVIDER_FAILED",
                            "%s provider returned an invalid media reference"
                            % component) from error

    def _recognize_input(self, app, params):
        """The bytes a hardware ASR provider should receive, from a blob or inline base64."""
        if "media_id" in params:
            mime, encoded = self.media.resolve(app, params["media_id"])
            require(len(encoded) <= MAX_INLINE_AUDIO, "QUOTA_EXCEEDED",
                    "audio input exceeds the inline budget")
            try:
                return base64.b64decode(encoded, validate=True), mime
            except Exception as error:
                raise AiosError("PROVIDER_FAILED",
                                "stored audio is not valid base64") from error
        raw = params.get("content_base64", "")
        require(isinstance(raw, str) and len(raw) <= MAX_INLINE_AUDIO, "INVALID_ARGUMENT",
                "content_base64 must be a bounded string")
        try:
            content = base64.b64decode(raw, validate=True) if raw else b""
        except Exception as error:
            raise AiosError("INVALID_ARGUMENT", "content_base64 is not valid base64") from error
        return content, text(params.get("mime") or "audio/wav", "mime", 64)

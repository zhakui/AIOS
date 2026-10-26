"""Perception adapters: one seam for audio, vision and future input modalities.

The control plane owns the *gate* - permissions, leases, untrusted data - and this module
owns only *which implementation answers* a modality. A real engine is injected when an OEM
integration supplies one; otherwise the simulator is the fallback and says so.

Keeping the registry here, rather than in a new top-level layer, preserves the import
direction: infra knows protocols, control decides who may call them, and no domain package
needs to grow a second copy of the adapter-selection logic when a modality is added.
"""
from typing import Protocol

from .errors import require

# A modality is the unit a caller asks for. Audio input and output are separate because a
# platform may have ASR without TTS, or the reverse.
MODALITIES = ("audio.input", "audio.output", "vision")

# What each modality calls on its adapter. The injected audio engine answers either audio
# modality when no narrower adapter is registered; the media device answers everything else.
_REQUIRED = {"audio.input": "transcribe", "audio.output": "synthesize", "vision": "analyze"}
_AUDIO = ("audio.input", "audio.output")

__all__ = ["MODALITIES", "AudioAdapter", "MediaDevice", "Perception", "VisionAdapter"]


class AudioAdapter(Protocol):
    """A real audio engine: speech to text and text to speech."""

    name: str

    def transcribe(self, content: bytes, mime: str): ...
    def synthesize(self, text: str): ...


class VisionAdapter(Protocol):
    """A real camera/vision engine. The gate supplies the lease; the adapter reads."""

    name: str

    def analyze(self): ...


class MediaDevice(Protocol):
    """The fallback device. The simulator implements this; a real device may too."""

    name: str

    def recognize(self): ...
    def speak(self, text: str): ...
    def analyze(self): ...


class Perception:
    """Resolve a modality to a registered adapter, or to the injected fallback.

    Registration is deliberately narrow: an adapter must implement the method its
    modality names, so a misconfigured vendor library fails at wiring time rather than
    halfway through an in-car request.
    """

    def __init__(self, audio=None, media=None):
        require(audio is None or (callable(getattr(audio, "transcribe", None)) and
                                  callable(getattr(audio, "synthesize", None))),
                "INVALID_ARGUMENT", "audio adapter must implement transcribe and synthesize")
        require(media is None or callable(getattr(media, "analyze", None)),
                "INVALID_ARGUMENT", "media device must implement analyze")
        self._defaults = {"audio": audio, "media": media}
        self._adapters = {}

    def register(self, modality, adapter):
        """Install an adapter for one modality and return it."""
        require(modality in MODALITIES, "NOT_SUPPORTED",
                "unknown perception modality: " + str(modality))
        require(callable(getattr(adapter, _REQUIRED[modality], None)), "INVALID_ARGUMENT",
                "adapter for %s must implement %s" % (modality, _REQUIRED[modality]))
        self._adapters[modality] = adapter
        return adapter

    def engine(self, modality):
        """The real adapter for a modality, or None when only the fallback exists."""
        require(modality in MODALITIES, "NOT_SUPPORTED",
                "unknown perception modality: " + str(modality))
        adapter = self._adapters.get(modality)
        if adapter is not None:
            return adapter
        return self._defaults.get("audio") if modality in _AUDIO else None

    def fallback(self, modality):
        """The injected device that answers when no real adapter is present."""
        require(modality in MODALITIES, "NOT_SUPPORTED",
                "unknown perception modality: " + str(modality))
        adapter = self._defaults.get("media")
        require(adapter is not None, "NOT_SUPPORTED",
                "no fallback device for " + modality)
        return adapter

    def describe(self):
        """What would answer each modality, for diagnostics and `system.support`."""
        result = {}
        for modality in MODALITIES:
            adapter = self.engine(modality) or self._defaults.get("media")
            result[modality] = getattr(adapter, "name", None) if adapter is not None else None
        return result

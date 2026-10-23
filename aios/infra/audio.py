"""The audio-device protocol: what the platform requires of anything it will listen to.

Same shape as `vehicle.py`: a protocol and a permission table, no behaviour and no
state. The gate (`control/router/sensing.py`) reads the protocol; the reading comes
from whatever implementation was injected - the simulator by default, a real engine
(sherpa-onnx, a vendor ASR SDK) when an OEM integration supplies one.
"""
from typing import Protocol

__all__ = ["AudioAdapter"]


class AudioAdapter(Protocol):
    """What the control plane requires of an audio engine.

    `transcribe` receives the raw audio bytes plus their declared mime type and
    returns the transcript. `synthesize` receives plain text and returns audio
    bytes. Either returning a result is the whole contract - quality markers,
    confidence and timing are the adapter's own vocabulary, and the platform
    reports what it was given rather than inventing a shape for it.
    """
    name: str

    def transcribe(self, content: bytes, mime: str): ...
    def synthesize(self, text: str): ...

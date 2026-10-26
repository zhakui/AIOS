"""Normalized readings, media references and their bounds.

Every provider answers with the same envelope, so an application, an agent tool and a
workflow node read the same shape whether the source is a simulator, a Linux HAL or a QNX
gateway. Large payloads are not in the envelope: they are referenced by a media blob id,
which keeps readings inside a checkpoint and a model context.
"""
import json
import math

from ..errors import require, text

COMPONENTS = ("vehicle", "camera", "audio", "gnss", "map", "motion", "network")
QUALITIES = ("valid", "degraded", "stale", "simulated", "unavailable")

_READING_FIELDS = {"component", "provider", "timestamp_ms", "monotonic_ms", "sequence",
                   "quality", "simulated", "source", "data"}
_MEDIA_FIELDS = {"blob_id", "mime", "bytes", "width", "height", "duration_ms", "sha256"}
MAX_DATA_BYTES = 262144
MAX_MEDIA_BYTES = 1 << 30
MAX_DATA_DEPTH = 32


def _json_value(value, depth=0):
    """Keep a reading representable by every SDK, not merely by Python's encoder."""
    require(depth <= MAX_DATA_DEPTH, "INVALID_ARGUMENT",
            "reading data is nested too deeply")
    if value is None or isinstance(value, (str, bool)):
        return
    if isinstance(value, int):
        return
    if isinstance(value, float):
        require(math.isfinite(value), "INVALID_ARGUMENT",
                "reading data contains a non-finite number")
        return
    if isinstance(value, list) or isinstance(value, tuple):
        for item in value:
            _json_value(item, depth + 1)
        return
    if isinstance(value, dict):
        for key, item in value.items():
            require(isinstance(key, str), "INVALID_ARGUMENT",
                    "reading data keys must be strings")
            _json_value(item, depth + 1)
        return
    require(False, "INVALID_ARGUMENT",
            "reading data must contain only JSON values")


def validate_reading(value):
    """Reject an envelope no consumer can interpret, without guessing missing fields."""
    require(isinstance(value, dict) and set(value) <= _READING_FIELDS,
            "INVALID_ARGUMENT", "invalid hardware reading fields")
    require(value.get("component") in COMPONENTS, "INVALID_ARGUMENT",
            "unknown hardware component")
    text(value.get("provider"), "provider", 128)
    timestamp = value.get("timestamp_ms")
    require(type(timestamp) is int and 0 <= timestamp <= 10 ** 15,
            "INVALID_ARGUMENT", "timestamp_ms must be an integer")
    require(value.get("quality") in QUALITIES, "INVALID_ARGUMENT",
            "invalid reading quality")
    require(type(value.get("simulated")) is bool, "INVALID_ARGUMENT",
            "simulated must be a boolean")
    if "monotonic_ms" in value:
        require(type(value["monotonic_ms"]) is int and value["monotonic_ms"] >= 0,
                "INVALID_ARGUMENT", "monotonic_ms must be a non-negative integer")
    if "sequence" in value:
        require(type(value["sequence"]) is int and value["sequence"] >= 0,
                "INVALID_ARGUMENT", "sequence must be a non-negative integer")
    if "source" in value:
        text(value["source"], "source", 128)
    require(isinstance(value.get("data"), dict), "INVALID_ARGUMENT",
            "reading data must be an object")
    _json_value(value["data"])
    try:
        encoded = json.dumps(value["data"], ensure_ascii=False,
                             allow_nan=False).encode("utf-8")
    except (TypeError, ValueError, UnicodeEncodeError):
        # A lone surrogate encodes as a Python string but not as UTF-8, and every
        # non-Python SDK needs UTF-8 JSON.
        require(False, "INVALID_ARGUMENT", "reading data is not valid UTF-8 JSON")
    require(len(encoded) <= MAX_DATA_BYTES, "QUOTA_EXCEEDED",
            "reading data exceeds the inline budget; use a media reference")
    return value


def reading(component, provider, data, timestamp_ms, *, quality="valid", simulated=False,
            monotonic_ms=None, sequence=None, source=None):
    """Build a normalized reading. `validate_reading` is the authority on its shape."""
    value = {"component": component, "provider": provider, "timestamp_ms": timestamp_ms,
             "quality": quality, "simulated": simulated, "data": data}
    if monotonic_ms is not None:
        value["monotonic_ms"] = monotonic_ms
    if sequence is not None:
        value["sequence"] = sequence
    if source is not None:
        value["source"] = source
    return validate_reading(value)


def validate_media_ref(value):
    """A media reference is a pointer with enough metadata to consume it, no content."""
    require(isinstance(value, dict) and set(value) <= _MEDIA_FIELDS,
            "INVALID_ARGUMENT", "invalid media reference fields")
    text(value.get("blob_id"), "blob_id", 128)
    text(value.get("mime"), "mime", 128)
    size = value.get("bytes")
    require(type(size) is int and 0 <= size <= MAX_MEDIA_BYTES, "INVALID_ARGUMENT",
            "invalid media size")
    for name in ("width", "height", "duration_ms"):
        if name in value:
            require(type(value[name]) is int and value[name] >= 0, "INVALID_ARGUMENT",
                    "invalid media " + name)
    if "sha256" in value:
        digest = value["sha256"]
        require(isinstance(digest, str) and len(digest) == 64 and
                all(c in "0123456789abcdef" for c in digest),
                "INVALID_ARGUMENT", "invalid media sha256")
    return value


def media_ref(blob_id, mime, size, **metadata):
    """Point at a blob without embedding it in a reading, tool result or checkpoint."""
    value = {"blob_id": blob_id, "mime": mime, "bytes": size, **metadata}
    return validate_media_ref(value)


__all__ = ["COMPONENTS", "MAX_DATA_BYTES", "MAX_MEDIA_BYTES", "QUALITIES", "media_ref",
           "reading", "validate_media_ref", "validate_reading"]

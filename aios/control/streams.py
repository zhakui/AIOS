"""Long-lived hardware streams: ownership, bounded queues and the wire frame.

The control plane owns the lifetime of every camera frame, recording and subscription.
A provider only produces data; it never decides who may read it, how much may be buffered,
or when the stream ends. That split is what keeps a slow application from turning into an
unbounded provider buffer, and keeps a revoked lease from leaving a live handle behind.

Frames are deliberately binary and separate from the JSON RPC surface. The header is the
small, versioned part an SDK can parse without knowing the payload; the payload is the
frame itself (JPEG/NV12/PCM16/Opus or one JSON reading for a subscription).
"""
import base64
import json
import secrets
import struct
import threading
import time
from collections import deque
from dataclasses import dataclass, field

from ..infra.errors import AiosError, integer, require, text
from ..infra.hardware import OPERATIONS
from ..infra.trace import trace

MAGIC = b"AIOS"
VERSION = 1
FRAME = 1
GAP = 2
STATS = 3
END = 4
ERROR = 5
FLAG_SIMULATED = 1

MAX_FRAME_BYTES = 8 * 1024 * 1024
MAX_HEADER_BYTES = 255
HEADER = struct.Struct("!4sBBBB I Q I")
HEADER_BYTES = HEADER.size  # 24

MAX_STREAMS_PER_APP = 2
MAX_STREAMS_TOTAL = 8
STREAM_RETAIN_SECONDS = 60.0

CAMERA_MAX_DURATION_S = 30.0
RECORDER_MAX_DURATION_S = 60.0
SUBSCRIPTION_MAX_DURATION_S = 300.0
MAX_AUDIO_CHUNK_BYTES = 256 * 1024
MAX_RETAIN_BYTES = 4 * 1024 * 1024
DROP_POLICIES = ("drop_oldest", "drop_newest", "disconnect")


def _now_ms():
    return int(time.time() * 1000)


def _json_bytes(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"),
                      allow_nan=False).encode("utf-8")


@dataclass(frozen=True)
class Frame:
    """One wire frame, before chunked transport encoding."""
    type: int
    sequence: int
    timestamp_ms: int
    header: dict
    payload: bytes = b""
    flags: int = 0

    def encode(self):
        header = _json_bytes(self.header)
        require(len(header) <= MAX_HEADER_BYTES, "STREAM_OVERFLOW",
                "stream frame header exceeds %d bytes" % MAX_HEADER_BYTES)
        require(len(header) + len(self.payload) <= MAX_FRAME_BYTES,
                "STREAM_OVERFLOW", "stream frame exceeds %d bytes" % MAX_FRAME_BYTES)
        return (HEADER.pack(MAGIC, VERSION, self.type, self.flags, len(header),
                            self.sequence, self.timestamp_ms, len(self.payload)) +
                header + self.payload)


def decode_frame(raw):
    """Parse one complete wire frame; used by tests and the uplink reader."""
    require(isinstance(raw, (bytes, bytearray)) and len(raw) >= HEADER_BYTES,
            "INVALID_ARGUMENT", "stream frame is too short")
    magic, version, kind, flags, header_len, sequence, timestamp_ms, payload_len = \
        HEADER.unpack(bytes(raw[:HEADER_BYTES]))
    require(magic == MAGIC, "PROTOCOL_MISMATCH", "stream frame magic is not AIOS")
    require(version == VERSION, "PROTOCOL_MISMATCH",
            "stream frame version %d is unsupported" % version)
    require(kind in (FRAME, GAP, STATS, END, ERROR), "PROTOCOL_MISMATCH",
            "unknown stream frame type")
    total = HEADER_BYTES + header_len + payload_len
    require(total == len(raw), "INVALID_ARGUMENT", "stream frame length does not match")
    require(total <= MAX_FRAME_BYTES, "STREAM_OVERFLOW", "stream frame is too large")
    try:
        header = json.loads(bytes(raw[HEADER_BYTES:HEADER_BYTES + header_len]) or b"{}")
    except ValueError as error:
        raise AiosError("PROTOCOL_MISMATCH", "stream frame header is not JSON") from error
    require(isinstance(header, dict), "PROTOCOL_MISMATCH",
            "stream frame header must be an object")
    return Frame(kind, sequence, timestamp_ms, header,
                 bytes(raw[HEADER_BYTES + header_len:]), flags)


def _frame(stream, kind, header, payload=b"", sequence=None, simulated=None):
    flags = FLAG_SIMULATED if (stream.simulated if simulated is None else simulated) else 0
    return Frame(kind, stream.sequence if sequence is None else sequence,
                 _now_ms(), header, payload, flags)


@dataclass
class Stream:
    id: str
    app_id: str
    user_id: str
    kind: str
    component: str
    method: str
    direction: str
    provider: str
    handle: object
    provider_handle: object
    format: str
    mime: str
    simulated: bool
    app: dict = field(repr=False)
    lease_id: str = None
    generation: int = None
    resource: str = None
    profile: str = "foreground"
    foreground: bool = False
    deadline: float = None
    created_at: float = field(default_factory=time.monotonic)
    max_queue_frames: int = 2
    max_queue_bytes: int = MAX_FRAME_BYTES
    drop_policy: str = "drop_oldest"
    max_frame_bytes: int = MAX_FRAME_BYTES
    player_id: str = None
    accepts_upload: bool = False
    retain: bool = False
    subscription_id: str = None
    interval_s: float = 0.0
    extra: dict = field(default_factory=dict)
    condition: threading.Condition = field(
        default_factory=lambda: threading.Condition(threading.RLock()))
    queue: deque = field(default_factory=deque)
    queue_bytes: int = 0
    sequence: int = 0
    delivered_frames: int = 0
    delivered_bytes: int = 0
    dropped_frames: int = 0
    last_latency_ms: int = 0
    gaps: deque = field(default_factory=deque)
    record: bytearray = field(default_factory=bytearray)
    record_overflow: bool = False
    closed: bool = False
    reason: str = None
    error_code: str = None
    error_message: str = None
    blob_id: str = None
    blob_error: str = None
    provider_closed: bool = False
    final_sent: bool = False
    final_emitted: bool = False
    final_ready: bool = False
    first_stats: bool = True
    next_stats: float = 0.0
    next_poll: float = 0.0
    next_lifecycle: float = 0.0
    consumer: object = None
    producer: threading.Thread = None
    closed_at: float = None


class StreamRegistry:
    """Owns stream records, quota, producers and provider handles."""

    def __init__(self, core):
        self.core = core
        self._lock = threading.RLock()
        self._streams = {}
        self._players = {}
        self._closed = False

    # ---- discovery and ownership -----------------------------------------
    def _owned(self, app, stream_id):
        require(isinstance(stream_id, str) and 0 < len(stream_id) <= 128,
                "INVALID_ARGUMENT", "stream_id must be a string")
        with self._lock:
            stream = self._streams.get(stream_id)
        # A stranger gets the same answer for "missing" and "somebody else's": a
        # distinguishable error would confirm that a guessed id exists.
        require(stream is not None and stream.app_id == app["id"] and
                stream.user_id == app["user_id"], "NOT_FOUND", "stream not found")
        return stream

    def _active(self):
        with self._lock:
            return [stream for stream in self._streams.values() if not stream.closed]

    def _admit_stream(self, app):
        with self._lock:
            active = [stream for stream in self._streams.values() if not stream.closed]
            require(sum(stream.app_id == app["id"] for stream in active) <
                    MAX_STREAMS_PER_APP, "QUOTA_EXCEEDED",
                    "application stream quota exceeded")
            require(len(active) < MAX_STREAMS_TOTAL, "RESOURCE_BUSY",
                    "too many concurrent hardware streams")

    def _register(self, stream):
        try:
            with self._lock:
                self._admit_stream(stream.app)
                self._prune_locked()
                self._streams[stream.id] = stream
                if stream.player_id:
                    self._players[stream.player_id] = stream.id
        except BaseException:
            # The quota check is repeated here because the pre-check in each start
            # method happens before the provider is opened. If a concurrent start
            # consumed the last slot in between, the provider handle we just obtained
            # must be released instead of leaking for the life of the process.
            self._close_provider(stream)
            raise
        self._event("hardware.stream.started",
                    {"stream_id": stream.id, "kind": stream.kind,
                     "component": stream.component, "direction": stream.direction,
                     "format": stream.format, "simulated": stream.simulated},
                    stream)
        trace("hardware", "stream.started", stream=stream.id, kind=stream.kind,
              component=stream.component, provider=stream.provider,
              simulated=stream.simulated)

    def _prune_locked(self):
        now = time.monotonic()
        for stream_id, stream in list(self._streams.items()):
            if stream.closed and stream.closed_at is not None and \
                    now - stream.closed_at >= STREAM_RETAIN_SECONDS:
                self._streams.pop(stream_id, None)
                if stream.player_id:
                    self._players.pop(stream.player_id, None)

    def _event(self, kind, data, stream):
        try:
            self.core.store.event(kind, data, stream.app_id, stream.user_id)
        except Exception:
            # Audit is best effort at shutdown; it must not turn a closed stream into
            # a live one because the database went away first.
            pass

    @staticmethod
    def _exact(params, allowed, required=()):
        require(isinstance(params, dict), "INVALID_ARGUMENT", "params must be an object")
        unknown = sorted(set(params) - set(allowed))
        require(not unknown, "UNSUPPORTED_FIELD",
                "unsupported stream fields: " + ", ".join(unknown))
        for name in required:
            require(name in params, "INVALID_ARGUMENT", name + " is required")

    @staticmethod
    def _lease_stream(app, core, lease_id, resource, profile):
        lease = core.broker.get(app, lease_id, resource)
        core.router["vehicle"].admit(resource, profile)
        return lease

    @staticmethod
    def _foreground(app, what):
        require(app["state"] == "foreground", "INVALID_STATE",
                "%s requires a foreground application" % what)

    # ---- control methods --------------------------------------------------
    def handle(self, app, method, params):
        if method == "camera.stream.start":
            return self.start_camera(app, params)
        if method == "camera.stream.stop":
            return self.stop_camera(app, params)
        if method == "audio.recorder.start":
            return self.start_recorder(app, params)
        if method == "audio.recorder.stop":
            return self.stop_recorder(app, params)
        if method == "audio.player.open":
            return self.open_player(app, params)
        if method in ("audio.player.play", "audio.player.pause", "audio.player.stop",
                      "audio.player.seek", "audio.player.volume"):
            return self.player_control(app, method, params)
        if method == "audio.player.close":
            return self.close_player(app, params)
        if method in ("gnss.subscribe", "motion.subscribe", "network.link.subscribe"):
            return self.subscribe(app, method, params)
        if method in ("gnss.unsubscribe", "motion.unsubscribe",
                      "network.link.unsubscribe"):
            return self.unsubscribe(app, method, params)
        if method == "stream.stats":
            return self.stats(app, params)
        raise AiosError("METHOD_NOT_FOUND", "unknown stream method")

    # ---- camera -----------------------------------------------------------
    def start_camera(self, app, params):
        self._exact(params, {"lease_id", "format", "max_fps", "max_bitrate", "width",
                             "height", "max_duration_ms"}, ("lease_id",))
        self.core.router["hardware"].authorize(app, "camera.stream.start")
        self._foreground(app, "camera stream")
        lease = self._lease_stream(app, self.core, params.get("lease_id"),
                                   "camera.frame", "foreground")
        format = params.get("format", "jpeg")
        require(format in ("jpeg", "png", "nv12"), "INVALID_ARGUMENT",
                "format must be jpeg, png or nv12")
        options = {"format": format,
                   "max_fps": integer(params.get("max_fps", 15), "max_fps", 1, 30)}
        if "max_bitrate" in params:
            options["max_bitrate"] = integer(params["max_bitrate"], "max_bitrate",
                                             100000, 100000000)
        for dimension in ("width", "height"):
            if dimension in params:
                options[dimension] = integer(params[dimension], dimension, 1, 8192)
        max_duration_ms = integer(params.get("max_duration_ms", 30000),
                                  "max_duration_ms", 100, 30000)
        self._admit_stream(app)
        provider = self.core.hal.provider("camera")
        require(provider is not None, "COMPONENT_UNAVAILABLE",
                "camera unavailable: no provider is registered")
        opened = self.core.hal.call("camera", "open_stream", options, timeout_ms=5000)
        handle = self._handle(opened, "camera")
        mime = {"jpeg": "image/jpeg", "png": "image/png", "nv12": "video/x-raw"}[format]
        stream = Stream(
            id="stream." + secrets.token_hex(16), app_id=app["id"],
            user_id=app["user_id"], kind="camera", component="camera",
            method="camera.stream.start", direction="downlink",
            provider=getattr(provider, "name", "unknown"), handle=handle,
            provider_handle=handle, format=format, mime=mime,
            simulated=bool(getattr(provider, "simulated", False)),
            app=dict(app), lease_id=lease.id, generation=lease.generation,
            resource="camera.frame", profile="foreground", foreground=True,
            deadline=time.monotonic() + max_duration_ms / 1000.0,
            max_queue_frames=2, max_queue_bytes=MAX_FRAME_BYTES,
            drop_policy="drop_oldest",
            extra={"max_fps": options["max_fps"],
                   "max_duration_ms": max_duration_ms})
        self._register(stream)
        self._start_producer(stream, self._produce_camera)
        return self.descriptor(stream)

    def stop_camera(self, app, params):
        self._exact(params, {"stream_id"}, ("stream_id",))
        self.core.router["hardware"].authorize(app, "camera.stream.stop")
        stream = self._owned(app, params.get("stream_id"))
        require(stream.kind == "camera", "INVALID_ARGUMENT", "stream is not a camera stream")
        self._finish(stream, "stopped")
        self._wait_closed(stream)
        return self._stats(stream)

    # ---- recorder ---------------------------------------------------------
    def start_recorder(self, app, params):
        self._exact(params, {"lease_id", "format", "sample_rate", "channels",
                             "max_duration_ms", "retain"}, ("lease_id",))
        self.core.router["hardware"].authorize(app, "audio.recorder.start")
        self._foreground(app, "audio recording")
        lease = self._lease_stream(app, self.core, params.get("lease_id"),
                                   "audio.input", "foreground")
        format = params.get("format", "pcm16")
        require(format in ("pcm16", "opus"), "INVALID_ARGUMENT",
                "format must be pcm16 or opus")
        retain = params.get("retain", False)
        require(type(retain) is bool, "INVALID_ARGUMENT", "retain must be boolean")
        options = {
            "format": format,
            "sample_rate": integer(params.get("sample_rate", 48000),
                                   "sample_rate", 8000, 48000),
            "channels": integer(params.get("channels", 1), "channels", 1, 2),
        }
        max_duration_ms = integer(params.get("max_duration_ms", 60000),
                                  "max_duration_ms", 100, 60000)
        self._admit_stream(app)
        provider = self.core.hal.provider("audio")
        require(provider is not None, "COMPONENT_UNAVAILABLE",
                "audio unavailable: no provider is registered")
        opened = self.core.hal.call("audio", "open_recorder", options, timeout_ms=5000)
        handle = self._handle(opened, "audio recorder")
        stream = Stream(
            id="stream." + secrets.token_hex(16), app_id=app["id"],
            user_id=app["user_id"], kind="recorder", component="audio",
            method="audio.recorder.start", direction="downlink",
            provider=getattr(provider, "name", "unknown"), handle=handle,
            provider_handle=handle, format=format,
            mime="audio/pcm" if format == "pcm16" else "audio/opus",
            simulated=bool(getattr(provider, "simulated", False)),
            app=dict(app), lease_id=lease.id, generation=lease.generation,
            resource="audio.input", profile="foreground", foreground=True,
            deadline=time.monotonic() + max_duration_ms / 1000.0,
            max_queue_frames=25, max_queue_bytes=256 * 1024,
            drop_policy="drop_oldest", retain=retain,
            extra={"sample_rate": options["sample_rate"],
                   "channels": options["channels"],
                   "max_duration_ms": max_duration_ms})
        self._register(stream)
        self._start_producer(stream, self._produce_recorder)
        return self.descriptor(stream)

    def stop_recorder(self, app, params):
        self._exact(params, {"stream_id", "retain"}, ("stream_id",))
        self.core.router["hardware"].authorize(app, "audio.recorder.stop")
        stream = self._owned(app, params.get("stream_id"))
        require(stream.kind == "recorder", "INVALID_ARGUMENT",
                "stream is not an audio recorder")
        retain = params.get("retain", False)
        require(type(retain) is bool, "INVALID_ARGUMENT", "retain must be boolean")
        self._finish(stream, "stopped", retain=retain)
        self._wait_closed(stream)
        return self._stats(stream)

    # ---- player -----------------------------------------------------------
    def open_player(self, app, params):
        self._exact(params, {"lease_id", "source", "volume"}, ("lease_id", "source"))
        self.core.router["hardware"].authorize(app, "audio.player.open")
        lease = self._lease_stream(app, self.core, params.get("lease_id"),
                                   "audio.output", "foreground")
        source = self._source(app, params.get("source"))
        volume = params.get("volume", 1.0)
        require(type(volume) in (int, float) and 0 <= volume <= 1,
                "INVALID_ARGUMENT", "volume must be 0..1")
        self._admit_stream(app)
        provider = self.core.hal.provider("audio")
        require(provider is not None, "COMPONENT_UNAVAILABLE",
                "audio unavailable: no provider is registered")
        opened = self.core.hal.call(
            "audio", "open_player",
            {"source": source["provider"], "volume": float(volume)},
            timeout_ms=5000)
        player_id = self._handle(opened, "audio player")
        require(isinstance(player_id, str) and 0 < len(player_id) <= 128,
                "PROVIDER_FAILED", "audio provider returned an invalid player handle")
        upload = source["kind"] == "upload"
        stream = Stream(
            id="stream." + secrets.token_hex(16), app_id=app["id"],
            user_id=app["user_id"], kind="player", component="audio",
            method="audio.player.open", direction="uplink",
            provider=getattr(provider, "name", "unknown"), handle=player_id,
            provider_handle=player_id, format="audio",
            mime="audio/pcm", simulated=bool(getattr(provider, "simulated", False)),
            app=dict(app), lease_id=lease.id, generation=lease.generation,
            resource="audio.output", profile="foreground", foreground=False,
            deadline=self.core.broker.deadlines.get(lease.id,
                                                    time.monotonic() + 300),
            max_queue_frames=0, max_queue_bytes=0, drop_policy="disconnect",
            player_id=player_id, accepts_upload=upload,
            extra={"source_kind": source["kind"], "volume": float(volume)})
        self._register(stream)
        return self.descriptor(stream)

    def player_control(self, app, method, params):
        allowed = {"player_id"}
        if method == "audio.player.seek":
            allowed.add("position_ms")
        if method == "audio.player.volume":
            allowed.add("volume")
        self._exact(params, allowed, tuple(sorted(allowed)))
        self.core.router["hardware"].authorize(app, method)
        stream = self._player(app, params.get("player_id"))
        self._require_open(stream)
        if stream.lease_id:
            # Controls are authority-bearing too: an expired or superseded lease must
            # not keep playing audio just because the stream handle is still open.
            lease = self.core.broker.get(app, stream.lease_id, stream.resource)
            require(lease.generation == stream.generation, "LEASE_STALE",
                    "the player belongs to a superseded lease")
        operation = method.rsplit(".", 1)[1]
        if method == "audio.player.seek":
            position = integer(params.get("position_ms"), "position_ms", 0, 3600000)
            answer = self.core.hal.call("audio", "seek", stream.provider_handle,
                                        position, timeout_ms=5000)
        elif method == "audio.player.volume":
            volume = params.get("volume")
            require(type(volume) in (int, float) and 0 <= volume <= 1,
                    "INVALID_ARGUMENT", "volume must be 0..1")
            answer = self.core.hal.call("audio", "set_volume", stream.provider_handle,
                                        float(volume), timeout_ms=5000)
        else:
            answer = self.core.hal.call("audio", operation, stream.provider_handle,
                                        timeout_ms=5000)
        return {"player_id": stream.player_id, "stream_id": stream.id,
                "state": (answer or {}).get("state", operation), "provider": answer}

    def close_player(self, app, params):
        self._exact(params, {"player_id"}, ("player_id",))
        self.core.router["hardware"].authorize(app, "audio.player.close")
        stream = self._player(app, params.get("player_id"))
        self._finish(stream, "closed")
        self._wait_closed(stream)
        return self._stats(stream)

    def _player(self, app, player_id):
        require(isinstance(player_id, str) and 0 < len(player_id) <= 128,
                "INVALID_ARGUMENT", "player_id must be a string")
        with self._lock:
            stream_id = self._players.get(player_id)
        require(stream_id is not None, "NOT_FOUND", "player not found")
        return self._owned(app, stream_id)

    def _source(self, app, value):
        require(isinstance(value, dict), "INVALID_ARGUMENT", "source must be an object")
        unknown = sorted(set(value) - {"kind", "media_id", "service"})
        require(not unknown, "UNSUPPORTED_FIELD",
                "unsupported source fields: " + ", ".join(unknown))
        kind = value.get("kind")
        require(kind in ("media", "upload", "network"), "INVALID_ARGUMENT",
                "source.kind must be media, upload or network")
        if kind == "media":
            require("media_id" in value and "service" not in value, "INVALID_ARGUMENT",
                    "a media source needs media_id and no service")
            media = self.core.media.get(app, {"media_id": value["media_id"]})
            return {"kind": "media",
                    "provider": {"kind": "media", "media_id": media["media_id"],
                                 "mime": media["mime"], "bytes": media["bytes"]}}
        if kind == "upload":
            require(set(value) == {"kind"}, "UNSUPPORTED_FIELD",
                    "an upload source takes no other fields")
            return {"kind": "upload", "provider": {"kind": "upload"}}
        raise AiosError("NOT_SUPPORTED",
                        "network-backed players are not implemented; use a media blob "
                        "or an upload stream")

    # ---- subscriptions ----------------------------------------------------
    def subscribe(self, app, method, params):
        self._exact(params, {"interval_ms", "max_duration_ms", "filter", "events"})
        self.core.router["hardware"].authorize(app, method)
        component = method.split(".", 1)[0]
        provider = self.core.hal.provider(component)
        require(provider is not None, "COMPONENT_UNAVAILABLE",
                "%s unavailable: no provider is registered" % component)
        interval = {"gnss": 1000, "motion": 100, "network": 1000}[component]
        interval_ms = integer(params.get("interval_ms", interval), "interval_ms",
                              {"gnss": 100, "motion": 20, "network": 100}[component],
                              60000)
        max_duration_ms = integer(params.get("max_duration_ms", 300000),
                                  "max_duration_ms", 100, 600000)
        self._admit_stream(app)
        if component == "gnss":
            filter = params.get("filter", {})
            require(isinstance(filter, dict), "INVALID_ARGUMENT", "filter must be an object")
            opened = self.core.hal.call("gnss", "subscribe", filter, timeout_ms=5000)
        elif component == "motion":
            events = params.get("events", [])
            require(isinstance(events, list) and len(events) <= 32 and
                    all(isinstance(event, str) and 0 < len(event) <= 64
                        for event in events), "INVALID_ARGUMENT",
                    "events must be at most 32 short strings")
            opened = self.core.hal.call("motion", "subscribe", events, timeout_ms=5000)
        else:
            opened = self.core.hal.call("network", "subscribe", timeout_ms=5000)
        subscription_id = self._handle(opened, component + " subscription")
        stream = Stream(
            id="stream." + secrets.token_hex(16), app_id=app["id"],
            user_id=app["user_id"], kind=component, component=component,
            method=method, direction="downlink",
            provider=getattr(provider, "name", "unknown"), handle=subscription_id,
            provider_handle=subscription_id, format="json",
            mime="application/json",
            simulated=bool(getattr(provider, "simulated", False)),
            app=dict(app), deadline=time.monotonic() + max_duration_ms / 1000.0,
            max_queue_frames=8, max_queue_bytes=256 * 1024,
            drop_policy="drop_newest", subscription_id=subscription_id,
            interval_s=interval_ms / 1000.0,
            extra={"interval_ms": interval_ms,
                   "max_duration_ms": max_duration_ms})
        self._register(stream)
        self._start_producer(stream, self._produce_subscription)
        return self.descriptor(stream)

    def unsubscribe(self, app, method, params):
        self._exact(params, {"stream_id"}, ("stream_id",))
        self.core.router["hardware"].authorize(app, method)
        stream = self._owned(app, params.get("stream_id"))
        require(stream.kind == method.split(".", 1)[0], "INVALID_ARGUMENT",
                "stream does not belong to " + method)
        self._finish(stream, "unsubscribed")
        self._wait_closed(stream)
        return self._stats(stream)

    # ---- stats and wire attach -------------------------------------------
    def stats(self, app, params):
        self._exact(params, {"stream_id"}, ("stream_id",))
        return self._stats(self._owned(app, params.get("stream_id")))

    def _stats(self, stream):
        with stream.condition:
            return {
                "stream_id": stream.id, "kind": stream.kind,
                "component": stream.component, "direction": stream.direction,
                "state": "closed" if stream.closed else "open",
                "reason": stream.reason, "error": stream.error_code,
                "delivered": stream.delivered_frames,
                "dropped": stream.dropped_frames,
                "bytes": stream.delivered_bytes,
                "queued": len(stream.queue), "queued_bytes": stream.queue_bytes,
                "last_latency_ms": stream.last_latency_ms,
                "sequence": stream.sequence,
                "expires_at_ms": None if stream.deadline is None else
                _now_ms() + max(0, int((stream.deadline - time.monotonic()) * 1000)),
                "format": stream.format, "simulated": stream.simulated,
                "blob_id": stream.blob_id,
            }

    def descriptor(self, stream):
        return {
            "stream_id": stream.id, "kind": stream.kind,
            "component": stream.component, "direction": stream.direction,
            "format": stream.format, "mime": stream.mime,
            "simulated": stream.simulated, "provider": stream.provider,
            "max_fps": stream.extra.get("max_fps"),
            "sample_rate": stream.extra.get("sample_rate"),
            "channels": stream.extra.get("channels"),
            "interval_ms": stream.extra.get("interval_ms"),
            "player_id": stream.player_id,
            "upload": stream.accepts_upload,
            "expires_at_ms": _now_ms() + max(
                0, int((stream.deadline - time.monotonic()) * 1000)),
        }

    def attach(self, app, body):
        """Validate and bind one consumer before the HTTP 200 is sent."""
        self._exact(body, {"stream_id", "direction"}, ("stream_id", "direction"))
        direction = text(body.get("direction"), "direction", 16)
        require(direction in ("downlink", "uplink"), "INVALID_ARGUMENT",
                "direction must be downlink or uplink")
        stream = self._owned(app, body.get("stream_id"))
        require(direction == stream.direction, "INVALID_ARGUMENT",
                "stream direction is " + stream.direction)
        if stream.kind == "player":
            require(stream.accepts_upload, "INVALID_ARGUMENT",
                    "this player does not accept an upload stream")
        else:
            require(direction == "downlink", "INVALID_ARGUMENT",
                    "only an upload player accepts an uplink")
        if not stream.closed:
            # The token was authenticated a moment ago; permissions, lease and vehicle
            # state are rechecked against this fresh app object before any frame.
            self.core.router["hardware"].authorize(app, stream.method)
            if stream.foreground:
                self._foreground(app, stream.kind + " stream")
            if stream.lease_id:
                lease = self.core.broker.get(app, stream.lease_id, stream.resource)
                require(lease.generation == stream.generation, "LEASE_STALE",
                        "the stream belongs to a superseded lease")
            if stream.resource:
                self.core.router["vehicle"].admit(stream.resource, stream.profile)
        with stream.condition:
            require(stream.consumer is None, "RESOURCE_BUSY",
                    "stream already has a consumer")
            stream.consumer = object()
        return StreamSession(self, stream, direction)

    def write_upload(self, stream, payload):
        """Write one uplink audio frame to the player's provider."""
        require(isinstance(payload, (bytes, bytearray)) and len(payload) > 0,
                "INVALID_ARGUMENT", "upload frame is empty")
        require(len(payload) <= MAX_AUDIO_CHUNK_BYTES, "QUOTA_EXCEEDED",
                "upload frame exceeds 256 KiB")
        self._require_open(stream)
        require(stream.kind == "player" and stream.accepts_upload, "INVALID_STATE",
                "stream is not an upload player")
        answer = self.core.hal.call("audio", "write_player", stream.provider_handle,
                                    bytes(payload), timeout_ms=5000)
        written = (answer or {}).get("written", len(payload))
        require(written == len(payload), "PROVIDER_FAILED",
                "audio provider did not accept the whole chunk")
        with stream.condition:
            stream.delivered_frames += 1
            stream.delivered_bytes += len(payload)
            stream.last_latency_ms = 0
            stream.condition.notify_all()
        return answer

    def detach(self, session, stop=True):
        stream = session.stream
        with stream.condition:
            if stream.consumer is session.consumer:
                stream.consumer = None
        if stop:
            self._finish(stream, "consumer_disconnected")

    # ---- producers --------------------------------------------------------
    def _start_producer(self, stream, target):
        thread = threading.Thread(target=target, args=(stream,),
                                  name="aios-stream-" + stream.kind, daemon=True)
        stream.producer = thread
        thread.start()

    def _produce_camera(self, stream):
        self._produce(stream, self._pull_camera, wait=0.05)

    def _produce_recorder(self, stream):
        self._produce(stream, self._pull_recorder, wait=0.02)

    def _produce_subscription(self, stream):
        self._produce(stream, self._pull_subscription, wait=0.02)

    def _produce(self, stream, pull, wait):
        while True:
            with stream.condition:
                if stream.closed or self._closed:
                    return
            if time.monotonic() >= stream.next_lifecycle:
                stream.next_lifecycle = time.monotonic() + 0.25
                reason = self._lifecycle(stream)
                if reason is not None:
                    self._finish(stream, reason[0], code=reason[1])
                    return
            try:
                item = pull(stream)
            except AiosError as error:
                if error.code in ("STREAM_CLOSED", "NOT_FOUND"):
                    self._finish(stream, "provider_closed", code=error.code)
                else:
                    self._finish(stream, "error", code=error.code,
                                 message=error.message)
                return
            except Exception as error:
                self._finish(stream, "error", code="PROVIDER_FAILED",
                             message=type(error).__name__)
                return
            if item is None:
                with stream.condition:
                    if not stream.closed:
                        stream.condition.wait(wait)
                continue
            if not self._enqueue(stream, item):
                self._finish(stream, "overflow",
                             code=stream.error_code or "STREAM_OVERFLOW",
                             message=stream.error_message)
                return

    def _pull_camera(self, stream):
        value = self.core.hal.call("camera", "read_frame", stream.provider_handle, 250,
                                   timeout_ms=1000)
        if value is None:
            return None
        require(isinstance(value, dict), "PROVIDER_FAILED",
                "camera provider returned a non-object frame")
        payload = value.get("payload", b"")
        require(isinstance(payload, (bytes, bytearray)) and len(payload) > 0,
                "PROVIDER_FAILED", "camera provider returned an empty frame")
        require(len(payload) <= stream.max_frame_bytes, "STREAM_OVERFLOW",
                "camera frame exceeds %d bytes" % stream.max_frame_bytes)
        header = {"mime": text(value.get("mime", stream.mime), "mime", 128),
                  "format": text(value.get("format", stream.format), "format", 16),
                  "bytes": len(payload)}
        for name in ("width", "height"):
            if name in value:
                header[name] = integer(value[name], name, 0, 8192)
        if "sequence" in value and type(value["sequence"]) is int:
            header["provider_sequence"] = value["sequence"]
        self._latency(stream, value.get("timestamp_ms"))
        return (header, bytes(payload))

    def _pull_recorder(self, stream):
        value = self.core.hal.call("audio", "read_chunk", stream.provider_handle, 100,
                                   timeout_ms=1000)
        if value is None:
            return None
        require(isinstance(value, dict), "PROVIDER_FAILED",
                "audio provider returned a non-object chunk")
        payload = value.get("payload", value.get("pcm", b""))
        require(isinstance(payload, (bytes, bytearray)), "PROVIDER_FAILED",
                "audio provider returned a non-bytes chunk")
        if not payload:
            return None
        require(len(payload) <= stream.max_frame_bytes, "STREAM_OVERFLOW",
                "audio chunk exceeds %d bytes" % stream.max_frame_bytes)
        header = {"mime": text(value.get("mime", stream.mime), "mime", 128),
                  "format": text(value.get("format", stream.format), "format", 16),
                  "bytes": len(payload),
                  "sample_rate": stream.extra.get("sample_rate"),
                  "channels": stream.extra.get("channels")}
        if "sequence" in value and type(value["sequence"]) is int:
            header["provider_sequence"] = value["sequence"]
        self._latency(stream, value.get("timestamp_ms"))
        with stream.condition:
            if not stream.record_overflow:
                if len(stream.record) + len(payload) > MAX_RETAIN_BYTES:
                    stream.record_overflow = True
                else:
                    stream.record.extend(payload)
        return (header, bytes(payload))

    def _pull_subscription(self, stream):
        now = time.monotonic()
        if now < stream.next_poll:
            with stream.condition:
                if not stream.closed:
                    stream.condition.wait(min(0.25, stream.next_poll - now))
            return None
        stream.next_poll = now + stream.interval_s
        provider = self.core.hal.provider(stream.component)
        require(provider is not None, "COMPONENT_UNAVAILABLE",
                stream.component + " unavailable")
        reader = getattr(provider, "read_subscription", None)
        if callable(reader):
            value = self.core.hal.call(stream.component, "read_subscription",
                                       stream.provider_handle,
                                       int(stream.interval_s * 1000),
                                       timeout_ms=min(60000, max(
                                           1000, int(stream.interval_s * 1000) + 500)))
        elif stream.component == "gnss":
            value = self.core.hal.call("gnss", "get_fix", timeout_ms=5000)
        elif stream.component == "motion":
            value = self.core.hal.call("motion", "snapshot",
                                       {"window_ms": int(stream.interval_s * 1000),
                                        "max_samples": 8}, timeout_ms=5000)
        else:
            value = self.core.hal.call("network", "status", timeout_ms=5000)
        value = self.core.router["hardware"].checked(stream.component, provider, value)
        payload = _json_bytes(value)
        require(len(payload) <= 256 * 1024, "QUOTA_EXCEEDED",
                "subscription reading exceeds the stream budget")
        return ({"mime": "application/json", "component": stream.component,
                 "quality": value["quality"], "bytes": len(payload)},
                payload)

    @staticmethod
    def _latency(stream, value):
        if type(value) is int and value > 0:
            latency = _now_ms() - value
            if 0 <= latency <= 60000:
                stream.last_latency_ms = latency

    def _enqueue(self, stream, item):
        header, payload = item
        with stream.condition:
            if stream.closed:
                return False
            sequence = stream.sequence + 1
            size = len(payload) + len(header)
            frames = len(stream.queue)
            full = (frames >= stream.max_queue_frames or
                    stream.queue_bytes + size > stream.max_queue_bytes)
            if full and stream.drop_policy == "disconnect":
                stream.error_code = "STREAM_OVERFLOW"
                stream.error_message = "consumer queue overflow"
                stream.condition.notify_all()
                return False
            if full and stream.drop_policy == "drop_newest":
                stream.dropped_frames += 1
                self._note_gap(stream, sequence)
                self._event("hardware.stream.dropped",
                            {"stream_id": stream.id, "dropped": 1,
                             "policy": stream.drop_policy}, stream)
                return True
            dropped = 0
            while stream.queue and (
                    len(stream.queue) >= stream.max_queue_frames or
                    stream.queue_bytes + size > stream.max_queue_bytes):
                old = stream.queue.popleft()
                stream.queue_bytes -= old[1]
                dropped += 1
                self._note_gap(stream, old[0])
            if stream.queue_bytes + size > stream.max_queue_bytes:
                # A single frame larger than the queue cannot be made room for.
                stream.dropped_frames += 1
                self._note_gap(stream, sequence)
                stream.condition.notify_all()
                return True
            stream.dropped_frames += dropped
            if dropped:
                self._event("hardware.stream.dropped",
                            {"stream_id": stream.id, "dropped": dropped,
                             "policy": stream.drop_policy}, stream)
            stream.sequence = sequence
            stream.queue.append((sequence, size, header, payload, _now_ms()))
            stream.queue_bytes += size
            stream.next_stats = min(stream.next_stats or 0,
                                    time.monotonic() + 1.0)
            stream.condition.notify_all()
            return True

    @staticmethod
    def _note_gap(stream, sequence):
        if stream.gaps and stream.gaps[-1][1] + 1 == sequence:
            start, _ = stream.gaps.pop()
            stream.gaps.append((start, sequence))
        else:
            stream.gaps.append((sequence, sequence))
        while len(stream.gaps) > 16:
            first = stream.gaps.popleft()
            second = stream.gaps.popleft()
            stream.gaps.appendleft((min(first[0], second[0]),
                                    max(first[1], second[1])))

    # ---- lifecycle --------------------------------------------------------
    def _lifecycle(self, stream):
        now = time.monotonic()
        if stream.deadline is not None and now >= stream.deadline:
            # Reaching the negotiated maximum is a normal end, not a fault.
            return "duration", None
        if stream.lease_id:
            lease = self.core.broker.leases.get(stream.lease_id)
            if lease is None:
                return "lease_revoked", "LEASE_INVALID"
            if lease.generation != stream.generation:
                return "lease_stale", "LEASE_STALE"
            deadline = self.core.broker.deadlines.get(stream.lease_id)
            if deadline is not None and deadline <= now:
                return "lease_expired", "LEASE_INVALID"
        state = self._app_state(stream)
        if state is None:
            return "app_gone", "NOT_FOUND"
        if stream.foreground and state != "foreground":
            return "background", "INVALID_STATE"
        if state not in ("foreground", "background"):
            return "app_stopped", "INVALID_STATE"
        if stream.resource:
            try:
                self.core.router["vehicle"].admit(stream.resource, stream.profile)
            except AiosError as error:
                return "policy", error.code
        return None

    def _app_state(self, stream):
        try:
            with self.core.store.lock:
                row = self.core.store.db.execute(
                    "SELECT state,user_id FROM apps WHERE id=?", (stream.app_id,)
                ).fetchone()
            if row is None or row["user_id"] != stream.user_id:
                return None
            return row["state"]
        except Exception:
            return None

    def _finish(self, stream, reason, code=None, message=None, retain=False):
        with stream.condition:
            emit = not stream.final_emitted
            stream.final_emitted = True
            if not stream.closed:
                stream.closed = True
                stream.reason = reason
                stream.error_code = code
                stream.error_message = message
                stream.closed_at = time.monotonic()
                stream.condition.notify_all()
        self._close_provider(stream)
        # Retention happens before `final_ready`: a consumer must never see the end
        # frame for a recording whose blob was created a moment later (or not at all).
        should_retain = stream.kind == "recorder" and stream.blob_id is None and (
            retain or (stream.retain and reason in ("duration",
                                                    "consumer_disconnected")))
        retention_error = None
        if should_retain:
            try:
                self._retain_recording(stream)
            except AiosError as error:
                stream.blob_error = error.code
                if retain:
                    # An explicit retain that cannot be honoured is a caller error,
                    # not a silent success with no blob. It is re-raised after the
                    # end event, so the failed attempt is still audited.
                    retention_error = error
        with stream.condition:
            stream.final_ready = True
            stream.condition.notify_all()
        if emit:
            self._event("hardware.stream.ended",
                        {"stream_id": stream.id, "kind": stream.kind,
                         "reason": reason, "code": code or stream.blob_error,
                         "delivered": stream.delivered_frames,
                         "dropped": stream.dropped_frames,
                         "bytes": stream.delivered_bytes,
                         "retained": stream.blob_id is not None}, stream)
            trace("hardware", "stream.ended", stream=stream.id, kind=stream.kind,
                  reason=reason, code=code or stream.blob_error,
                  delivered=stream.delivered_frames,
                  dropped=stream.dropped_frames)
        if retention_error is not None:
            raise retention_error

    def _close_provider(self, stream):
        with stream.condition:
            if stream.provider_closed:
                return
            stream.provider_closed = True
        try:
            if stream.kind == "camera":
                self.core.hal.call("camera", "close_stream", stream.provider_handle,
                                   timeout_ms=1000)
            elif stream.kind == "recorder":
                self.core.hal.call("audio", "close_recorder", stream.provider_handle,
                                   timeout_ms=1000)
            elif stream.kind in ("gnss", "motion", "network"):
                self.core.hal.call(stream.kind, "unsubscribe", stream.provider_handle,
                                   timeout_ms=1000)
            elif stream.kind == "player":
                self.core.hal.call("audio", "close_player", stream.provider_handle,
                                   timeout_ms=1000)
        except AiosError as error:
            trace("hardware", "stream.close_failed", stream=stream.id,
                  code=error.code)

    def _wait_closed(self, stream, timeout=2.0):
        deadline = time.monotonic() + timeout
        with stream.condition:
            while not stream.provider_closed and time.monotonic() < deadline:
                stream.condition.wait(0.05)

    def _retain_recording(self, stream):
        require(stream.blob_id is None, "INVALID_STATE", "recording is already retained")
        require(stream.format != "pcm16", "NOT_SUPPORTED",
                "raw PCM recordings are not persisted; record Opus to retain a blob")
        with stream.condition:
            require(not stream.record_overflow, "STREAM_OVERFLOW",
                    "recording exceeded the retained-bytes limit")
            content = bytes(stream.record)
        require(content, "INVALID_STATE", "recording contains no audio frames")
        blob = self.core.media.put(stream.app, {
            "name": "recording-" + stream.id.rsplit(".", 1)[-1][:16] + ".opus",
            "mime": "audio/opus",
            "content_base64": base64.b64encode(content).decode("ascii"),
            "lease_id": stream.lease_id,
        })
        stream.blob_id = blob["media_id"]

    def _require_open(self, stream):
        with stream.condition:
            require(not stream.closed, "STREAM_CLOSED",
                    "stream is closed" + (": " + stream.reason if stream.reason else ""))

    @staticmethod
    def _handle(opened, what):
        value = opened.get("id") if isinstance(opened, dict) else opened
        require(isinstance(value, str) and 0 < len(value) <= 128,
                "PROVIDER_FAILED", "%s provider returned an invalid handle" % what)
        return value

    # ---- wire frames ------------------------------------------------------
    def next_frame(self, stream):
        """Block until a gap/data/stats frame is available, or the terminal frame."""
        with stream.condition:
            while True:
                # The first frame is metadata (kind, direction, negotiation) before any
                # payload, so a client knows what it is about to receive.
                if stream.first_stats:
                    # Build the header while `first_stats` still says this is the
                    # negotiation frame; clearing it first dropped stream_id/kind.
                    header = self._stats_header(stream)
                    stream.first_stats = False
                    stream.next_stats = time.monotonic() + 1.0
                    return _frame(stream, STATS, header)
                if stream.gaps:
                    start, stop = stream.gaps.popleft()
                    return _frame(stream, GAP,
                                  {"dropped": stop - start + 1,
                                   "from_sequence": start,
                                   "to_sequence": stop}, sequence=stop)
                if stream.queue:
                    sequence, size, header, payload, timestamp = stream.queue.popleft()
                    stream.queue_bytes -= size
                    stream.delivered_frames += 1
                    stream.delivered_bytes += len(payload)
                    stream.condition.notify_all()
                    return Frame(FRAME, sequence, timestamp, header, payload,
                                 FLAG_SIMULATED if stream.simulated else 0)
                now = time.monotonic()
                if now >= stream.next_stats:
                    stream.next_stats = now + 1.0
                    header = self._stats_header(stream)
                    frame = _frame(stream, STATS, header)
                    stream.first_stats = False
                    return frame
                if stream.closed and not stream.final_ready:
                    # The terminal frame waits for retention/provider close, so a
                    # recording end can carry the blob id it was asked to produce.
                    stream.condition.wait(0.1)
                    continue
                if stream.closed:
                    if stream.final_sent:
                        return None
                    stream.final_sent = True
                    if stream.error_code or stream.reason == "consumer_disconnected":
                        return _frame(stream, ERROR, {
                            "code": stream.error_code or "STREAM_CLOSED",
                            "message": stream.error_message or stream.reason or "stream closed",
                            "reason": stream.reason,
                            "stats": self._stats_values(stream),
                        })
                    return _frame(stream, END, {
                        "reason": stream.reason,
                        "blob_id": stream.blob_id,
                        "stats": self._stats_values(stream),
                    })
                stream.condition.wait(0.1)

    def _stats_values(self, stream):
        return {"delivered": stream.delivered_frames,
                "dropped": stream.dropped_frames,
                "bytes": stream.delivered_bytes,
                "queue": len(stream.queue),
                "last_latency_ms": stream.last_latency_ms}

    def _stats_header(self, stream):
        header = self._stats_values(stream)
        if stream.first_stats:
            header.update({"stream_id": stream.id, "kind": stream.kind,
                           "direction": stream.direction, "format": stream.format,
                           "mime": stream.mime, "simulated": stream.simulated})
        return header

    def uplink_result_frames(self, stream):
        with stream.condition:
            header = self._stats_header(stream)
            yield _frame(stream, STATS, header)
            yield _frame(stream, END, {
                "reason": "upload_complete", "stats": self._stats_values(stream)})

    # ---- shutdown ---------------------------------------------------------
    def close(self):
        with self._lock:
            if self._closed:
                return
            self._closed = True
            streams = list(self._streams.values())
        for stream in streams:
            if not stream.closed:
                self._finish(stream, "shutdown")
        for stream in streams:
            thread = stream.producer
            if thread is not None and thread.is_alive() and \
                    thread is not threading.current_thread():
                thread.join(timeout=1.5)


class StreamSession:
    """One bound consumer. Closing it ends the stream unless it was detached cleanly."""

    def __init__(self, registry, stream, direction):
        self.registry = registry
        self.stream = stream
        self.direction = direction
        self.consumer = stream.consumer

    def frames(self):
        while True:
            frame = self.registry.next_frame(self.stream)
            if frame is None:
                return
            yield frame

    def close(self):
        self.registry.detach(self)

    def detach(self):
        self.registry.detach(self, stop=False)


__all__ = ["END", "ERROR", "FLAG_SIMULATED", "FRAME", "Frame", "GAP", "HEADER_BYTES",
           "MAX_FRAME_BYTES", "MAGIC", "STATS", "StreamRegistry", "StreamSession",
           "VERSION", "decode_frame"]

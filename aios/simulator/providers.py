"""Reference providers for every hardware component.

These are not the default anywhere. `Core` registers them only when an operator explicitly
asks for simulated hardware, and every reading carries `simulated=True` so a caller cannot
mistake a demo for a device. They exist to exercise the provider contract, the manager and
the later routers without a car.

Camera and audio are deliberately metadata-only here: the frame/stream data plane is P4,
and a simulator that invented plausible JPEGs or PCM would be harder to tell apart from a
real device than one that returns an empty reference.
"""
import base64
import struct
import threading
import time
import uuid
import zlib

from ..infra.errors import require
from ..infra.hardware import describe, media_ref, reading
from ..simulator.vehicle import SimulatedVehicle


def _now_ms():
    return int(time.time() * 1000)


# A real 1x1 JPEG and PNG. The reference provider emits valid containers rather than
# inventing an encoding; the frame header still says `simulated`, so a consumer can
# never mistake the pixels for a camera.
_JPEG_1X1 = base64.b64decode(
    "/9j/4AAQSkZJRgABAQEAYABgAAD/2wBDAP//////////////////////////////////////"
    "////////////////////////////////////////////////2wBDAf//////////////////"
    "//////////////////////////////////////////////////////wAARCAABAAEDASIA"
    "AhEBAxEB/8QAFQABAQAAAAAAAAAAAAAAAAAAAAf/xAAUEAEAAAAAAAAAAAAAAAAAAAAA/9oA"
    "DAMBAAIQAxAAAAF//8QAFBABAAAAAAAAAAAAAAAAAAAAAP/aAAgBAQABBQJ//8QAFBEBAAAA"
    "AAAAAAAAAAAAAAAAAP/aAAgBAwEBPwF//8QAFBEBAAAAAAAAAAAAAAAAAAAAAP/aAAgBAgEB"
    "PwF//8QAFBABAAAAAAAAAAAAAAAAAAAAAP/aAAgBAQAGPwJ//8QAFBABAAAAAAAAAAAAAAAA"
    "AAAAAP/aAAgBAQABPyF//9oADAMBAAIAAwAAABD/xAAUEQEAAAAAAAAAAAAAAAAAAAAA/9oA"
    "CAEDAQE/EB//xAAUEQEAAAAAAAAAAAAAAAAAAAAA/9oACAECAQE/EB//xAAUEAEAAAAAAAAA"
    "AAAAAAAAAAAA/9oACAEBAAE/EB//2Q==")


def _png_1x1():
    def chunk(kind, payload):
        return (struct.pack(">I", len(payload)) + kind + payload +
                struct.pack(">I", zlib.crc32(kind + payload) & 0xffffffff))
    header = struct.pack(">IIBBBBB", 1, 1, 8, 6, 0, 0, 0)
    pixels = zlib.compress(b"\x00\xff\x00\x00\xff", 9)
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header) +
            chunk(b"IDAT", pixels) + chunk(b"IEND", b""))


_PNG_1X1 = _png_1x1()
# An Opus DTX frame: silence, not a fabricated audio program.
_OPUS_SILENCE_20MS = b"\xf8\xff\xfe"


def _capabilities(component, provider="simulator"):
    return [{"component": component, "provider": provider, "protocol": 1,
             "simulated": True,
             "operations": sorted(name.split(".", 1)[1]
                                  for name, spec in describe(component).items()
                                  if spec["component"] == component)}]


class _SimulatedComponent:
    name = "simulator"
    simulated = True
    component = None

    def capabilities(self):
        return _capabilities(self.component, self.name)

    def _reading(self, data, source=None):
        return reading(self.component, self.name, data, _now_ms(),
                       quality="simulated", simulated=True, source=source)


class SimulatedVehicleBus(SimulatedVehicle):
    """The vehicle simulator, extended to the provider contract.

    `SimulatedVehicle` remains the legacy adapter the router already knows. This subclass
    adds the write/subscribe half of the contract and makes concurrent provider calls safe;
    its readings still say `adapter=simulator` and `quality=simulated`.
    """

    simulated = True
    component = "vehicle"

    def __init__(self):
        super().__init__()
        self._lock = threading.RLock()
        self._subscriptions = {}

    def capabilities(self):
        return _capabilities(self.component, self.name)

    def read(self, signal):
        with self._lock:
            return super().read(signal)

    def write(self, signal, value):
        with self._lock:
            return self.update(signal, value)

    def subscribe(self, signals):
        require(isinstance(signals, (list, tuple)) and 0 < len(signals) <= 32,
                "INVALID_ARGUMENT", "signals must be a nonempty list")
        with self._lock:
            for signal in signals:
                require(signal in self.values, "NOT_FOUND", "unknown vehicle signal")
            subscription_id = uuid.uuid4().hex
            self._subscriptions[subscription_id] = tuple(signals)
            return {"id": subscription_id, "signals": list(signals),
                    "initial": {signal: self.read(signal) for signal in signals},
                    "simulated": True}

    def unsubscribe(self, subscription_id):
        with self._lock:
            require(subscription_id in self._subscriptions, "NOT_FOUND",
                    "unknown subscription")
            self._subscriptions.pop(subscription_id)
            return {"unsubscribed": True, "simulated": True}

    def submit_climate(self, temperature):
        with self._lock:
            return super().submit_climate(temperature)

    def command(self, command_id):
        with self._lock:
            return super().command(command_id)

    def confirm(self, command_id, success):
        with self._lock:
            return super().confirm(command_id, success)


class SimulatedCamera(_SimulatedComponent):
    component = "camera"

    def __init__(self):
        self._streams = {}
        self.occupancy = {"driver": True, "front_passenger": False}
        self._lock = threading.Lock()

    def capture(self, options):
        options = options or {}
        width = options.get("width", 640)
        height = options.get("height", 480)
        format = options.get("format", "jpeg")
        require(format in ("jpeg", "png", "nv12"), "INVALID_ARGUMENT",
                "camera capture format must be jpeg, png or nv12")
        require(type(width) is int and 1 <= width <= 8192 and
                type(height) is int and 1 <= height <= 8192,
                "INVALID_ARGUMENT", "invalid camera dimensions")
        reference = media_ref("sim-camera-" + uuid.uuid4().hex,
                              {"jpeg": "image/jpeg", "png": "image/png",
                               "nv12": "video/x-raw"}[format], 0,
                              width=width, height=height)
        return self._reading({"media": reference, "format": format})

    def analyze(self, options):
        return self._reading({"occupancy": dict(self.occupancy)})

    def open_stream(self, options):
        options = options or {}
        format = options.get("format", "jpeg")
        require(format in ("jpeg", "png", "nv12"), "INVALID_ARGUMENT",
                "camera stream format must be jpeg, png or nv12")
        max_fps = options.get("max_fps", 15)
        require(type(max_fps) is int and 1 <= max_fps <= 30,
                "INVALID_ARGUMENT", "max_fps must be 1..30")
        width = options.get("width", 640)
        height = options.get("height", 480)
        require(type(width) is int and 1 <= width <= 8192 and
                type(height) is int and 1 <= height <= 8192,
                "INVALID_ARGUMENT", "invalid camera dimensions")
        if format == "nv12":
            require(width % 2 == 0 and height % 2 == 0, "INVALID_ARGUMENT",
                    "nv12 dimensions must be even")
        stream_id = "sim-camera-stream-" + uuid.uuid4().hex
        handle = {"id": stream_id, "format": format, "max_fps": max_fps,
                  "width": width, "height": height, "sequence": 0,
                  "next_frame": time.monotonic(), "simulated": True}
        with self._lock:
            self._streams[stream_id] = handle
        return dict(handle)

    def read_frame(self, handle, timeout_ms):
        stream_id = handle.get("id") if isinstance(handle, dict) else handle
        with self._lock:
            stream = self._streams.get(stream_id)
            require(stream is not None, "STREAM_CLOSED", "unknown camera stream")
            now = time.monotonic()
            if now < stream["next_frame"]:
                # The caller's deadline is short and the negotiated rate has not arrived
                # yet. This is "no frame", not the end of the stream.
                return None
            stream["next_frame"] = now + 1.0 / stream["max_fps"]
            stream["sequence"] += 1
            sequence = stream["sequence"]
            if stream["format"] == "jpeg":
                payload, mime = _JPEG_1X1, "image/jpeg"
                width = height = 1
            elif stream["format"] == "png":
                payload, mime = _PNG_1X1, "image/png"
                width = height = 1
            else:
                width, height = stream["width"], stream["height"]
                payload = b"\x00" * (width * height * 3 // 2)
                mime = "video/x-raw"
            return {"payload": payload, "mime": mime, "format": stream["format"],
                    "width": width, "height": height, "sequence": sequence,
                    "timestamp_ms": _now_ms(), "simulated": True}

    def close_stream(self, handle):
        stream_id = handle.get("id") if isinstance(handle, dict) else handle
        with self._lock:
            require(self._streams.pop(stream_id, None) is not None, "STREAM_CLOSED",
                    "unknown camera stream")
        return {"closed": True, "simulated": True}


class SimulatedAudioIo(_SimulatedComponent):
    component = "audio"

    def __init__(self):
        self._players = {}
        self._recorders = {}
        self._lock = threading.Lock()

    def _player(self, player_id):
        with self._lock:
            require(player_id in self._players, "NOT_FOUND", "unknown player")
            return self._players[player_id]

    def _recorder(self, recorder_id):
        with self._lock:
            require(recorder_id in self._recorders, "NOT_FOUND", "unknown recorder")
            return self._recorders[recorder_id]

    def open_player(self, options):
        options = options or {}
        player_id = "sim-player-" + uuid.uuid4().hex
        with self._lock:
            self._players[player_id] = {"id": player_id, "state": "open",
                                         "source": options.get("source"),
                                         "volume": 1.0, "simulated": True}
            return dict(self._players[player_id])

    def play(self, player_id):
        self._player(player_id)["state"] = "playing"
        return {"id": player_id, "state": "playing", "simulated": True}

    def pause(self, player_id):
        self._player(player_id)["state"] = "paused"
        return {"id": player_id, "state": "paused", "simulated": True}

    def stop(self, player_id):
        self._player(player_id)["state"] = "stopped"
        return {"id": player_id, "state": "stopped", "simulated": True}

    def seek(self, player_id, position_ms):
        require(type(position_ms) is int and position_ms >= 0, "INVALID_ARGUMENT",
                "position_ms must be non-negative")
        self._player(player_id)["position_ms"] = position_ms
        return {"id": player_id, "position_ms": position_ms, "simulated": True}

    def set_volume(self, player_id, volume):
        require(type(volume) in (int, float) and 0 <= volume <= 1,
                "INVALID_ARGUMENT", "volume must be 0..1")
        self._player(player_id)["volume"] = float(volume)
        return {"id": player_id, "volume": float(volume), "simulated": True}

    def close_player(self, player_id):
        with self._lock:
            require(self._players.pop(player_id, None) is not None, "NOT_FOUND",
                    "unknown player")
        return {"closed": True, "simulated": True}

    def open_recorder(self, options):
        options = options or {}
        format = options.get("format", "pcm16")
        require(format in ("pcm16", "opus"), "INVALID_ARGUMENT",
                "recorder format must be pcm16 or opus")
        sample_rate = options.get("sample_rate", 48000)
        channels = options.get("channels", 1)
        require(type(sample_rate) is int and 8000 <= sample_rate <= 48000,
                "INVALID_ARGUMENT", "sample_rate must be 8000..48000")
        require(type(channels) is int and 1 <= channels <= 2,
                "INVALID_ARGUMENT", "channels must be 1 or 2")
        recorder_id = "sim-recorder-" + uuid.uuid4().hex
        with self._lock:
            self._recorders[recorder_id] = {
                "id": recorder_id, "format": format, "sample_rate": sample_rate,
                "channels": channels, "sequence": 0,
                "next_chunk": time.monotonic(), "simulated": True}
            return dict(self._recorders[recorder_id])

    def read_chunk(self, recorder_id, timeout_ms):
        with self._lock:
            recorder = self._recorders.get(recorder_id)
            require(recorder is not None, "NOT_FOUND", "unknown recorder")
            now = time.monotonic()
            if now < recorder["next_chunk"]:
                return {"payload": b"", "pcm": b"", "simulated": True}
            recorder["next_chunk"] = now + 0.020
            recorder["sequence"] += 1
            if recorder["format"] == "pcm16":
                # 20 ms of digital silence in the requested channel layout.
                frames = recorder["sample_rate"] // 50
                payload = b"\x00\x00" * frames * recorder["channels"]
                mime = "audio/pcm"
            else:
                payload = _OPUS_SILENCE_20MS
                mime = "audio/opus"
            return {"payload": payload, "pcm": payload, "mime": mime,
                    "format": recorder["format"],
                    "sample_rate": recorder["sample_rate"],
                    "channels": recorder["channels"],
                    "sequence": recorder["sequence"], "timestamp_ms": _now_ms(),
                    "simulated": True}

    def close_recorder(self, recorder_id):
        with self._lock:
            require(self._recorders.pop(recorder_id, None) is not None, "NOT_FOUND",
                    "unknown recorder")
        return {"closed": True, "simulated": True}

    def write_player(self, player_id, chunk):
        require(isinstance(chunk, (bytes, bytearray)), "INVALID_ARGUMENT",
                "player chunk must be bytes")
        require(len(chunk) <= 262144, "QUOTA_EXCEEDED",
                "player chunk exceeds 256 KiB")
        self._player(player_id)
        with self._lock:
            player = self._players[player_id]
            player["bytes_written"] = player.get("bytes_written", 0) + len(chunk)
            return {"id": player_id, "written": len(chunk),
                    "bytes_written": player["bytes_written"], "simulated": True}

    def capture(self, options):
        options = options or {}
        duration_ms = options.get("duration_ms", 1000)
        require(type(duration_ms) is int and 1 <= duration_ms <= 10000,
                "INVALID_ARGUMENT", "duration_ms must be 1..10000")
        format = options.get("format", "pcm16")
        require(format in ("pcm16", "opus"), "INVALID_ARGUMENT",
                "audio capture format must be pcm16 or opus")
        reference = media_ref("sim-audio-" + uuid.uuid4().hex,
                              "audio/pcm" if format == "pcm16" else "audio/opus",
                              0, duration_ms=duration_ms)
        return self._reading({"media": reference, "format": format})

    def play_media(self, options):
        options = options or {}
        media_id = options.get("media_id")
        require(isinstance(media_id, str) and 0 < len(media_id) <= 128,
                "INVALID_ARGUMENT", "media_id must be a nonempty string")
        return self._reading({"media_id": media_id, "state": "played",
                              "audio_emitted": False})

    def transcribe(self, content, mime):
        return self._reading({"text": "", "bytes": len(content or b""), "mime": mime})

    def synthesize(self, text):
        return self._reading({"text": text, "audio_emitted": False})


class SimulatedGnss(_SimulatedComponent):
    component = "gnss"

    def __init__(self):
        self._subscriptions = set()

    def get_fix(self):
        return self._reading({"fix": "3d", "latitude": 31.2304, "longitude": 121.4737,
                              "accuracy_m": 5.0, "heading_deg": 0.0, "altitude_m": 4.0,
                              "speed_kph": 0.0, "satellites": 12}, source="nmea")

    def subscribe(self, filter):
        subscription_id = uuid.uuid4().hex
        self._subscriptions.add(subscription_id)
        return {"id": subscription_id, "filter": filter or {}, "simulated": True}

    def unsubscribe(self, subscription_id):
        require(subscription_id in self._subscriptions, "NOT_FOUND",
                "unknown subscription")
        self._subscriptions.discard(subscription_id)
        return {"unsubscribed": True, "simulated": True}

    def read_subscription(self, subscription_id, timeout_ms):
        require(subscription_id in self._subscriptions, "NOT_FOUND",
                "unknown subscription")
        return self.get_fix()


class SimulatedMap(_SimulatedComponent):
    component = "map"

    def route(self, options):
        options = options or {}
        return self._reading({"distance_m": 0, "duration_s": 0, "steps": [],
                              "origin": options.get("origin"),
                              "destination": options.get("destination")})

    def search(self, options):
        options = options or {}
        return self._reading({"results": [], "query": options.get("query")})

    def geocode(self, options):
        options = options or {}
        return self._reading({"results": [], "address": options.get("address")})

    def reverse_geocode(self, options):
        options = options or {}
        return self._reading({"results": [], "latitude": options.get("latitude"),
                              "longitude": options.get("longitude")})


class SimulatedMotion(_SimulatedComponent):
    component = "motion"

    def __init__(self):
        self._subscriptions = set()

    def snapshot(self, options):
        options = options or {}
        maximum = options.get("max_samples", 16)
        require(type(maximum) is int and 1 <= maximum <= 100, "INVALID_ARGUMENT",
                "max_samples must be 1..100")
        sample = {"ax": 0.0, "ay": 0.0, "az": 9.81, "gx": 0.0, "gy": 0.0, "gz": 0.0}
        return self._reading({"samples": [dict(sample) for _ in range(maximum)],
                              "window_ms": options.get("window_ms", 1000),
                              "events": []})

    def subscribe(self, events):
        subscription_id = uuid.uuid4().hex
        self._subscriptions.add(subscription_id)
        return {"id": subscription_id, "events": list(events or []), "simulated": True}

    def unsubscribe(self, subscription_id):
        require(subscription_id in self._subscriptions, "NOT_FOUND",
                "unknown subscription")
        self._subscriptions.discard(subscription_id)
        return {"unsubscribed": True, "simulated": True}

    def read_subscription(self, subscription_id, timeout_ms):
        require(subscription_id in self._subscriptions, "NOT_FOUND",
                "unknown subscription")
        return self.snapshot({"window_ms": 1000, "max_samples": 8})


class SimulatedNetwork(_SimulatedComponent):
    component = "network"

    def __init__(self):
        self._subscriptions = set()

    def status(self, interface=None):
        return self._reading({"interface": interface or "sim0", "link": "ethernet",
                              "online": True, "metered": False, "signal_dbm": None,
                              "roaming": False}, source="simulator")

    def subscribe(self):
        subscription_id = uuid.uuid4().hex
        self._subscriptions.add(subscription_id)
        return {"id": subscription_id, "simulated": True}

    def unsubscribe(self, subscription_id):
        require(subscription_id in self._subscriptions, "NOT_FOUND",
                "unknown subscription")
        self._subscriptions.discard(subscription_id)
        return {"unsubscribed": True, "simulated": True}

    def read_subscription(self, subscription_id, timeout_ms):
        require(subscription_id in self._subscriptions, "NOT_FOUND",
                "unknown subscription")
        return self.status()


def simulated_providers():
    """A fresh set, so two Cores in one process do not share simulated state."""
    return [SimulatedVehicleBus(), SimulatedCamera(), SimulatedAudioIo(), SimulatedGnss(),
            SimulatedMap(), SimulatedMotion(), SimulatedNetwork()]


__all__ = ["SimulatedAudioIo", "SimulatedCamera", "SimulatedGnss", "SimulatedMap",
           "SimulatedMotion", "SimulatedNetwork", "SimulatedVehicleBus",
           "simulated_providers"]

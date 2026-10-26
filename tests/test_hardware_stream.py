"""P4 hardware data plane: frames, gaps, lifecycle and ownership.

The control methods mint handles; `/v1/hardware/stream` carries the bytes. These tests
exercise both halves against the reference providers and a deliberately broken one, and
they pin the invariants that make a stream safe: bounded queues, lease/foreground
termination, cross-installation isolation, and a terminal frame that says why.
"""
import json
import struct
import tempfile
import threading
import time
import unittest
from http.client import HTTPConnection
from pathlib import Path

from aios.agent.tools.registry import PLATFORM_TOOLS
from aios.control.core import Core
from aios.control.streams import (END, ERROR, FLAG_SIMULATED, FRAME, GAP, HEADER_BYTES,
                                  MAX_FRAME_BYTES, STATS, Frame, decode_frame)
from aios.interface.http import Server
from aios.infra.errors import AiosError
from aios.sdk.client import Client
from tests.test_core import ADMIN, manifest

GRANTS = ["camera.frame.read", "audio.record", "audio.play", "media.read",
          "media.write", "gnss.read", "motion.read", "network.link.read"]


def read_exact(response, size):
    chunks, remaining = [], size
    while remaining:
        chunk = response.read(remaining)
        if not chunk:
            return None
        chunks.append(chunk)
        remaining -= len(chunk)
    return b"".join(chunks)


def read_frames(response):
    frames = []
    while True:
        raw = read_exact(response, HEADER_BYTES)
        if raw is None:
            break
        _magic, _version, _kind, _flags, header_len, _seq, _ts, payload_len = \
            struct.unpack("!4sBBBB I Q I", raw)
        rest = read_exact(response, header_len + payload_len)
        if rest is None:
            raise AssertionError("stream ended inside a frame")
        frame = decode_frame(raw + rest)
        frames.append(frame)
        if frame.type in (END, ERROR):
            break
    return frames


class OversizeCamera:
    """A provider that violates the per-frame limit; the control plane must stop it."""

    name = "oversize"
    simulated = True
    component = "camera"

    def capabilities(self):
        return [{"component": "camera", "provider": self.name, "protocol": 1,
                 "simulated": True, "operations": ["open_stream", "read_frame",
                                                   "close_stream"]}]

    def open_stream(self, options):
        return {"id": "oversize-stream"}

    def read_frame(self, handle, timeout_ms):
        return {"payload": b"x" * (MAX_FRAME_BYTES + 1), "mime": "image/jpeg",
                "timestamp_ms": int(time.time() * 1000), "simulated": True}

    def close_stream(self, handle):
        return {"closed": True, "simulated": True}


class StreamCase(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.core = Core(Path(self.temp.name) / "core.db", ADMIN, simulate_hardware=True)
        self.addCleanup(self.core.close)
        self.server = Server(("127.0.0.1", 0), self.core)
        self.thread = threading.Thread(target=self.server.serve_forever)
        self.thread.start()
        self.addCleanup(self._stop_server)
        self.endpoint = "http://127.0.0.1:%d" % self.server.server_port
        self.tokens = {}

    def _stop_server(self):
        self.server.shutdown()
        self.thread.join()
        self.server.server_close()

    def install(self, name, permissions=None):
        m = manifest("com.example." + name,
                     GRANTS if permissions is None else permissions)
        token = self.core.dispatch(ADMIN, "admin.apps.install",
                                   {"manifest": m, "grants": m["permissions"]})["token"]
        self.core.dispatch(token, "app.transition", {"state": "foreground"})
        self.tokens[name] = token
        return token

    def call(self, app, method, params=None, **fields):
        self.assertFalse(params is not None and fields)
        return self.core.dispatch(self.tokens[app], method,
                                  params if params is not None else fields)

    def lease(self, app, resource, ttl_ms=30000):
        return self.call(app, "resource.acquire", resource=resource, ttl_ms=ttl_ms)

    def http_frames(self, token, stream_id, direction="downlink"):
        connection = HTTPConnection("127.0.0.1", self.server.server_port, timeout=20)
        connection.request("POST", "/v1/hardware/stream",
                           json.dumps({"stream_id": stream_id, "direction": direction}),
                           {"Content-Type": "application/json",
                            "Authorization": "Bearer " + token})
        response = connection.getresponse()
        self.assertEqual(response.status, 200)
        self.assertEqual(response.getheader("Content-Type"), "application/x-aios-frames")
        self.assertEqual(response.getheader("Transfer-Encoding"), "chunked")
        try:
            return read_frames(response)
        finally:
            connection.close()

    def direct_frames(self, token, stream_id, direction="downlink"):
        session = self.core.open_hardware_stream(
            token, {"stream_id": stream_id, "direction": direction})
        try:
            return list(session.frames())
        finally:
            session.close()

    def start_camera(self, app="camera", **options):
        lease = self.lease(app, "camera.frame")
        params = {"lease_id": lease["id"], "format": "png", "max_fps": 30,
                  "max_duration_ms": 400}
        params.update(options)
        return self.call(app, "camera.stream.start", params)


class CameraStreamTests(StreamCase):
    def test_frames_are_ordered_and_terminate_with_end(self):
        token = self.install("camera")
        descriptor = self.start_camera()
        frames = self.http_frames(token, descriptor["stream_id"])
        self.assertEqual(frames[0].type, STATS)
        self.assertEqual(frames[0].header["stream_id"], descriptor["stream_id"])
        self.assertEqual(frames[0].header["kind"], "camera")
        self.assertEqual(frames[-1].type, END)
        self.assertEqual(frames[-1].header["reason"], "duration")
        data = [frame for frame in frames if frame.type == FRAME]
        self.assertTrue(data)
        self.assertEqual([frame.sequence for frame in data],
                         sorted(frame.sequence for frame in data))
        self.assertEqual(len({frame.sequence for frame in data}), len(data))
        self.assertTrue(all(frame.payload.startswith(b"\x89PNG\r\n\x1a\n")
                            for frame in data))
        self.assertTrue(all(frame.flags & FLAG_SIMULATED for frame in data))
        stats = self.call("camera", "stream.stats", stream_id=descriptor["stream_id"])
        self.assertEqual(stats["delivered"], len(data))
        self.assertEqual(stats["state"], "closed")
        self.assertNotIn("handle", stats)

    def test_a_slow_consumer_gets_a_gap_not_an_unbounded_queue(self):
        token = self.install("slow")
        descriptor = self.start_camera("slow", max_duration_ms=900)
        # Do not attach yet: the producer keeps only two frames and accounts for the
        # rest as dropped. The provider is never blocked by the consumer.
        time.sleep(0.35)
        frames = self.direct_frames(token, descriptor["stream_id"])
        gaps = [frame for frame in frames if frame.type == GAP]
        self.assertTrue(gaps, "expected at least one gap frame")
        self.assertGreater(gaps[0].header["dropped"], 0)
        stats = self.call("slow", "stream.stats", stream_id=descriptor["stream_id"])
        self.assertGreater(stats["dropped"], 0)
        self.assertLessEqual(stats["queued"], 2)

    def test_lease_expiry_terminates_an_open_stream(self):
        token = self.install("lease")
        lease = self.lease("lease", "camera.frame", ttl_ms=200)
        descriptor = self.call("lease", "camera.stream.start",
                               {"lease_id": lease["id"], "format": "png",
                                "max_fps": 30, "max_duration_ms": 5000})
        frames = self.direct_frames(token, descriptor["stream_id"])
        self.assertEqual(frames[-1].type, ERROR)
        self.assertEqual(frames[-1].header["code"], "LEASE_INVALID")
        # Whether the scheduler's sweep removed the lease before the producer checked
        # is a race between two correct observers; both reasons are the same fact.
        self.assertIn(frames[-1].header["reason"], ("lease_expired", "lease_revoked"))

    def test_background_terminates_camera_but_not_before_it_started(self):
        token = self.install("background")
        descriptor = self.start_camera("background", max_duration_ms=5000)
        session = self.core.open_hardware_stream(
            token, {"stream_id": descriptor["stream_id"], "direction": "downlink"})
        try:
            self.core.dispatch(token, "app.transition", {"state": "background"})
            frames = list(session.frames())
        finally:
            session.close()
        self.assertEqual(frames[-1].type, ERROR)
        self.assertEqual(frames[-1].header["reason"], "background")
        with self.assertRaises(AiosError) as caught:
            self.call("background", "camera.stream.start",
                      {"lease_id": "unused", "max_duration_ms": 1000})
        self.assertEqual(caught.exception.code, "INVALID_STATE", caught.exception.message)

    def test_an_oversize_frame_becomes_an_error_frame(self):
        token = self.install("oversize")
        self.core.hal.register("camera", OversizeCamera(), name="oversize",
                               priority=100)
        descriptor = self.start_camera("oversize", max_duration_ms=3000)
        frames = self.direct_frames(token, descriptor["stream_id"])
        self.assertEqual(frames[-1].type, ERROR)
        self.assertEqual(frames[-1].header["code"], "STREAM_OVERFLOW")

    def test_cross_installation_stream_ids_are_not_found(self):
        owner = self.install("owner")
        stranger = self.install("stranger")
        descriptor = self.start_camera("owner")
        with self.assertRaises(AiosError) as caught:
            self.core.open_hardware_stream(
                stranger, {"stream_id": descriptor["stream_id"],
                           "direction": "downlink"})
        self.assertEqual(caught.exception.code, "NOT_FOUND")
        with self.assertRaises(AiosError) as caught:
            self.call("stranger", "stream.stats", stream_id=descriptor["stream_id"])
        self.assertEqual(caught.exception.code, "NOT_FOUND")
        self.core.streams._finish(self.core.streams._owned(
            self.core._authenticate(owner), descriptor["stream_id"]), "stopped")

    def test_wrong_direction_and_a_second_consumer_are_refused(self):
        token = self.install("camera")
        descriptor = self.start_camera(max_duration_ms=2000)
        session = self.core.open_hardware_stream(
            token, {"stream_id": descriptor["stream_id"], "direction": "downlink"})
        try:
            with self.assertRaises(AiosError) as caught:
                self.core.open_hardware_stream(
                    token, {"stream_id": descriptor["stream_id"],
                            "direction": "downlink"})
            self.assertEqual(caught.exception.code, "RESOURCE_BUSY")
            with self.assertRaises(AiosError) as caught:
                self.core.open_hardware_stream(
                    token, {"stream_id": descriptor["stream_id"],
                            "direction": "uplink"})
            self.assertEqual(caught.exception.code, "INVALID_ARGUMENT")
        finally:
            session.close()

    def test_the_http_endpoint_requires_a_credential(self):
        connection = HTTPConnection("127.0.0.1", self.server.server_port, timeout=10)
        connection.request("POST", "/v1/hardware/stream",
                           json.dumps({"stream_id": "x", "direction": "downlink"}),
                           {"Content-Type": "application/json"})
        response = connection.getresponse()
        body = json.loads(response.read(65536))
        connection.close()
        self.assertEqual(response.status, 401)
        self.assertEqual(body["error"]["code"], "UNAUTHENTICATED")

    def test_the_python_sdk_iterates_the_same_frames(self):
        token = self.install("sdk")
        lease = self.lease("sdk", "camera.frame")
        client = Client(self.endpoint, token)
        with client.camera.stream(lease["id"], format="png", max_fps=30,
                                  max_duration_ms=300) as stream:
            frames = list(stream)
        self.assertEqual(frames[0].type, STATS)
        self.assertEqual(frames[-1].type, END)
        self.assertTrue([frame for frame in frames if frame.type == FRAME])
        self.assertFalse([frame for frame in frames if frame.type == ERROR])

    def test_stream_methods_are_not_agent_tools(self):
        for method in ("camera.stream.start", "camera.stream.stop",
                       "audio.recorder.start", "audio.recorder.stop",
                       "audio.player.open", "audio.player.play", "gnss.subscribe",
                       "motion.subscribe", "network.link.subscribe"):
            self.assertNotIn(method, PLATFORM_TOOLS)


class RecorderPlayerTests(StreamCase):
    def test_opus_recording_can_be_retained_as_a_blob(self):
        self.install("recorder")
        lease = self.lease("recorder", "audio.input")
        descriptor = self.call("recorder", "audio.recorder.start",
                               {"lease_id": lease["id"], "format": "opus",
                                "max_duration_ms": 3000})
        time.sleep(0.15)
        stopped = self.call("recorder", "audio.recorder.stop",
                            stream_id=descriptor["stream_id"], retain=True)
        self.assertTrue(stopped["blob_id"].startswith("media."))
        blob = self.call("recorder", "media.get", media_id=stopped["blob_id"])
        self.assertEqual(blob["mime"], "audio/opus")
        self.assertGreater(blob["bytes"], 0)

    def test_raw_pcm_is_not_persisted(self):
        self.install("raw")
        lease = self.lease("raw", "audio.input")
        descriptor = self.call("raw", "audio.recorder.start",
                               {"lease_id": lease["id"], "format": "pcm16",
                                "max_duration_ms": 3000})
        time.sleep(0.1)
        with self.assertRaises(AiosError) as caught:
            self.call("raw", "audio.recorder.stop",
                      stream_id=descriptor["stream_id"], retain=True)
        self.assertEqual(caught.exception.code, "NOT_SUPPORTED")

    def test_player_controls_and_upload_are_owner_scoped(self):
        self.install("player")
        self.install("stranger")
        speaker = self.lease("player", "audio.output")
        opened = self.call("player", "audio.player.open",
                           {"lease_id": speaker["id"],
                            "source": {"kind": "upload"}})
        self.assertTrue(opened["upload"])
        session = self.core.open_hardware_stream(
            self.tokens["player"], {"stream_id": opened["stream_id"],
                                    "direction": "uplink"})
        try:
            answer = self.core.streams.write_upload(session.stream, b"\x00" * 120)
            self.assertEqual(answer["written"], 120)
            played = self.call("player", "audio.player.play",
                               player_id=opened["player_id"])
            self.assertEqual(played["state"], "playing")
            self.call("player", "audio.player.pause", player_id=opened["player_id"])
            self.call("player", "audio.player.seek", player_id=opened["player_id"],
                      position_ms=10)
            volume = self.call("player", "audio.player.volume",
                               player_id=opened["player_id"], volume=0.4)
            self.assertEqual(volume["state"], "volume")
            stats = self.call("player", "stream.stats", stream_id=opened["stream_id"])
            self.assertEqual((stats["delivered"], stats["bytes"]), (1, 120))
            with self.assertRaises(AiosError) as caught:
                self.call("stranger", "audio.player.play",
                          player_id=opened["player_id"])
            self.assertEqual(caught.exception.code, "NOT_FOUND")
        finally:
            session.detach()
        closed = self.call("player", "audio.player.close",
                           player_id=opened["player_id"])
        self.assertEqual(closed["state"], "closed")

    def test_a_media_source_player_does_not_accept_an_upload(self):
        self.install("media-player")
        speaker = self.lease("media-player", "audio.output")
        blob = self.call("media-player", "media.put", name="tone.mp3",
                         mime="audio/mpeg", content_base64="aGVsbG8=")
        opened = self.call("media-player", "audio.player.open",
                           {"lease_id": speaker["id"],
                            "source": {"kind": "media", "media_id": blob["media_id"]}})
        self.assertFalse(opened["upload"])
        with self.assertRaises(AiosError) as caught:
            self.core.open_hardware_stream(
                self.tokens["media-player"], {"stream_id": opened["stream_id"],
                                              "direction": "uplink"})
        self.assertEqual(caught.exception.code, "INVALID_ARGUMENT")
        self.call("media-player", "audio.player.close", player_id=opened["player_id"])

    def test_http_uplink_accepts_framed_chunks(self):
        self.install("uploader")
        speaker = self.lease("uploader", "audio.output")
        opened = self.call("uploader", "audio.player.open",
                           {"lease_id": speaker["id"],
                            "source": {"kind": "upload"}})
        connection = HTTPConnection("127.0.0.1", self.server.server_port, timeout=20)
        connection.putrequest("POST", "/v1/hardware/stream")
        connection.putheader("Authorization", "Bearer " + self.tokens["uploader"])
        connection.putheader("Content-Type", "application/json")
        connection.putheader("Transfer-Encoding", "chunked")
        connection.endheaders()

        def chunk(payload):
            connection.send(("%x\r\n" % len(payload)).encode() + payload + b"\r\n")

        chunk(json.dumps({"stream_id": opened["stream_id"],
                          "direction": "uplink"}).encode())
        chunk(Frame(FRAME, 1, int(time.time() * 1000),
                    {"mime": "audio/pcm", "bytes": 80},
                    b"\x01" * 80).encode())
        connection.send(b"0\r\n\r\n")
        response = connection.getresponse()
        self.assertEqual(response.status, 200)
        frames = read_frames(response)
        connection.close()
        self.assertEqual(frames[-1].type, END, frames[-1].header)
        self.assertEqual(frames[-1].header["reason"], "upload_complete")
        self.assertEqual(frames[-1].header["stats"]["bytes"], 80)
        stats = self.call("uploader", "stream.stats", stream_id=opened["stream_id"])
        self.assertEqual(stats["bytes"], 80)
        self.call("uploader", "audio.player.close", player_id=opened["player_id"])

    def test_player_lease_expiry_terminates_the_stream(self):
        self.install("expiring-player")
        speaker = self.lease("expiring-player", "audio.output", ttl_ms=200)
        opened = self.call("expiring-player", "audio.player.open",
                           {"lease_id": speaker["id"],
                            "source": {"kind": "upload"}})
        # The player has no producer of its own; the next control call observes the
        # expired lease. Close must still work, because that is what releases the handle.
        time.sleep(0.3)
        with self.assertRaises(AiosError) as caught:
            self.call("expiring-player", "audio.player.play",
                      player_id=opened["player_id"])
        self.assertEqual(caught.exception.code, "LEASE_INVALID")
        self.call("expiring-player", "audio.player.close",
                  player_id=opened["player_id"])


class SubscriptionTests(StreamCase):
    def test_gnss_subscription_streams_simulated_readings(self):
        token = self.install("gnss")
        descriptor = self.call("gnss", "gnss.subscribe",
                               {"interval_ms": 100, "max_duration_ms": 400})
        frames = self.direct_frames(token, descriptor["stream_id"])
        data = [frame for frame in frames if frame.type == FRAME]
        self.assertTrue(data)
        for frame in data:
            reading = json.loads(frame.payload)
            self.assertEqual(reading["component"], "gnss")
            self.assertEqual(reading["quality"], "simulated")
        self.assertEqual(frames[-1].type, END)
        self.assertEqual(frames[-1].header["reason"], "duration")

    def test_unsubscribe_ends_the_stream_and_is_owner_scoped(self):
        self.install("motion")
        self.install("stranger")
        descriptor = self.call("motion", "motion.subscribe",
                               {"interval_ms": 100, "max_duration_ms": 3000})
        time.sleep(0.1)
        with self.assertRaises(AiosError) as caught:
            self.call("stranger", "motion.unsubscribe",
                      stream_id=descriptor["stream_id"])
        self.assertEqual(caught.exception.code, "NOT_FOUND")
        stopped = self.call("motion", "motion.unsubscribe",
                            stream_id=descriptor["stream_id"])
        self.assertEqual(stopped["reason"], "unsubscribed")
        self.assertEqual(stopped["state"], "closed")

    def test_all_shared_subscriptions_are_routed(self):
        self.install("links")
        for method, component in (("gnss.subscribe", "gnss"),
                                  ("motion.subscribe", "motion"),
                                  ("network.link.subscribe", "network")):
            descriptor = self.call("links", method,
                                   {"interval_ms": 100, "max_duration_ms": 300})
            self.assertEqual(descriptor["component"], component)
            self.assertEqual(descriptor["direction"], "downlink")
            unsubscribe = {"gnss": "gnss.unsubscribe",
                           "motion": "motion.unsubscribe",
                           "network": "network.link.unsubscribe"}[component]
            self.call("links", unsubscribe, stream_id=descriptor["stream_id"])


if __name__ == "__main__":
    unittest.main()

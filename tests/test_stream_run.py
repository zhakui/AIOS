"""Run-level SSE: /v1/stream with a run_id streams the retained run trace.

The stream is not a second event pipeline. It reads ``run.events`` (same visibility,
same redaction, same cursor), replays what a late caller missed, and says ``lagged``
when the 200-event retention cap has already trimmed the requested range.
"""
import json
import tempfile
import threading
import unittest
from http.client import HTTPConnection
from pathlib import Path

from aios.control.core import Core
from aios.interface.http import Server
from aios.sdk.client import Client
from tests.test_core import ADMIN, manifest, wait_settled


class RunStreamTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.core = Core(Path(self.temp.name) / "core.db", ADMIN, simulate_vehicle=True)
        self.server = Server(("127.0.0.1", 0), self.core)
        self.thread = threading.Thread(target=self.server.serve_forever)
        self.thread.start()
        self.endpoint = "http://127.0.0.1:%d" % self.server.server_port
        installed = self.core.dispatch(ADMIN, "admin.apps.install",
                                       {"manifest": manifest(), "grants": manifest()["permissions"]})
        self.token = installed["token"]
        self.core.dispatch(self.token, "app.transition", {"state": "foreground"})

    def tearDown(self):
        self.server.shutdown()
        self.thread.join()
        self.server.server_close()
        self.core.close()
        self.temp.cleanup()

    def _run(self, key="stream-run", prompt="hello"):
        run = self.core.dispatch(self.token, "run.submit", {
            "kind": "model", "request": {"prompt": prompt, "idempotency_key": key}})
        return wait_settled(
            self.core,
            lambda: self.core.dispatch(self.token, "run.get", {"run_id": run["id"]}),
            ("succeeded", "failed", "cancelled", "timed_out", "interrupted"),
            what=run["id"])

    def _open(self, body, token=None):
        connection = HTTPConnection("127.0.0.1", self.server.server_port, timeout=20)
        connection.request("POST", "/v1/stream", json.dumps(body).encode(),
                           {"Content-Type": "application/json",
                            "Authorization": "Bearer " + (token or self.token)})
        return connection

    def _frames(self, connection):
        response = connection.getresponse()
        frames, event, buffer = [], None, b""
        while True:
            chunk = response.read1(4096)
            if not chunk:
                break
            buffer += chunk
            while b"\n\n" in buffer:
                block, buffer = buffer.split(b"\n\n", 1)
                name = data = None
                for line in block.decode("utf-8", "replace").splitlines():
                    if line.startswith("event: "):
                        name = line[7:]
                    elif line.startswith("data: "):
                        data = json.loads(line[6:])
                if name:
                    frames.append((name, data))
                    if name == "done":
                        connection.close()
                        return frames
        connection.close()
        return frames

    def _polled(self, run_id):
        return self.core.dispatch(self.token, "run.events",
                                  {"run_id": run_id, "cursor": 0})["events"]

    def test_a_late_stream_replays_the_run_trace_then_done(self):
        row = self._run()
        frames = self._frames(self._open({"run_id": row["id"]}))
        streamed = [data for name, data in frames if name == "run"]
        self.assertEqual([event["type"] for event in streamed],
                         [event["type"] for event in self._polled(row["id"])])
        done = [data for name, data in frames if name == "done"][0]
        self.assertEqual(done["state"], "succeeded")
        self.assertEqual(done["id"], row["id"])

    def test_cursor_resumes_after_the_events_already_seen(self):
        row = self._run("cursor-run")
        page = self._polled(row["id"])
        cursor = page[0]["cursor"]
        frames = self._frames(self._open({"run_id": row["id"], "cursor": cursor}))
        streamed = [data["cursor"] for name, data in frames if name == "run"]
        self.assertTrue(streamed)
        self.assertGreater(min(streamed), cursor)
        self.assertEqual(streamed, [event["cursor"] for event in page[1:]])

    def test_a_foreign_run_is_not_found_before_frames_start(self):
        other = self.core.dispatch(ADMIN, "admin.apps.install", {
            "manifest": manifest("com.example.other"),
            "grants": manifest()["permissions"], "user_id": "driver"})["token"]
        self.core.dispatch(other, "app.transition", {"state": "foreground"})
        foreign = self.core.dispatch(other, "run.submit", {
            "kind": "model", "request": {"prompt": "secret",
                                         "idempotency_key": "foreign-run"}})
        connection = self._open({"run_id": foreign["id"]})
        response = connection.getresponse()
        body = json.loads(response.read(65536))
        connection.close()
        self.assertEqual(response.status, 404)
        self.assertEqual(body["error"]["code"], "NOT_FOUND")

    def test_exactly_one_of_task_id_and_run_id_is_required(self):
        for body in ({}, {"task_id": "t", "run_id": "r"}):
            connection = self._open(body)
            response = connection.getresponse()
            payload = json.loads(response.read(65536))
            connection.close()
            self.assertEqual(response.status, 400)
            self.assertEqual(payload["error"]["code"], "INVALID_ARGUMENT")

    def test_cursor_must_be_a_non_negative_integer(self):
        row = self._run("bad-cursor")
        connection = self._open({"run_id": row["id"], "cursor": -1})
        response = connection.getresponse()
        body = json.loads(response.read(65536))
        connection.close()
        self.assertEqual(response.status, 400)
        self.assertEqual(body["error"]["code"], "INVALID_ARGUMENT")

    def test_the_sdk_stream_yields_the_same_events(self):
        row = self._run("sdk-stream")
        client = Client(self.endpoint, self.token)
        frames = list(client.runs.stream(row["id"], timeout=20))
        streamed = [frame["data"] for frame in frames if frame["event"] == "run"]
        self.assertEqual([event["type"] for event in streamed],
                         [event["type"] for event in self._polled(row["id"])])
        self.assertEqual(frames[-1]["event"], "done")
        self.assertEqual(frames[-1]["data"]["state"], "succeeded")

    def test_a_trimmed_range_emits_one_lagged_frame(self):
        row = self._run("trimmed")
        # 250 more events on the same tree pushes the oldest out of the 200-event cap.
        for index in range(250):
            self.core.platform.runs.event(row["id"], "loop.progress",
                                          {"phase": "fill", "index": index})
        frames = self._frames(self._open({"run_id": row["id"], "cursor": 0}))
        lagged = [data for name, data in frames if name == "lagged"]
        self.assertEqual(len(lagged), 1)
        self.assertGreater(lagged[0]["first_available"], 1)
        self.assertEqual(lagged[0]["resume_hint"], "run.events")
        self.assertTrue([name for name, _data in frames if name == "run"])
        self.assertEqual(frames[-1][0], "done")


if __name__ == "__main__":
    unittest.main()

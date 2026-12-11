"""SSE data plane (DDS-045): /v1/stream frames come from the events table, not a second stream.

The stream is checked against the polled stream (`events.poll`): same task deltas, same
ownership rules, same terminal frame. Nothing here contacts a real model - the fixture
backend streams deterministically.
"""
import json
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from http.client import HTTPConnection
from pathlib import Path

from aios.control.core import Core
from aios.interface.http import Server
from aios.sdk.client import Client
from tests.test_core import ADMIN, manifest, wait_settled


class HeldBackend:
    """A streaming backend that holds its first chunk until the caller releases it.

    The fixture settles a task in a single dispatch, so a stream opened even one
    dispatch later sees an already-terminal task and no deltas - fine for the terminal
    tests, fatal for the frame-order ones. Holding the chunk makes the streaming case
    deterministic regardless of machine load.
    """
    name = "held"
    revision = "held-1"
    capabilities = frozenset({"generation"})
    max_output_tokens = 65536

    def __init__(self):
        self.gate = threading.Event()

    def output_limit(self, max_tokens=None):
        return max_tokens

    def generate(self, prompt, max_tokens=None, timeout=30):
        return {"text": "[AIOS held] " + prompt, "model": "held", "backend": self.name,
                "simulated": True, "finish_reason": "stop"}

    def generate_messages(self, messages, max_tokens=None, timeout=30):
        return self.generate(messages[-1]["content"], max_tokens, timeout)

    def stream_generate(self, messages, max_tokens, timeout, reasoning_effort=None):
        text = self.generate_messages(messages, max_tokens, timeout)["text"]
        # Two chunks, split mid-text, with the first one held: the stream must be open
        # (already polling) before the platform writes the first delta event.
        if not self.gate.wait(timeout=30):
            raise TimeoutError("stream test never released the first chunk")
        yield text[:12]
        yield text[12:]

    def agent_step(self, messages, tools, max_tokens, timeout, reasoning_effort=None):
        return {**self.generate_messages(messages, max_tokens, timeout), "tool_calls": []}


class StreamTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.backend = HeldBackend()
        self.core = Core(Path(self.temp.name) / "core.db", ADMIN, simulate_vehicle=True,
                         backend=self.backend)
        self.server = Server(("127.0.0.1", 0), self.core)
        self.thread = threading.Thread(target=self.server.serve_forever)
        self.thread.start()
        self.endpoint = f"http://127.0.0.1:{self.server.server_port}"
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

    def open_stream(self, body, token=None):
        connection = HTTPConnection("127.0.0.1", self.server.server_port, timeout=20)
        connection.request("POST", "/v1/stream", json.dumps(body).encode(),
                           {"Content-Type": "application/json",
                            "Authorization": "Bearer " + (token or self.token)})
        return connection

    def frames(self, connection):
        """Parse SSE frames until the connection closes (or the done frame arrives)."""
        frames = []
        event = None
        buffer = b""
        response = connection.getresponse()
        while True:
            chunk = response.read1(4096)
            if not chunk:
                break
            buffer += chunk
            while b"\n\n" in buffer:
                block, buffer = buffer.split(b"\n\n", 1)
                name, data = None, None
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

    def test_sse_stream_ordered_frames_and_done(self):
        _app, task = self.core.submit_chat(
            self.token, {"messages": [{"role": "user", "content": "hello"}],
                         "idempotency_key": "s1", "stream": True})
        connection = self.open_stream({"task_id": task["id"]})
        # The backend holds its first chunk until the stream is open, so the task cannot
        # settle (and degrade to an immediate done) before any delta was streamed.
        self.backend.gate.set()
        frames = self.frames(connection)
        deltas = [data["text"] for name, data in frames if name == "delta"]
        self.assertTrue(deltas)
        done = [data for name, data in frames if name == "done"][0]
        self.assertEqual(done["state"], "succeeded")
        # The streamed deltas concatenate to the final text the task reports.
        self.assertEqual("".join(deltas), done["result"]["text"])

    def test_stream_frames_match_the_polled_stream(self):
        _app, task = self.core.submit_chat(
            self.token, {"messages": [{"role": "user", "content": "hello"}],
                         "idempotency_key": "s2", "stream": True})
        connection = self.open_stream({"task_id": task["id"]})
        self.backend.gate.set()
        frames = self.frames(connection)
        polled = self.core.dispatch(self.token, "events.poll", {"cursor": 0})
        poll_deltas = [event["data"]["text"] for event in polled["events"]
                       if event["type"] == "task.delta" and event["data"]["task_id"] == task["id"]]
        stream_deltas = [data["text"] for name, data in frames if name == "delta"]
        self.assertEqual(stream_deltas, poll_deltas)

    def test_late_stream_of_a_settled_task_replays_deltas_then_done(self):
        # The defect this pins (DDS-055): a stream opened after the task settled used to
        # answer with the terminal frame alone - a streaming caller that arrives late saw
        # less than a polling caller did. The replay makes "one frame sequence, two
        # transports" hold regardless of when the stream opened.
        _app, task = self.core.submit_chat(
            self.token, {"messages": [{"role": "user", "content": "hello"}],
                         "idempotency_key": "s4", "stream": True})
        self.backend.gate.set()
        for _ in wait_settled(self.core, lambda: self.core.dispatch(
                self.token, "task.get", {"task_id": task["id"]}), what="streamed task"):
            pass
        frames = self.frames(self.open_stream({"task_id": task["id"]}))
        deltas = [data["text"] for name, data in frames if name == "delta"]
        self.assertEqual(deltas, ["[AIOS held] ", "hello"])
        done = [data for name, data in frames if name == "done"][0]
        self.assertEqual(done["state"], "succeeded")
        self.assertEqual("".join(deltas), done["result"]["text"])

    def test_stream_of_another_users_task_is_refused(self):
        other = self.core.dispatch(ADMIN, "admin.apps.install",
                                   {"manifest": manifest("com.example.other"),
                                    "grants": manifest()["permissions"], "user_id": "driver"})["token"]
        self.core.dispatch(other, "app.transition", {"state": "foreground"})
        _app, foreign = self.core.submit_chat(
            other, {"messages": [{"role": "user", "content": "secret"}],
                    "idempotency_key": "s3"})
        connection = self.open_stream({"task_id": foreign["id"]})
        response = connection.getresponse()
        body = json.loads(response.read(65536))
        connection.close()
        # The same task.get ownership rule as /v1/rpc: a task that is not the caller's
        # is "not found" - a 403 would confirm to a stranger that the task exists.
        self.assertEqual(response.status, 404)
        self.assertEqual(body["error"]["code"], "NOT_FOUND")

    def test_stream_without_credential_is_401(self):
        connection = HTTPConnection("127.0.0.1", self.server.server_port, timeout=10)
        connection.request("POST", "/v1/stream", json.dumps({"task_id": "x"}).encode(),
                           {"Content-Type": "application/json"})
        response = connection.getresponse()
        body = json.loads(response.read(65536))
        self.assertEqual(response.status, 401)
        self.assertEqual(body["error"]["code"], "UNAUTHENTICATED")
        connection.close()

    def test_stream_of_a_terminal_task_returns_done_immediately(self):
        completion = self.core.dispatch(
            self.token, "ai.generate",
            {"messages": [{"role": "user", "content": "hi"}],
             "idempotency_key": "s4"})
        task_id = completion["aios_task_id"]
        wait_settled(self.core, lambda: self.core.dispatch(
            self.token, "task.get", {"task_id": task_id}))
        frames = self.frames(self.open_stream({"task_id": task_id}))
        self.assertEqual([name for name, _data in frames], ["done"])
        self.assertEqual(frames[0][1]["state"], "succeeded")


if __name__ == "__main__":
    unittest.main()

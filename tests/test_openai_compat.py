"""`POST /v1/chat/completions`: the OpenAI SDK's wire, end to end.

These tests speak HTTP directly (no `openai` package required) so they pin the
protocol a third-party SDK sees: status codes, the error object, the SSE frame
sequence and the `[DONE]` sentinel. The companion `test_openai_sdk.py` runs the
same path through the real SDK when it is installed.
"""
import base64
import json
import socket
import struct
import tempfile
import threading
import time
import unittest
from http.client import HTTPConnection
from pathlib import Path

from aios.control.core import Core
from aios.interface import openai as openai_wire
from aios.interface.http import Server
from tests.test_core import ADMIN, PERMISSIONS, manifest

TINY_PNG = ("data:image/png;base64," +
            base64.b64encode(b"\x89PNG\r\n\x1a\n" + b"\x00" * 32).decode())

WEATHER_TOOL = {
    "type": "function",
    "function": {
        "name": "get_weather",
        "description": "Look up the weather",
        "parameters": {"type": "object",
                       "properties": {"city": {"type": "string"}},
                       "required": ["city"]},
    },
}


class ChatBackend:
    """A backend that returns whatever the test asked for, with real usage."""

    name = "compat-chat"
    model = "compat-chat-1"
    revision = "compat-chat-r1"
    max_output_tokens = 4096
    capabilities = frozenset({"generation", "sampling", "structured_output",
                              "tool_calling", "vision", "embedding"})

    def __init__(self):
        self.text = "hello from the model"
        self.schema_text = '{"answer":"ok"}'
        self.first = threading.Event()
        # Open by default: an ordinary stream must finish. The disconnect test clears
        # it so the model stays busy while the client goes away.
        self.release = threading.Event()
        self.release.set()

    def generate_messages(self, messages, max_tokens=None, timeout=60.0,
                          reasoning_effort=None, sampling=None, response_format=None):
        text = self.text
        if response_format is not None:
            text = self.schema_text
        return {"text": text, "model": self.model, "backend": self.name,
                "simulated": False, "finish_reason": "stop",
                "usage": {"prompt_tokens": 7, "completion_tokens": 3,
                          "total_tokens": 10}}

    def agent_step(self, messages, tools, max_tokens=None, timeout=60.0,
                   reasoning_effort=None, sampling=None, response_format=None,
                   tool_choice=None, parallel_tool_calls=None):
        return {"text": "", "model": self.model, "backend": self.name,
                "simulated": False, "finish_reason": "tool_calls",
                "tool_calls": [{"id": "call_weather", "name": "get_weather",
                                "arguments": {"city": "上海"}}]}

    def stream_generate(self, messages, max_tokens=None, timeout=60.0,
                        reasoning_effort=None, sampling=None, response_format=None,
                        include_usage=False):
        if response_format is not None:
            yield self.schema_text
            return {"finish_reason": "stop"}
        yield "hel"
        self.first.set()
        # Tests that simulate a client going away leave `release` unset while they
        # disconnect; the generator is what keeps the task running until then.
        self.release.wait(10)
        yield "lo"
        return {"finish_reason": "stop",
                "usage": ({"prompt_tokens": 1, "completion_tokens": 2,
                           "total_tokens": 3} if include_usage else None)}

    def embed(self, value, timeout=60.0):
        return {"embedding": [0.0] * 64, "model": self.model,
                "backend": self.name, "simulated": False}


class OpenAICompatTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.backend = ChatBackend()
        self.core = Core(Path(self.temp.name) / "compat.db", ADMIN,
                         backend=self.backend, simulate_vehicle=True)
        self.addCleanup(self.core.close)
        m = manifest("com.example.chat", permissions=sorted(PERMISSIONS))
        m["resources"]["max_concurrent_tasks"] = 8
        m["resources"]["max_leases"] = 16
        self.token = self.core.dispatch(
            ADMIN, "admin.apps.install",
            {"manifest": m, "grants": m["permissions"],
             "user_id": self.core.active_user})["token"]
        self.core.dispatch(self.token, "app.transition", {"state": "foreground"})
        self.server = Server(("127.0.0.1", 0), self.core)
        self.thread = threading.Thread(target=self.server.serve_forever)
        self.thread.start()
        self.addCleanup(self._stop)
        self.port = self.server.server_port
        # Disconnect detection happens on the next write. The heartbeat is that write;
        # shortening it keeps the teardown test fast without changing the code path.
        self._beat = openai_wire.HEARTBEAT_SECONDS
        openai_wire.HEARTBEAT_SECONDS = 0.05
        self.addCleanup(setattr, openai_wire, "HEARTBEAT_SECONDS", self._beat)

    def _stop(self):
        self.backend.release.set()
        self.server.shutdown()
        self.thread.join()
        self.server.server_close()

    def post(self, body, token=None, headers=None, path="/v1/chat/completions"):
        payload = json.dumps(body).encode()
        connection = HTTPConnection("127.0.0.1", self.port, timeout=30)
        sent = {"Content-Type": "application/json",
                "Content-Length": str(len(payload))}
        if token is not False:
            sent["Authorization"] = "Bearer " + (token or self.token)
        sent.update(headers or {})
        connection.request("POST", path, body=payload, headers=sent)
        response = connection.getresponse()
        raw = response.read()
        status = response.status
        connection.close()
        return status, raw

    def json_post(self, body, **kwargs):
        status, raw = self.post(body, **kwargs)
        return status, json.loads(raw)

    def stream_post(self, body, token=None):
        payload = json.dumps(body).encode()
        connection = HTTPConnection("127.0.0.1", self.port, timeout=30)
        connection.request("POST", "/v1/chat/completions", body=payload,
                           headers={"Content-Type": "application/json",
                                    "Authorization": "Bearer " + (token or self.token),
                                    "Content-Length": str(len(payload))})
        response = connection.getresponse()
        self.assertEqual(response.status, 200)
        frames, done = [], False
        for raw in response:
            line = raw.decode("utf-8").strip()
            if not line.startswith("data:"):
                continue
            data = line[5:].strip()
            if data == "[DONE]":
                done = True
                break
            frames.append(json.loads(data))
        connection.close()
        return frames, done

    def user(self, text="hello"):
        return [{"role": "user", "content": text}]

    # ---- non-streaming -------------------------------------------------
    def test_non_stream_response_is_a_chat_completion(self):
        status, payload = self.json_post({"model": "compat-chat-1",
                                          "messages": self.user()})
        self.assertEqual(status, 200, payload)
        self.assertEqual(payload["object"], "chat.completion")
        self.assertTrue(payload["id"].startswith("chatcmpl-"))
        self.assertEqual(payload["model"], "compat-chat-1")
        choice = payload["choices"][0]
        self.assertEqual(choice["index"], 0)
        self.assertEqual(choice["message"], {"role": "assistant",
                                             "content": "hello from the model"})
        self.assertEqual(choice["finish_reason"], "stop")
        self.assertEqual(payload["usage"], {"prompt_tokens": 7, "completion_tokens": 3,
                                            "total_tokens": 10})
        self.assertTrue(payload["aios_task_id"])
        self.assertFalse(payload["aios_simulated"])
        self.assertNotIn("state", payload)

    def test_idempotency_key_header_reuses_the_task(self):
        body = {"messages": self.user("same")}
        _, first = self.json_post(body, headers={"Idempotency-Key": "header-key"})
        _, second = self.json_post(body, headers={"Idempotency-Key": "header-key"})
        self.assertEqual(first["aios_task_id"], second["aios_task_id"])

    def test_sampling_and_schema_are_accepted(self):
        schema = {"type": "object",
                  "properties": {"answer": {"type": "string"}},
                  "required": ["answer"], "additionalProperties": False}
        status, payload = self.json_post({
            "messages": self.user(),
            "temperature": 1.25, "top_p": 0.9, "stop": ["END"], "seed": 7,
            "response_format": {"type": "json_schema",
                                "json_schema": {"name": "answer", "schema": schema}},
        })
        self.assertEqual(status, 200, payload)
        self.assertEqual(json.loads(payload["choices"][0]["message"]["content"]),
                         {"answer": "ok"})

    def test_tools_are_returned_to_the_client_not_executed(self):
        status, payload = self.json_post({"messages": self.user(),
                                          "tools": [WEATHER_TOOL],
                                          "tool_choice": "auto"})
        self.assertEqual(status, 200, payload)
        message = payload["choices"][0]["message"]
        self.assertIsNone(message["content"])
        call = message["tool_calls"][0]
        self.assertEqual(call["id"], "call_weather")
        self.assertEqual(call["type"], "function")
        self.assertEqual(call["function"]["name"], "get_weather")
        # Arguments cross the wire as a JSON string, as the OpenAI schema requires.
        self.assertEqual(json.loads(call["function"]["arguments"]), {"city": "上海"})
        self.assertEqual(payload["choices"][0]["finish_reason"], "tool_calls")
        # A tool definition is prompt material, not an execution request: no run was
        # queued, and no tool.invoke reached the platform.
        count = self.core.store.db.execute("SELECT COUNT(*) FROM runs").fetchone()[0]
        self.assertEqual(count, 0)

    def test_image_data_url_reaches_the_model(self):
        status, payload = self.json_post({"messages": [{
            "role": "user",
            "content": [{"type": "text", "text": "what is this?"},
                        {"type": "image_url", "image_url": {"url": TINY_PNG}}]}]})
        self.assertEqual(status, 200, payload)
        self.assertEqual(payload["choices"][0]["message"]["content"],
                         "hello from the model")

    def test_remote_image_url_is_refused(self):
        status, payload = self.json_post({"messages": [{
            "role": "user",
            "content": [{"type": "image_url",
                         "image_url": {"url": "https://example.com/cat.png"}}]}]})
        self.assertEqual(status, 400)
        self.assertEqual(payload["error"]["type"], "invalid_request_error")
        self.assertIn("remote URLs are not fetched", payload["error"]["message"])

    # ---- streaming -----------------------------------------------------
    def test_stream_frame_sequence_ends_with_done(self):
        frames, done = self.stream_post({"model": "compat-chat-1",
                                         "messages": self.user(),
                                         "stream": True})
        self.assertTrue(done)
        self.assertEqual(frames[0]["object"], "chat.completion.chunk")
        self.assertEqual(frames[0]["choices"][0]["delta"]["role"], "assistant")
        text = "".join(frame["choices"][0]["delta"].get("content", "")
                       for frame in frames if frame["choices"])
        self.assertEqual(text, "hello")
        finish = [frame for frame in frames
                  if frame["choices"] and frame["choices"][0]["finish_reason"]]
        self.assertEqual(finish[-1]["choices"][0]["finish_reason"], "stop")
        self.assertEqual(len({frame["id"] for frame in frames}), 1)
        self.assertEqual(frames[0]["model"], "compat-chat-1")

    def test_stream_include_usage_emits_an_empty_choices_frame(self):
        frames, done = self.stream_post({"messages": self.user(), "stream": True,
                                         "stream_options": {"include_usage": True}})
        self.assertTrue(done)
        usage_frames = [frame for frame in frames
                        if frame["choices"] == [] and frame.get("usage")]
        self.assertEqual(len(usage_frames), 1)
        self.assertEqual(usage_frames[0]["usage"]["total_tokens"], 3)
        # It is the frame immediately before [DONE]: finish, usage, done.
        self.assertIs(frames[-1], usage_frames[0])

    def test_tools_with_stream_arrive_as_one_buffered_chunk(self):
        frames, done = self.stream_post({"messages": self.user(),
                                         "tools": [WEATHER_TOOL], "stream": True})
        self.assertTrue(done)
        calls = [frame["choices"][0]["delta"]["tool_calls"]
                 for frame in frames
                 if frame["choices"] and "tool_calls" in frame["choices"][0]["delta"]]
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][0]["function"]["name"], "get_weather")
        self.assertEqual(json.loads(calls[0][0]["function"]["arguments"]),
                         {"city": "上海"})
        self.assertEqual([frame["choices"][0]["finish_reason"] for frame in frames
                          if frame["choices"] and frame["choices"][0]["finish_reason"]],
                         ["tool_calls"])

    def test_a_failed_stream_ends_with_an_error_and_no_done(self):
        self.backend.schema_text = '{"wrong":1}'
        schema = {"type": "object",
                  "properties": {"answer": {"type": "string"}},
                  "required": ["answer"], "additionalProperties": False}
        frames, done = self.stream_post({
            "messages": self.user(), "stream": True,
            "response_format": {"type": "json_schema",
                                "json_schema": {"name": "answer", "schema": schema}}})
        self.assertFalse(done)
        self.assertIn("error", frames[-1])
        self.assertEqual(frames[-1]["error"]["type"], "server_error")
        self.assertEqual(frames[-1]["error"]["code"], "schema_mismatch")

    def test_a_disconnected_stream_cancels_the_task(self):
        """Best effort, as the contract says: the next write is what notices."""
        self.backend.release.clear()
        body = json.dumps({"messages": self.user(), "stream": True}).encode()
        request = (
            "POST /v1/chat/completions HTTP/1.1\r\n"
            "Host: 127.0.0.1\r\n"
            "Authorization: Bearer %s\r\n"
            "Content-Type: application/json\r\n"
            "Content-Length: %d\r\n\r\n" % (self.token, len(body))).encode() + body
        sock = socket.create_connection(("127.0.0.1", self.port), timeout=10)
        sock.sendall(request)
        received, deadline = b"", time.time() + 10
        while b"content" not in received and time.time() < deadline:
            received += sock.recv(4096)
        self.assertIn(b"hel", received)
        task_id = json.loads(received.split(b"data: ", 1)[1]
                             .split(b"\n", 1)[0])["id"].split("chatcmpl-", 1)[1]
        # RST, not FIN: a half-closed socket would let writes succeed quietly and the
        # next heartbeat would learn about the loss only eventually.
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER,
                        struct.pack("ii", 1, 0))
        sock.close()
        state = None
        for _ in range(400):
            with self.core.store.lock:
                app = self.core._authenticate(self.token)
                state = self.core.runtime.get(app, task_id)["state"]
            if state in ("cancelled", "succeeded", "failed"):
                break
            time.sleep(0.02)
        self.assertEqual(state, "cancelled")

    # ---- errors --------------------------------------------------------
    def test_missing_credential_is_401(self):
        status, payload = self.json_post({"messages": self.user()}, token=False)
        self.assertEqual(status, 401)
        self.assertEqual(payload["error"]["type"], "authentication_error")
        self.assertEqual(payload["error"]["code"], "invalid_api_key")

    def test_administrator_credential_is_not_an_app(self):
        status, payload = self.json_post({"messages": self.user()}, token=ADMIN)
        self.assertEqual(status, 403)
        self.assertEqual(payload["error"]["type"], "permission_error")

    def test_unknown_model_is_404_model_not_found(self):
        status, payload = self.json_post({"model": "no-such-model",
                                          "messages": self.user()})
        self.assertEqual(status, 404)
        self.assertEqual(payload["error"]["type"], "not_found_error")
        self.assertEqual(payload["error"]["code"], "model_not_found")
        self.assertEqual(payload["error"]["param"], "model")

    def test_unknown_parameter_is_named_and_not_dropped(self):
        status, payload = self.json_post({"messages": self.user(),
                                          "presence_penalty": 0.5})
        self.assertEqual(status, 400)
        error = payload["error"]
        self.assertEqual(error["type"], "invalid_request_error")
        self.assertEqual(error["code"], "unsupported_parameter")
        self.assertEqual(error["param"], "presence_penalty")

    def test_invalid_sampling_value_is_rejected(self):
        status, payload = self.json_post({"messages": self.user(),
                                          "temperature": 3})
        self.assertEqual(status, 400)
        self.assertEqual(payload["error"]["param"], "temperature")
        self.assertEqual(payload["error"]["code"], "invalid_value")

    def test_stream_options_without_stream_is_rejected(self):
        status, payload = self.json_post({"messages": self.user(),
                                          "stream_options": {"include_usage": True}})
        self.assertEqual(status, 400)
        self.assertEqual(payload["error"]["param"], "stream_options")

    def test_image_over_the_quota_is_429(self):
        huge = "data:image/png;base64," + "A" * (4 * 1024 * 1024 + 4)
        status, payload = self.json_post({"messages": [{
            "role": "user", "content": [{"type": "image_url",
                                         "image_url": {"url": huge}}]}]})
        self.assertEqual(status, 429)
        self.assertEqual(payload["error"]["code"], "insufficient_quota")

    def test_body_over_ten_mib_is_refused_before_reading(self):
        sock = socket.create_connection(("127.0.0.1", self.port), timeout=10)
        sock.sendall((
            "POST /v1/chat/completions HTTP/1.1\r\nHost: 127.0.0.1\r\n"
            "Authorization: Bearer %s\r\nContent-Type: application/json\r\n"
            "Connection: close\r\n"
            "Content-Length: %d\r\n\r\n" % (self.token, 10 * 1024 * 1024 + 1)
        ).encode())
        received = b""
        while True:
            chunk = sock.recv(4096)
            if not chunk:
                break
            received += chunk
        sock.close()
        self.assertIn(b" 400 ", received.split(b"\r\n", 1)[0])


if __name__ == "__main__":
    unittest.main()

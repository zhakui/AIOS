"""The real `openai` SDK against `/v1/chat/completions`.

`test_openai_compat.py` pins the wire by hand; this one proves the client library a
user actually installs can parse what the hand-written frames produce. It skips when
the package is absent rather than adding a hard dependency to the test suite.
"""
import tempfile
import threading
import unittest
from pathlib import Path

try:                                        # the package is optional for contributors
    import openai
except ImportError:                         # pragma: no cover - environment dependent
    openai = None

from aios.control.core import Core
from aios.interface.http import Server
from tests.test_core import ADMIN, PERMISSIONS, manifest
from tests.test_openai_compat import ChatBackend, WEATHER_TOOL


@unittest.skipIf(openai is None, "the openai package is not installed")
class OpenAISdkTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.backend = ChatBackend()
        self.core = Core(Path(self.temp.name) / "sdk.db", ADMIN,
                         backend=self.backend, simulate_vehicle=True)
        self.addCleanup(self.core.close)
        m = manifest("com.example.sdk", permissions=sorted(PERMISSIONS))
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
        self.client = openai.OpenAI(
            base_url="http://127.0.0.1:%d/v1" % self.server.server_port,
            api_key=self.token, max_retries=0)
        # Registered after `_stop`, so it runs first (cleanups are LIFO): an idle
        # keep-alive connection otherwise makes the server wait out its read timeout
        # while closing, turning every test into a ten-second one.
        self.addCleanup(self.client.close)

    def _stop(self):
        self.backend.release.set()
        self.server.shutdown()
        self.thread.join()
        self.server.server_close()

    @staticmethod
    def user(text="hello"):
        return [{"role": "user", "content": text}]

    def test_non_stream_create(self):
        completion = self.client.chat.completions.create(
            model="compat-chat-1", messages=self.user())
        self.assertEqual(completion.object, "chat.completion")
        self.assertEqual(completion.model, "compat-chat-1")
        self.assertEqual(completion.choices[0].message.role, "assistant")
        self.assertEqual(completion.choices[0].message.content,
                         "hello from the model")
        self.assertEqual(completion.choices[0].finish_reason, "stop")
        self.assertEqual(completion.usage.prompt_tokens, 7)
        self.assertEqual(completion.usage.total_tokens, 10)
        self.assertEqual(completion.model_dump()["aios_task_id"],
                         completion.id.split("chatcmpl-", 1)[1])

    def test_stream_create(self):
        stream = self.client.chat.completions.create(
            model="compat-chat-1", messages=self.user(), stream=True)
        chunks = list(stream)
        self.assertEqual(chunks[0].object, "chat.completion.chunk")
        self.assertEqual(chunks[0].choices[0].delta.role, "assistant")
        text = "".join(chunk.choices[0].delta.content or ""
                       for chunk in chunks if chunk.choices)
        self.assertEqual(text, "hello")
        finish = [chunk.choices[0].finish_reason for chunk in chunks
                  if chunk.choices and chunk.choices[0].finish_reason]
        self.assertEqual(finish, ["stop"])

    def test_stream_with_usage(self):
        stream = self.client.chat.completions.create(
            model="compat-chat-1", messages=self.user(), stream=True,
            stream_options={"include_usage": True})
        chunks = list(stream)
        usage = [chunk.usage for chunk in chunks if chunk.usage is not None]
        self.assertEqual(usage[-1].total_tokens, 3)
        self.assertEqual(chunks[-1].choices, [])

    def test_tool_calls_round_trip(self):
        completion = self.client.chat.completions.create(
            model="compat-chat-1", messages=self.user(), tools=[WEATHER_TOOL])
        message = completion.choices[0].message
        self.assertIsNone(message.content)
        call = message.tool_calls[0]
        self.assertEqual(call.type, "function")
        self.assertEqual(call.function.name, "get_weather")
        import json
        self.assertEqual(json.loads(call.function.arguments), {"city": "上海"})
        self.assertEqual(completion.choices[0].finish_reason, "tool_calls")

    def test_idempotency_header(self):
        first = self.client.chat.completions.create(
            model="compat-chat-1", messages=self.user("same"),
            extra_headers={"Idempotency-Key": "sdk-key"})
        second = self.client.chat.completions.create(
            model="compat-chat-1", messages=self.user("same"),
            extra_headers={"Idempotency-Key": "sdk-key"})
        self.assertEqual(first.id, second.id)

    def test_unknown_model_is_a_not_found_error(self):
        with self.assertRaises(openai.NotFoundError) as caught:
            self.client.chat.completions.create(model="no-such-model",
                                                messages=self.user())
        self.assertEqual(caught.exception.status_code, 404)
        self.assertEqual(caught.exception.code, "model_not_found")

    def test_bad_key_is_an_authentication_error(self):
        client = openai.OpenAI(
            base_url="http://127.0.0.1:%d/v1" % self.server.server_port,
            api_key="not-a-credential", max_retries=0)
        self.addCleanup(client.close)
        with self.assertRaises(openai.AuthenticationError):
            client.chat.completions.create(model="compat-chat-1",
                                           messages=self.user())


if __name__ == "__main__":
    unittest.main()

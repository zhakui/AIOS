"""Phase 1: the model layer's OpenAI Chat Completions normalization.

These tests drive `AIRuntime.submit_chat` directly. The wire endpoint and the
synchronous RPC boundary are covered in later phases; what is pinned here is the
part both of them share: closed-field validation, sampling/structured-output/tool
passthrough, image handling, fingerprint material, and response shaping.
"""
import json
import tempfile
import time
import unittest
from pathlib import Path

from aios.control.core import Core
from aios.infra.errors import AiosError
from tests.test_core import ADMIN, TERMINAL_STATES, manifest


IMAGE = "data:image/png;base64,aGVsbG8="
OTHER_IMAGE = "data:image/png;base64,d29ybGQ="
SCHEMA = {"type": "object",
          "properties": {"answer": {"type": "string"}},
          "required": ["answer"],
          "additionalProperties": False}


class RecordingBackend:
    """A backend that records exactly what the model layer handed it."""

    name = "recording"
    model = "recorder-1"
    revision = "recorder-r1"
    url = "http://recorder.invalid/v1"
    max_output_tokens = 4096
    capabilities = frozenset({"generation", "sampling", "structured_output",
                              "tool_calling", "vision"})

    def __init__(self):
        self.calls = []
        self.text = '{"answer": "ok"}'
        self.usage = {"prompt_tokens": 3, "completion_tokens": 5,
                      "total_tokens": 8, "internal_counter": 99}
        self.finish_reason = "stop"
        self.tool_calls = []
        self.stream_text = ["he", "llo"]

    def _reply(self):
        return {"text": self.text, "model": self.model, "backend": self.name,
                "simulated": False, "usage": dict(self.usage),
                "finish_reason": self.finish_reason}

    def generate(self, prompt, max_tokens=None, timeout=60.0, reasoning_effort=None,
                 sampling=None, response_format=None):
        self.calls.append({"method": "generate", "prompt": prompt,
                           "sampling": sampling, "response_format": response_format})
        return self._reply()

    def generate_messages(self, messages, max_tokens=None, timeout=60.0,
                          reasoning_effort=None, sampling=None, response_format=None):
        self.calls.append({"method": "generate_messages", "messages": messages,
                           "max_tokens": max_tokens, "sampling": sampling,
                           "response_format": response_format})
        return self._reply()

    def stream_generate(self, messages, max_tokens=None, timeout=60.0,
                        reasoning_effort=None, sampling=None, response_format=None,
                        include_usage=False):
        self.calls.append({"method": "stream_generate", "messages": messages,
                           "sampling": sampling, "response_format": response_format,
                           "include_usage": include_usage})
        yield from self.stream_text
        return {"finish_reason": self.finish_reason, "usage": dict(self.usage)}

    def agent_step(self, messages, tools, max_tokens=None, timeout=60.0,
                   reasoning_effort=None, sampling=None, response_format=None,
                   tool_choice=None, parallel_tool_calls=None):
        self.calls.append({"method": "agent_step", "messages": messages,
                           "tools": tools, "sampling": sampling,
                           "response_format": response_format,
                           "tool_choice": tool_choice,
                           "parallel_tool_calls": parallel_tool_calls})
        return {**self._reply(), "tool_calls": list(self.tool_calls)}


class OpenAIChatModelTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.path = Path(self.directory.name) / "chat.db"
        self.core = Core(self.path, ADMIN, simulate_vehicle=True)
        m = manifest("com.example.openai")
        self.token = self.core.dispatch(
            ADMIN, "admin.apps.install",
            {"manifest": m, "grants": m["permissions"]})["token"]
        self.core.dispatch(self.token, "app.transition", {"state": "foreground"})
        self.app = self.core._authenticate(self.token)
        self.backend = RecordingBackend()
        self.core.runtime.backend = self.backend

    def tearDown(self):
        self.core.close()
        self.directory.cleanup()

    # ---- helpers ------------------------------------------------------
    def submit(self, **params):
        return self.core.runtime.submit_chat(self.app, params)

    def wait(self, task_id, timeout=15.0):
        give_up = time.time() + timeout
        while time.time() < give_up:
            view = self.core.runtime.get(self.app, task_id)
            if view["state"] in TERMINAL_STATES:
                return view
            time.sleep(0.005)
        self.fail("model task did not settle")

    def completion(self, task_id):
        return self.core.runtime.chat_completion(self.app, task_id)

    def assert_error(self, code, callback, param=None):
        with self.assertRaises(AiosError) as context:
            callback()
        self.assertEqual(context.exception.code, code)
        if param is not None:
            self.assertEqual((context.exception.details or {}).get("param"), param)
        return context.exception

    @staticmethod
    def user(text="hello"):
        return [{"role": "user", "content": text}]

    # ---- completion shape --------------------------------------------
    def test_a_plain_chat_request_returns_a_completion_with_usage(self):
        task = self.submit(messages=self.user())
        settled = self.wait(task["id"])
        self.assertEqual(settled["state"], "succeeded")
        completion = self.completion(task["id"])
        self.assertEqual(completion["object"], "chat.completion")
        self.assertTrue(completion["id"].startswith("chatcmpl-"))
        self.assertEqual(completion["aios_task_id"], task["id"])
        self.assertEqual(completion["model"], "recorder-1")
        choice = completion["choices"][0]
        self.assertEqual(choice["message"], {"role": "assistant",
                                             "content": '{"answer": "ok"}'})
        self.assertEqual(choice["finish_reason"], "stop")
        # Only the three OpenAI keys; provider-private counters are not leaked.
        self.assertEqual(completion["usage"], {"prompt_tokens": 3,
                                               "completion_tokens": 5,
                                               "total_tokens": 8})

    def test_sampling_is_forwarded_only_when_provided(self):
        task = self.submit(messages=self.user(), temperature=0.3, top_p=0.9,
                           stop=["END"], seed=7)
        self.wait(task["id"])
        self.assertEqual(self.backend.calls[0]["sampling"],
                         {"temperature": 0.3, "top_p": 0.9,
                          "stop": ["END"], "seed": 7})
        task = self.submit(messages=self.user())
        self.wait(task["id"])
        self.assertIsNone(self.backend.calls[-1]["sampling"])

    def test_streaming_reports_text_and_usage(self):
        task = self.submit(messages=self.user(), stream=True,
                           stream_options={"include_usage": True})
        settled = self.wait(task["id"])
        self.assertEqual(settled["state"], "succeeded")
        self.assertEqual(settled["result"]["text"], "hello")
        self.assertTrue(self.backend.calls[0]["include_usage"])
        completion = self.completion(task["id"])
        self.assertEqual(completion["choices"][0]["message"]["content"], "hello")
        self.assertEqual(completion["usage"]["total_tokens"], 8)

    # ---- structured output -------------------------------------------
    def test_json_schema_maps_to_output_schema_and_is_validated(self):
        response_format = {"type": "json_schema",
                           "json_schema": {"name": "answer", "schema": SCHEMA}}
        task = self.submit(messages=self.user(), response_format=response_format)
        settled = self.wait(task["id"])
        self.assertEqual(settled["state"], "succeeded")
        self.assertEqual(settled["result"]["structured"], {"answer": "ok"})
        self.assertEqual(self.backend.calls[0]["response_format"], response_format)

        self.backend.text = '{"answer": 1}'
        task = self.submit(messages=self.user(), response_format=response_format)
        settled = self.wait(task["id"])
        self.assertEqual(settled["state"], "failed")
        self.assertEqual(settled["error"]["code"], "SCHEMA_MISMATCH")
        self.assert_error("SCHEMA_MISMATCH", lambda: self.completion(task["id"]))

    def test_json_object_requires_an_object_and_text_does_not(self):
        task = self.submit(messages=self.user(),
                           response_format={"type": "json_object"})
        self.wait(task["id"])
        self.assertEqual(self.backend.calls[0]["response_format"],
                         {"type": "json_object"})

        self.backend.text = "not json"
        task = self.submit(messages=self.user(),
                           response_format={"type": "json_object"})
        self.assertEqual(self.wait(task["id"])["state"], "failed")

    # ---- tools --------------------------------------------------------
    def test_tool_calls_are_returned_to_the_caller_and_not_executed(self):
        self.backend.tool_calls = [{"id": "call_1", "name": "lookup",
                                    "arguments": {"q": "x"}}]
        tools = [{"type": "function", "function": {
            "name": "lookup", "description": "look something up",
            "parameters": {"type": "object",
                           "properties": {"q": {"type": "string"}}}}}]
        task = self.submit(messages=self.user("find x"), tools=tools,
                           tool_choice="auto", parallel_tool_calls=False)
        settled = self.wait(task["id"])
        self.assertEqual(settled["state"], "succeeded")
        call = self.backend.calls[0]
        self.assertEqual(call["method"], "agent_step")
        self.assertEqual(call["tools"], [{"name": "lookup",
                                          "description": "look something up",
                                          "parameters": {"type": "object",
                                                         "properties": {"q": {"type": "string"}}}}])
        self.assertEqual(call["tool_choice"], "auto")
        self.assertIs(call["parallel_tool_calls"], False)
        # Nothing but the model call happened: the platform did not execute the tool.
        self.assertEqual(len(self.backend.calls), 1)
        completion = self.completion(task["id"])
        choice = completion["choices"][0]
        self.assertIsNone(choice["message"]["content"])
        self.assertEqual(choice["finish_reason"], "tool_calls")
        self.assertEqual(choice["message"]["tool_calls"], [{
            "id": "call_1", "type": "function",
            "function": {"name": "lookup", "arguments": '{"q":"x"}'}}])

    def test_tools_with_stream_still_buffer_one_completion(self):
        self.backend.tool_calls = [{"id": "call_1", "name": "lookup",
                                    "arguments": {}}]
        task = self.submit(messages=self.user(), stream=True,
                           tools=[{"type": "function", "function": {"name": "lookup"}}])
        self.wait(task["id"])
        self.assertEqual(self.backend.calls[0]["method"], "agent_step")
        self.assertEqual(self.completion(task["id"])["choices"][0]["finish_reason"],
                         "tool_calls")

    # ---- images -------------------------------------------------------
    def test_image_data_url_is_passed_through_as_a_content_part(self):
        task = self.submit(messages=[{"role": "user", "content": [
            {"type": "text", "text": "describe"},
            {"type": "image_url", "image_url": {"url": IMAGE}}]}])
        self.wait(task["id"])
        content = self.backend.calls[0]["messages"][0]["content"]
        self.assertEqual(content[1]["image_url"]["url"], IMAGE)

    def test_a_remote_image_url_is_refused(self):
        self.assert_error(
            "INVALID_ARGUMENT",
            lambda: self.submit(messages=[{"role": "user", "content": [
                {"type": "image_url",
                 "image_url": {"url": "https://example.invalid/a.png"}}]}]),
            "messages[0].content[0].image_url.url")

    def test_session_history_does_not_store_inline_image_bytes(self):
        session = self.core.dispatch(self.token, "session.create", {})
        task = self.submit(session_id=session["id"], messages=[{
            "role": "user", "content": [
                {"type": "text", "text": "what is this"},
                {"type": "image_url", "image_url": {"url": IMAGE}}]}])
        self.wait(task["id"])
        # The model saw the image...
        parts = self.backend.calls[0]["messages"][-1]["content"]
        self.assertIn(IMAGE, json.dumps(parts))
        # ...but the transcript kept only the text turn.
        history = self.core.dispatch(self.token, "session.get",
                                     {"session_id": session["id"]})
        self.assertNotIn("data:image", json.dumps(history))
        self.assertEqual(history["messages"][0]["content"], "what is this")

    # ---- limits and closed fields ------------------------------------
    def test_unknown_parameters_are_refused_by_name(self):
        self.assert_error("UNSUPPORTED_FIELD",
                          lambda: self.submit(messages=self.user(),
                                              presence_penalty=0.5),
                          "presence_penalty")
        self.assert_error("UNSUPPORTED_FIELD",
                          lambda: self.submit(prompt="legacy"),
                          "prompt")

    def test_duplicate_token_budgets_and_image_limits_are_refused(self):
        self.assert_error("INVALID_ARGUMENT",
                          lambda: self.submit(messages=self.user(),
                                              max_tokens=10,
                                              max_completion_tokens=10),
                          "max_completion_tokens")
        parts = [{"type": "image_url", "image_url": {"url": IMAGE}}] * 9
        self.assert_error("QUOTA_EXCEEDED",
                          lambda: self.submit(messages=[{"role": "user",
                                                         "content": parts}]),
                          "messages")
        huge = [{"role": "user", "content": "x" * 65537}]
        self.assert_error("QUOTA_EXCEEDED", lambda: self.submit(messages=huge),
                          "messages[0].content")

    def test_tools_are_closed_and_bounded(self):
        self.assert_error(
            "INVALID_ARGUMENT",
            lambda: self.submit(messages=self.user(), tools=[
                {"type": "function", "function": {"name": "bad.name"}}]),
            "tools[0].function.name")
        self.assert_error(
            "INVALID_ARGUMENT",
            lambda: self.submit(messages=self.user(), tools=[
                {"type": "function", "function": {"name": "ok"}}],
                tool_choice={"type": "function",
                             "function": {"name": "absent"}}),
            "tool_choice.function.name")

    # ---- model resolution and idempotency ----------------------------
    def test_a_client_may_name_the_backend_model(self):
        task = self.submit(model="recorder-1", messages=self.user())
        self.assertEqual(self.wait(task["id"])["state"], "succeeded")
        self.assert_error("NOT_FOUND",
                          lambda: self.submit(model="not-installed",
                                              messages=self.user()),
                          "model")

    def test_the_fingerprint_ignores_stream_options_but_distinguishes_images(self):
        task = self.submit(messages=self.user(), stream=True,
                           idempotency_key="stream-options")
        self.wait(task["id"])
        reused = self.submit(messages=self.user(), stream=True,
                             stream_options={"include_usage": True},
                             idempotency_key="stream-options")
        self.assertEqual(reused["id"], task["id"])

        first = self.submit(messages=[{"role": "user", "content": [
            {"type": "image_url", "image_url": {"url": IMAGE}}]}],
            idempotency_key="image-key")
        self.wait(first["id"])
        self.assert_error("CONFLICT", lambda: self.submit(
            messages=[{"role": "user", "content": [
                {"type": "image_url", "image_url": {"url": OTHER_IMAGE}}]}],
            idempotency_key="image-key"))


if __name__ == "__main__":
    unittest.main()

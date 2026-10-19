import json
import threading
import unittest
from pathlib import Path
from http.server import BaseHTTPRequestHandler, HTTPServer

from aios.infra.errors import AiosError
from aios.models import (
    CLOUD_PROVIDERS,
    FixtureBackend,
    OpenAICompatibleBackend,
    backend_from_config,
    backend_from_env,
    create_backend,
    load_model_config,
    resolve_cloud_config,
    select_profile,
)

ROOT = Path(__file__).resolve().parents[1]
CLOUD_CONFIG = ROOT / ".aios" / "models.json"


class ModelTests(unittest.TestCase):
    def setUp(self):
        self.requests = []
        self.response = {"choices": [{"message": {"content": "真实后端协议测试"}}], "usage": {"total_tokens": 10}}
        self.status = 200
        self.raw_response = None
        test = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                test.requests.append((self.path, self.headers.get("Authorization"),
                                      json.loads(self.rfile.read(int(self.headers["Content-Length"])))))
                body = test.raw_response if test.raw_response is not None else json.dumps(test.response).encode()
                self.send_response(test.status)
                if test.status == 302:
                    self.send_header("Location", "/credential-leak")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        self.server = HTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever)
        self.thread.start()
        self.backend = OpenAICompatibleBackend(f"http://127.0.0.1:{self.server.server_port}/v1", "test-model", "test-key")

    def tearDown(self):
        self.server.shutdown()
        self.thread.join()
        self.server.server_close()

    def test_reasoning_only_completion_reports_no_content(self):
        # A reasoning model that spends the whole budget returns empty content; that must be
        # an explicit, actionable error rather than a silently empty answer.
        self.response = {"choices": [{"message": {"content": ""}}],
                         "usage": {"completion_tokens": 64,
                                   "completion_tokens_details": {"reasoning_tokens": 64}}}
        with self.assertRaises(AiosError) as error:
            self.backend.generate("你好", 64, 2)
        self.assertEqual(error.exception.code, "MODEL_NO_CONTENT")
        self.assertIn("reasoning_tokens=64", error.exception.message)

    def test_empty_content_without_budget_evidence_is_kept(self):
        self.response = {"choices": [{"message": {"content": ""}}], "usage": {"completion_tokens": 3}}
        output = self.backend.generate("你好", 64, 2)
        self.assertEqual(output["text"], "")

    def test_real_http_backend_protocol(self):
        output = self.backend.generate("你好", 30, 2)
        self.assertFalse(output["simulated"])
        self.assertEqual(output["text"], "真实后端协议测试")
        path, auth, body = self.requests[0]
        self.assertEqual(path, "/v1/chat/completions")
        self.assertEqual(auth, "Bearer test-key")
        self.assertEqual(body["messages"][0]["content"], "你好")
        self.assertEqual(body["model"], "test-model")
        self.assertEqual(body["max_tokens"], 30)

    def test_backend_output_validation_and_redirect_rejection(self):
        self.response = {"choices": [{"message": {"content": {"tool": "untrusted"}}}]}
        with self.assertRaises(AiosError) as context:
            self.backend.generate("hello", 30, 2)
        self.assertEqual(context.exception.code, "BACKEND_ERROR")
        self.status = 302
        with self.assertRaises(AiosError):
            self.backend.generate("hello", 30, 2)
        self.assertEqual(len(self.requests), 2)

    def test_streaming_sse_protocol_and_truncation_detection(self):
        self.raw_response = (b'data: {"choices":[{"delta":{"content":"Hello"}}]}\n\n'
                             b'data: {"choices":[{"delta":{"content":" world"}}]}\n\n'
                             b'data: [DONE]\n\n')
        messages = [{"role": "user", "content": "hello"}]
        self.assertEqual("".join(self.backend.stream_generate(messages, 20, 2)), "Hello world")
        self.assertTrue(self.requests[0][2]["stream"])
        self.raw_response = b'data: {"choices":[{"delta":{"content":"partial"}}]}\n\n'
        with self.assertRaises(AiosError):
            list(self.backend.stream_generate(messages, 20, 2))

    def test_reasoning_only_stream_reports_no_content_instead_of_empty_text(self):
        """A reasoning model that streams only thinking must not yield a silent "".

        The non-streaming path already raises MODEL_NO_CONTENT for this; streaming used to
        return an empty string, which the run loop then reported as a successful empty answer.
        """
        messages = [{"role": "user", "content": "hello"}]
        self.raw_response = (b'data: {"choices":[{"delta":{"reasoning_content":"thinking..."}}]}\n\n'
                             b'data: {"usage":{"completion_tokens_details":{"reasoning_tokens":20}}}\n\n'
                             b'data: [DONE]\n\n')
        with self.assertRaises(AiosError) as context:
            list(self.backend.stream_generate(messages, 20, 2))
        self.assertEqual(context.exception.code, "MODEL_NO_CONTENT")
        self.assertIn("reasoning", context.exception.message)

        # No reasoning and no content is still an unusable answer: diagnose, do not fake it.
        self.raw_response = b'data: {"choices":[{"delta":{}}]}\n\ndata: [DONE]\n\n'
        with self.assertRaises(AiosError) as context:
            list(self.backend.stream_generate(messages, 20, 2))
        self.assertEqual(context.exception.code, "MODEL_NO_CONTENT")

    def test_embedding_http_protocol(self):
        self.response = {"data": [{"embedding": [0.1, 0.2, 0.3]}], "usage": {"total_tokens": 4}}
        result = self.backend.embed("manual text", 2)
        self.assertEqual(result["embedding"], [0.1, 0.2, 0.3])
        self.assertFalse(result["simulated"])
        self.assertEqual(self.requests[0][0], "/v1/embeddings")
        self.assertEqual(self.requests[0][2]["input"], "manual text")


class CloudBackendFactoryTests(unittest.TestCase):
    def test_create_fixture_backend(self):
        backend = create_backend("fixture")
        self.assertIsInstance(backend, FixtureBackend)
        self.assertEqual(backend.name, "fixture")

    def test_create_cloud_backend_from_provider_preset(self):
        env = {"OPENAI_API_KEY": "sk-test"}
        backend = create_backend("openai", model="gpt-4o", env=env)
        self.assertIsInstance(backend, OpenAICompatibleBackend)
        self.assertEqual(backend.url, "https://api.openai.com/v1/chat/completions")
        self.assertEqual(backend.model, "gpt-4o")
        self.assertEqual(backend.api_key, "sk-test")
        self.assertEqual(backend.name, "openai-compatible")

    def test_named_cloud_provider_as_kind(self):
        env = {"DEEPSEEK_API_KEY": "sk-deep"}
        backend = create_backend("deepseek", env=env)
        self.assertEqual(backend.url, "https://api.deepseek.com/v1/chat/completions")
        self.assertEqual(backend.model, CLOUD_PROVIDERS["deepseek"]["default_model"])
        self.assertEqual(backend.api_key, "sk-deep")

    def test_custom_base_url_and_empty_api_key_falls_back_to_env(self):
        config = resolve_cloud_config(
            base_url="https://example.com/v1/",
            model="m",
            api_key="",
            credential_env="CUSTOM_KEY",
            env={"CUSTOM_KEY": "from-env"},
        )
        self.assertEqual(config["base_url"], "https://example.com/v1")
        self.assertEqual(config["api_key"], "from-env")

    def test_missing_base_url_rejected(self):
        with self.assertRaises(AiosError) as context:
            resolve_cloud_config(env={})
        self.assertEqual(context.exception.code, "INVALID_ARGUMENT")

    def test_unknown_provider_rejected(self):
        with self.assertRaises(AiosError) as context:
            resolve_cloud_config(provider="nope", env={})
        self.assertEqual(context.exception.code, "INVALID_ARGUMENT")

    def test_unknown_kind_rejected(self):
        with self.assertRaises(AiosError) as context:
            create_backend("not-a-backend")
        self.assertEqual(context.exception.code, "INVALID_ARGUMENT")

    def test_backend_from_env_cloud(self):
        env = {
            "AIOS_BACKEND": "cloud",
            "AIOS_CLOUD_PROVIDER": "moonshot",
            "MOONSHOT_API_KEY": "ms-key",
            "AIOS_MODEL": "moonshot-v1-32k",
        }
        backend = backend_from_env(env)
        self.assertEqual(backend.name, "openai-compatible")
        self.assertEqual(backend.url, "https://api.moonshot.cn/v1/chat/completions")
        self.assertEqual(backend.model, "moonshot-v1-32k")
        self.assertEqual(backend.api_key, "ms-key")

    def test_backend_from_env_defaults_fixture(self):
        backend = backend_from_env({})
        self.assertIsInstance(backend, FixtureBackend)

    def test_create_cloud_requires_model_name(self):
        with self.assertRaises(AiosError) as context:
            create_backend("cloud", base_url="https://example.com/v1", env={})
        self.assertEqual(context.exception.code, "INVALID_ARGUMENT")


class LiveCloudModelTests(unittest.TestCase):
    """Real endpoint tests. Skip unless .aios/models.json is filled and enabled."""

    @classmethod
    def setUpClass(cls):
        cls.configured = False
        cls.reason = "model config missing or not configured"
        if not CLOUD_CONFIG.is_file():
            return
        try:
            config = load_model_config(CLOUD_CONFIG)
            _, profile = select_profile(config, "generation")
        except AiosError as exc:
            cls.reason = exc.message
            return
        cls.config = config
        base = profile.get("base_url") or ""
        model = profile.get("model") or ""
        if not profile.get("enabled", True):
            cls.reason = "enabled=false"
            return
        if "YOUR-" in base or "YOUR-" in model:
            cls.reason = "placeholder base_url/model in models.json"
            return
        if not profile.get("api_key") and not profile.get("credential_env"):
            cls.reason = "api_key_file empty or missing"
            return
        cls.configured = True

    def test_load_model_config_template_shape(self):
        if not CLOUD_CONFIG.is_file():
            self.skipTest("no model config file")
        config = load_model_config(CLOUD_CONFIG)
        self.assertTrue(config["categories"])
        self.assertTrue(config["config_path"])
        _, profile = select_profile(config, "generation")
        for key in ("base_url", "model", "api_key", "enabled"):
            self.assertIn(key, profile)

    def test_live_generate_non_simulated(self):
        if not self.configured:
            self.skipTest(self.reason)
        backend = backend_from_config(self.config)
        try:
            # No `max_tokens`: the backend fills in the profile's ceiling. Passing a small
            # literal here asked a reasoning model for that many tokens of *total* output,
            # and reasoning comes out of the same budget - so it could think through the
            # whole allowance and return nothing, which surfaces as MODEL_NO_CONTENT.
            out = backend.generate("Reply with exactly: AIOS_CLOUD_OK")
        except AiosError as exc:
            if "HTTP 429" in exc.message:
                self.skipTest("cloud quota exhausted")
            if exc.code == "BACKEND_ERROR":
                self.skipTest("configured model endpoint unreachable: " + exc.message)
            raise
        self.assertFalse(out.get("simulated"), out)
        self.assertTrue(str(out.get("text", "")).strip(), out)
        self.assertNotEqual(out.get("backend"), "fixture")

    def test_live_stream_if_supported(self):
        if not self.configured:
            self.skipTest(self.reason)
        backend = backend_from_config(self.config)
        try:
            text = "".join(backend.stream_generate(
                [{"role": "user", "content": "Say OK"}], 512, 60.0))
        except AiosError as exc:
            if exc.code == "NOT_SUPPORTED":
                self.skipTest("stream not supported by endpoint")
            if "HTTP 429" in exc.message:
                self.skipTest("cloud quota exhausted")
            if exc.code == "BACKEND_ERROR":
                self.skipTest("configured model endpoint unreachable: " + exc.message)
            raise
        self.assertTrue(text.strip())


if __name__ == "__main__":
    unittest.main()

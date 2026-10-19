"""Regression test for the ceiling being dropped between config and backend.

The chain: a profile config declares `max_output_tokens`, and `create_backend` accepted the
keyword but never handed it to `OpenAICompatibleBackend`. Every stub-based test passed
because they set `backend.max_output_tokens` after construction, which is exactly the step
that was broken. This checks the path an operator actually takes - a config file.
"""
import json
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

from aios.control.core import Core
from aios.models.backends import OpenAICompatibleBackend, create_backend
from aios.models.config import load_model_config
from tests.test_core import ADMIN

CONFIG = json.loads(Path(".aios/models.json").read_text(encoding="utf-8"))
CEILING = 32768

PLAIN_TEXT = {
    "id": "x", "model": "m",
    "choices": [{"index": 0, "message": {"role": "assistant", "content": "ok"},
                 "finish_reason": "stop"}],
    "usage": {"prompt_tokens": 3, "completion_tokens": 2},
}


class RecordingEndpoint:
    """Answers a plain-text turn and keeps every request body it was sent."""

    def __init__(self):
        self.requests = []
        owner = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                owner.requests.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
                payload = json.dumps(owner.body).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, *args):
                pass

        self.body = PLAIN_TEXT
        self.server = HTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    @property
    def url(self):
        return "http://127.0.0.1:%d/v1" % self.server.server_port

    def close(self):
        self.server.shutdown()
        self.server.server_close()


def write_config(directory, ceiling=CEILING):
    """A copy of the real config, with the key file it resolves against it."""
    import shutil
    shutil.copyfile(Path(".aios") / "cloud.key", directory / "cloud.key")
    config = json.loads(json.dumps(CONFIG))
    config["categories"]["generation"]["profiles"]["default"]["max_output_tokens"] = ceiling
    path = directory / "models.json"
    path.write_text(json.dumps(config, ensure_ascii=False), encoding="utf-8")
    return path


class ProfileCeilingWiringTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name)

    def test_a_declared_ceiling_reaches_the_backend_object(self):
        """The whole point: what the file says is what the backend reports."""
        backend = create_backend(
            kind=CONFIG["categories"]["generation"]["profiles"]["default"]["kind"],
            base_url=CONFIG["categories"]["generation"]["profiles"]["default"]["base_url"],
            model=CONFIG["categories"]["generation"]["profiles"]["default"]["model"],
            api_key="k", max_output_tokens=CEILING)
        self.assertEqual(backend.max_output_tokens, CEILING)

    def test_the_run_layer_sees_the_declared_ceiling(self):
        """A run may ask past 4096 once the profile says so - the reason DDS-008 exists."""
        token = (Path(".aios") / "admin.token").read_text(encoding="utf-8").strip()
        core = Core(self.path / "core.db", token,
                    model_config=load_model_config(write_config(self.path)))
        self.addCleanup(core.close)
        self.assertEqual(core.runtime.output_ceiling("default"), CEILING)

    def test_an_undeclared_profile_gets_the_platform_default(self):
        token = (Path(".aios") / "admin.token").read_text(encoding="utf-8").strip()
        core = Core(self.path / "core.db", token, model_config=load_model_config(write_config(
            self.path, ceiling=None)))
        self.addCleanup(core.close)
        # None is dropped by `or None`, which is the intended meaning of "not declared". The
        # platform default is 128K: it was 4096, which refused a request a reasoning model
        # is built to answer and was enforced before any profile's own declaration.
        self.assertEqual(core.runtime.output_ceiling("default"), 131072)

    def test_a_bare_backend_call_that_names_no_budget_uses_the_profile_ceiling(self):
        """`max_tokens` is optional, so a caller cannot get it wrong by guessing.

        The flake this removes: a bare call passing 256 asked a reasoning model for 256
        tokens of *total* output. Reasoning tokens come out of the same budget, so the
        model spent all of it thinking and returned nothing - reported as MODEL_NO_CONTENT.
        Omitting the argument is the fix; there is no magic number to get wrong.
        """
        backend = create_backend(
            kind=CONFIG["categories"]["generation"]["profiles"]["default"]["kind"],
            base_url=CONFIG["categories"]["generation"]["profiles"]["default"]["base_url"],
            model=CONFIG["categories"]["generation"]["profiles"]["default"]["model"],
            api_key="k", max_output_tokens=CEILING)
        self.assertEqual(backend.output_limit(), CEILING)
        self.assertEqual(backend.output_limit(None), CEILING)
        # An explicit value still wins - the parameter is optional, not ignored.
        self.assertEqual(backend.output_limit(256), 256)

    def test_a_profile_that_declares_no_ceiling_still_gets_the_platform_default(self):
        backend = create_backend(
            kind=CONFIG["categories"]["generation"]["profiles"]["default"]["kind"],
            base_url=CONFIG["categories"]["generation"]["profiles"]["default"]["base_url"],
            model=CONFIG["categories"]["generation"]["profiles"]["default"]["model"],
            api_key="k")
        self.assertEqual(backend.output_limit(), 131072)

    def test_a_bare_call_that_names_no_budget_still_sends_one(self):
        """Omitting the parameter removes the guess, not the field.

        The field is the anchor for `completion_tokens >= max_tokens`, which is how a
        reasoning model that spends everything thinking is told apart from one that
        answered. Dropping it would turn a clear MODEL_NO_CONTENT into a silent empty
        result, so the payload keeps the field and the backend fills it in.
        """
        endpoint = RecordingEndpoint()
        self.addCleanup(endpoint.close)
        backend = OpenAICompatibleBackend(endpoint.url, "m", "k", max_output_tokens=CEILING)
        backend.generate_messages([{"role": "user", "content": "hi"}])
        self.assertEqual(endpoint.requests[0]["max_tokens"], CEILING)

    def test_an_explicit_budget_is_still_sent_verbatim(self):
        endpoint = RecordingEndpoint()
        self.addCleanup(endpoint.close)
        backend = OpenAICompatibleBackend(endpoint.url, "m", "k", max_output_tokens=CEILING)
        backend.generate_messages([{"role": "user", "content": "hi"}], 512)
        self.assertEqual(endpoint.requests[0]["max_tokens"], 512)


if __name__ == "__main__":
    unittest.main()
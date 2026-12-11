import json
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path

from aios.sdk.client import Client
from aios.control.core import Core
from aios.infra.errors import AiosError
from aios.interface.http import Server
from tests.test_core import ADMIN, manifest


class HttpTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.core = Core(Path(self.temp.name) / "core.db", ADMIN, simulate_vehicle=True)
        self.server = Server(("127.0.0.1", 0), self.core)
        self.thread = threading.Thread(target=self.server.serve_forever)
        self.thread.start()
        self.endpoint = f"http://127.0.0.1:{self.server.server_port}"
        self.admin = Client(self.endpoint, ADMIN)

    def tearDown(self):
        self.server.shutdown()
        self.thread.join()
        self.server.server_close()
        self.core.close()
        self.temp.cleanup()

    def test_sdk_roundtrip_install_generate_events(self):
        m = manifest()
        installed = self.admin.call("admin.apps.install", {"manifest": m, "grants": m["permissions"]})
        app = Client(self.endpoint, installed["token"])
        app.call("app.transition", {"state": "foreground"})
        completion = app.generate([{"role": "user", "content": "explain remaining range"}])
        self.assertEqual(completion["object"], "chat.completion")
        self.assertIn("range", completion["choices"][0]["message"]["content"])
        self.assertTrue(app.call("events.poll")["events"])

    def test_version_auth_and_invalid_payload(self):
        for payload, token, expected in [
            ({"id": "1", "api_version": "2", "method": "system.info"}, ADMIN, "API_VERSION_UNSUPPORTED"),
            ({"id": "1", "api_version": "1", "method": "system.info"}, "bad", "UNAUTHENTICATED"),
            ([], ADMIN, "INVALID_ARGUMENT"),
            ({"id": {}, "api_version": "1"}, ADMIN, "INVALID_ARGUMENT"),
        ]:
            request = urllib.request.Request(self.endpoint + "/v1/rpc", data=json.dumps(payload).encode(),
                                             headers={"Content-Type": "application/json", "Authorization": "Bearer " + token})
            with self.assertRaises(urllib.error.HTTPError) as context:
                urllib.request.urlopen(request)
            with context.exception as response:
                self.assertEqual(json.load(response)["error"]["code"], expected)

    def test_client_exposes_platform_errors(self):
        with self.assertRaises(AiosError) as context:
            Client(self.endpoint, "bad").call("system.info")
        self.assertEqual(context.exception.code, "UNAUTHENTICATED")

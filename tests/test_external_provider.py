"""External Provider host: stdio handshake, cancellation and restart budget."""
import os
import sys
import tempfile
import unittest
from pathlib import Path

from aios.hal.protocol import (PROTOCOL_VERSION, ExternalProviderClient,
                               scrubbed_environment)
from aios.infra.errors import AiosError

FIXTURE = Path(__file__).parent / "fixtures" / "external_provider.py"


def command(*args):
    return [sys.executable, "-u", str(FIXTURE), *args]


class ExternalProviderTests(unittest.TestCase):
    def client(self, *args, **options):
        options.setdefault("restart_delay_s", 0)
        client = ExternalProviderClient(command(*args), **options)
        self.addCleanup(client.close)
        return client

    def test_handshake_and_capabilities(self):
        client = self.client().start()
        self.assertEqual(client.hello["protocol"], PROTOCOL_VERSION)
        self.assertEqual(client.hello["provider"], "fixture")
        self.assertFalse(client.simulated)
        capabilities = client.capabilities()
        self.assertEqual(capabilities[0]["component"], "camera")
        self.assertEqual(capabilities[0]["operations"], ["capture", "open_stream"])
        self.assertEqual(client.call("echo", {"value": 7}), {"value": 7})

    def test_the_provider_environment_carries_no_credentials_or_proxies(self):
        environ = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "HOME": tempfile.gettempdir(),
            "SAFE_VAR": "visible",
            "AIOS_TOKEN_FILE": "/run/aios/token",
            "AIOS_LOG_LEVEL": "debug",
            "OPENAI_API_KEY": "sk-test",
            "ANTHROPIC_API_KEY": "sk-ant",
            "HTTP_PROXY": "http://proxy.invalid:3128",
            "HTTPS_PROXY": "http://proxy.invalid:3128",
            "MY_SECRET_TOKEN": "shh",
            "CREDENTIALS_DIRECTORY": "/run/credentials",
        }
        client = self.client(environ=environ).start()
        seen = set(client.hello["env"])
        self.assertIn("SAFE_VAR", seen)
        for forbidden in ("AIOS_TOKEN_FILE", "AIOS_LOG_LEVEL", "OPENAI_API_KEY",
                          "ANTHROPIC_API_KEY", "HTTP_PROXY", "HTTPS_PROXY",
                          "MY_SECRET_TOKEN", "CREDENTIALS_DIRECTORY"):
            self.assertNotIn(forbidden, seen)
        self.assertEqual(scrubbed_environment({"api_key": "x"}), {})

    def test_a_provider_error_code_reaches_the_caller(self):
        client = self.client("--fail", "read").start()
        with self.assertRaises(AiosError) as caught:
            client.call("read", {"signal": "speed"})
        self.assertEqual(caught.exception.code, "CAMERA_BUSY")
        self.assertEqual(caught.exception.message, "lens in use")

    def test_a_timeout_kills_the_process_and_the_next_call_restarts(self):
        client = self.client("--hang", "read", max_restarts=3).start()
        first_pid = client.hello["pid"]
        with self.assertRaises(AiosError) as caught:
            client.call("read", timeout_s=0.2)
        self.assertEqual(caught.exception.code, "PROVIDER_TIMEOUT")
        self.assertEqual(client.call("echo", {"after": "restart"}), {"after": "restart"})
        self.assertEqual(client.restarts, 1)
        self.assertNotEqual(client.hello["pid"], first_pid)

    def test_a_crash_is_detected_and_counted(self):
        client = self.client(max_restarts=2).start()
        with self.assertRaises(AiosError) as caught:
            client.call("die")
        self.assertEqual(caught.exception.code, "COMPONENT_UNAVAILABLE")
        self.assertEqual(client.call("echo", {"ok": True}), {"ok": True})
        self.assertEqual(client.restarts, 1)

    def test_the_restart_budget_is_finite(self):
        client = self.client("--hang", "read", max_restarts=0).start()
        with self.assertRaises(AiosError) as caught:
            client.call("read", timeout_s=0.2)
        self.assertEqual(caught.exception.code, "PROVIDER_TIMEOUT")
        with self.assertRaises(AiosError) as caught:
            client.call("echo", {})
        self.assertEqual(caught.exception.code, "COMPONENT_UNAVAILABLE")
        self.assertIn("after 0 restarts", caught.exception.message)

    def test_a_protocol_version_mismatch_is_refused(self):
        client = self.client("--protocol", str(PROTOCOL_VERSION + 1))
        with self.assertRaises(AiosError) as caught:
            client.start()
        self.assertEqual(caught.exception.code, "PROTOCOL_MISMATCH")
        with self.assertRaises(AiosError):
            client.call("echo", {})

    def test_binary_fields_are_decoded_by_name(self):
        client = self.client().start()
        frame = client.read_frame("camera", 100)
        self.assertEqual(frame["payload"], b"\x89PNG\r\n\x1a\nfixture")
        self.assertNotIn("payload_base64", frame)
        chunk = client.read_chunk("recorder", 100)
        self.assertEqual(chunk["payload"], b"opus")
        self.assertEqual(chunk["pcm"], b"\x01\x02")
        self.assertNotIn("pcm_base64", chunk)

    def test_a_bad_command_is_rejected_before_spawning(self):
        with self.assertRaises(AiosError) as caught:
            ExternalProviderClient([])
        self.assertEqual(caught.exception.code, "INVALID_ARGUMENT")
        with self.assertRaises(AiosError) as caught:
            ExternalProviderClient(["sh"], timeout_s=0)
        self.assertEqual(caught.exception.code, "INVALID_ARGUMENT")


if __name__ == "__main__":
    unittest.main()

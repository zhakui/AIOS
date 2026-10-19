"""CLI `call` parameter resolution: positional, --params, --params-file, stdin."""
import argparse
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from aios.infra.errors import AiosError
from aios.interface.cli import resolve_call_params


def namespace(**kwargs):
    base = {"params": None, "params_option": None, "params_file": None}
    base.update(kwargs)
    return argparse.Namespace(**base)


class CallParamsTests(unittest.TestCase):
    def test_positional_and_flag_forms(self):
        self.assertEqual(resolve_call_params(namespace(params='{"a":1}')), {"a": 1})
        self.assertEqual(resolve_call_params(namespace(params_option='{"b":2}')), {"b": 2})
        self.assertEqual(resolve_call_params(namespace()), {})

    def test_flag_wins_over_positional(self):
        args = namespace(params='{"a":1}', params_option='{"b":2}')
        self.assertEqual(resolve_call_params(args), {"b": 2})

    def test_params_file(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "params.json"
            path.write_text(json.dumps({"service": "weather", "config": {"base_url": "https://x/y"}}), encoding="utf-8")
            self.assertEqual(resolve_call_params(namespace(params_file=path)),
                             {"service": "weather", "config": {"base_url": "https://x/y"}})

    def test_params_file_from_stdin(self):
        with mock.patch("sys.stdin", io.StringIO('{"from":"stdin"}')):
            self.assertEqual(resolve_call_params(namespace(params_file="-")), {"from": "stdin"})

    def test_inline_json_without_quotes_explains_powershell(self):
        # PowerShell hands native programs {service:weather} (quotes stripped).
        with self.assertRaises(AiosError) as error:
            resolve_call_params(namespace(params="{service:weather}"))
        self.assertEqual(error.exception.code, "INVALID_ARGUMENT")
        self.assertIn("double quotes", error.exception.message)
        self.assertIn("--params-file", error.exception.message)

    def test_invalid_json_is_reported_with_origin(self):
        with self.assertRaises(AiosError) as error:
            resolve_call_params(namespace(params="not json"))
        self.assertEqual(error.exception.code, "INVALID_ARGUMENT")
        self.assertIn("inline argument", error.exception.message)

    def test_non_object_payload_rejected(self):
        with self.assertRaises(AiosError) as error:
            resolve_call_params(namespace(params="[1,2]"))
        self.assertEqual(error.exception.code, "INVALID_ARGUMENT")


class ServeStartupTests(unittest.TestCase):
    """`serve` must build a Core on the path the config precedence above it advertises.

    The Core construction used to sit inside the `else` arm that runs when no model config
    was given, so `serve --models-config` - the documented form, and the only one the
    precedence comment above it justifies - built a backend and then fell through to
    `UnboundLocalError` at the first use of `core`. Nothing tested that arm, because every
    CLI test called something else.
    """

    def _serve(self, with_config):
        """Drive `run(["serve"])` with the server stubbed, and return what it built."""
        home = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: None)
        (home / "admin.token").write_text("t" * 32, encoding="utf-8")
        argv = ["--home", str(home), "serve", "--port", "0"]
        if with_config:
            (home / "cloud.key").write_text("not-a-real-key", encoding="utf-8")
            config = {"categories": {"generation": {"default": "d", "profiles": {
                "d": {"enabled": True, "kind": "fixture", "model": "m",
                      "api_key_file": "cloud.key"}}}}}
            path = home / "models.json"
            path.write_text(json.dumps(config), encoding="utf-8")
            argv += ["--models-config", str(path)]
        built = {}

        class StopServer:
            def __init__(self, address, core):
                built["core"] = core

            def serve_forever(self, poll_interval=0.1):
                built["served"] = True

            def server_close(self):
                pass

        from aios.interface import cli as cli_module
        with mock.patch.object(cli_module, "Server", StopServer), \
                mock.patch.object(cli_module.signal, "signal", lambda *a: None):
            cli_module.run(cli_module.parser().parse_args(argv))
        return built

    def test_serve_builds_a_core_with_a_model_config(self):
        # `run` closes the Core in its own finally block, so nothing to tear down here.
        built = self._serve(with_config=True)
        self.assertIsNotNone(built.get("core"), "no Core was built on the --models-config path")

    def test_serve_builds_a_core_without_a_model_config(self):
        built = self._serve(with_config=False)
        self.assertIsNotNone(built.get("core"))


if __name__ == "__main__":
    unittest.main()

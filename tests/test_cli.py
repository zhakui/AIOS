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


if __name__ == "__main__":
    unittest.main()

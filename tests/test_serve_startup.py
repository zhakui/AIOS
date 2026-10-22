"""Regression test for the startup paths that the docs tell operators to use.

Two defects are covered here, both found by running the documented `serve` command rather
than by a unit test that stubbed the pieces:

1. `core` was only constructed in the branch taken when *no* model config was given, so
   `serve --models-config` died on `UnboundLocalError` - the exact form the config
   precedence comment above it recommends.
2. `Server` assigned `self.reaper` only *after* binding the socket. `socketserver` calls
   `server_close()` on a partially-built server when the bind fails, so a taken or reserved
   port surfaced as `no attribute 'reaper'` and hid the real reason.

The second is why this file constructs a real `Server` instead of a stub: a stub's
`__init__` cannot fail, and a test of the failure path that cannot fail proves nothing.
"""
import json
import socket
import tempfile
import unittest
from pathlib import Path

from aios.control.core import Core
from aios.infra.errors import AiosError
from aios.interface.http import Server
from tests.test_core import ADMIN, manifest


class HttpServerStartupTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        home = Path(self.temp.name)
        (home / "admin.token").write_text("t" * 32, encoding="utf-8")
        self.home = home

    def core(self, **overrides):
        core = Core(self.home / "core.db", ADMIN, simulate_vehicle=True, **overrides)
        self.addCleanup(core.close)
        return core

    def free_port(self):
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            return s.getsockname()[1]

    def test_server_close_survives_a_server_that_never_bound(self):
        """The failure path itself must not replace the reason with a different error."""
        port = self.free_port()
        # Occupy the port so `super().__init__` fails inside `server_bind`.
        blocker = socket.socket()
        blocker.bind(("127.0.0.1", port))
        blocker.listen(1)
        self.addCleanup(lambda: blocker.close())

        with self.assertRaises(Exception) as caught:
            Server(("127.0.0.1", port), self.core())

        # Before the fix this was `AttributeError: no attribute 'reaper'`, which names
        # neither the socket nor the cause. The real failure has to be the one reported.
        self.assertNotIn("reaper", str(caught.exception))

    def test_server_starts_stops_and_reports_its_port(self):
        """And the ordinary path still works: binds, ticks, closes."""
        port = self.free_port()
        server = Server(("127.0.0.1", port), self.core())
        self.addCleanup(server.server_close)
        # The scheduler belongs to the Core, not to the server: the server used to run
        # its own reaper thread, which meant two schedulers once the Core owned one.
        self.assertIsNotNone(server.core._scheduler)
        self.assertTrue(server.core._scheduler.is_alive())
        self.assertGreater(server.server_port, 0)
        server.stopping.set()


class ServeCommandTests(unittest.TestCase):
    """`serve` must build a Core on the path the config precedence above it advertises."""

    def _serve(self, with_config, port=0):
        home = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: None)
        (home / "admin.token").write_text("t" * 32, encoding="utf-8")
        argv = ["--home", str(home), "serve", "--port", str(port)]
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

        from unittest import mock
        from aios.interface import cli as cli_module
        with mock.patch.object(cli_module, "Server", StopServer), \
                mock.patch.object(cli_module.signal, "signal", lambda *a: None):
            cli_module.run(cli_module.parser().parse_args(argv))
        return built

    def test_serve_builds_a_core_with_a_model_config(self):
        # `run` closes the Core in its own finally block, so nothing to tear down here.
        built = self._serve(with_config=True)
        self.assertIsNotNone(built.get("core"),
                             "no Core was built on the --models-config path")

    def test_serve_builds_a_core_without_a_model_config(self):
        built = self._serve(with_config=False)
        self.assertIsNotNone(built.get("core"))


if __name__ == "__main__":
    unittest.main()
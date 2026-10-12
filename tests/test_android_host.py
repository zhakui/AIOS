import json
import shlex
import subprocess
import tempfile
import unittest
from pathlib import Path

from aios.control.android_host import AndroidHost
from aios.control.core import Core
from aios.infra.errors import AiosError
from aios.infra.package.bundle import pack
from aios.infra.signing import keygen
from tests.test_core import ADMIN, manifest


class FakeAdb:
    def __init__(self):
        self.commands = []
        self.installed = None
        self.alive = False
        self.user = 0

    def __call__(self, command, **kwargs):
        args = command[3:]
        self.commands.append((args, kwargs.get("input")))
        if args[0] == "get-state":
            output = "device\n"
        elif args[0] == "install":
            self.installed = 1
            output = "Success\n"
        else:
            remote = shlex.split(args[1])
            if remote[:2] == ["am", "get-current-user"]:
                output = str(self.user)
            elif remote[:4] == ["cmd", "package", "list", "packages"]:
                output = f"package:com.example.apk versionCode:{self.installed}\n" if self.installed else ""
            elif remote[:2] == ["am", "start"]:
                self.alive = True
                output = "Status: ok\n"
            elif remote[:2] == ["am", "force-stop"]:
                self.alive = False
                output = ""
            elif remote[0] == "pidof":
                output = "1234" if self.alive else ""
            elif remote[:3] == ["cmd", "package", "uninstall"]:
                self.installed = None
                output = "Success\n"
            else:
                output = ""
        return subprocess.CompletedProcess(command, 0, output.encode(), b"")


class AndroidHostTests(unittest.TestCase):
    def test_signed_apk_deployment_lifecycle_and_uninstall(self):
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            adb = FakeAdb()
            host = AndroidHost("test-device", runner=adb)
            core = Core(home / "core.db", ADMIN, app_root=home / "apps", android_host=host, simulate_vehicle=True)
            try:
                keys = keygen()
                core.dispatch(ADMIN, "admin.publisher.trust", {"public_key": keys["public_key"], "app_prefix": "com.example."})
                source = home / "package"
                source.mkdir()
                m = manifest("com.example.apk")
                m["runtime"] = {"type": "android", "entrypoint": "app.apk", "android": {"version_code": 1, "activity": ".MainActivity"}}
                (source / "manifest.json").write_text(json.dumps(m))
                (source / "app.apk").write_bytes(b"test-double-apk-not-installed-on-a-real-device")
                bundle = home / "app.aiosapp"
                pack(source, bundle, keys["private_key"])
                deployed = core.deploy(ADMIN, bundle.read_bytes(), grant_requested=True)
                install_args, payload = next(item for item in adb.commands if item[0][0] == "install")
                self.assertEqual(install_args[install_args.index("--pkg") + 1], "com.example.apk")
                self.assertTrue(Path(install_args[-1]).is_file())
                core.dispatch(deployed["token"], "app.transition", {"state": "foreground"})
                self.assertTrue(adb.alive)
                self.assertEqual(core.dispatch(deployed["token"], "app.self", {})["process"]["host"], "android-guest")
                adb.user = 10
                core.last_process_poll = 0
                self.assertEqual(core.dispatch(deployed["token"], "app.self", {})["state"], "stopped")
                self.assertFalse(adb.alive)
                adb.user = 0
                core.dispatch(deployed["token"], "app.transition", {"state": "foreground"})
                core.dispatch(deployed["token"], "app.transition", {"state": "stopped"})
                self.assertFalse(adb.alive)
                with self.assertRaises(AiosError) as error:
                    core.dispatch(ADMIN, "admin.apps.rollback", {"app_id": "com.example.apk"})
                self.assertEqual(error.exception.code, "NOT_SUPPORTED")
                core.dispatch(ADMIN, "admin.apps.uninstall", {"app_id": "com.example.apk"})
                self.assertIsNone(adb.installed)
            finally:
                core.close()

    def test_does_not_replace_unmanaged_apk_or_cross_android_user(self):
        adb = FakeAdb()
        adb.installed = 1
        host = AndroidHost("device", runner=adb)
        m = manifest("com.example.apk")
        m["runtime"] = {"type": "android", "android": {"version_code": 1, "activity": ".MainActivity"}}
        with self.assertRaises(AiosError) as error:
            host.install(m, "not-read.apk")
        self.assertEqual(error.exception.code, "CONFLICT")
        adb.user = 10
        with self.assertRaises(AiosError) as error:
            host.start(m)
        self.assertEqual(error.exception.code, "STATE_RESTRICTED")

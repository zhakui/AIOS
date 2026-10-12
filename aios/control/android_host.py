"""APK integration with an existing Android 14 guest; Android retains HAL ownership."""
import re
import shlex
import subprocess
from pathlib import Path

from ..infra.errors import AiosError, require, text, integer


class AndroidHost:
    def __init__(self, serial, user=0, adb="adb", runner=subprocess.run):
        self.serial = text(serial, "adb serial", 128)
        self.user = integer(user, "Android user", 0, 100000)
        self.adb = adb
        self.runner = runner

    def _run(self, args, payload=None, timeout=30, check=True):
        try:
            result = self.runner([self.adb, "-s", self.serial, *args], input=payload,
                                 stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout)
        except (OSError, subprocess.TimeoutExpired) as error:
            raise AiosError("ANDROID_UNAVAILABLE", "ADB command could not complete") from error
        output = result.stdout.decode("utf-8", errors="replace")
        if check:
            require(result.returncode == 0 and "SecurityException" not in output, "ANDROID_COMMAND_FAILED",
                    (output + result.stderr.decode("utf-8", errors="replace"))[:4096])
        return output

    def shell(self, *args, check=True):
        return self._run(["shell", shlex.join(map(str, args))], check=check)

    def probe(self):
        state = self._run(["get-state"]).strip()
        sdk = self.shell("getprop", "ro.build.version.sdk").strip()
        version = self.shell("getprop", "ro.build.version.release").strip()
        abis = self.shell("getprop", "ro.product.cpu.abilist").strip().split(",")
        features = self.shell("pm", "list", "features").splitlines()
        return {"connected": state == "device", "sdk": int(sdk) if sdk.isdigit() else None,
                "android_version": version, "abis": abis, "automotive": "feature:android.hardware.type.automotive" in features,
                "current_android_user": self.current_user(), "configured_android_user": self.user,
                "host": "existing-android-guest", "transport": "adb", "apk_runtime": "Android PackageManager/ART",
                "hardware_owner": "Android HAL", "qnx_integration": "OEM-managed"}

    def current_user(self):
        value = self.shell("am", "get-current-user").strip()
        require(value.isdigit(), "ANDROID_COMMAND_FAILED", "cannot determine current Android user")
        return int(value)

    def installed_version(self, package):
        output = self.shell("cmd", "package", "list", "packages", "-u", "--show-versioncode", package)
        match = re.search(r"^package:" + re.escape(package) + r" versionCode:(\d+)\s*$", output, re.MULTILINE)
        return int(match.group(1)) if match else None

    def install(self, manifest, path, owned=False):
        package = manifest["app"]["id"]
        expected = manifest["runtime"]["android"]["version_code"]
        require(self.current_user() == self.user, "STATE_RESTRICTED", "Android occupant/user changed")
        require(owned or self.installed_version(package) is None, "CONFLICT", "APK already exists outside this AIOS deployment")
        # adb exec-in is one-way in platform-tools 33 and discards PackageManager status.
        # The standard installer preserves stdout/exit status and forwards --pkg to PM.
        output = self._run(["install", "--no-streaming", "-r", "--user", str(self.user),
                            "--pkg", package, str(Path(path).resolve())], timeout=120)
        require(re.search(r"^Success\b", output, re.MULTILINE), "ANDROID_INSTALL_FAILED", output[:4096] or "PackageManager returned no install status")
        require(self.installed_version(package) == expected, "ANDROID_VERSION_MISMATCH", "APK versionCode differs from signed manifest")
        return {"package": package, "version_code": expected, "android_user": self.user}

    def start(self, manifest):
        package = manifest["app"]["id"]
        require(self.current_user() == self.user, "STATE_RESTRICTED", "Android occupant/user changed")
        require(self.installed_version(package) == manifest["runtime"]["android"]["version_code"],
                "ANDROID_VERSION_MISMATCH", "installed Android package drifted from AIOS release")
        activity = manifest["runtime"]["android"].get("activity")
        if activity:
            component = package + "/" + activity
        else:
            output = self.shell("cmd", "package", "resolve-activity", "--brief", "--user", self.user,
                                "-a", "android.intent.action.MAIN", "-c", "android.intent.category.LAUNCHER", "-p", package)
            matches = [line.strip() for line in output.splitlines() if line.strip().startswith(package + "/")]
            require(len(matches) == 1, "NOT_FOUND", "APK has no unique launcher activity")
            component = matches[0]
        require(re.fullmatch(re.escape(package) + r"/[A-Za-z0-9_.$]+", component), "INVALID_ARGUMENT", "invalid Android component")
        output = self.shell("am", "start", "-W", "--user", self.user, "-n", component)
        require("Status: ok" in output and "Error:" not in output, "ANDROID_START_FAILED", output[:4096])
        return {"component": component, "android_user": self.user}

    def stop(self, package):
        self.shell("am", "force-stop", "--user", self.user, package)

    def pids(self, package):
        result = self.shell("pidof", package, check=False).strip()
        return [int(pid) for pid in result.split() if pid.isdigit()]

    def uninstall(self, package):
        self.stop(package)
        output = self.shell("cmd", "package", "uninstall", "--user", self.user, package)
        require(re.search(r"^Success\b", output, re.MULTILINE), "ANDROID_UNINSTALL_FAILED", output[:4096])

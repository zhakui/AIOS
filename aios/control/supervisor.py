"""Process ownership. Development mode is explicit; Linux mode uses transient systemd units."""
import os
import hashlib
import signal
import subprocess
import sys
from pathlib import Path

from ..infra.errors import AiosError, require


def _process_host():
    """Locate the managed-process host by importing it, not by guessing a path.

    A hardcoded relative path silently breaks when the package layout changes, and the
    failure is invisible because the child's stderr is discarded.
    """
    import importlib.util
    spec = importlib.util.find_spec("aios.services.isolate.process_host")
    if spec is None or not spec.origin:
        raise AiosError("NOT_SUPPORTED", "managed process host is not installed")
    return Path(spec.origin)


class Supervisor:
    def __init__(self, root, mode="disabled", endpoint="http://127.0.0.1:8765", android=None):
        require(mode in ("disabled", "development", "systemd"), "INVALID_ARGUMENT", "invalid process mode")
        require(mode != "systemd" or sys.platform == "linux", "NOT_SUPPORTED", "systemd hosting requires Linux")
        self.root = Path(root).resolve() if root else None
        self.mode = mode
        self.endpoint = endpoint
        self.android = android
        self.processes = {}

    def support(self, manifest):
        r = manifest["resources"]
        enforced = {"memory_limit_mb", "cpu_quota_percent", "tasks_limit"} & set(r)
        if manifest["runtime"]["type"] == "android":
            require(not enforced, "NOT_SUPPORTED", "Android guest does not expose AIOS per-process cgroup budgets")
            return
        # Development hosting can now honor budget manifests: the process guardian applies
        # POSIX rlimits where the platform allows (DDS-047). What each budget field maps
        # to - and which ones a platform refuses - is reported per process in metrics
        # (`budget_source`), never silently assumed.
        require(not enforced or self.mode in ("systemd", "development"), "NOT_SUPPORTED",
                "declared process budgets require systemd or development hosting: " + ",".join(sorted(enforced)))

    def token_path(self, app_id):
        return self.root / "credentials" / (app_id + ".token")

    def credential(self, app_id, token):
        folder = self.root / "credentials"
        folder.mkdir(parents=True, exist_ok=True, mode=0o700)
        path = self.token_path(app_id)
        temporary = path.with_suffix(".next")
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(token)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)

    def start(self, app, release):
        self.support(app["manifest"])
        if app["id"] in self.processes:
            return self.status(app["id"])
        runtime = app["manifest"]["runtime"]
        entry = Path(release["path"]) / runtime["entrypoint"]
        require(isinstance(release.get("inventory"), dict), "INTEGRITY_ERROR", "release inventory missing")
        for name, digest in release["inventory"].items():
            path = Path(release["path"]) / name
            require(path.is_file() and path.resolve().is_relative_to(Path(release["path"]).resolve()) and
                    hashlib.sha256(path.read_bytes()).hexdigest() == digest,
                    "INTEGRITY_ERROR", "installed release changed since verification")
        require(entry.is_file(), "INVALID_PACKAGE", "entrypoint missing")
        if runtime["type"] == "android":
            require(self.android is not None, "NOT_SUPPORTED", "Android guest host not configured")
            state = self.android.start(app["manifest"])
            self.processes[app["id"]] = {"android": True, "pid": None, "package_id": app["manifest"]["app"]["id"], **state}
            return self.status(app["id"])
        require(self.mode != "disabled", "NOT_SUPPORTED", "process hosting is disabled")
        require(runtime["type"] in ("agent", "native"), "NOT_SUPPORTED", "unsupported managed runtime")
        credential = self.token_path(app["id"])
        require(credential.is_file(), "INVALID_STATE", "managed app credential missing; rotate token")
        args = runtime.get("args", [])
        command = ([sys.executable, str(entry)] if runtime["type"] == "agent" else [str(entry)])
        unit = "aios-managed-" + app["id"]
        if self.mode == "development":
            command += [a.replace("{endpoint}", self.endpoint).replace("{token_file}", str(credential)) for a in args]
            env = {key: os.environ[key] for key in ("PATH", "SYSTEMROOT", "WINDIR", "TEMP", "TMP") if key in os.environ}
            env.update({"AIOS_ENDPOINT": self.endpoint, "AIOS_TOKEN_FILE": str(credential),
                        "PYTHONPATH": str(Path(__file__).resolve().parents[1]), "PYTHONUTF8": "1", "PYTHONDONTWRITEBYTECODE": "1"})
            # Budgets travel to the guardian as AIOS_BUDGET_* env vars rather than argv:
            # they are operating instruction, not identity, and env survives the arg list
            # being shell-inspected. With a budget the guardian writes one readiness line
            # ("field=source,...") to stderr - the child shares the guardian's stdout, so
            # stderr is the only channel that is the guardian's alone. Reading the line
            # back is what keeps metrics honest: they report what the platform enforced,
            # never what was asked (DDS-047).
            resources = app["manifest"]["resources"]
            budgeted = [key for key in ("memory_limit_mb", "cpu_quota_percent", "tasks_limit")
                        if key in resources]
            if budgeted:
                env.update({"AIOS_BUDGET_" + key.upper(): str(resources[key]) for key in budgeted})
            process = subprocess.Popen([sys.executable, str(_process_host()), *command], cwd=release["path"], env=env,
                                       stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                                       stderr=subprocess.PIPE, start_new_session=os.name != "nt")
            applied = {}
            if budgeted:
                line = process.stderr.readline().decode("utf-8", "replace").strip()
                for field in line.split(","):
                    key, _, value = field.partition("=")
                    if key in budgeted and value in ("rlimit", "unavailable"):
                        applied[key] = value
            self.processes[app["id"]] = {"process": process, "pid": process.pid,
                                         "budget_source": applied or None}
        else:
            require(not any("{token_file}" in a for a in args), "INVALID_ARGUMENT",
                    "systemd apps must read AIOS credentials from CREDENTIALS_DIRECTORY")
            r = app["manifest"]["resources"]
            properties = {
                "DynamicUser": "yes", "NoNewPrivileges": "yes", "PrivateTmp": "yes", "PrivateDevices": "yes",
                "ProtectSystem": "strict", "ProtectHome": "yes", "ProtectControlGroups": "yes",
                "ProtectKernelTunables": "yes", "ProtectKernelModules": "yes", "RestrictSUIDSGID": "yes",
                "DevicePolicy": "closed", "CapabilityBoundingSet": "", "KillMode": "control-group",
                "TimeoutStopSec": "2s", "MemoryMax": f"{r.get('memory_limit_mb', 512)}M",
                "CPUQuota": f"{r.get('cpu_quota_percent', 50)}%", "TasksMax": str(r.get("tasks_limit", 32)),
                "IPAddressDeny": "any", "IPAddressAllow": "localhost",
                "LoadCredential": "app.token:" + str(credential),
                "BindReadOnlyPaths": release["path"] + ":/opt/aios-app",
                "SystemCallFilter": "@system-service",
            }
            launch = ["systemd-run", "--quiet", "--collect", "--service-type=exec", "--unit=" + unit,
                      "--working-directory=/opt/aios-app", "--setenv=AIOS_ENDPOINT=" + self.endpoint,
                      "--setenv=PYTHONDONTWRITEBYTECODE=1"]
            command = ([sys.executable, "/opt/aios-app/" + runtime["entrypoint"]] if runtime["type"] == "agent"
                       else ["/opt/aios-app/" + runtime["entrypoint"]])
            launch += [f"--property={k}={v}" for k, v in properties.items()]
            # Applications use an installed SDK, not a repository PYTHONPATH in isolated mode.
            subprocess.run(launch + ["--"] + command + [a.replace("{endpoint}", self.endpoint) for a in args],
                           check=True, timeout=10, capture_output=True)
            self.processes[app["id"]] = {"unit": unit, "pid": None}
        return self.status(app["id"])

    def status(self, app_id):
        info = self.processes.get(app_id)
        return {"managed": info is not None, "pid": info.get("pid") if info else None,
                "unit": info.get("unit") if info else None, "host": "android-guest" if info and info.get("android") else self.mode,
                "budget_source": info.get("budget_source") if info else None}

    def stop(self, app_id):
        info = self.processes.get(app_id)
        if not info:
            return
        if info.get("android"):
            self.android.stop(info["package_id"])
        elif "unit" in info:
            subprocess.run(["systemctl", "stop", info["unit"]], check=True, timeout=10, capture_output=True)
        else:
            process = info["process"]
            if process.stdin:
                process.stdin.close()
            if process.poll() is None:
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    if os.name != "nt":
                        os.killpg(process.pid, signal.SIGKILL)
                    else:
                        subprocess.run(["taskkill", "/PID", str(process.pid), "/T", "/F"], capture_output=True, timeout=10)
                    process.wait(timeout=5)
        self.processes.pop(app_id, None)

    def exited(self):
        results = []
        for app_id, info in list(self.processes.items()):
            if info.get("android"):
                try:
                    if self.android.current_user() == self.android.user:
                        if self.android.pids(info["package_id"]):
                            continue
                    else:
                        self.android.stop(info["package_id"])
                except AiosError:
                    pass  # Lost guest connection revokes control-plane authority.
                code = None
            elif "process" in info:
                code = info["process"].poll()
                if code is None:
                    continue
            else:
                result = subprocess.run(["systemctl", "is-active", info["unit"]], timeout=5,
                                        capture_output=True, text=True)
                if result.stdout.strip() in ("active", "activating"):
                    continue
                code = None  # Unit exit status may already be collected by systemd.
            self.processes.pop(app_id, None)
            if "process" in info and info["process"].stdin:
                info["process"].stdin.close()
            results.append((app_id, code))
        return results

    def close(self):
        for app_id in list(self.processes):
            self.stop(app_id)

    def reconcile(self, app_ids):
        if self.mode == "systemd":
            # Transient units can outlive a crashed core. Revoke them before serving requests.
            for app_id in app_ids:
                subprocess.run(["systemctl", "stop", "aios-managed-" + app_id], timeout=10, capture_output=True)

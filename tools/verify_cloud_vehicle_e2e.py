#!/usr/bin/env python3
"""SA8255 vehicle-level cloud model e2e verification.

Architecture: device app -> (adb reverse) -> host Core (cloud backend) -> cloud API.

Host Core runs with --models-config (real model config) and --android-serial
(device managed via host adb). The on-device app connects to the host Core
through `adb reverse tcp:8765 tcp:8765`, so the device needs no internet.
An `embedding` model profile is registered as fixture because chat endpoints
typically serve no embeddings (knowledge/RAG indexing still works).

Usage:
  python tools/verify_cloud_vehicle_e2e.py
  python tools/verify_cloud_vehicle_e2e.py --serial fb353fd5 --port 8765
  python tools/verify_cloud_vehicle_e2e.py --json
"""
import argparse
import json
import os
import secrets
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from aios.sdk.client import Client  # noqa: E402
from aios.infra.errors import AiosError  # noqa: E402


def parse_args():
    parser = argparse.ArgumentParser(description="Vehicle-level cloud model e2e verification")
    parser.add_argument("--serial", default="fb353fd5")
    parser.add_argument("--config", type=Path, default=ROOT / ".aios" / "models.json")
    parser.add_argument("--package", type=Path, default=ROOT / ".aios" / "vehicle-native" / "demo.aiosapp")
    parser.add_argument("--publisher", type=Path, default=ROOT / ".aios" / "vehicle-native" / "publisher.pub")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--app-id", default="io.aios.demo")
    parser.add_argument("--adb", default="adb")
    parser.add_argument("--wait", type=int, default=240, help="seconds to wait for on-device result.json")
    parser.add_argument("--json", action="store_true")
    return parser.parse_args()


def adb(args_list, adb_path, serial, timeout=120, check=True):
    cmd = [adb_path, "-s", serial, *args_list]
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, check=check)
    except subprocess.CalledProcessError:
        time.sleep(2.0)
        return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, check=check)


def main():
    args = parse_args()
    report = {"ok": False, "serial": args.serial, "port": args.port, "checks": {}, "errors": [], "warnings": []}
    state = subprocess.run([args.adb, "devices"], capture_output=True, text=True).stdout
    if args.serial not in state or "device" not in state.split(args.serial)[-1][:20]:
        report["errors"].append({"code": "DEVICE_UNAVAILABLE", "message": f"device {args.serial} not connected"})
        return finish(report, args.json)
    report["checks"]["device_connected"] = True

    # Device may have rebooted: restore root adbd and permissive SELinux so the
    # app can read root-provisioned files (matches the deployment preconditions).
    adb(["root"], args.adb, args.serial, check=False)
    subprocess.run([args.adb, "-s", args.serial, "wait-for-device"], timeout=60, capture_output=True)
    time.sleep(1.0)
    identity = adb(["shell", "id"], args.adb, args.serial)
    report["checks"]["adbd_root"] = "uid=0" in (identity.stdout or "")
    adb(["shell", "setenforce", "0"], args.adb, args.serial, check=False)
    mode = adb(["shell", "getenforce"], args.adb, args.serial)
    report["checks"]["selinux_permissive"] = "Permissive" in (mode.stdout or "")

    home = Path(tempfile.mkdtemp(prefix="aios-vehicle-cloud-"))
    (home / "apps").mkdir(parents=True, exist_ok=True)
    token = secrets.token_urlsafe(32)
    token_path = home / "admin.token"
    fd = os.open(token_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as stream:
        stream.write(token + "\n")

    serve = subprocess.Popen(
        [sys.executable, "-m", "aios", "--home", str(home), "serve",
         "--port", str(args.port), "--models-config", str(args.config),
         "--android-serial", args.serial, "--adb", args.adb],
        cwd=str(ROOT), stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    reverse_installed = False
    try:
        endpoint = f"http://127.0.0.1:{args.port}"
        admin = None
        support = None
        last_error = ""
        for _ in range(60):
            try:
                candidate = Client(endpoint, token, timeout=10)
                support = candidate.call("system.support")
                admin = candidate
                break
            except Exception as exc:
                last_error = str(exc)
                time.sleep(0.5)
        if admin is None or support is None:
            report["errors"].append({"code": "BACKEND_ERROR", "message": f"host core did not answer: {last_error}"})
            return finish(report, args.json)
        report["checks"]["core_started"] = True
        report["support"] = {"android_apk_host": support.get("android_apk_host"),
                             "package_signing": support.get("package_signing")}

        admin.call("admin.publisher.trust", {
            "public_key": args.publisher.read_text(encoding="utf-8").strip(),
            "app_prefix": "io.aios."})
        report["checks"]["publisher_trusted"] = True

        admin.call("admin.model.configure", {"profile": "embedding", "kind": "fixture", "revision": "fixture-1"})
        report["checks"]["embedding_profile_fixture"] = True

        # APK may already exist from another AIOS core instance (e.g. on-device
        # deployment); this fresh core has no ownership record, so take over.
        out = adb(["shell", f"pm path {args.app_id}"], args.adb, args.serial, check=False)
        if (out.stdout or "").strip():
            adb(["uninstall", args.app_id], args.adb, args.serial, check=False)
            report["checks"]["apk_takeover_uninstalled"] = True

        release = Client(endpoint, token, timeout=240).deploy(
            args.package.read_bytes(), [], True, "driver")
        app_token = release["token"]
        report["checks"]["package_deployed"] = True
        report["release"] = {k: release[k] for k in release if k != "token"}

        app_files = "/data/user/0/" + args.app_id + "/files"
        adb(["shell", f"rm -f {app_files}/result.json"], args.adb, args.serial)
        conn = json.dumps({"endpoint": endpoint, "token": app_token})
        conn_tmp = home / "connection.json"
        conn_tmp.write_text(conn, encoding="utf-8")
        adb(["push", str(conn_tmp), "/data/local/tmp/aios-conn.json"], args.adb, args.serial)
        adb(["shell",
             f"mkdir -p {app_files} && cp /data/local/tmp/aios-conn.json {app_files}/connection.json && "
             f"OWNER=$(stat -c '%u.%g' /data/user/0/{args.app_id}) && "
             f"chown $OWNER {app_files} {app_files}/connection.json && "
             f"chmod 700 {app_files} && chmod 600 {app_files}/connection.json && rm -f /data/local/tmp/aios-conn.json"],
            args.adb, args.serial)
        report["checks"]["connection_provisioned"] = True

        adb(["reverse", f"tcp:{args.port}", f"tcp:{args.port}"], args.adb, args.serial)
        reverse_installed = True
        report["checks"]["adb_reverse"] = True

        admin.call("admin.apps.transition", {"app_id": release["app_id"], "state": "foreground"})
        report["checks"]["app_foreground"] = True

        raw = ""
        deadline = time.monotonic() + args.wait
        while time.monotonic() < deadline:
            out = adb(["shell", f"cat {app_files}/result.json 2>/dev/null"], args.adb, args.serial, check=False)
            raw = (out.stdout or "").strip()
            if raw.startswith("{"):
                break
            time.sleep(1.0)
        if not raw.startswith("{"):
            report["errors"].append({"code": "TIMEOUT", "message": f"no result.json after {args.wait}s"})
            return finish(report, args.json)
        result = json.loads(raw)
        report["device_result"] = {
            "success": result.get("success"),
            "android_sdk": result.get("android_sdk"),
            "package": result.get("package"),
            "platform_services": result.get("platform_services"),
            "task_state": (result.get("task") or {}).get("state"),
            "task_model": ((result.get("task") or {}).get("result") or {}).get("model"),
            "task_backend": ((result.get("task") or {}).get("result") or {}).get("backend"),
            "task_simulated": ((result.get("task") or {}).get("result") or {}).get("simulated"),
            "task_text_preview": str(((result.get("task") or {}).get("result") or {}).get("text", ""))[:200],
        }
        if result.get("success") is not True:
            report["errors"].append({"code": "APP_CHECK_FAILED", "message": str(result.get("error") or result.get("platform_services"))})
        task = result.get("task") or {}
        if task.get("state") != "succeeded":
            report["errors"].append({"code": "TASK_FAILED", "message": str(task.get("error") or task.get("state"))})
        tr = task.get("result") or {}
        if tr.get("simulated") is not False:
            report["errors"].append({"code": "NOT_REAL_CLOUD", "message": "task output is simulated; expected real cloud"})
        if not str(tr.get("text", "")).strip():
            report["errors"].append({"code": "EMPTY_TEXT", "message": "empty cloud text"})
        if tr.get("backend") not in (None, "openai-compatible"):
            report["errors"].append({"code": "WRONG_BACKEND", "message": f"backend={tr.get('backend')}"})
        services = result.get("platform_services") or {}
        if services and not all(services.values()):
            report["errors"].append({"code": "PLATFORM_SERVICES", "message": str(services)})
        report["checks"]["device_result"] = not report["errors"]
        report["ok"] = not report["errors"]
        return finish(report, args.json)
    except (AiosError, subprocess.SubprocessError, OSError, ValueError) as exc:
        detail = exc.as_dict() if isinstance(exc, AiosError) else {"code": "E2E_ERROR", "message": str(exc)}
        report["errors"].append(detail)
        return finish(report, args.json)
    finally:
        if reverse_installed:
            try:
                adb(["reverse", "--remove", f"tcp:{args.port}"], args.adb, args.serial, check=False)
            except Exception:
                pass
        serve.terminate()
        try:
            serve.wait(timeout=10)
        except subprocess.TimeoutExpired:
            serve.kill()
        if not args.json and serve.stdout:
            log = serve.stdout.read()
            for line in log.splitlines():
                if "listening" in line:
                    print("  core:", line)
            if not report.get("ok"):
                print("  --- core log tail ---")
                for line in log.splitlines()[-60:]:
                    print("  core:", line)


def finish(report, as_json):
    if as_json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        status = "PASS" if report["ok"] else "FAIL"
        print(f"[{status}] vehicle-level cloud model e2e ({report.get('serial')})")
        for name, value in report.get("checks", {}).items():
            print(f"  check {name}: {value}")
        if report.get("support"):
            print(f"  support: {report['support']}")
        if report.get("release"):
            print(f"  release: app={report['release'].get('app_id')} version={report['release'].get('version')}")
        if report.get("device_result"):
            print(f"  device: {json.dumps(report['device_result'], ensure_ascii=False)[:600]}")
        for warn in report.get("warnings", []):
            print(f"  warning: {warn.get('code')}: {warn.get('message')}")
        for err in report.get("errors", []):
            print(f"  error: {err.get('code')}: {err.get('message')}")
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())

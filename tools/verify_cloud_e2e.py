#!/usr/bin/env python3
"""Platform-level end-to-end cloud model verification.

Starts a real Core with the cloud backend from a models.json config,
installs a test application, runs an `ai.generate` task through the full
control plane, and asserts the output is real (non-simulated) cloud text.

Usage:
  python tools/verify_cloud_e2e.py
  python tools/verify_cloud_e2e.py --config .aios/models.json --port 8871
  python tools/verify_cloud_e2e.py --json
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
    parser = argparse.ArgumentParser(description="Platform-level cloud model e2e verification")
    parser.add_argument("--config", type=Path, default=ROOT / ".aios" / "models.json")
    parser.add_argument("--port", type=int, default=8871)
    parser.add_argument("--prompt", default="Reply with exactly: AIOS_E2E_OK")
    parser.add_argument("--max-tokens", type=int, default=256)
    parser.add_argument("--timeout", type=int, default=60, help="per-task timeout seconds (platform cap: 60)")
    parser.add_argument("--wait", type=int, default=90, help="wall-clock budget for task completion")
    parser.add_argument("--json", action="store_true", help="single JSON report")
    return parser.parse_args()


def main():
    args = parse_args()
    report = {"ok": False, "config": str(args.config), "port": args.port, "checks": {}, "errors": []}
    if not args.config.is_file():
        report["errors"].append({"code": "INVALID_ARGUMENT", "message": f"config not found: {args.config}"})
        return finish(report, args.json)

    home = Path(tempfile.mkdtemp(prefix="aios-cloud-e2e-"))
    (home / "apps").mkdir(parents=True, exist_ok=True)
    token = secrets.token_urlsafe(32)
    token_path = home / "admin.token"
    fd = os.open(token_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as stream:
        stream.write(token + "\n")

    endpoint = f"http://127.0.0.1:{args.port}"
    serve = subprocess.Popen(
        [sys.executable, "-m", "aios", "--home", str(home), "serve",
         "--port", str(args.port), "--models-config", str(args.config)],
        cwd=str(ROOT), stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    try:
        admin = None
        for _ in range(60):
            try:
                admin = Client(endpoint, token, timeout=10)
                admin.call("system.support")
                break
            except Exception:
                time.sleep(0.5)
        if admin is None:
            report["errors"].append({"code": "BACKEND_ERROR", "message": "core did not start"})
            return finish(report, args.json)
        report["checks"]["core_started"] = True

        manifest = {
            "app": {"id": "io.aios.cloudtest", "version": "1.0.0", "api_version": "1"},
            "runtime": {"type": "agent"},
            "permissions": ["ai.generate"],
            "resources": {"max_leases": 2, "max_concurrent_tasks": 1, "storage_quota_bytes": 1048576},
            "lifecycle": {"background_allowed": False},
        }
        installed = admin.call("admin.apps.install", {"manifest": manifest, "grants": manifest["permissions"]})
        report["checks"]["app_installed"] = True
        app = Client(endpoint, installed["token"], timeout=args.wait + 30)
        admin.call("admin.apps.transition", {"app_id": installed["app_id"], "state": "foreground"})
        report["checks"]["app_foreground"] = True

        task = app.call("ai.generate", {
            "prompt": args.prompt, "idempotency_key": "e2e-1",
            "max_tokens": args.max_tokens, "timeout_ms": min(args.timeout, 60) * 1000})
        deadline = time.monotonic() + args.wait
        while time.monotonic() < deadline:
            task = app.call("task.get", {"task_id": task["id"]})
            if task["state"] in ("succeeded", "failed", "cancelled", "timed_out"):
                break
            time.sleep(0.5)

        report["task_state"] = task["state"]
        if task["state"] != "succeeded":
            report["errors"].append(task.get("error") or {"code": "BACKEND_ERROR", "message": task["state"]})
            return finish(report, args.json)
        result = task["result"]
        report["result"] = {
            "model": result.get("model"), "backend": result.get("backend"),
            "simulated": result.get("simulated"), "text_preview": str(result.get("text", ""))[:200],
        }
        if result.get("simulated") is not False:
            report["errors"].append({"code": "BACKEND_ERROR", "message": "output is simulated, not real cloud"})
        if not str(result.get("text", "")).strip():
            report["errors"].append({"code": "BACKEND_ERROR", "message": "empty model text (increase --max-tokens for reasoning models)"})
        if result.get("backend") == "fixture":
            report["errors"].append({"code": "BACKEND_ERROR", "message": "fixture backend used"})
        report["checks"]["ai_generate"] = not report["errors"]
        report["ok"] = not report["errors"]
        return finish(report, args.json)
    except AiosError as exc:
        report["errors"].append(exc.as_dict())
        return finish(report, args.json)
    finally:
        serve.terminate()
        try:
            serve.wait(timeout=10)
        except subprocess.TimeoutExpired:
            serve.kill()
        if not args.json and serve.stdout:
            log = serve.stdout.read()
            for line in log.splitlines():
                if "listening" in line or "ERROR" in line:
                    print("  core:", line)


def finish(report, as_json):
    if as_json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        status = "PASS" if report["ok"] else "FAIL"
        print(f"[{status}] platform-level cloud model e2e")
        print(f"  config: {report.get('config')}  port: {report.get('port')}")
        for name, value in report.get("checks", {}).items():
            print(f"  check {name}: {value}")
        if report.get("task_state"):
            print(f"  task_state: {report['task_state']}")
        if report.get("result"):
            print(f"  result: {report['result']}")
        for err in report.get("errors", []):
            print(f"  error: {err.get('code')}: {err.get('message')}")
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())

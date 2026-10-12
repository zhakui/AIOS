"""Signed package -> HTTP upload -> actual process -> delegated workflow -> stop."""
import json
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

from aios.sdk.client import Client
from aios.interface.cli import write_secret
from aios.control.core import Core
from aios.interface.http import Server

ROOT = Path(__file__).resolve().parents[1]

TERMINAL = ("succeeded", "failed", "cancelled", "timed_out", "interrupted")


def settle(client, run_id, attempts=400):
    """Drive a run to a terminal state. Every dispatch ticks the scheduler."""
    for _ in range(attempts):
        row = client.call("run.get", {"run_id": run_id})
        if row["state"] in TERMINAL:
            return row
        time.sleep(0.05)
    raise AssertionError("run never finished: " + run_id)


def main():
    with tempfile.TemporaryDirectory(prefix="aios-managed-smoke-") as directory:
        home = Path(directory)
        admin_token = "managed-smoke-administrator-token-at-least-32-characters"
        write_secret(home / "admin.token", admin_token)
        core = Core(home / "core.db", admin_token, app_root=home / "apps", process_mode="development", simulate_vehicle=True)
        server = Server(("127.0.0.1", 0), core)
        core.start()
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        endpoint = f"http://127.0.0.1:{server.server_port}"

        def cli(*args):
            result = subprocess.run([sys.executable, "-m", "aios", "--home", str(home), "--endpoint", endpoint, *map(str, args)],
                                    cwd=ROOT, capture_output=True, text=True, encoding="utf-8", check=True)
            return json.loads(result.stdout)

        try:
            cli("keygen", "--out", home / "publisher.key")
            cli("trust", home / "publisher.pub", "--app-prefix", "com.example.")
            cli("pack", ROOT / "examples/managed", home / "managed.aiosapp", "--signing-key", home / "publisher.key")
            installed = cli("deploy", home / "managed.aiosapp", "--grant-requested", "--credential-out", home / "managed.token")
            cli("start", installed["app_id"])
            provider = Client(endpoint, (home / "managed.token").read_text().strip())
            # Starting a managed app spawns two interpreters (the host harness and the app),
            # so allow a realistic startup budget rather than failing on a slow cold start.
            for _ in range(600):
                try:
                    assert provider.call("storage.get", {"key": "startup"})["value"]["message"] == "managed process started"
                    break
                except Exception:
                    time.sleep(0.05)
            else:
                raise AssertionError("managed app did not call the platform")
            admin = Client(endpoint, admin_token)
            manifest = {"app": {"id": "com.example.orchestrator", "version": "1.0.0", "api_version": "1"},
                        "runtime": {"type": "agent"}, "permissions": ["workflow.execute", "tool.invoke", "ai.generate", "vehicle.energy.read", "capability.energy.battery.invoke"],
                        "resources": {}, "lifecycle": {}}
            caller = Client(endpoint, admin.call("admin.apps.install", {"manifest": manifest, "grants": manifest["permissions"]})["token"])
            caller.call("app.transition", {"state": "foreground"})
            # The DAG calls the exported capability across the application boundary.
            # `capability.invoke` returns a *handle*, not a value - the provider's Workflow
            # runs on its own run - so the node yields the inner run id and the caller
            # observes that. This is the cross-app path end to end: signed package, HTTP
            # upload, real process, exported DAG, observed through run.get.
            workflow = caller.workflow({"nodes": [
                {"id": "battery", "kind": "tool",
                 "params": {"tool_id": "builtin.capability.invoke",
                            "arguments": {"provider_id": installed["app_id"], "name": "energy.battery",
                                          "input": {}}}}],
                "output": {"capability_run_id": {"$ref": "steps.battery.id"}}})
            outer = settle(caller, workflow["id"])
            assert outer["state"] == "succeeded", outer
            inner = settle(caller, outer["result"]["capability_run_id"])
            assert inner["state"] == "succeeded", inner
            assert inner["result"] == {"battery_percent": 65.0}, inner
            cli("stop", installed["app_id"])
            assert not provider.call("app.self")["process"]["managed"]
            print("Signed HTTP deployment, managed process and cross-app workflow smoke passed")
        finally:
            server.shutdown()
            thread.join()
            server.server_close()
            core.close()


if __name__ == "__main__":
    main()

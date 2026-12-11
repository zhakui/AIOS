"""Opt-in real-device validation of io.aios.demo. Keeps the demo installed and stopped."""
import argparse
import json
import secrets
import shlex
import threading
import time
from pathlib import Path

from aios.control.android_host import AndroidHost
from aios.interface.cli import write_secret
from aios.sdk.client import Client
from aios.control.core import Core
from aios.infra.package.bundle import pack
from aios.interface.http import Server
from aios.infra.signing import keygen

ROOT = Path(__file__).resolve().parents[1]
PACKAGE = "io.aios.demo"


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--serial", required=True)
    parser.add_argument("--android-user", type=int, default=0)
    parser.add_argument("--home", type=Path, default=ROOT / ".aios/android-demo")
    parser.add_argument("--package-source", type=Path, default=ROOT / "build/android-demo/package")
    parser.add_argument("--port", type=int, default=9876)
    parser.add_argument("--resume", action="store_true", help="resume only this tool's existing state directory")
    parser.add_argument("--upgrade", action="store_true", help="upgrade only the demo owned by this state directory")
    args = parser.parse_args()
    host = AndroidHost(args.serial, args.android_user)
    probe = host.probe()
    if probe["sdk"] != 34 or "arm64-v8a" not in probe["abis"]:
        raise RuntimeError("this acceptance scenario targets Android 14 / ARM64")
    if host.installed_version(PACKAGE) is not None and not (args.resume or args.upgrade):
        raise RuntimeError("io.aios.demo already exists; refusing to overwrite an existing installation")
    if not (args.package_source / "demo.apk").is_file():
        raise RuntimeError("build the demo APK first")
    if args.resume or args.upgrade:
        token = (args.home / "admin.token").read_text().strip()
        keys = {"private_key": (args.home / "publisher.key").read_text().strip(),
                "public_key": (args.home / "publisher.pub").read_text().strip()}
    else:
        args.home.mkdir(parents=True, exist_ok=False)
        token = secrets.token_urlsafe(32)
        write_secret(args.home / "admin.token", token)
        keys = keygen()
        write_secret(args.home / "publisher.key", keys["private_key"])
        write_secret(args.home / "publisher.pub", keys["public_key"])
    source_manifest = json.loads((args.package_source / "manifest.json").read_text(encoding="utf-8"))
    version = source_manifest["app"]["version"]
    bundle = args.home / (f"demo-{version}.aiosapp" if args.upgrade else "demo.aiosapp")
    if (args.upgrade and not bundle.exists()) or not (args.resume or args.upgrade):
        pack(args.package_source, bundle, keys["private_key"])
    core = Core(args.home / "core.db", token, app_root=args.home / "apps", android_host=host)
    server = Server(("127.0.0.1", args.port), core)
    thread = threading.Thread(target=server.serve_forever)
    thread.start()
    endpoint = f"http://127.0.0.1:{args.port}"
    admin = Client(endpoint, token, timeout=150)
    reverse_created = False
    deployed = False
    try:
        admin.call("admin.publisher.trust", {"public_key": keys["public_key"], "app_prefix": "io.aios."})
        active = core.releases.active(PACKAGE)
        if args.upgrade and active is None:
            raise RuntimeError("no AIOS-owned demo installation to upgrade")
        if (args.resume or args.upgrade) and active and (not args.upgrade or active["version"] == version):
            release = {"app_id": PACKAGE, "token": core.supervisor.token_path(PACKAGE).read_text().strip()}
        else:
            release = admin.deploy(bundle.read_bytes(), grant_requested=True)
        deployed = True
        credential_file = args.home / (f"demo-{version}.token" if args.upgrade else "demo.token")
        if not credential_file.exists():
            write_secret(credential_file, release["token"])
        host._run(["reverse", "--no-rebind", f"tcp:{args.port}", f"tcp:{args.port}"])
        reverse_created = True
        host.shell("run-as", PACKAGE, "mkdir", "-p", "files")
        host.shell("run-as", PACKAGE, "rm", "-f", "files/result.json")
        # Secret travels over stdin into debug app-private storage, never in process arguments.
        remote = shlex.join(["run-as", PACKAGE, "sh", "-c", "cat > files/connection.json"])
        host._run(["shell", "-T", remote], payload=json.dumps({"endpoint": endpoint, "token": release["token"]}).encode())
        admin.call("admin.apps.transition", {"app_id": PACKAGE, "state": "foreground"})
        result = None
        for _ in range(120):
            raw = host.shell("run-as", PACKAGE, "cat", "files/result.json", check=False)
            try:
                result = json.loads(raw)
                break
            except ValueError:
                time.sleep(0.5)
        if not result or not result.get("success"):
            raise RuntimeError("Android demo failed: " + json.dumps(result))
        completion = result.get("completion") or {}
        if (result["android_sdk"] != 34 or result["package"] != PACKAGE
                or completion.get("object") != "chat.completion"
                or not completion.get("choices")):
            raise RuntimeError("unexpected Android acceptance result")
        if source_manifest["runtime"]["android"]["version_code"] >= 2 and not all(result.get("platform_services", {}).get(name) for name in ("memory", "knowledge", "rag", "tool_registry", "tool_invoke", "skill", "session")):
            raise RuntimeError("independent platform SDK services were not all verified")
        admin.call("admin.apps.transition", {"app_id": PACKAGE, "state": "stopped"})
        if host.pids(PACKAGE):
            raise RuntimeError("demo process survived stop")
        report = {"device": probe, "installed_version_code": host.installed_version(PACKAGE),
                  "apk_lifecycle": {"installed": True, "started": True, "sdk_roundtrip": True, "stopped": True, "uninstalled": False},
                  "demo": result, "home": str(args.home), "port": args.port}
        (args.home / "device-verification.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        print(json.dumps(report, ensure_ascii=False, indent=2))
    finally:
        if deployed:
            host.stop(PACKAGE)
        if reverse_created:
            host._run(["reverse", "--remove", f"tcp:{args.port}"], check=False)
        server.shutdown()
        thread.join()
        server.server_close()
        core.close()


if __name__ == "__main__":
    main()

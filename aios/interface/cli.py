import argparse
import json
import logging
import os
import secrets
import signal
import sys
from pathlib import Path

from ..sdk.client import Client
from ..control.core import Core
from ..infra.errors import AiosError, require
from ..hal.config import config_from_environment, load_config
from ..models.config import backend_from_config, load_model_config, select_profile
from ..models.backends import CLOUD_PROVIDERS, create_backend
from ..infra.package.bundle import inspect_package, pack
from .http import Server
from ..infra.manifest import validate_manifest
from ..infra.signing import keygen
from ..control.android_host import AndroidHost


def write_secret(path, value):
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
        stream.write(value + "\n")


def parser():
    root = argparse.ArgumentParser(prog="aios", description="Vehicle AIOS development platform")
    root.add_argument("--home", type=Path, default=Path(".aios"))
    root.add_argument("--endpoint", default="http://127.0.0.1:8765")
    root.add_argument("--token-file", type=Path)
    root.add_argument("--debug", action="store_true",
                      help="record an execution trace: which router answered, which step ran, "
                           "why a call was reused. Printed to stderr; the last 2000 events "
                           "stay readable in process. Never logs a credential")
    commands = root.add_subparsers(dest="command", required=True)
    commands.add_parser("init", help="create local state and administrator credential")
    serve = commands.add_parser("serve", help="start loopback control-plane server")
    serve.add_argument("--port", type=int, default=8765)
    serve.add_argument("--backend", choices=["fixture", "openai", *sorted(CLOUD_PROVIDERS)], default=None,
                       help="fixture, openai-compatible cloud, or a named cloud provider preset")
    serve.add_argument("--model-url", default=None, help="override OpenAI-compatible base URL")
    serve.add_argument("--model", default=None, help="cloud/local model name")
    serve.add_argument("--provider", choices=sorted(CLOUD_PROVIDERS), default=None,
                       help="cloud provider preset (base_url + credential env)")
    serve.add_argument("--models-config", type=Path, default=None,
                       help="model config JSON (categories: generation/embedding/...); env AIOS_MODELS_CONFIG")
    serve.add_argument("--process-mode", choices=["disabled", "development", "systemd"], default="disabled")
    serve.add_argument("--android-serial", help="ADB serial of the existing Android guest")
    serve.add_argument("--android-user", type=int, default=0)
    serve.add_argument("--adb", default="adb")
    serve.add_argument("--simulate-vehicle", action="store_true",
                       help="answer vehicle.* from a fixed simulator (development only); "
                            "without it, no vehicle is attached and reads fail")
    serve.add_argument("--simulate-hardware", action="store_true",
                       help="attach every hardware component's simulator (development only)")
    serve.add_argument("--hardware-config", type=Path, default=None,
                       help="hardware provider profile JSON; env AIOS_HARDWARE_CONFIG")
    install = commands.add_parser("install", help="register manifest or verified development package")
    install.add_argument("manifest", type=Path)
    install.add_argument("--grant", action="append", default=[])
    install.add_argument("--grant-requested", action="store_true", help="explicitly grant all manifest requests")
    install.add_argument("--user", default="driver")
    install.add_argument("--credential-out", type=Path, required=True)
    call = commands.add_parser("call", help="call public API")
    call.add_argument("method")
    call.add_argument("params", nargs="?", default=None, help="JSON params (positional)")
    call.add_argument("--params", dest="params_option", default=None,
                      help="JSON params (flag form, equivalent to the positional argument)")
    call.add_argument("--params-file", type=Path, default=None,
                      help="read JSON params from a file, or '-' for stdin (avoids shell quoting)")
    replay = commands.add_parser("replay", help="replay administrative simulator scenario")
    replay.add_argument("scenario", type=Path)
    package = commands.add_parser("pack")
    package.add_argument("source", type=Path)
    package.add_argument("destination", type=Path)
    package.add_argument("--signing-key", type=Path)
    inspect = commands.add_parser("inspect")
    inspect.add_argument("package", type=Path)
    commands.add_parser("support", help="show actual platform feature support")
    keys = commands.add_parser("keygen", help="create Ed25519 publisher keypair")
    keys.add_argument("--out", type=Path, required=True)
    trust = commands.add_parser("trust", help="register a publisher public key")
    trust.add_argument("public_key", type=Path)
    trust.add_argument("--app-prefix", required=True)
    validate = commands.add_parser("validate", help="validate and normalize application manifest")
    validate.add_argument("manifest", type=Path)
    capabilities = commands.add_parser("capabilities", help="discover callable methods from a live Core")
    capabilities.add_argument("--installed-only", action="store_true",
                              help="use the credential in --token-file and list only its granted methods")
    capabilities.add_argument("--search", help="filter by substring in method name or side effects")
    capabilities.add_argument("--namespace", help="filter by method prefix, e.g. memory or vehicle")
    capabilities.add_argument("--quiet", action="store_true", help="suppress the human-readable table")
    deploy = commands.add_parser("deploy", help="upload, verify and activate a signed package")
    deploy.add_argument("package", type=Path)
    deploy.add_argument("--grant", action="append", default=[])
    deploy.add_argument("--grant-requested", action="store_true")
    deploy.add_argument("--user", default="driver")
    deploy.add_argument("--credential-out", type=Path, required=True)
    start = commands.add_parser("start")
    start.add_argument("app_id")
    stop = commands.add_parser("stop")
    stop.add_argument("app_id")
    rollback = commands.add_parser("rollback")
    rollback.add_argument("app_id")
    rollback.add_argument("--restore-data", action="store_true")
    rollback.add_argument("--credential-out", type=Path, required=True)
    probe = commands.add_parser("android-probe", help="read-only probe of Android guest")
    probe.add_argument("--serial", required=True)
    probe.add_argument("--user", type=int, default=0)
    probe.add_argument("--adb", default="adb")
    selfhost = commands.add_parser("selfhost", help="ingest governance documents into this state's knowledge")
    selfhost.add_argument("--query", default=None,
                          help="after ingesting, run one governance retrieval (acceptance probe)")
    selfhost.add_argument("--root", type=Path, default=None,
                          help="repository root holding contracts/ and docs/requirements/ (default: this checkout)")
    return root


def run(args):
    if args.command == "init":
        args.home.mkdir(parents=True, exist_ok=True, mode=0o700)
        write_secret(args.home / "admin.token", secrets.token_urlsafe(32))
        return {"home": str(args.home), "credential": str(args.home / "admin.token")}
    if args.command == "pack":
        return pack(args.source, args.destination, args.signing_key.read_text().strip() if args.signing_key else None)
    if args.command == "inspect":
        return inspect_package(args.package)
    if args.command == "android-probe":
        return AndroidHost(args.serial, args.user, args.adb).probe()
    if args.command == "validate":
        return validate_manifest(json.loads(args.manifest.read_text(encoding="utf-8")))
    if args.command == "keygen":
        if args.out.exists() or args.out.with_suffix(".pub").exists():
            raise ValueError("key output already exists")
        keys = keygen()
        write_secret(args.out, keys["private_key"])
        write_secret(args.out.with_suffix(".pub"), keys["public_key"])
        return {"key_id": keys["key_id"], "private_key_file": str(args.out), "public_key_file": str(args.out.with_suffix(".pub"))}
    token = (args.token_file or args.home / "admin.token").read_text(encoding="utf-8").strip()
    if args.command == "serve":
        # Precedence: explicit flag, then env var, then the canonical <home>/models.json.
        # Without the last step `aios --home .aios serve` silently boots on the fixture
        # backend even though the documented config sits right there in the state dir.
        config_path = (args.models_config
                       or (os.environ.get("AIOS_MODELS_CONFIG") or None)
                       or _default_model_config(args.home))
        model_config = load_model_config(config_path) if config_path else None
        if model_config:
            name, profile = select_profile(model_config, "generation")
            backend = backend_from_config(model_config, "generation", name)
        else:
            kind = args.backend or args.provider or os.environ.get("AIOS_BACKEND", "fixture") or "fixture"
            backend = create_backend(
                kind=kind,
                provider=args.provider,
                base_url=args.model_url,
                model=args.model,
                api_key=os.environ.get("AIOS_MODEL_API_KEY", ""),
                credential_env="AIOS_MODEL_API_KEY",
            )
        hardware_config = (load_config(args.hardware_config) if args.hardware_config
                           else config_from_environment())
        # Outside the branch above, deliberately. It used to sit inside the `else`, which
        # meant the documented `serve --models-config` path - the one the config precedence
        # above exists to support - never built a Core and died on `UnboundLocalError` at
        # the first use of `core`.
        core = Core(args.home / "core.db", token, backend, app_root=args.home / "apps", process_mode=args.process_mode,
                    endpoint=f"http://127.0.0.1:{args.port}", model_config=model_config,
                    extension_root=args.home / "extensions",
                    simulate_vehicle=args.simulate_vehicle,
                    simulate_hardware=args.simulate_hardware,
                    hardware=hardware_config,
                    debug=args.debug,
                    android_host=AndroidHost(args.android_serial, args.android_user, args.adb) if args.android_serial else None)
        try:
            server = Server(("127.0.0.1", args.port), core)
            def terminate(signum, frame):
                raise KeyboardInterrupt
            signal.signal(signal.SIGTERM, terminate)
            core.start()
            logging.warning("AIOS listening at http://127.0.0.1:%s; backend=%s; categories=%s; vehicle=%s",
                            args.port, backend.name, json.dumps(core.runtime.profiles.view(), ensure_ascii=False),
                            core.vehicle.name)
            try:
                server.serve_forever(poll_interval=0.1)
            except KeyboardInterrupt:
                pass
            finally:
                core.stop()
                server.server_close()
        finally:
            core.close()
        return {"stopped": True}
    client = Client(args.endpoint, token, timeout=150 if args.command in ("deploy", "start", "stop") else 10)
    if args.command == "support":
        return client.call("system.support")
    if args.command == "capabilities":
        return _capabilities(client, args)
    if args.command == "trust":
        return client.call("admin.publisher.trust", {"public_key": args.public_key.read_text().strip(), "app_prefix": args.app_prefix})
    if args.command in ("start", "stop"):
        return client.call("admin.apps.transition", {"app_id": args.app_id, "state": "foreground" if args.command == "start" else "stopped"})
    if args.command in ("deploy", "rollback"):
        if args.credential_out.exists() or not args.credential_out.parent.is_dir():
            raise ValueError("credential output must be a new file in an existing directory")
        if args.command == "deploy":
            result = client.deploy(args.package.read_bytes(), args.grant, args.grant_requested, args.user)
        else:
            result = client.call("admin.apps.rollback", {"app_id": args.app_id, "restore_data": args.restore_data})
        write_secret(args.credential_out, result.pop("token"))
        return {**result, "credential": str(args.credential_out)}
    if args.command == "install":
        if args.credential_out.exists():
            raise ValueError("credential output already exists")
        if not args.credential_out.parent.is_dir():
            raise ValueError("credential output parent must exist")
        manifest = (inspect_package(args.manifest) if args.manifest.suffix == ".aiosapp"
                    else json.loads(args.manifest.read_text(encoding="utf-8")))
        result = client.call("admin.apps.install", {"manifest": manifest, "user_id": args.user,
                            "grants": manifest["permissions"] if args.grant_requested else args.grant})
        write_secret(args.credential_out, result.pop("token"))
        return {**result, "credential": str(args.credential_out)}
    if args.command == "call":
        return client.call(args.method, resolve_call_params(args))
    if args.command == "replay":
        scenario = json.loads(args.scenario.read_text(encoding="utf-8"))
        if not isinstance(scenario, list):
            raise ValueError("scenario must be an ordered list")
        results = []
        for step in scenario:
            if not isinstance(step, dict) or not str(step.get("method", "")).startswith("simulator."):
                raise ValueError("replay only accepts simulator methods")
            results.append(client.call(step["method"], step.get("params", {})))
        return results
    if args.command == "selfhost":
        # Self-hosting runs against this state's own Core (DDS-054): the platform is
        # its own first knowledge tenant, not a remote client of itself. One Core for
        # both steps - a second Core would be a second connection to the same database.
        from ..selfhost import selfhost, governance_retrieve
        core = Core(Path(args.home) / "core.db", token, simulate_vehicle=True)
        report = selfhost(core, token, root=args.root)
        if args.query:
            report["retrieval"] = governance_retrieve(core, report["token"], args.query)
        core.close()
        return report


def _capabilities(client, args):
    """Discover callable methods against a live Core.

    With the administrator credential this reads the whole catalog (`system.contracts`).
    Pass `--token-file` with an application credential to see only what that installation
    is granted (`capabilities.list`), which is the list a tool picker should use.
    """
    installed_only = getattr(args, "installed_only", False)
    if installed_only:
        methods = client.call("capabilities.list")
    else:
        document = client.call("system.contracts")
        methods = document["methods"]
    query = (getattr(args, "search", None) or "").lower()
    namespace = (getattr(args, "namespace", None) or "").lower()
    selected = []
    for entry in methods:
        if namespace and not entry["name"].startswith(namespace):
            continue
        if query and query not in entry["name"].lower() and query not in entry["side_effects"].lower():
            continue
        selected.append(entry)
    if not getattr(args, "quiet", False):
        print(f"{len(selected)} callable methods", "(grant-filtered)" if installed_only else "")
        for entry in selected:
            permission = "+".join(entry["permission"]) or "-"
            print(f"  {entry['name']:<28} {permission:<26} {entry['side_effects']}")
    return {"count": len(selected), "methods": selected}


def resolve_call_params(args):
    """Resolve `call` params from --params-file / --params / positional argument.

    Inline JSON is hostile on Windows shells (PowerShell strips the double quotes
    out of arguments passed to native programs), so a file or stdin is preferred
    and inline failures explain the escaping instead of surfacing a bare
    JSONDecodeError.
    """
    source = getattr(args, "params_file", None)
    if source is not None:
        text = sys.stdin.read() if str(source) == "-" else Path(source).read_text(encoding="utf-8")
        return _parse_call_json(text, f"params file {source}")
    payload = getattr(args, "params_option", None)
    if payload is None:
        payload = args.params
    return _parse_call_json(payload or "{}", "inline argument")


def _parse_call_json(text, origin):
    try:
        value = json.loads(text)
    except ValueError as error:
        if origin == "inline argument" and '"' not in text and "{" in text:
            raise AiosError("INVALID_ARGUMENT",
                            "inline JSON lost its double quotes (typical PowerShell behaviour). "
                            r"Escape them: '{\"key\":\"value\"}', or avoid quoting entirely with "
                            "--params-file <file> / --params-file - for stdin") from error
        raise AiosError("INVALID_ARGUMENT", f"invalid JSON in {origin}: {error}") from error
    require(isinstance(value, dict), "INVALID_ARGUMENT", f"{origin} must be a JSON object")
    return value


REMOVED_OPTIONS = {
    "--cloud-config": "--models-config  (single canonical config: .aios/models.json with a top-level 'categories' object)",
    "--categories": "--models-config",
    "--model-categories": "--models-config",
}


def _default_model_config(home):
    """The canonical config inside the state dir, if the operator has created one."""
    candidate = Path(home) / "models.json"
    return candidate if candidate.is_file() else None


def main():
    for option, replacement in REMOVED_OPTIONS.items():
        if option in sys.argv[1:]:
            print(json.dumps({"error": {"code": "CLI_OPTION_REMOVED", "message":
                          f"{option} was removed; use {replacement}"}}, ensure_ascii=False), file=sys.stderr)
            return 1
    try:
        result = run(parser().parse_args())
        print(json.dumps(result, ensure_ascii=False, indent=2))
    except (AiosError, OSError, ValueError) as exc:
        error = exc.as_dict() if isinstance(exc, AiosError) else {"code": "CLI_ERROR", "message": str(exc)}
        print(json.dumps({"error": error}, ensure_ascii=False), file=sys.stderr)
        return 1
    return 0

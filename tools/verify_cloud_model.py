#!/usr/bin/env python3
"""Live cloud model verification against configured OpenAI-compatible endpoint.

Usage:
  python tools/verify_cloud_model.py
  python tools/verify_cloud_model.py --config .aios/models.json
  python tools/verify_cloud_model.py --prompt "hi" --stream --embed
"""
import argparse
import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from aios.infra.errors import AiosError
from aios.models import backend_from_config, load_model_config, select_profile


def main():
    parser = argparse.ArgumentParser(description="Verify real cloud model backend")
    parser.add_argument("--config", type=Path, default=ROOT / ".aios" / "models.json")
    parser.add_argument("--category", default="generation", help="model category to verify")
    parser.add_argument("--profile", default=None, help="override the category default profile")
    parser.add_argument("--prompt", default="Reply with exactly: AIOS_CLOUD_OK")
    parser.add_argument("--max-tokens", type=int, default=256,
                        help="reasoning models need headroom (e.g. 256+) for content after reasoning")
    parser.add_argument("--timeout", type=float, default=30.0)
    parser.add_argument("--stream", action="store_true")
    parser.add_argument("--embed", action="store_true")
    parser.add_argument("--json", action="store_true", help="machine-readable single JSON object")
    args = parser.parse_args()

    report = {
        "ok": False,
        "config": str(args.config),
        "checks": {},
        "errors": [],
    }

    try:
        config = load_model_config(args.config)
        report["checks"]["config_loaded"] = True
        name, profile = select_profile(config, args.category, args.profile)
        report["profile"] = name
        report["category"] = args.category
        report["base_url"] = profile.get("base_url")
        report["model"] = profile.get("model")
        report["provider"] = profile.get("provider")
        report["has_api_key"] = bool(profile.get("api_key"))
        if not profile.get("enabled", True):
            raise AiosError("INVALID_ARGUMENT", "model profile enabled=false")
        if not report["has_api_key"] and not profile.get("credential_env"):
            raise AiosError("INVALID_ARGUMENT",
                            "API key missing: put key in api_key_file (default .aios/cloud.key) or set credential_env")
        placeholder = "YOUR-" in (profile.get("base_url") or "") or "YOUR-" in (profile.get("model") or "")
        if placeholder:
            raise AiosError("INVALID_ARGUMENT",
                            "models.json still has placeholder base_url/model; fill real values")
        backend = backend_from_config(config, args.category, name)
        report["checks"]["backend_created"] = True
    except AiosError as exc:
        report["errors"].append(exc.as_dict())
        return _finish(report, args.json)

    # 1) non-stream generate
    t0 = time.monotonic()
    try:
        out = backend.generate(args.prompt, args.max_tokens, args.timeout)
        elapsed = time.monotonic() - t0
        text = out.get("text") or ""
        report["checks"]["generate"] = True
        report["generate"] = {
            "elapsed_ms": int(elapsed * 1000),
            "simulated": out.get("simulated"),
            "backend": out.get("backend"),
            "model": out.get("model"),
            "text_preview": text[:200],
            "usage": out.get("usage"),
        }
        if out.get("simulated"):
            raise AiosError("BACKEND_ERROR", "backend returned simulated fixture output")
        if not isinstance(text, str) or not text.strip():
            raise AiosError("BACKEND_ERROR", "empty model text")
    except AiosError as exc:
        report["errors"].append(exc.as_dict())
        return _finish(report, args.json)
    except Exception as exc:
        report["errors"].append({"code": "BACKEND_ERROR", "message": str(exc)})
        return _finish(report, args.json)

    # 2) optional stream
    if args.stream:
        try:
            chunks = []
            for delta in backend.stream_generate(
                    [{"role": "user", "content": args.prompt}], max(args.max_tokens, 512), args.timeout):
                chunks.append(delta)
            joined = "".join(chunks)
            report["checks"]["stream"] = bool(joined)
            report["stream"] = {"chunks": len(chunks), "text_preview": joined[:200]}
            if not joined.strip():
                raise AiosError("BACKEND_ERROR", "empty stream")
        except AiosError as exc:
            report["errors"].append(exc.as_dict())
        except Exception as exc:
            report["errors"].append({"code": "BACKEND_ERROR", "message": str(exc)})

    # 3) optional embed (informational: many chat endpoints do not serve embeddings)
    if args.embed:
        try:
            emb = backend.embed(args.prompt, args.timeout)
            vector = emb.get("embedding") or []
            report["checks"]["embed"] = isinstance(vector, list) and len(vector) > 0
            report["embed"] = {
                "dims": len(vector) if isinstance(vector, list) else None,
                "simulated": emb.get("simulated"),
                "model": emb.get("model"),
            }
            if emb.get("simulated"):
                raise AiosError("BACKEND_ERROR", "embedding is simulated fixture")
        except AiosError as exc:
            report.setdefault("warnings", []).append(
                {**exc.as_dict(), "note": "endpoint may not support embeddings; platform embedding tasks need an embedding-capable profile"})
        except Exception as exc:
            report.setdefault("warnings", []).append(
                {"code": "BACKEND_ERROR", "message": str(exc),
                 "note": "endpoint may not support embeddings; platform embedding tasks need an embedding-capable profile"})

    report["ok"] = not report["errors"] and report["checks"].get("generate") is True
    return _finish(report, args.json)


def _finish(report, as_json):
    if as_json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        status = "PASS" if report["ok"] else "FAIL"
        print(f"[{status}] cloud model verification")
        print(f"  config: {report.get('config')}")
        if report.get("base_url"):
            print(f"  base_url: {report['base_url']}")
            print(f"  model: {report.get('model')}")
            print(f"  has_api_key: {report.get('has_api_key')}")
        for name, value in report.get("checks", {}).items():
            print(f"  check {name}: {value}")
        if report.get("generate"):
            g = report["generate"]
            print(f"  generate: {g['elapsed_ms']}ms model={g['model']} simulated={g['simulated']}")
            print(f"  text: {g['text_preview']!r}")
        if report.get("stream"):
            print(f"  stream: {report['stream']}")
        if report.get("embed"):
            print(f"  embed: {report['embed']}")
        for warn in report.get("warnings", []):
            print(f"  warning: {warn.get('code')}: {warn.get('message')}")
        for err in report.get("errors", []):
            print(f"  error: {err.get('code')}: {err.get('message')}")
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())

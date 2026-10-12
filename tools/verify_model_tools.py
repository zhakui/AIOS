"""Verify whether the configured model endpoint actually supports tool calling.

Usage:
  python tools/verify_model_tools.py                 # uses .aios/models.json
  python tools/verify_model_tools.py --config path/to/models.json --category generation
  python tools/verify_model_tools.py --category embedding

Exit codes: 0 tool calling works, 1 unsupported/rejected, 2 endpoint unreachable.
"""
import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from aios.infra.errors import AiosError  # noqa: E402
from aios.models import backend_from_config, load_model_config, select_profile  # noqa: E402

WEATHER_TOOL = {"name": "get_live_weather", "description": "Get live weather for a city from the network",
                "parameters": {"type": "object", "properties": {"city": {"type": "string"}}, "required": ["city"]}}
PROMPT = "Use the get_live_weather tool to look up live weather for Chengdu. You must call the tool, not answer from memory."


def probe(backend):
    result = backend.agent_step([{"role": "user", "content": PROMPT}], [WEATHER_TOOL], 512, 60.0)
    return result


def report(label, backend):
    print(f"endpoint   : {getattr(backend, 'url', '')}")
    print(f"model      : {getattr(backend, 'model', '?')}")
    print(f"capabilities: {sorted(getattr(backend, 'capabilities', []))}")
    try:
        result = probe(backend)
    except AiosError as error:
        if error.code == "NOT_SUPPORTED":
            print(f"verdict    : TOOL CALLING UNSUPPORTED - {error.message}")
            return 1
        print(f"verdict    : ENDPOINT UNREACHABLE - {error.message}")
        return 2
    calls = result.get("tool_calls") or []
    if calls:
        print(f"verdict    : TOOL CALLING OK (model called {calls[0]['name']} with {json.dumps(calls[0]['arguments'], ensure_ascii=False)})")
        return 0
    print("verdict    : NO TOOL CALLS - the endpoint accepted the request but the model ignored the tools")
    print("            text:", (result.get("text") or "")[:160].replace("\n", " "))
    print("            fix  : use an endpoint with OpenAI tool-calling support, or run the agent with a scripted/fixture backend")
    return 1


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", default=str(ROOT / ".aios" / "models.json"),
                        help="canonical model config (categories: generation/embedding/...)")
    parser.add_argument("--category", default="generation")
    parser.add_argument("--profile", default=None, help="override the category default profile")
    args = parser.parse_args()

    config = load_model_config(args.config)
    try:
        name, _ = select_profile(config, args.category, args.profile)
    except AiosError as error:
        print(f"cannot select a profile: {error.message}")
        return 2
    print(f"profile    : {name} (category {args.category})")
    return report("config", backend_from_config(config, args.category, name))


if __name__ == "__main__":
    raise SystemExit(main())

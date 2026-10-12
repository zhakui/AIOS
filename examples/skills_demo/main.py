"""Skill demo: register a workflow-backed Skill and execute it.

A Skill packages a deterministic DAG (or an agent definition) as a versioned,
shareable asset. This demo registers a "range check" skill that reads battery
and range through the built-in vehicle tool, computes a simple recommendation
in a value node, and runs it without any model call.

Run from repository root (Core must be running):
  python -m aios --home .aios install examples/skills_demo/manifest.json --grant-requested --credential-out .aios/skills-demo.token
  python -m examples.skills_demo.main --token-file .aios/skills-demo.token
"""
import argparse
import json
import sys
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[2]
try:  # allow `python examples/<name>/main.py` from any working directory
    import aios  # noqa: F401
except ModuleNotFoundError:  # pragma: no cover - convenience path
    sys.path.insert(0, str(_ROOT))
from aios.sdk.client import Client

SKILL_DEFINITION = {
    "description": "Check battery and range, then recommend whether to charge",
    "workflow": {"nodes": [
        {"id": "battery", "kind": "tool",
         "params": {"tool_id": "builtin.vehicle.read", "arguments": {"signal": "vehicle.energy.battery_percent"}}},
        {"id": "range", "kind": "tool", "depends_on": ["battery"],
         "params": {"tool_id": "builtin.vehicle.read", "arguments": {"signal": "vehicle.energy.range_km"}}},
        {"id": "recommendation", "kind": "value", "depends_on": ["range"],
         "params": {"value": "charge soon if range is low"}},
    ], "output": {"battery_percent": {"$ref": "steps.battery.value"},
                  "range_km": {"$ref": "steps.range.value"},
                  "note": {"$ref": "steps.recommendation"}}},
    "output_schema": {"type": "object", "required": ["battery_percent", "range_km"]},
}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--endpoint", default="http://127.0.0.1:8765")
    parser.add_argument("--token-file", type=Path, required=True)
    args = parser.parse_args()
    client = Client(args.endpoint, args.token_file.read_text().strip())
    if client.call("app.self")["state"] != "foreground":
        client.call("app.transition", {"state": "foreground"})

    existing = [s for s in client.skills.list() if s.get("name") == "vehicle.range_check"]
    skill = existing[0] if existing else client.skills.register("vehicle.range_check", SKILL_DEFINITION)
    print("skill_id:", skill["id"], "digest:", skill["digest"][:12])

    result = client.skills.execute(skill["id"], input={}).result(timeout=60)
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()

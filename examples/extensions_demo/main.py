"""Extension demo: load an external SDK module, then use its Skill and Tool.

Run from repository root (Core must be running):

  # install the app (needs an administrator for the extension step)
  python -m aios --home .aios install examples/extensions_demo/manifest.json --grant-requested --credential-out .aios/ext-demo.token

  # copy the sample extension into the extension root and load it
  copy examples/extensions/acme_sdk.py .aios/extensions/acme_sdk.py
  python -m aios --home .aios call admin.extensions.load '{"name":"acme_sdk"}'

  python -m examples.extensions_demo.main --token-file .aios/ext-demo.token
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


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--endpoint", default="http://127.0.0.1:8765")
    parser.add_argument("--token-file", type=Path, required=True)
    args = parser.parse_args()
    client = Client(args.endpoint, args.token_file.read_text().strip())
    if client.call("app.self")["state"] != "foreground":
        client.call("app.transition", {"state": "foreground"})

    support = client.call("system.support")
    print("builtin skills:", support["extensions"]["builtin_skills"])
    print("sdk tools:", support["extensions"]["sdk_tools"])

    catalog = {skill["id"]: skill for skill in client.skills.catalog()}
    print("catalog:", sorted(catalog))
    skill = catalog.get("skill.acme.trip_summary")
    if skill is None:
        print("(acme.trip_summary not loaded; copy examples/extensions/acme_sdk.py into the extension root)")
        return
    print("skill result:", json.dumps(client.skills.execute(skill["id"], input={}).result(timeout=60),
                                       ensure_ascii=False))

    tools = {tool["id"] for tool in client.tools.list()}
    if "sdk.acme.energy_snapshot" in tools:
        result = client.tools.invoke("sdk.acme.energy_snapshot",
                                     {"signal": "vehicle.energy.battery_percent"}).result(timeout=60)
        print("tool result:", json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    main()

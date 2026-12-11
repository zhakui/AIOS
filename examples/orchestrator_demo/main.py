"""Autonomous orchestration demo: Planner -> Workers -> Reviewer -> final answer.

The orchestrator itself never calls a model. It submits each role as a normal child run:
the planner returns a bounded linear plan, the chosen worker executes one step, and the
reviewer can retry, replan or pass it. `--short-chain` deliberately gives the first root a
59 s deadline so the chain hands the remaining work to a successor root.

The JSON files next to this demo are complete assets:
  agent-planner.json / agent-researcher.json / agent-writer.json / agent-reviewer.json
  orchestrator.json (agent-id tokens are replaced with the registered ids at runtime)

Run from repository root (Core must be running):
  python -m aios --home .aios install examples/orchestrator_demo/manifest.json \
    --grant-requested --credential-out .aios/orchestrator-demo.token
  python -m examples.orchestrator_demo.main \
    --token-file .aios/orchestrator-demo.token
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

HERE = Path(__file__).resolve().parent
AGENTS = {
    "planner": ("aios-demo-planner", "agent-planner.json", "PLANNER_AGENT_ID"),
    "researcher": ("aios-demo-researcher", "agent-researcher.json", "RESEARCHER_AGENT_ID"),
    "writer": ("aios-demo-writer", "agent-writer.json", "WRITER_AGENT_ID"),
    "reviewer": ("aios-demo-reviewer", "agent-reviewer.json", "REVIEWER_AGENT_ID"),
}


def ensure_agents(client):
    """Register each demo agent once, returning the placeholders used by orchestrator.json."""
    existing = {agent["name"]: agent["id"] for agent in client.agents.list()}
    ids = {}
    for role, (name, filename, token) in AGENTS.items():
        definition = json.loads((HERE / filename).read_text(encoding="utf-8"))
        asset_id = existing.get(name)
        if asset_id is None:
            asset_id = client.agents.register(name, definition)["id"]
        ids[token] = asset_id
    return ids


def bind(value, ids):
    """Recursively replace agent-id tokens in the orchestrator definition."""
    if isinstance(value, str):
        return ids.get(value, value)
    if isinstance(value, list):
        return [bind(item, ids) for item in value]
    if isinstance(value, dict):
        return {key: bind(item, ids) for key, item in value.items()}
    return value


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--endpoint", default="http://127.0.0.1:8765")
    parser.add_argument("--token-file", type=Path, required=True)
    parser.add_argument("--input", default="检查当前电量，并用一句话说明是否适合继续长途驾驶。")
    parser.add_argument("--short-chain", action="store_true",
                        help="give the first root a 59 s deadline to demonstrate chain handoff")
    parser.add_argument("--timeout", type=float, default=300)
    args = parser.parse_args()

    client = Client(args.endpoint, args.token_file.read_text(encoding="utf-8").strip(),
                    timeout=120)
    if client.call("app.self")["state"] != "foreground":
        client.call("app.transition", {"state": "foreground"})

    definition = bind(json.loads((HERE / "orchestrator.json").read_text(encoding="utf-8")),
                      ensure_agents(client))
    params = {"definition": definition, "input": args.input}
    if args.short_chain:
        params["budget"] = {"timeout_ms": 59000}

    run = client.orchestrators.run(**params)
    print("root run:", run.id)
    while True:
        result = run.result(timeout=args.timeout)
        orchestration = result.get("orchestration") or {}
        print("\n== root", run.id, "==")
        print("status:", orchestration.get("status"),
              "| replans:", orchestration.get("replans"),
              "| chain:", (orchestration.get("chain") or {}).get("index"))
        for step in orchestration.get("steps") or []:
            print("  step %-4s %-10s agent=%s" % (
                step.get("id"), step.get("status"), step.get("agent_id")))
        print("final:", result.get("text"))
        tree = client.runs.tree(run.id)
        labels = sorted(node["label"] for node in tree["runs"] if node.get("label"))
        print("child labels:", ", ".join(labels))
        successor = orchestration.get("successor_run_id")
        if not successor:
            break
        print("\n-> chain handoff to", successor)
        run = client.runs.get(successor)


if __name__ == "__main__":
    main()

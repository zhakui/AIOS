"""Team / Workflow SDK demo.

Covers both workflow flavours and the Team service:

1. Declarative DAG workflow (workflow.run) - nodes with depends_on / when /
   compensation / value nodes, executed on the durable Run scheduler.
2. Legacy steps workflow (client.workflow) - the ai.generate + tool allowlist
   engine with its own checkpoint table.
3. Team (team.run) - several agents as role nodes, optional supervisor, plus
   team.send / team.messages for human-in-the-loop steering.

Run from repository root (Core must be running):
  python -m aios install examples/orchestration_demo/manifest.json --grant-requested --credential-out .aios/orchestration.token
  python -m examples.orchestration_demo.main --token-file .aios/orchestration.token
"""
import argparse
import json
import time
import sys
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[2]
try:  # allow `python examples/<name>/main.py` from any working directory
    import aios  # noqa: F401
except ModuleNotFoundError:  # pragma: no cover - convenience path
    sys.path.insert(0, str(_ROOT))
from aios.infra.errors import AiosError
from aios.sdk.client import Client

RESEARCHER = {"instructions": "You research a topic and report findings.", "max_steps": 2}
WRITER = {"instructions": "You turn findings into a short brief.", "max_steps": 2}
SUPERVISOR = {"instructions": "You merge role outputs into one paragraph.", "max_steps": 2}

TEAM_NAME = "briefing-team"


def ensure_agents(client):
    ids = {}
    for name, definition in (("researcher", RESEARCHER), ("writer", WRITER), ("supervisor", SUPERVISOR)):
        found = [a for a in client.agents.list() if a["name"] == name]
        ids[name] = found[0]["id"] if found else client.agents.register(name, definition)["id"]
    return ids


def dag_workflow(client, topic):
    """Declarative DAG: read a signal, branch on a condition, then generate a summary."""
    definition = {
        "nodes": [
            {"id": "battery", "kind": "tool",
             "params": {"tool_id": "builtin.vehicle.read",
                        "arguments": {"signal": "vehicle.energy.battery_percent"}}},
            {"id": "note", "kind": "value", "depends_on": ["battery"],
             "params": {"value": "battery checked"}},
            # `when` supports eq / ne / all / any / not over resolved values.
            {"id": "flat", "kind": "value", "depends_on": ["battery"],
             "when": {"eq": [{"$ref": "steps.battery.value"}, 0]},
             "params": {"value": "battery is empty"}},
            {"id": "summary", "kind": "model", "depends_on": ["note"],
             "params": {"max_tokens": 256,
                        "prompt": {"$concat": [
                            "用一句话说明车辆状态。主题：", {"$json": {"$ref": "input.topic"}},
                            "；电量：", {"$json": {"$ref": "steps.battery.value"}}, "%"]}}},
        ],
        "output": {"battery_percent": {"$ref": "steps.battery.value"},
                   "note": {"$ref": "steps.note"},
                   "flat": {"$ref": "steps.flat"},
                   "summary": {"$ref": "steps.summary.text"}},
    }
    return client.workflows.run(definition=definition, input={"topic": topic}).result(timeout=180)


def dag_workflow_with_compensation(client):
    """A write node plus compensation: on failure the write is undone (reverse order)."""
    definition = {
        "nodes": [
            {"id": "write", "kind": "tool",
             "params": {"tool_id": "builtin.storage.put", "arguments": {"key": "demo_state", "value": "after"}},
             "compensation": {"tool_id": "builtin.storage.put",
                              "arguments": {"key": "demo_state", "value": "before"}}},
            {"id": "boom", "kind": "tool", "depends_on": ["write"],
             "params": {"tool_id": "builtin.vehicle.read", "arguments": {"signal": "not.a.signal"}}},
        ],
        "output": {"$ref": "steps.write.value"},
    }
    return client.workflows.run(definition=definition, input={}).wait(timeout=120, raise_on_error=False)


def steps_workflow(client):
    """Legacy steps engine: allowlisted methods only, executed strictly in order (no depends_on)."""
    definition = {
        "steps": [
            {"id": "battery", "method": "vehicle.read",
             "params": {"signal": "vehicle.energy.battery_percent"}},
            {"id": "explain", "method": "ai.generate",
             "params": {"prompt": {"$concat": ["当前电量 ", {"$json": {"$ref": "steps.battery.value"}},
                                          "%，是否需要充电？"]},
                        "max_tokens": 256}},
        ],
        "output": {"battery": {"$ref": "steps.battery.value"}, "explain": {"$ref": "steps.explain.text"}},
    }
    submitted = client.workflow(definition, inputs={})
    deadline = time.monotonic() + 120
    while time.monotonic() < deadline:
        view = client.call("workflow.get", {"workflow_id": submitted["id"]})
        if view["state"] in ("succeeded", "failed", "cancelled", "timed_out"):
            return view
        time.sleep(0.1)
    raise TimeoutError("steps workflow did not finish")


def team_run(client, agents, topic, steer=True):
    """Team: role agents as a DAG plus an optional supervisor, with steering messages."""
    definition = {
        "agents": [
            {"name": "research", "agent_id": agents["researcher"]},
            {"name": "write", "agent_id": agents["writer"], "depends_on": ["research"],
             "input": {"$json": {"topic": topic, "findings": {"$ref": "steps.research.text"}}}},
        ],
        "supervisor": agents["supervisor"],
    }
    existing = [t for t in client.teams.list() if t["name"] == TEAM_NAME]
    if existing and existing[0]["definition"] == definition:
        team_id = existing[0]["id"]
    else:
        try:
            team_id = client.teams.register(TEAM_NAME, definition)["id"]
        except AiosError as error:      # assets are immutable per (name, version)
            if error.code != "VERSION_CONFLICT":
                raise
            team_id = [t for t in client.teams.list() if t["name"] == TEAM_NAME][0]["id"]
    run = client.teams.run(team_id, topic)
    steered = None
    if steer:
        try:
            steered = client.teams.send(run.id, "Focus on battery and range.", to="*")
        except AiosError as error:      # the team may already be terminal
            steered = {"skipped": error.message}
    result = run.result(timeout=240)
    return result, client.teams.messages(run.id), steered


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--endpoint", default="http://127.0.0.1:8765")
    parser.add_argument("--token-file", type=Path, required=True)
    parser.add_argument("--topic", default="车辆能耗")
    args = parser.parse_args()
    client = Client(args.endpoint, args.token_file.read_text(encoding="utf-8").strip(), timeout=120)
    if client.call("app.self")["state"] != "foreground":
        client.call("app.transition", {"state": "foreground"})

    print("== 1) DAG workflow（depends_on / when / value / model） ==")
    print(json.dumps(dag_workflow(client, args.topic), ensure_ascii=False, indent=2))

    print("== 2) DAG workflow + compensation ==")
    failed = dag_workflow_with_compensation(client)
    print("state:", failed["state"], "| error:", (failed.get("error") or {}).get("code"))
    print("补偿后的 storage 值:", client.call("storage.get", {"key": "demo_state"})["value"])

    print("== 3) 旧式 steps workflow（client.workflow） ==")
    view = steps_workflow(client)
    print("state:", view["state"])
    print(json.dumps(view.get("result"), ensure_ascii=False, indent=2))

    print("== 4) Team（角色 DAG + supervisor + team.send） ==")
    agents = ensure_agents(client)
    result, messages, steered = team_run(client, agents, args.topic)
    print("steer:", json.dumps(steered, ensure_ascii=False))
    print(json.dumps(result, ensure_ascii=False, indent=2))
    print("team messages:", json.dumps(messages, ensure_ascii=False)[:400])


if __name__ == "__main__":
    main()

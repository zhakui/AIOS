"""Team execution: role DAG plus optional supervisor and role-bound identities."""
import copy
import json
from ... import definitions
from ....infra.errors import require
from ....infra.database.store import encode


def step_team(platform, app, row, request, checkpoint, definition):
    definitions.team(definition)
    nodes = []
    for role in definition["agents"]:
        nodes.append({"id": role["name"], "kind": "agent", "depends_on": role.get("depends_on", []),
            "params": {"agent_id": role["agent_id"], "input": role.get("input", {"$ref": "input"})}})
    if definition.get("supervisor"):
        require("supervisor" not in {n["id"] for n in nodes}, "INVALID_ARGUMENT", "reserved supervisor role name")
        nodes.append({"id": "supervisor", "kind": "agent", "depends_on": [n["id"] for n in nodes],
                      "params": {"agent_id": definition["supervisor"], "input": {"$ref": "steps"}}})
    graph = {"nodes": nodes, "input_schema": definition.get("input_schema", {}),
             "output": definition.get("output", {"$ref": "steps.supervisor"} if definition.get("supervisor") else {"$ref": "steps"})}
    if definition.get("output_schema"):
        graph["output_schema"] = definition["output_schema"]
    app = copy.deepcopy(app)
    app["_team_id"] = row["id"]
    # Roles are bound to child IDs server-side in the scheduler; no caller-supplied sender.
    result = platform.router.step_workflow(app, row, request, checkpoint, graph)
    for name, item in checkpoint.get("nodes", {}).items():
        if item.get("run_id"):
            child = platform.runs.row(app, item["run_id"])
            authority = json.loads(child["authority"])
            if authority.get("_role") != name:
                authority["_team_id"], authority["_role"] = row["id"], name
                platform.store.db.execute("UPDATE runs SET authority=? WHERE id=?", (encode(authority), child["id"]))
    return result

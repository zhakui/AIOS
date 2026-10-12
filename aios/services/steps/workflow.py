"""DAG workflow execution: dependencies, conditions, retries, compensation.

Follows contracts/08-execution-loop.md: every iteration opens with the mandatory Guard
and routes its events through the closed vocabulary in ``aios.agent.runs.loop``.
"""
import json
import time
from ...agent import definitions
from ...agent.runs.loop import event, guard, record_progress, retry_backoff, terminate
from ...agent.runs.engine import TERMINAL, WAIT
from ...agent.workflow.expr import resolve
from ...policy import schema_validate
from ...infra.errors import AiosError, require, text
from ...infra.database.store import encode


def _shared_contract(definition):
    """The prompt every model node in this DAG runs under (system.md + workflow.md)."""
    parts = [definition.get(field) for field in ("system_prompt", "workflow_prompt") if definition.get(field)]
    return "\n\n".join(parts)


def step_workflow(platform, app, row, request, checkpoint, definition):
    definitions.dag(definition)
    # G: a DAG has no intrinsic step limit, but budget and deadline are still re-checked
    # on every iteration, exactly as the agent loop does.
    guard(platform.runs, row, checkpoint)
    value = request.get("input", {})
    schema_validate(value, definition.get("input_schema", {}))
    states = checkpoint.setdefault("nodes", {})
    outputs = checkpoint.setdefault("outputs", {})
    context = {"input": value, "steps": outputs}
    nodes = {node["id"]: node for node in definition["nodes"]}
    shared = _shared_contract(definition)
    if checkpoint.get("failure"):
        # Stop concurrent siblings before compensating completed effects in reverse order.
        for item in states.values():
            if item.get("run_id"):
                child = platform.runs.row(app, item["run_id"])
                if child["state"] not in TERMINAL:
                    platform.runs.cancel(app, child["id"])
        pending = checkpoint.setdefault("compensations", [name for name in reversed(checkpoint.get("completion_order", [])) if nodes[name].get("compensation")])
        if pending:
            name = pending[0]
            compensation = resolve(nodes[name]["compensation"], context)
            result = platform._child(app, row, checkpoint, "compensate-" + name, "tool", compensation)
            if result is WAIT:
                return WAIT
            pending.pop(0)
            platform.runs.save(row, checkpoint, "compensating")
            platform.runs.event(row["id"], "loop.progress", {"phase": "compensate", "node": name})
            event(platform.runs, row, "workflow.compensated", {"node": name})
            return WAIT
        raise AiosError("WORKFLOW_FAILED", encode(checkpoint["failure"]))
    for name, node in nodes.items():
        item = states.get(name)
        if item and item["state"] in ("succeeded", "skipped"):
            continue
        if item and item.get("run_id"):
            child = platform.runs.row(app, item["run_id"])
            if child["state"] not in TERMINAL:
                continue
            if child["state"] != "succeeded":
                error = json.loads(child["error"]) if child["error"] else {"code": child["state"]}
                retryable = error.get("code") in ("BACKEND_ERROR", "NETWORK_ERROR", "MCP_TRANSPORT_ERROR", "RESOURCE_BUSY")
                attempt = item.get("attempt", 1)
                if retryable and attempt < node.get("max_attempts", 1):
                    # Exponential backoff with jitter before resubmitting, so a struggling
                    # upstream is not hit again in lockstep with every other run (M11).
                    delay = retry_backoff(attempt)
                    states[name] = {"state": "retry", "attempt": attempt + 1,
                                    "not_before": time.time() + delay}
                    platform.runs.save(row, checkpoint, "waiting")
                    platform.runs.event(row["id"], "loop.progress",
                                        {"phase": "retry", "node": name, "delay": delay})
                    return WAIT
                checkpoint["failure"] = {"node": name, "error": error}
                platform.runs.save(row, checkpoint, "compensating")
                return WAIT
            else:
                require(platform.refs_valid(app, json.loads(child["refs"])), "SOURCE_REVOKED", "DAG source invalidated")
                outputs[name] = json.loads(child["result"]) if child["result"] else None
                item["state"] = "succeeded"
                checkpoint.setdefault("completion_order", []).append(name)
                platform.runs.save(row, checkpoint, "running", json.loads(child["refs"]))
                platform.runs.event(row["id"], "loop.progress", {"phase": "observe", "node": name})
                event(platform.runs, row, "workflow.node_completed", {"node": name})
            continue
        if not all(states.get(d, {}).get("state") in ("succeeded", "skipped") for d in node.get("depends_on", [])):
            continue
        if not definitions.condition(node.get("when"), context, resolve):
            states[name] = {"state": "skipped"}
            outputs[name] = None
            continue
        pending = states.get(name, {})
        if pending.get("state") == "retry" and pending.get("not_before", 0) > time.time():
            continue  # still in its backoff window (M11)
        params = resolve(node.get("params", {}), context)
        if node["kind"] == "model" and shared:
            # The workflow's shared contract (system.md + workflow.md) goes ahead of the
            # node's own prompt, so every model node in the DAG follows one responsibility
            # and output shape. A node prompt may narrow it, never contradict it.
            params = {**params, "prompt": shared + "\n\n" + text(params.get("prompt", ""), "node prompt", 32768)}
        attempt = states.get(name, {}).get("attempt", 1)
        child = platform.runs.submit(app, node["kind"], params, parent=row, label=f"node-{name}-{attempt}")
        states[name] = {"state": "running", "run_id": child["id"], "attempt": attempt}
        record_progress(platform.runs, row, checkpoint, "act", {"node": name, "kind": node["kind"]})
    platform.runs.save(row, checkpoint, "waiting")
    if all(states.get(name, {}).get("state") in ("succeeded", "skipped") for name in nodes):
        result = resolve(definition.get("output", {"$ref": "steps"}), context)
        if definition.get("output_schema"):
            schema_validate(result, definition["output_schema"])
        terminate(platform.runs, row, "succeeded", "all nodes settled")
        return result
    return WAIT

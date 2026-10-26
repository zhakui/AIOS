"""Tool execution with the shared invocation gate, network/MCP awaiting, response shaping."""
import json
import time
from ..engine import WAIT
from ....policy import schema_validate
from ...tools.registry import (MAX_REASON_NOTE_CHARS, MAX_REASON_NOTES, RPC,
                               RUN_BACKED_TOOLS)
from ....infra.vehicle import WRITABLE_SIGNALS
from ....infra.errors import require, text
from ....infra.database.store import encode


def _structured_body(response):
    """Expose a JSON response body as structured data so workflows can address fields.

    `builtin.network.request` returns the raw payload text; DAG expressions can only
    navigate objects, so a bounded parse lets the next node build a follow-up request
    (for example coordinates -> weather) without a model round trip.
    """
    if not isinstance(response, dict) or "json" in response:
        return response
    body = response.get("body")
    if not isinstance(body, str) or len(body) > 65536:
        return response
    try:
        parsed = json.loads(body)
    except ValueError:
        return response
    if not isinstance(parsed, (dict, list)):
        return response
    return {**response, "json": parsed}



def _reason_note(platform, row, checkpoint, tool, arguments):
    """Record a reasoning note in its own root run's trace and acknowledge it as data.

    Notes go to a table rather than the checkpoint because a tool call executes as a
    *child* run: anything written into the child's checkpoint would be discarded when the
    parent resumed, and writing into the parent's row would race the parent's own save.
    The note performs no action and carries no authority - the acknowledgement tells the
    model only that the note was recorded.
    """
    counted = platform.store.db.execute(
        "SELECT COUNT(*) FROM reason_notes WHERE root_id=?", (row["root_id"],)).fetchone()[0]
    require(counted < MAX_REASON_NOTES, "QUOTA_EXCEEDED", "reasoning note budget exhausted")
    payload = encode(arguments)
    require(len(payload) <= MAX_REASON_NOTE_CHARS, "INVALID_ARGUMENT", "reasoning note too large")
    platform.store.db.execute(
        "INSERT INTO reason_notes(run_id,root_id,owner,user_id,tool_id,payload,created) VALUES(?,?,?,?,?,?,?)",
        (row["id"], row["root_id"], row["owner"], row["user_id"], tool["id"], payload, time.time()))
    platform.runs.event(row["id"], "reason.note", {"tool_id": tool["id"], "note": counted + 1})
    return {"recorded": True, "note": counted + 1, "remaining": MAX_REASON_NOTES - counted - 1}


def step_tool(platform, app, row, request, checkpoint):
    # The third value is the arguments to use: prepare has filled every schema-declared
    # default into them (DDS-022), so the rest of this function must not re-read the
    # sparse request copy - the two would silently disagree about what was called.
    tool, effect, arguments = platform.tools.prepare(app, request.get("tool_id"),
                                                     request.get("arguments", {}))
    require(not app.get("_read_only") or effect in ("read", "none"), "REPLAY_UNSAFE", "evaluation/replay cannot execute write tools")
    definition = tool["definition"]
    # Resolved through the registry so the transitional `binding` name still works, and
    # so the permission set always matches what the implementation actually reaches.
    implementation = platform.tools.implementation_of(definition)
    permissions = ["tool.invoke", *definition.get("permissions", [])]
    if implementation["kind"] in ("platform_tool", "platform_service"):
        permissions += RPC[implementation["method"]][0]
        if implementation["method"] == "vehicle.read":
            permissions.append(platform.core.vehicle.SIGNAL_PERMISSIONS[arguments["signal"]])
        elif implementation["method"] == "vehicle.write":
            permissions.append(WRITABLE_SIGNALS[arguments["signal"]]["permission"])
        elif implementation["method"] == "capability.invoke":
            # The permission is per capability (`capability.<name>.invoke`), so it cannot
            # be a static entry in the binding table. Naming the capability names the
            # permission; the provider's own grants narrow what the target may reach.
            permissions.append("capability.%s.invoke" % text(arguments.get("name"), "name", 100))
    platform.runs.save(row, checkpoint, row["state"], refs=[{"kind": "permission", "id": p} for p in set(permissions)])
    # ---- Governance, tool side: platform-level hooks fire around every tool call.
    # These are administrator-configured (not agent-declared) so a tool invocation is
    # always observed, even when it comes from a workflow node or a skill.
    tool_hooks = checkpoint.get("_tool_hooks") or platform.core.tool_hooks
    if tool_hooks:
        platform.core.hooks.fire(tool_hooks, "pre_tool", {"tool_id": request.get("tool_id"),
                                                          "run_id": row["id"]})
    if implementation["kind"] == "mcp":
        config = platform.mcp.config(app, implementation["server_id"])
        revision = checkpoint.setdefault("mcp_revision", config["revision"])
        require(revision == config["revision"], "REVOKED", "MCP configuration changed during invocation")
    if tool["owner"] != "system":
        platform.runs.save(row, checkpoint, refs=[{"kind": "asset", "asset_kind": "tool", "id": tool["id"], "digest": tool["digest"]}])
    if checkpoint.get("pending", {}).get("source") == "network":
        result = platform.core.network.get(app, checkpoint["pending"]["id"])
        if result["state"] in ("queued", "running"):
            return WAIT
        require(result["state"] == "succeeded", "TOOL_FAILED", encode(result.get("error")))
        result = _structured_body(result["response"])
    elif checkpoint.get("pending", {}).get("source") == "run":
        # `rag.retrieve` is a run, so the first call returns a descriptor like any other
        # run and carries nothing the model could read. Wait for it the same way
        # `network.request` is waited for (ARC-017, ADR-010). `tool_calls` was already
        # charged on the branch that submitted it, so a wait costs nothing further.
        child = platform.runs.get(app, checkpoint["pending"]["id"])
        if child["state"] in ("queued", "running", "waiting"):
            return WAIT
        require(child["state"] == "succeeded", "TOOL_FAILED", encode(child.get("error")))
        # `runs.get` already cleared `result` when the source documents were revoked, so
        # carrying `redacted` through is what tells the model its evidence is gone rather
        # than that retrieval found nothing.
        result = child["result"]
        if child["redacted"]:
            result = {"redacted": True, "sources": [],
                      "note": "the source documents were revoked after retrieval; "
                              "the excerpts are no longer available"}
    elif checkpoint.get("pending", {}).get("source") == "external":
        pending = checkpoint["pending"]
        result = platform.runs.external_result(row)
        if result is WAIT:
            return WAIT
        if pending.get("kind") == "code.execute":
            # A sandbox timeout, OSError or blocked operation is information the model
            # needs in order to recover; treating it as TOOL_FAILED would turn every
            # recoverable bug in generated code into a failed run.
            checkpoint.pop("pending", None)
            checkpoint.pop("write_intent", None)
            platform.runs.save(row, checkpoint)
        else:
            require(not result.get("isError", False), "TOOL_FAILED",
                    "MCP server reported a tool error")
    else:
        require(not checkpoint.get("write_intent"), "INDETERMINATE_SIDE_EFFECT", "write outcome must be reconciled")
        platform.runs.consume(row, "tool_calls", 1)
        platform.runs.event(row["id"], "tool.started", {"tool_id": tool["id"], "side_effect": effect})
        if implementation["kind"] == "mcp":
            config = platform.mcp.config(app, implementation["server_id"])
            timeout = min(30, max(0.1, row["deadline"] - time.time()))
            platform.runs.start_external(row, checkpoint, lambda: platform.mcp.call(app, config, "tools/call", {"name": implementation["tool_name"], "arguments": arguments}, timeout, lambda: platform.runs.cancelled(row["id"])), effect)
            return WAIT
        if effect == "write":
            checkpoint["write_intent"] = True
            platform.runs.save(row, checkpoint)
        if implementation.get("method") == "code.execute":
            # Off the scheduler thread: generated code can take seconds and may hang.
            # `cancelled` is the same predicate cancellation and deadlines already use,
            # so cancel kills the process group rather than waiting for the timeout.
            platform.runs.start_external(
                row, checkpoint,
                lambda: platform.code.run_code(
                    arguments["code"], arguments.get("timeout_ms", 5000),
                    arguments.get("stdin", ""), arguments.get("files") or {},
                    lambda: platform.runs.cancelled(row["id"])),
                effect, kind="code.execute")
            return WAIT
        if implementation["kind"] == "note":
            result = _reason_note(platform, row, checkpoint, tool, arguments)
        else:
            if implementation["method"] in RUN_BACKED_TOOLS:
                # The model's arguments carry no `idempotency_key` and this path submits
                # through the bus without a parent, so `submit` would reject it. Derive one
                # that is stable across resumes of this same attempt and different on a
                # retry, which is exactly what a replay needs.
                arguments = {**arguments, "idempotency_key":
                             "tool:%s:%s" % (row["id"], row["generation"])}
                result = platform.core._app_call(app, implementation["method"], arguments)
                checkpoint["pending"] = {"source": "run", "id": result["id"]}
                platform.runs.save(row, checkpoint, "waiting")
                return WAIT
            result = platform.core._app_call(app, implementation["method"], arguments)
            if implementation["method"] == "network.request":
                checkpoint["pending"] = {"source": "network", "id": result["id"]}
                platform.runs.save(row, checkpoint, "waiting")
                return WAIT
            if implementation["method"] in RUN_BACKED_TOOLS:
                checkpoint["pending"] = {"source": "run", "id": result["id"]}
                platform.runs.save(row, checkpoint, "waiting")
                return WAIT
    schema_validate(result, definition.get("output_schema", {}))
    if tool_hooks:
        platform.core.hooks.fire(tool_hooks, "post_tool", {"tool_id": request.get("tool_id"),
                                                           "run_id": row["id"], "effect": effect})
    if implementation.get("method") in ("memory.get", "memory.query"):
        refs = [result["ref"]] if "ref" in result else [m["ref"] for m in result.get("items", [])]
        platform.runs.save(row, checkpoint, refs=refs)
    elif implementation.get("method") in RUN_BACKED_TOOLS and isinstance(result, dict):
        # The retrieved documents become this tool run's sources, so deleting a document
        # later redacts what the agent was shown rather than leaving it citing a corpse.
        sources = result.get("sources") if isinstance(result.get("sources"), list) else []
        platform.runs.save(row, checkpoint, refs=[s["ref"] for s in sources if "ref" in s])
    platform.runs.event(row["id"], "tool.finished", {"tool_id": tool["id"]})
    return result

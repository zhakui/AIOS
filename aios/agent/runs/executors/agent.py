"""Agent reasoning loop: strategy dispatch, ReAct fallback and per-turn context.

Follows contracts/08-execution-loop.md: every iteration opens with the mandatory Guard
and routes its events through the closed vocabulary in ``aios.agent.runs.loop``.

The shared mechanics (setup, model retry, child dispatch, finalisation) live in
``agent_common``; Plan-and-Execute lives in ``agent_plan``. This module keeps the
default ReAct path and re-exports the context constants the tool-result tests import.
"""
from ..engine import WAIT
from ..loop import (event, guard, record_degraded, record_progress, should_degrade,
                    terminate)
from ....policy import permit, schema_validate
from ....infra.errors import AiosError, require
from ....infra.trace import trace
from ....infra.database.store import encode
from ...context import (CONTEXT_BUDGET, CONTEXT_DEGRADE_RATIO, TOOL_RESULT_INLINE_LIMIT,
                        compact, context_bytes as _context_bytes,
                        record as record_compaction)
from . import agent_common, agent_plan
from .agent_common import (advance_calls, append_tool_calls, ensure_setup, finalize,
                           model_turn, request_for, role_for, validate_calls)

MAX_MODEL_ATTEMPTS = agent_common.MAX_MODEL_ATTEMPTS


def _model_with_retry(platform, role, row, checkpoint, model_request):
    """Backward-compatible React model call (the label is the iteration's label)."""
    return model_turn(platform, role, row, checkpoint, model_request,
                      "reason-" + str(checkpoint.get("iteration", 0)),
                      checkpoint["messages"], checkpoint["functions"])


def step_agent(platform, app, row, request, checkpoint, definition):
    permit(app, "ai.generate")
    strategy = definition.get("strategy", "react")
    # The fallback is a dispatch decision, not a plan phase: once the planner has given
    # up, the next tick belongs to ReAct. Keeping it here means `agent_plan` has no reason
    # to import this module, so the dependency runs one way.
    if strategy == "plan_execute" and not checkpoint.get("strategy_fallback"):
        return agent_plan.step_plan_execute(platform, app, row, request, checkpoint,
                                            definition)
    return step_react(platform, app, row, request, checkpoint, definition)


def step_react(platform, app, row, request, checkpoint, definition):
    permit(app, "ai.generate")
    # G: budget, deadline and step limit are re-checked every iteration, not once at start.
    guard(platform.runs, row, checkpoint, step=checkpoint.get("iteration", 0),
          limit=definition.get("max_steps", 8))
    value = request.get("input", "")
    schema_validate(value, definition.get("input_schema", {}))
    role = role_for(app, definition)

    result = ensure_setup(platform, app, role, row, request, checkpoint, definition)
    if result is WAIT:
        return WAIT
    # Each turn compacts its own working set. The hard ceiling stays after compaction: a
    # single message that cannot be dropped still fails closed rather than being sent.
    stats = compact(platform, row, checkpoint, role, definition, reason="budget")
    if stats:
        record_compaction(platform, row, stats)
        platform.runs.save(row, checkpoint)
    require(_context_bytes(checkpoint) <= CONTEXT_BUDGET, "CONTEXT_LIMIT",
            "Agent context budget exhausted")

    if checkpoint.get("calls"):
        advanced = advance_calls(platform, role, row, checkpoint, checkpoint["messages"])
        if advanced is WAIT:
            return WAIT
        return WAIT

    if role.get("_team_id"):
        messages = platform.team.handle(role, "team.messages", {"run_id": role["_team_id"]})
        last = checkpoint.get("message_cursor", 0)
        new = [m for m in messages if m["sequence"] > last]
        if new:
            checkpoint["messages"].append({"role": "user",
                                           "content": encode({"team_messages": new})})
            checkpoint["message_cursor"] = max(m["sequence"] for m in new)

    model_request = request_for(request, definition)
    result = _model_with_retry(platform, role, row, checkpoint, model_request)
    if result is WAIT:
        return WAIT
    calls = result.get("tool_calls", [])
    validate_calls(calls, checkpoint["targets"])
    if not calls:
        tools_offered = None
        if checkpoint["iteration"] == 0 and checkpoint.get("functions"):
            tools_offered = [f["name"] for f in checkpoint["functions"]]
        return finalize(platform, row, checkpoint, definition, result,
                        tools_offered=tools_offered)
    # M10: close out with what we already have instead of spending the rest of the
    # budget. A partial answer beats BUDGET_EXCEEDED, which is what a driver would see.
    if should_degrade(row, step=checkpoint["iteration"] + 1,
                      limit=definition.get("max_steps", 8),
                      context=(_context_bytes(checkpoint), CONTEXT_BUDGET)):
        partial_text = (result.get("text") or "").strip()
        if not partial_text:
            record_degraded(platform.runs, row, "no answer produced",
                            {"iterations": checkpoint["iteration"] + 1})
            raise AiosError("LOOP_DEGRADED_NO_ANSWER",
                            "the run ran out of budget or context before producing an answer; "
                            "raise resources.ai.max_tokens / model_calls, lower per-call "
                            "max_tokens, or reduce max_steps")
        partial = {"text": partial_text, "model": result.get("model"),
                   "simulated": result.get("simulated", False),
                   "iterations": checkpoint["iteration"] + 1, "degraded": True,
                   "reason": "approaching budget limit; answered with the current state"}
        record_degraded(platform.runs, row, "budget headroom low",
                        {"iterations": partial["iterations"]})
        terminate(platform.runs, row, "succeeded", "degraded: budget headroom low")
        return partial

    append_tool_calls(checkpoint["messages"], result, calls)
    checkpoint["calls"] = calls
    checkpoint["iteration"] += 1
    checkpoint["call_index"] = 0
    platform.runs.save(row, checkpoint)
    trace("run", "agent.planned_tools", run_id=row["id"],
          iteration=checkpoint["iteration"], tools=[c["name"] for c in calls])
    event(platform.runs, row, "agent.planned_tools",
          {"count": len(calls), "iteration": checkpoint["iteration"]})
    record_progress(platform.runs, row, checkpoint, "select",
                    {"iteration": checkpoint["iteration"]})
    return WAIT

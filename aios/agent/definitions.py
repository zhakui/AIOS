"""Validators for immutable Skill, Agent, DAG, Team and Orchestrator definitions."""
import json
import re

from ..infra.errors import require, integer, text
from ..infra.manifest import permission_name
from ..policy import Hooks, schema_check, validate_guardrails
from .prompts.directives import validate_directives
from .runs.split import validate as validate_split

KINDS = {"model", "tool", "rag", "retrieve", "skill", "agent", "workflow", "team", "value", "wait"}


def agent(definition):
    allowed = {"description", "instructions", "system_md", "system_prompt", "prompt_provenance",
               "guardrails", "hooks", "approval_required", "tools", "skills", "workflows", "knowledge",
               "memory", "model_profile", "model_category", "max_steps", "input_schema",
               "output_schema", "permissions", "reasoning_effort", "budget_directives",
               "strategy", "max_plan_steps", "max_replan", "max_reflections", "context"}
    require(set(definition) <= allowed, "INVALID_ARGUMENT", "unknown Agent field")
    validate_guardrails(definition.get("guardrails"))
    Hooks.validate(definition.get("hooks"))
    if "reasoning_effort" in definition:
        require(definition["reasoning_effort"] in ("low", "medium", "high"),
                "INVALID_ARGUMENT", "reasoning_effort must be low, medium or high")
    validate_directives(definition.get("budget_directives"))
    if "approval_required" in definition:
        require(isinstance(definition["approval_required"], bool), "INVALID_ARGUMENT",
                "approval_required must be boolean")
    # A system prompt comes either inline (`instructions`) or from a prompt document
    # (`system_md`, resolved to `system_prompt` at registration). One of them is required:
    # an Agent with no instructions would run on the model's own defaults.
    require("instructions" in definition or "system_md" in definition or "system_prompt" in definition,
            "INVALID_ARGUMENT", "Agent requires instructions or system_md")
    if "instructions" in definition:
        text(definition["instructions"], "instructions", 16384)
    for field in ("system_md",):
        if field in definition:
            text(definition[field], field, 256)
    if "system_prompt" in definition:
        text(definition["system_prompt"], "system_prompt", 16384)
    integer(definition.get("max_steps", 8), "max_steps", 1, 32)
    strategy = definition.get("strategy", "react")
    require(strategy in ("react", "plan_execute"), "INVALID_ARGUMENT",
            "strategy must be react or plan_execute")
    plan_fields = {"max_plan_steps", "max_replan", "max_reflections"}
    if strategy != "plan_execute":
        require(not (plan_fields & set(definition)), "INVALID_ARGUMENT",
                "plan fields require strategy=plan_execute")
    if "max_plan_steps" in definition:
        integer(definition["max_plan_steps"], "max_plan_steps", 1, 16)
    if "max_replan" in definition:
        integer(definition["max_replan"], "max_replan", 0, 4)
    if "max_reflections" in definition:
        integer(definition["max_reflections"], "max_reflections", 0, 8)
    # In-loop context compaction applies to both strategies. It governs how much tool
    # history the live run keeps; it never rewrites the session's durable transcript.
    context = definition.get("context", {})
    require(isinstance(context, dict) and set(context) <= {"keep_last"}, "INVALID_ARGUMENT",
            "unsupported context fields")
    integer(context.get("keep_last", 8), "context.keep_last", 2, 32)
    for field in ("tools", "skills", "workflows", "knowledge"):
        require(isinstance(definition.get(field, []), list) and len(definition.get(field, [])) <= 16 and all(isinstance(v, str) and 0 < len(v) <= 128 for v in definition.get(field, [])), "INVALID_ARGUMENT", "invalid Agent " + field)
    require(definition.get("memory", "none") in ("none", "read"), "INVALID_ARGUMENT", "memory policy must be none/read; writes require explicit tools")
    require(isinstance(definition.get("permissions", []), list) and all(permission_name(p) for p in definition.get("permissions", [])), "INVALID_ARGUMENT", "invalid Agent permission narrowing")
    schema_check(definition.get("input_schema", {}))
    if "output_schema" in definition:
        schema_check(definition["output_schema"])


def dag(definition):
    """Validate a declarative DAG workflow (nodes with depends_on / when / compensation).

    A DAG may carry a shared prompt contract: `system_md` for platform-wide rules and
    `workflow_md` for this workflow's own responsibility and node data shapes. Both are
    resolved to text at registration and injected ahead of every `model` node prompt
    (see contracts/07-prompt-documents.md).
    """
    require(set(definition) <= {"nodes", "output", "input_schema", "output_schema",
                                "system_md", "workflow_md", "system_prompt", "workflow_prompt",
                                "prompt_provenance", "guardrails", "hooks"},
            "INVALID_ARGUMENT", "unknown DAG field")
    validate_guardrails(definition.get("guardrails"))
    Hooks.validate(definition.get("hooks"))
    for field, limit in (("system_md", 256), ("workflow_md", 256),
                         ("system_prompt", 16384), ("workflow_prompt", 16384)):
        if field in definition:
            text(definition[field], field, limit)
    nodes = definition.get("nodes")
    require(isinstance(nodes, list) and 1 <= len(nodes) <= 32, "INVALID_ARGUMENT", "DAG requires 1..32 nodes")
    names = set()
    for node in nodes:
        require(isinstance(node, dict) and set(node) <= {"id", "kind", "params", "depends_on", "when", "max_attempts", "compensation", "split"}, "INVALID_ARGUMENT", "invalid DAG node")
        name = text(node.get("id"), "node.id", 64)
        require(re.fullmatch(r"[a-z][a-z0-9_]*", name) and name not in names, "INVALID_ARGUMENT", "duplicate/invalid node id")
        names.add(name)
        require(isinstance(node.get("kind"), str) and node["kind"] in KINDS, "NOT_SUPPORTED", "unsupported DAG node kind")
        if node.get("split") is not None:
            # Splitting is a recovery for a model call that did not fit. Allowing it on any
            # other kind would be a policy the executor cannot honour.
            require(node["kind"] == "model", "INVALID_ARGUMENT", "split applies to model nodes only")
            validate_split(node.get("split"))
        require(isinstance(node.get("params", {}), dict), "INVALID_ARGUMENT", "node params must be object")
        require(isinstance(node.get("depends_on", []), list) and all(isinstance(v, str) for v in node.get("depends_on", [])), "INVALID_ARGUMENT", "invalid dependencies")
        integer(node.get("max_attempts", 1), "max_attempts", 1, 3)
        if "compensation" in node:
            c = node["compensation"]
            require(isinstance(c, dict) and set(c) <= {"tool_id", "arguments"} and isinstance(c.get("tool_id"), str) and isinstance(c.get("arguments", {}), dict), "INVALID_ARGUMENT", "compensation must be an explicit tool invocation")
    graph = {n["id"]: set(n.get("depends_on", [])) for n in nodes}
    require(all(d <= names and name not in d for name, d in graph.items()), "INVALID_ARGUMENT", "unknown/self dependency")
    done = set()
    while len(done) < len(names):
        ready = {name for name, deps in graph.items() if deps <= done} - done
        require(bool(ready), "INVALID_ARGUMENT", "DAG cycle detected")
        done |= ready
    schema_check(definition.get("input_schema", {}))
    if "output_schema" in definition:
        schema_check(definition["output_schema"])


def team(definition):
    require(set(definition) <= {"agents", "output", "supervisor", "input_schema", "output_schema"}, "INVALID_ARGUMENT", "invalid Team definition")
    agents = definition.get("agents")
    require(isinstance(agents, list) and 1 <= len(agents) <= 8, "INVALID_ARGUMENT", "Team requires 1..8 roles")
    nodes = []
    for role in agents:
        require(isinstance(role, dict) and set(role) <= {"name", "agent_id", "input", "depends_on"}, "INVALID_ARGUMENT", "invalid Team role")
        text(role.get("agent_id"), "agent_id", 128)
        nodes.append({"id": role.get("name"), "kind": "agent", "depends_on": role.get("depends_on", []), "params": {}})
    dag({"nodes": nodes})
    if "supervisor" in definition:
        text(definition["supervisor"], "supervisor", 128)
    schema_check(definition.get("input_schema", {}))
    if "output_schema" in definition:
        schema_check(definition["output_schema"])


def orchestrator(definition):
    """Validate an inline orchestration definition.

    Planner / Worker / Reviewer are *registered* agents, so this definition names them
    rather than describing them. The plan itself is produced at run time and is a linear
    step table - a DAG here would advertise ordering the executor does not implement, and
    `team`/`workflow` already own that shape.
    """
    allowed = {"planner_agent_id", "worker_agent_ids", "reviewer_agent_id",
               "synthesizer_agent_id", "max_steps", "max_replans", "max_step_attempts",
               "approval_points", "input_schema", "output_schema", "permissions", "chain"}
    require(isinstance(definition, dict) and set(definition) <= allowed,
            "INVALID_ARGUMENT", "unknown orchestrator field")
    encoded = json.dumps(definition, ensure_ascii=False, sort_keys=True,
                         separators=(",", ":")).encode("utf-8")
    require(len(encoded) <= 65536, "INVALID_ARGUMENT", "orchestrator definition exceeds 64 KiB")
    planner = text(definition.get("planner_agent_id"), "planner_agent_id", 128)
    reviewer = text(definition.get("reviewer_agent_id"), "reviewer_agent_id", 128)
    workers = definition.get("worker_agent_ids")
    require(isinstance(workers, list) and 1 <= len(workers) <= 8, "INVALID_ARGUMENT",
            "worker_agent_ids must list 1..8 agents")
    workers = [text(worker, "worker_agent_id", 128) for worker in workers]
    require(len(set(workers)) == len(workers), "INVALID_ARGUMENT", "duplicate worker_agent_id")
    # A Planner may only choose from the workers, and a Reviewer judges rather than acts.
    # Keeping them out of the worker list makes "the planner is also a worker" unexpressible
    # instead of a rule the executor has to remember.
    require(planner not in set(workers) and reviewer not in set(workers), "INVALID_ARGUMENT",
            "planner and reviewer must not appear in worker_agent_ids")
    if "synthesizer_agent_id" in definition:
        text(definition["synthesizer_agent_id"], "synthesizer_agent_id", 128)
    integer(definition.get("max_steps", 5), "max_steps", 1, 16)
    integer(definition.get("max_replans", 1), "max_replans", 0, 4)
    integer(definition.get("max_step_attempts", 2), "max_step_attempts", 1, 3)
    points = definition.get("approval_points", [])
    require(isinstance(points, list) and all(isinstance(point, str) for point in points)
            and len(points) <= 3 and len(set(points)) == len(points)
            and set(points) <= {"plan", "step", "final"}, "INVALID_ARGUMENT",
            "approval_points must be a subset of plan/step/final")
    if "permissions" in definition:
        permissions = definition["permissions"]
        require(isinstance(permissions, list) and all(permission_name(p) for p in permissions),
                "INVALID_ARGUMENT", "invalid orchestrator permission narrowing")
        # The whole subtree runs as ordinary agent runs. A declaration that omits either
        # would be a configuration that cannot start its first worker.
        require({"agent.run", "ai.generate"} <= set(permissions), "INVALID_ARGUMENT",
                "orchestrator permissions must include agent.run and ai.generate")
    schema_check(definition.get("input_schema", {}))
    if "output_schema" in definition:
        schema_check(definition["output_schema"])
    if "chain" in definition:
        chain = definition["chain"]
        require(isinstance(chain, dict) and set(chain) <= {"enabled", "max_runs", "deadline_ms"},
                "INVALID_ARGUMENT", "unknown chain field")
        require(isinstance(chain.get("enabled"), bool), "INVALID_ARGUMENT",
                "chain.enabled must be boolean")
        if chain["enabled"]:
            require({"max_runs", "deadline_ms"} <= set(chain), "INVALID_ARGUMENT",
                    "an enabled chain requires max_runs and deadline_ms")
            integer(chain["max_runs"], "chain.max_runs", 1, 8)
            integer(chain["deadline_ms"], "chain.deadline_ms", 60000, 86400000)
        else:
            require(set(chain) == {"enabled"}, "INVALID_ARGUMENT",
                    "a disabled chain must not carry limits")


def dataset(definition):
    """An evaluation dataset: a versioned, immutable set of cases.

    Cases carry assertions rather than expected prose, so the same dataset stays usable
    across model or prompt changes. `name` is part of the definition and therefore part
    of the asset digest, which is what lets a trend be attributed to a dataset version.
    """
    require(set(definition) <= {"cases", "description"}, "INVALID_ARGUMENT", "invalid dataset definition")
    if "description" in definition:
        text(definition["description"], "description", 1024)
    cases = definition.get("cases")
    require(isinstance(cases, list) and 1 <= len(cases) <= 64, "INVALID_ARGUMENT", "dataset requires 1..64 cases")
    for index, case in enumerate(cases):
        require(isinstance(case, dict), "INVALID_ARGUMENT", "each case must be an object")
        require(set(case) <= {"name", "input", "contains", "not_contains", "output_schema", "judge"},
                "INVALID_ARGUMENT", "unknown case field")
        if "name" in case:
            text(case["name"], "case.name", 128)
        require(isinstance(case.get("input", ""), str), "INVALID_ARGUMENT", "case input must be a string")
        for field in ("contains", "not_contains"):
            if field in case:
                require(isinstance(case[field], list) and len(case[field]) <= 8
                        and all(isinstance(x, str) for x in case[field]),
                        "INVALID_ARGUMENT", "case %s must be a list of strings" % field)
        if "judge" in case:
            judge = case["judge"]
            require(isinstance(judge, dict) and set(judge) <= {"judge_prompt", "min_score"},
                    "INVALID_ARGUMENT", "judge must declare judge_prompt and optional min_score")
            # The judge prompt is the one string that goes to a model as-is; bound it so a
            # dataset cannot be a vehicle for an arbitrarily large model call.
            text(judge.get("judge_prompt", ""), "judge_prompt", 4096)
            require(judge.get("judge_prompt", ""), "INVALID_ARGUMENT", "judge_prompt is required when judge is declared")
            require(0.0 <= judge.get("min_score", 0.7) <= 1.0, "INVALID_ARGUMENT", "min_score must be 0..1")
        require(case.get("contains") or case.get("not_contains") or case.get("output_schema") or case.get("judge"),
                "INVALID_ARGUMENT", "a case needs at least one assertion")
        if "output_schema" in case:
            schema_check(case["output_schema"])
    # An explicit name must be unique inside the dataset, so a comparison can point at a
    # single case rather than guessing by position.
    names = [c["name"] for c in cases if "name" in c]
    require(len(names) == len(set(names)), "INVALID_ARGUMENT", "duplicate case name")


def condition(expression, context, resolve):
    if expression is None:
        return True
    require(isinstance(expression, dict) and len(expression) == 1, "INVALID_ARGUMENT", "invalid DAG condition")
    operator, value = next(iter(expression.items()))
    if operator in ("eq", "ne"):
        require(isinstance(value, list) and len(value) == 2, "INVALID_ARGUMENT", "condition requires two operands")
        equal = resolve(value[0], context) == resolve(value[1], context)
        return equal if operator == "eq" else not equal
    if operator in ("all", "any"):
        require(isinstance(value, list) and len(value) <= 16, "INVALID_ARGUMENT", "invalid boolean condition")
        results = [condition(x, context, resolve) for x in value]
        return all(results) if operator == "all" else any(results)
    if operator == "not":
        return not condition(value, context, resolve)
    require(False, "INVALID_ARGUMENT", "unsupported condition operator")

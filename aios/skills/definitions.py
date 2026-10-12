"""Skill definition validator: the method layer only.

A Skill carries the operating rules, judgement criteria, procedure and supporting
resources for a class of task - it is prompt, not execution. A DAG is therefore rejected
here: orchestration belongs to Workflow, registered through ``workflow.register`` or
dropped into the external workflow root, and referenced from an Agent's ``workflows``
field. See ``contracts/00-glossary.md``.
"""
from ..infra.errors import require


def skill(definition):
    # Imported lazily: aios.assets.definitions pulls in the agent/rag/skills chain, and
    # this module is reachable from it (skill catalog -> asset validators).
    from ..assets.definitions import agent
    require(isinstance(definition, dict) and definition, "INVALID_ARGUMENT", "skill definition required")
    require("workflow" not in definition, "NOT_SUPPORTED",
            "a Skill is the method layer and cannot carry a DAG; register a Workflow "
            "(workflow.register, or a document in the workflow root) and reference it from "
            "the Agent's workflows field")
    agent(definition)
    return definition

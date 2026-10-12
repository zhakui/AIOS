"""Skills: the method layer, its catalogue and its Markdown compiler.

A Skill is prompt that teaches how to judge and handle. It carries no DAG - orchestration
moved to `agent.workflow` (contracts/00-glossary.md).
"""
from .definitions import skill
from .markdown import to_definition
from .registry import Skills

__all__ = ["skill", "to_definition", "Skills"]

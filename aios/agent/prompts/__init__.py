"""Prompt documents: the authoring format for system.md / workflow.md.

contracts/07 is the contract; `documents.py` is its implementation. Belongs to the agent
domain because a prompt document is an asset an agent is registered with, not a model
concern.
"""
from .documents import PromptDocuments, bounded, parse, render, sections
from .directives import BUDGET_DIRECTIVES, digest, render_directives, validate_directives

__all__ = ["PromptDocuments", "bounded", "parse", "render", "sections",
           "BUDGET_DIRECTIVES", "digest", "render_directives", "validate_directives"]

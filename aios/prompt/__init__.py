"""Prompt documents: the authoring format for system.md / workflow.md."""
from .documents import PromptDocuments, bounded, parse, render, sections

__all__ = ["PromptDocuments", "bounded", "parse", "render", "sections"]
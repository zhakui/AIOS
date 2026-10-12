"""Workflow orchestration: the expression language and the external document root.

There is one workflow form. The sequential step engine and `workflow.submit` were removed;
an exported capability is a DAG now, so it runs on the shared harness and inherits budgets,
checkpoints and provenance revalidation.
"""
from .expr import resolve
from .root import WorkflowRoot

__all__ = ["resolve", "WorkflowRoot"]

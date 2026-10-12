"""DAG workflows: the external document root and the expression language.

``root`` discovers ``*.json`` DAG documents from a configured directory; ``expr`` is the
tiny `$ref`/`$json`/`$concat` language a DAG uses to read earlier nodes' results.

There is one workflow form. The sequential `{"steps": [...]}` engine and its
`workflow.submit` entry point were removed: it had its own table, its own checkpoint and
its own expression evaluator, and participated in none of the run harness's guarantees.
"""
from .expr import resolve
from .root import WorkflowRoot

__all__ = ["WorkflowRoot", "resolve"]
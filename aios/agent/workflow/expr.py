"""The workflow expression language: `$ref`, `$json`, `$concat`.

A workflow definition is data, so the parts of it that come from earlier results are
data too. These three operators are the whole language, and they are deliberately tiny:
a workflow can read what a previous step produced and join strings, and nothing else.
There is no arithmetic, no conditional and no way to name an external function, because
every one of those would be a hole in "declarative DAG".

This module used to live inside `legacy_steps.py`, which meant the current DAG engine
imported a module named after the form it replaced. It has its own home now.
"""
import re

from ...infra.database.store import encode
from ...infra.errors import AiosError, require, text

# A reference may only address the run's input or a named step's result. The path is
# matched before it is walked so a reference cannot reach an arbitrary key.
REFERENCE = re.compile(r"(?:input|steps)(?:\.[a-zA-Z0-9_-]+)*")
MAX_DEPTH = 24

__all__ = ["resolve", "REFERENCE", "MAX_DEPTH"]


def resolve(value, context, depth=0):
    require(depth <= MAX_DEPTH, "INVALID_ARGUMENT", "workflow expression too deep")
    if isinstance(value, list):
        return [resolve(v, context, depth + 1) for v in value]
    if not isinstance(value, dict):
        return value
    if set(value) == {"$ref"}:
        path = text(value["$ref"], "$ref", 256)
        require(REFERENCE.fullmatch(path), "INVALID_ARGUMENT", "invalid reference")
        result = context
        try:
            for part in path.split("."):
                result = result[int(part)] if isinstance(result, list) else result[part]
        except (KeyError, IndexError, TypeError, ValueError) as error:
            raise AiosError("INVALID_ARGUMENT", "unresolved workflow reference: " + path) from error
        return result
    if set(value) == {"$json"}:
        return encode(resolve(value["$json"], context, depth + 1))
    if set(value) == {"$concat"}:
        parts = resolve(value["$concat"], context, depth + 1)
        require(isinstance(parts, list) and all(isinstance(p, str) for p in parts),
                "INVALID_ARGUMENT", "$concat requires strings")
        return "".join(parts)
    return {k: resolve(v, context, depth + 1) for k, v in value.items()}
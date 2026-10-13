"""Schema rules: the bounded JSON Schema dialect every public contract must satisfy.

A tool or asset declares its input shape as JSON Schema. Two properties matter and are
not expressible by delegating to `jsonschema` alone:

* **Document-local references only.** A `$ref` that leaves the document would let a
  definition pull in a schema the platform never validated, so it is refused at
  registration.
* **Bounded.** Depth and encoded size are capped, because a schema is stored, digested
  and re-walked on every call.
"""
import json

from ..infra.database.store import encode
from ..infra.errors import AiosError, require


def schema_check(schema):
    require(isinstance(schema, dict) and len(encode(schema).encode()) <= 32768,
            "INVALID_SCHEMA", "schema must be a bounded object")

    def walk(node, depth=0):
        require(depth <= 32, "INVALID_SCHEMA", "schema is too deep")
        if isinstance(node, dict):
            for key, value in node.items():
                if key in ("$ref", "$dynamicRef"):
                    require(isinstance(value, str) and value.startswith("#"),
                            "INVALID_SCHEMA", "only document-local schema references are supported")
                walk(value, depth + 1)
        elif isinstance(node, list):
            for value in node:
                walk(value, depth + 1)

    walk(schema)
    from jsonschema import Draft202012Validator, SchemaError
    try:
        Draft202012Validator.check_schema(schema)
    except SchemaError as error:
        raise AiosError("INVALID_SCHEMA", error.message[:1024]) from error


def schema_validate(value, schema):
    from jsonschema import Draft202012Validator
    from referencing import Registry
    try:
        error = next(Draft202012Validator(schema, registry=Registry()).iter_errors(value), None)
        require(error is None, "SCHEMA_MISMATCH", error.message[:1024] if error else "")
    except AiosError:
        raise
    except Exception as error:
        raise AiosError("SCHEMA_MISMATCH", "schema validation failed") from error

"""Implementation resolution for a Callable contract.

A contract declares either `implementation` or `binding` (the older name) and a client
registering a tool has to know which it used. This is a pure function over a declaration,
not a registry method - the registry's only reason to hold it was that it was the tool
layer's own logic, and `sdk/facades.py` used to reach for it by constructing a `Tools`
without its `__init__`. That was a protocol adapter reaching into the domain, and moving
the function out of the class is what lets both sides use it without the dependency.

The platform's `Tools` still resolves a declaration through here, so there is one
implementation of the rule.
"""
from ...infra.errors import require

# Kinds the rules below accept. `_implementation_of` is the only consumer; the registry's
# own `KINDS` was a separate constant with overlapping but different values and the two
# are now checked against each other by `tests/test_layering.py`.
LEGAL_KINDS = ("platform_tool", "platform_service", "mcp", "note")

# The field that carries the kind in each form, so a `binding` declaration is read with the
# same rules as an `implementation` one.
KIND_FIELD = {"implementation": "implementation", "binding": "binding"}


def implementation_of(definition):
    """The implementation a contract points at, accepting `binding` as its old name."""
    implementation = definition.get("implementation")
    if implementation is None and "binding" in definition:
        implementation = dict(definition["binding"])
        if "type" in implementation:
            implementation["kind"] = implementation.pop("type")
    implementation = implementation or {}
    require(isinstance(implementation, dict), "INVALID_ARGUMENT",
            "tool definition needs an implementation")
    require("kind" in implementation, "INVALID_ARGUMENT",
            "tool implementation needs a kind")
    kind = text_kind(implementation["kind"])
    require(kind in LEGAL_KINDS, "NOT_SUPPORTED",
            "unsupported tool implementation kind: " + implementation["kind"])
    if kind == "mcp":
        require(bool(implementation.get("server_id")) and bool(implementation.get("tool_name")),
                "INVALID_ARGUMENT", "mcp implementation needs server_id and tool_name")
    elif kind == "note":
        require(set(implementation) <= {"kind", "session"}, "UNSUPPORTED_FIELD",
                "note implementation accepts only kind and session")
    else:
        require(set(implementation) == {"kind", "method"}, "INVALID_ARGUMENT",
                "platform implementation needs exactly kind and method")
    return {"kind": kind, **{k: v for k, v in implementation.items() if k != "kind"}}


def text_kind(value):
    from ...infra.errors import text
    return text(value, "implementation.kind", 32)
"""Method-level input schemas generated from the catalog (DDS-052).

`system.contracts` lists which parameters a method takes; this module says *what type*
each one is, so an external client can validate a request before sending it. Types are
inferred from the parameter's name against a closed heuristic table - a name that matches
nothing gets `{}` (unknown), never a guess: a wrong type silently accepted is worse than a
client that validates nothing at all.
"""
from .catalog import METHOD_INDEX

# Heuristic table: parameter-name suffix/exact match -> JSON schema fragment.
# Closed: anything not matching stays {}. Adding a param whose name is ambiguous
# means adding a row here, consciously, not inferring from call-site usage.
RULES = (
    ("_ms", {"type": "integer", "minimum": 0}),
    ("_bytes", {"type": "integer", "minimum": 0}),
    ("_mb", {"type": "integer", "minimum": 0}),
    ("_percent", {"type": "integer", "minimum": 0, "maximum": 100}),
    ("_id", {"type": "string", "minLength": 1, "maxLength": 128}),
    ("_ids", {"type": "array", "items": {"type": "string"}, "minItems": 1}),
    ("_key", {"type": "string", "minLength": 1, "maxLength": 512}),
    ("_name", {"type": "string", "minLength": 1, "maxLength": 256}),
    ("_count", {"type": "integer", "minimum": 0}),
    ("_tokens", {"type": "integer", "minimum": 1}),
    ("_s", {"type": "integer", "minimum": 0}),
    ("cursor", {"type": "integer", "minimum": 0}),
    ("limit", {"type": "integer", "minimum": 1}),
    ("enabled", {"type": "boolean"}),
    ("force", {"type": "boolean"}),
    ("level", {"type": "string", "enum": ["idle", "background", "foreground", "interactive"]}),
    # `value` is method-dependent (storage objects, run signals, vehicle writes). Leaving
    # it unconstrained is honest; declaring it a string was not.
    ("data", {"type": "string"}),
    ("signal", {"type": "string", "minLength": 1, "maxLength": 128}),
    ("latitude", {"type": "number", "minimum": -90, "maximum": 90}),
    ("longitude", {"type": "number", "minimum": -180, "maximum": 180}),
    ("destination", {"type": "object"}),
    ("origin", {"type": "object"}),
    ("near", {"type": "object"}),
    ("waypoints", {"type": "array", "maxItems": 8, "items": {"type": "object"}}),
    ("address", {"type": "string", "minLength": 1, "maxLength": 512}),
    ("filter", {"type": "object"}),
    ("events", {"type": "array", "maxItems": 32, "items": {"type": "string"}}),
    ("max_samples", {"type": "integer", "minimum": 1, "maximum": 100}),
    ("format", {"type": "string", "minLength": 1, "maxLength": 16}),
    ("max_fps", {"type": "integer", "minimum": 1, "maximum": 30}),
    ("max_bitrate", {"type": "integer", "minimum": 100000, "maximum": 100000000}),
    ("channels", {"type": "integer", "minimum": 1, "maximum": 2}),
    ("sample_rate", {"type": "integer", "minimum": 8000, "maximum": 48000}),
    ("source", {"type": "object"}),
    ("volume", {"type": "number", "minimum": 0, "maximum": 1}),
    ("retain", {"type": "boolean"}),
    ("direction", {"type": "string", "enum": ["downlink", "uplink"]}),
    ("prompt", {"type": "string", "minLength": 1, "maxLength": 65536}),
    ("input", {"type": "string", "minLength": 1, "maxLength": 65536}),
    ("content", {"type": "string"}),
    ("query", {"type": "string", "minLength": 1, "maxLength": 4096}),
    ("question", {"type": "string", "minLength": 1, "maxLength": 4096}),
    ("text", {"type": "string", "minLength": 1, "maxLength": 65536}),
    ("state", {"type": "string", "minLength": 1, "maxLength": 64}),
    ("temperature", {"type": "number", "minimum": 16, "maximum": 30}),
    ("definition", {"type": "object"}),
    ("manifest", {"type": "object"}),
    ("request", {"type": "object"}),
    ("inputs", {"type": "object"}),
    ("grants", {"type": "array", "items": {"type": "string"}}),
    ("permissions", {"type": "array", "items": {"type": "string"}}),
    ("readers", {"type": "array", "items": {"type": "string"}}),
    ("args", {"type": "array", "items": {"type": "string"}}),
    ("config", {"type": "object"}),
    ("params", {"type": "object"}),
)


# Method-specific schemas. The name heuristic cannot know that `ai.generate`'s
# `temperature` is a sampling knob (0..2) rather than the cabin's 16..30, or that its
# `messages` is a list of objects. The override wins over `schema_for_param` for the
# named method only; everything else keeps the closed heuristic.
METHOD_SCHEMAS = {
    "ai.generate": {
        "messages": {"type": "array", "minItems": 1, "maxItems": 128,
                     "items": {"type": "object"}},
        "model": {"type": "string", "minLength": 1, "maxLength": 128},
        "model_profile": {"type": "string", "minLength": 1, "maxLength": 128},
        "max_tokens": {"type": "integer", "minimum": 1},
        "max_completion_tokens": {"type": "integer", "minimum": 1},
        "temperature": {"type": "number", "minimum": 0, "maximum": 2},
        "top_p": {"type": "number", "minimum": 0, "maximum": 1},
        "stop": {"oneOf": [{"type": "string"}, {"type": "array",
                                                "maxItems": 4,
                                                "items": {"type": "string"}}]},
        "seed": {"type": "integer"},
        "reasoning_effort": {"type": "string", "enum": ["low", "medium", "high"]},
        "response_format": {"type": "object"},
        "output_schema": {"type": "object"},
        "tools": {"type": "array", "maxItems": 64, "items": {"type": "object"}},
        "tool_choice": {},
        "parallel_tool_calls": {"type": "boolean"},
        "stream": {"type": "boolean"},
        "stream_options": {"type": "object"},
        "session_id": {"type": "string", "minLength": 1, "maxLength": 128},
        "media": {"type": "array", "minItems": 1, "maxItems": 8,
                  "items": {"type": "string"}},
        "idempotency_key": {"type": "string", "minLength": 1, "maxLength": 128},
        "timeout_ms": {"type": "integer", "minimum": 100, "maximum": 300000},
    },
}


def schema_for_param(name, method=None):
    override = METHOD_SCHEMAS.get(method or "", {})
    if name in override:
        return dict(override[name])
    for suffix, schema in RULES:
        if name == suffix or name.endswith(suffix):
            return dict(schema)
    return {}


def build_idl(methods=None):
    """{method_name: {type, properties, required}} for the whole catalog.

    Every catalogued method is covered - the IDL is generated, so a method that lands in
    the catalog without a schema entry is a catalog bug, not an IDL gap (the catalog test
    already enforces this; see test_catalog.py).
    """
    index = METHOD_INDEX if methods is None else methods
    result = {}
    for name, entry in sorted(index.items()):
        params = entry["params"]
        properties = {}
        for param in params:
            properties[param] = schema_for_param(param, name)
        # Method overrides may also describe accepted *optional* fields. They are
        # advertised as properties but never as required: the catalog tuple remains the
        # single source for "must be present".
        for param, schema in METHOD_SCHEMAS.get(name, {}).items():
            properties.setdefault(param, dict(schema))
        # 'idempotency_key' style params are the ones marked required by convention:
        # the catalog tuple is the required list (contracts/02: params are the required
        # argument names; optional ones are documented in the contract text).
        result[name] = {"type": "object", "properties": properties, "required": list(params)}
    return result

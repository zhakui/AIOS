"""Small, explicitly bounded JSON schema dialect for public tool contracts."""
from .errors import require

KEYWORDS = {"type", "properties", "required", "additionalProperties", "items", "enum",
            "minimum", "maximum", "minLength", "maxLength", "minItems", "maxItems", "description"}
TYPES = {"object", "array", "string", "integer", "number", "boolean", "null"}


def finite_number(value):
    return type(value) in (int, float) and -1e308 <= value <= 1e308


def check_schema(schema, depth=0):
    require(depth <= 8 and isinstance(schema, dict), "INVALID_SCHEMA", "schema too deep or not an object")
    require(set(schema) <= KEYWORDS, "INVALID_SCHEMA", "unsupported schema keyword")
    require(isinstance(schema.get("type"), str) and schema["type"] in TYPES,
            "INVALID_SCHEMA", "schema requires a supported type")
    if "enum" in schema:
        require(isinstance(schema["enum"], list) and 0 < len(schema["enum"]) <= 100,
                "INVALID_SCHEMA", "invalid enum")
    for name in ("minimum", "maximum", "minLength", "maxLength", "minItems", "maxItems"):
        if name in schema:
            require(finite_number(schema[name]), "INVALID_SCHEMA", f"invalid {name}")
    if schema["type"] == "object":
        props = schema.get("properties", {})
        required = schema.get("required", [])
        require(isinstance(props, dict) and len(props) <= 64 and isinstance(required, list) and
                all(isinstance(key, str) and key in props for key in required), "INVALID_SCHEMA", "invalid properties/required")
        require(type(schema.get("additionalProperties", False)) is bool, "INVALID_SCHEMA", "additionalProperties must be boolean")
        for child in props.values():
            check_schema(child, depth + 1)
    if schema["type"] == "array":
        check_schema(schema.get("items"), depth + 1)


def validate(value, schema, path="$"):
    kind = schema["type"]
    valid = {"object": isinstance(value, dict), "array": isinstance(value, list),
             "string": isinstance(value, str), "integer": type(value) is int,
             "number": finite_number(value),
             "boolean": type(value) is bool, "null": value is None}[kind]
    require(valid, "SCHEMA_MISMATCH", f"{path}: expected {kind}")
    if "enum" in schema:
        require(value in schema["enum"], "SCHEMA_MISMATCH", f"{path}: unexpected value")
    if kind == "object":
        props = schema.get("properties", {})
        require(set(schema.get("required", [])) <= set(value), "SCHEMA_MISMATCH", f"{path}: missing property")
        require(schema.get("additionalProperties", False) or set(value) <= set(props),
                "SCHEMA_MISMATCH", f"{path}: unexpected property")
        for key in set(value) & set(props):
            validate(value[key], props[key], path + "." + key)
    if kind == "array":
        for index, item in enumerate(value):
            validate(item, schema["items"], f"{path}[{index}]")
    for low, high, measured in (("minimum", "maximum", value),) if kind in ("integer", "number") else (
        (("minLength", "maxLength", len(value)),) if kind == "string" else
        (("minItems", "maxItems", len(value)),) if kind == "array" else ()):
        require(low not in schema or measured >= schema[low], "SCHEMA_MISMATCH", f"{path}: below {low}")
        require(high not in schema or measured <= schema[high], "SCHEMA_MISMATCH", f"{path}: exceeds {high}")

"""The OpenAI Chat Completions request shape, normalized for the model layer.

This module is the single parser for both entry points (`POST /v1/chat/completions`
and the `ai.generate` RPC). It validates the closed field set, turns OpenAI content
parts into the message list a backend receives, maps `response_format` onto the
platform's own `output_schema`, and shapes the two response objects.

It deliberately does not submit, poll, or touch the store: `AIRuntime.submit_chat`
owns admission and idempotency, and the protocol adapters own HTTP and SSE. Keeping
the parser free of those concerns is what lets the RPC and the wire endpoint share
one set of limits instead of drifting apart.
"""
import json
import re
import hashlib

from ..infra.errors import AiosError, require
from ..infra.schema import check_schema

# ---- closed request surface -------------------------------------------------
#
# Everything the platform honours. OpenAI fields outside this set are *refused*,
# never ignored: a caller that sends `presence_penalty` and gets a 200 would
# believe the penalty was applied.
CHAT_FIELDS = {
    "model", "model_profile", "messages",
    "max_tokens", "max_completion_tokens",
    "temperature", "top_p", "stop", "seed", "reasoning_effort",
    "response_format", "output_schema",
    "tools", "tool_choice", "parallel_tool_calls",
    "stream", "stream_options",
    "session_id", "media", "idempotency_key", "timeout_ms",
}

ROLES = ("system", "developer", "user", "assistant", "tool")
MESSAGE_FIELDS = {"role", "content", "tool_calls", "tool_call_id", "name"}
TOOL_NAME = re.compile(r"^[a-zA-Z0-9_-]{1,64}$")
MIME = re.compile(r"^image/[A-Za-z0-9.+-]+$")
BASE64 = re.compile(r"^[A-Za-z0-9+/]+={0,2}$")

MAX_MESSAGES = 128
MAX_PARTS = 64
MAX_TEXT_PART = 65536                  # bytes, per text part
MAX_TEXT_TOTAL = 262144                # bytes, across all text parts
MAX_IMAGES = 8
MAX_IMAGE_CHARS = 4 * 1024 * 1024      # a data URL string, not decoded bytes
MAX_IMAGE_TOTAL_CHARS = 8 * 1024 * 1024
MAX_TOOLS = 64
MAX_TOOL_SCHEMA = 16384                # bytes, per tool parameters object
MAX_TOOLS_TOTAL = 262144               # bytes, the whole `tools` array
MAX_TOOL_CALLS = 8                     # the same bound the backend already enforces
SAMPLING_FIELDS = ("temperature", "top_p", "stop", "seed")


def _error(code, field, message):
    return AiosError(code, message, {"param": field})


def _require(condition, code, field, message):
    require(condition, code, message, {"param": field})


def _object(value, field, allowed):
    _require(isinstance(value, dict), "INVALID_ARGUMENT", field, f"{field} must be an object")
    unknown = set(value) - set(allowed)
    if unknown:
        name = field + "." + sorted(unknown)[0]
        raise _error("UNSUPPORTED_FIELD", name, f"unsupported field: {name}")
    return value


def _string(value, field, maximum, minimum=1):
    _require(isinstance(value, str) and minimum <= len(value) <= maximum,
             "INVALID_ARGUMENT", field,
             f"{field} must be a string of length {minimum}..{maximum}")
    return value


def _boolean(value, field):
    _require(type(value) is bool, "INVALID_ARGUMENT", field, f"{field} must be boolean")
    return value


def _number(value, field, low, high):
    _require(type(value) in (int, float) and not isinstance(value, bool) and low <= value <= high,
             "INVALID_ARGUMENT", field, f"{field} must be a number in [{low}, {high}]")
    return float(value)


def _positive_int(value, field):
    _require(type(value) is int and 1 <= value, "INVALID_ARGUMENT", field,
             f"{field} must be a positive integer")
    return value


def _text_bytes(value, field):
    size = len(value.encode("utf-8"))
    _require(size <= MAX_TEXT_PART, "QUOTA_EXCEEDED", field,
             f"{field} exceeds {MAX_TEXT_PART} bytes")
    return size


def _data_url(value, field):
    """Accept only an inline `data:image/*;base64,...` URL.

    A remote `http(s)` URL would make the platform fetch an attacker-chosen address
    on behalf of the caller - SSRF with the model endpoint's network position. The
    contract therefore accepts inline bytes only; the client fetches, the platform
    validates size and type.
    """
    _require(isinstance(value, str) and bool(value), "INVALID_ARGUMENT", field,
             "image_url.url must be a nonempty string")
    _require(len(value) <= MAX_IMAGE_CHARS, "QUOTA_EXCEEDED", field,
             f"image data URL exceeds {MAX_IMAGE_CHARS} bytes")
    if not value.startswith("data:"):
        _require(False, "INVALID_ARGUMENT", field,
                 "image_url must be a data URL (data:image/...;base64,...); "
                 "remote URLs are not fetched")
    header, separator, payload = value[5:].partition(",")
    _require(bool(separator), "INVALID_ARGUMENT", field, "image data URL has no payload")
    pieces = header.split(";")
    _require(len(pieces) == 2 and pieces[1] == "base64", "INVALID_ARGUMENT", field,
             "image data URL must be data:image/<type>;base64,<payload>")
    _require(bool(MIME.match(pieces[0])), "INVALID_ARGUMENT", field,
             "image data URL must declare an image/* MIME type")
    _require(len(payload) % 4 == 0 and bool(BASE64.match(payload)), "INVALID_ARGUMENT", field,
             "image data URL payload is not valid base64")
    return value


def _tool_calls(value, field):
    _require(isinstance(value, list) and 1 <= len(value) <= MAX_TOOL_CALLS,
             "INVALID_ARGUMENT", field, f"{field} must list 1..{MAX_TOOL_CALLS} tool calls")
    result, seen = [], set()
    for index, call in enumerate(value):
        where = f"{field}[{index}]"
        _object(call, where, {"id", "type", "function"})
        _require(call.get("type") == "function", "INVALID_ARGUMENT", where + ".type",
                 "only function tool calls are supported")
        call_id = _string(call.get("id"), where + ".id", 128)
        _require(call_id not in seen, "INVALID_ARGUMENT", where + ".id",
                 "duplicate tool call id")
        seen.add(call_id)
        function = _object(call.get("function"), where + ".function", {"name", "arguments"})
        name = _string(function.get("name"), where + ".function.name", 64)
        _require(bool(TOOL_NAME.match(name)), "INVALID_ARGUMENT", where + ".function.name",
                 "tool function name must match ^[a-zA-Z0-9_-]{1,64}$")
        arguments = function.get("arguments")
        if isinstance(arguments, dict):
            arguments = json.dumps(arguments, ensure_ascii=False, separators=(",", ":"))
        _string(arguments, where + ".function.arguments", MAX_TEXT_PART, minimum=0)
        try:
            decoded = json.loads(arguments)
        except ValueError as error:
            raise _error("INVALID_ARGUMENT", where + ".function.arguments",
                         "tool call arguments must be a JSON object") from error
        _require(isinstance(decoded, dict), "INVALID_ARGUMENT", where + ".function.arguments",
                 "tool call arguments must be a JSON object")
        result.append({"id": call_id, "type": "function",
                       "function": {"name": name, "arguments": arguments}})
    return result


def _content_parts(content, where):
    _require(isinstance(content, list) and 1 <= len(content) <= MAX_PARTS,
             "INVALID_ARGUMENT", where, f"{where} must list 1..{MAX_PARTS} content parts")
    parts, text_bytes = [], 0
    for index, part in enumerate(content):
        pwhere = f"{where}[{index}]"
        _object(part, pwhere, {"type", "text", "image_url"})
        kind = part.get("type")
        if kind == "text":
            _object(part, pwhere, {"type", "text"})
            value = part.get("text")
            _require(isinstance(value, str), "INVALID_ARGUMENT", pwhere + ".text",
                     "text part must carry a string")
            text_bytes += _text_bytes(value, pwhere + ".text")
            parts.append({"type": "text", "text": value})
        elif kind == "image_url":
            _object(part, pwhere, {"type", "image_url"})
            image = _object(part.get("image_url"), pwhere + ".image_url", {"url", "detail"})
            url = _data_url(image.get("url"), pwhere + ".image_url.url")
            normalized = {"url": url}
            if "detail" in image:
                _require(image["detail"] in ("auto", "low", "high"), "INVALID_ARGUMENT",
                         pwhere + ".image_url.detail", "detail must be auto, low or high")
                normalized["detail"] = image["detail"]
            parts.append({"type": "image_url", "image_url": normalized})
        else:
            raise _error("INVALID_ARGUMENT", pwhere + ".type",
                         "content part type must be text or image_url")
    return parts, text_bytes


def parse_messages(value):
    """Validate and normalize a message array; also returns the image accounting."""
    _require(isinstance(value, list) and 1 <= len(value) <= MAX_MESSAGES,
             "INVALID_ARGUMENT", "messages",
             f"messages must list 1..{MAX_MESSAGES} messages")
    messages, text_total, images, image_total = [], 0, 0, 0
    for index, raw in enumerate(value):
        where = f"messages[{index}]"
        _object(raw, where, MESSAGE_FIELDS)
        role = raw.get("role")
        _require(role in ROLES, "INVALID_ARGUMENT", where + ".role",
                 "role must be one of: " + ", ".join(ROLES))
        message = {"role": role}
        calls = raw.get("tool_calls")
        if calls is not None:
            _require(role == "assistant", "INVALID_ARGUMENT", where + ".tool_calls",
                     "only an assistant message may carry tool_calls")
            message["tool_calls"] = _tool_calls(calls, where + ".tool_calls")
        content = raw.get("content")
        if content is None:
            _require(role == "assistant" and calls, "INVALID_ARGUMENT", where + ".content",
                     "content may be null only for an assistant tool-call turn")
        elif isinstance(content, str):
            text_total += _text_bytes(content, where + ".content")
            message["content"] = content
        elif isinstance(content, list):
            parts, size = _content_parts(content, where + ".content")
            text_total += size
            for part in parts:
                if part["type"] == "image_url":
                    images += 1
                    image_total += len(part["image_url"]["url"])
            message["content"] = parts
        else:
            _require(False, "INVALID_ARGUMENT", where + ".content",
                     "content must be a string, a content-part array, or null")
        if "name" in raw:
            message["name"] = _string(raw["name"], where + ".name", 64)
        if role == "tool":
            message["tool_call_id"] = _string(raw.get("tool_call_id"),
                                              where + ".tool_call_id", 128)
        else:
            _require("tool_call_id" not in raw, "INVALID_ARGUMENT", where + ".tool_call_id",
                     "tool_call_id is only valid on a tool message")
        messages.append(message)
    _require(text_total <= MAX_TEXT_TOTAL, "QUOTA_EXCEEDED", "messages",
             f"message text exceeds {MAX_TEXT_TOTAL} bytes")
    _require(images <= MAX_IMAGES, "QUOTA_EXCEEDED", "messages",
             f"at most {MAX_IMAGES} images are accepted")
    _require(image_total <= MAX_IMAGE_TOTAL_CHARS, "QUOTA_EXCEEDED", "messages",
             f"image data exceeds {MAX_IMAGE_TOTAL_CHARS} bytes")
    return messages, images


def parse_sampling(params):
    """Collect the sampling knobs that were actually provided.

    Only non-null values are returned, so an OpenAI client that sends its own
    defaults does not change the fingerprint of a request that had none.
    """
    sampling = {}
    if params.get("temperature") is not None:
        sampling["temperature"] = _number(params["temperature"], "temperature", 0, 2)
    if params.get("top_p") is not None:
        sampling["top_p"] = _number(params["top_p"], "top_p", 0, 1)
    if params.get("stop") is not None:
        stop = params["stop"]
        if isinstance(stop, str):
            sampling["stop"] = _string(stop, "stop", 256)
        else:
            _require(isinstance(stop, list) and 1 <= len(stop) <= 4,
                     "INVALID_ARGUMENT", "stop", "stop must be a string or 1..4 strings")
            sampling["stop"] = [_string(item, f"stop[{index}]", 256)
                                for index, item in enumerate(stop)]
    if params.get("seed") is not None:
        seed = params["seed"]
        _require(type(seed) is int and -(2 ** 63) <= seed < 2 ** 63,
                 "INVALID_ARGUMENT", "seed", "seed must be a 64-bit integer")
        sampling["seed"] = seed
    return sampling


def parse_tools(value):
    """Validate the request's tool definitions and return the function objects.

    The result is prompt material, not authority: nothing here registers a tool,
    grants a permission, or makes the platform execute anything during this call.
    """
    if value is None:
        return None
    _require(isinstance(value, list) and len(value) <= MAX_TOOLS,
             "INVALID_ARGUMENT", "tools", f"tools must list at most {MAX_TOOLS} definitions")
    if not value:
        return []
    tools, names, size_total = [], set(), 0
    for index, tool in enumerate(value):
        where = f"tools[{index}]"
        _object(tool, where, {"type", "function"})
        _require(tool.get("type") == "function", "INVALID_ARGUMENT", where + ".type",
                 "only function tools are supported")
        function = _object(tool.get("function"), where + ".function",
                           {"name", "description", "parameters", "strict"})
        name = _string(function.get("name"), where + ".function.name", 64)
        _require(bool(TOOL_NAME.match(name)), "INVALID_ARGUMENT", where + ".function.name",
                 "tool function name must match ^[a-zA-Z0-9_-]{1,64}$")
        _require(name not in names, "INVALID_ARGUMENT", where + ".function.name",
                 "duplicate tool function name")
        names.add(name)
        normalized = {"name": name}
        if "description" in function:
            normalized["description"] = _string(function["description"],
                                                where + ".function.description", 1024)
        if "parameters" in function:
            parameters = function["parameters"]
            _require(isinstance(parameters, dict), "INVALID_ARGUMENT",
                     where + ".function.parameters",
                     "tool parameters must be a JSON Schema object")
            try:
                encoded = json.dumps(parameters, ensure_ascii=False,
                                     separators=(",", ":")).encode()
            except (TypeError, ValueError) as error:
                raise _error("INVALID_ARGUMENT", where + ".function.parameters",
                             "tool parameters must be JSON") from error
            _require(len(encoded) <= MAX_TOOL_SCHEMA, "QUOTA_EXCEEDED",
                     where + ".function.parameters",
                     f"tool parameters exceed {MAX_TOOL_SCHEMA} bytes")
            size_total += len(encoded)
            normalized["parameters"] = parameters
        if "strict" in function:
            normalized["strict"] = _boolean(function["strict"], where + ".function.strict")
        tools.append(normalized)
    _require(size_total <= MAX_TOOLS_TOTAL, "QUOTA_EXCEEDED", "tools",
             f"tool definitions exceed {MAX_TOOLS_TOTAL} bytes")
    return tools


def parse_tool_choice(value, tools):
    _require(tools, "INVALID_ARGUMENT", "tool_choice",
             "tool_choice requires at least one tool definition")
    if isinstance(value, str):
        _require(value in ("none", "auto", "required"), "INVALID_ARGUMENT", "tool_choice",
                 "tool_choice must be none, auto, required, or a function object")
        return value
    _object(value, "tool_choice", {"type", "function"})
    _require(value.get("type") == "function", "INVALID_ARGUMENT", "tool_choice.type",
             "tool_choice must name a function")
    function = _object(value.get("function"), "tool_choice.function", {"name"})
    name = _string(function.get("name"), "tool_choice.function.name", 64)
    _require(name in {tool["name"] for tool in tools}, "INVALID_ARGUMENT",
             "tool_choice.function.name",
             "tool_choice names a function that is not in tools")
    return {"type": "function", "function": {"name": name}}


def parse_response_format(value):
    """Map an OpenAI `response_format` onto the platform's `output_schema`.

    `json_schema` is forwarded to the provider *and* enforced locally with the
    platform's restricted schema dialect. A provider that ignores the field must
    not be able to turn a declared output contract into an unvalidated answer.
    """
    _object(value, "response_format", {"type", "json_schema"})
    kind = value.get("type")
    _require(kind in ("text", "json_object", "json_schema"), "INVALID_ARGUMENT",
             "response_format.type",
             "response_format.type must be text, json_object or json_schema")
    if kind == "text":
        _require(set(value) == {"type"}, "UNSUPPORTED_FIELD", "response_format",
                 "response_format of type text carries only 'type'")
        return value, None
    if kind == "json_object":
        _require(set(value) == {"type"}, "UNSUPPORTED_FIELD", "response_format",
                 "response_format of type json_object carries only 'type'")
        return value, {"type": "object"}
    description = _object(value.get("json_schema"), "response_format.json_schema",
                          {"name", "description", "schema", "strict"})
    _string(description.get("name"), "response_format.json_schema.name", 64)
    if "description" in description:
        _string(description["description"], "response_format.json_schema.description", 1024)
    if "strict" in description:
        _boolean(description["strict"], "response_format.json_schema.strict")
    schema = description.get("schema")
    _require(isinstance(schema, dict), "INVALID_ARGUMENT",
             "response_format.json_schema.schema", "schema must be an object")
    check_schema(schema)
    return value, schema


def _prompt(messages):
    """The text used for session history and traces.

    It is *not* the request payload from here on; the backend always receives the
    normalized message list. Flattening only exists because a session stores a
    string turn.
    """
    for message in reversed(messages):
        if message["role"] != "user":
            continue
        content = message.get("content")
        if isinstance(content, str):
            return content
        return "\n".join(part["text"] for part in content if part["type"] == "text")
    return ""


def _resolve_profile(runtime, app, requested):
    if requested is None:
        return runtime.resolve_profile(app, "generation", None)
    try:
        return runtime.resolve_profile(app, "generation", requested)
    except AiosError as error:
        # A client names the provider's model, not the installation's profile name
        # (`gpt-4o-mini`, not `generation-fast`). Fall back to the backend's declared
        # model, but only inside the installation allowlist and only for generation.
        if error.code != "NOT_FOUND":
            raise
    declared = app["manifest"]["resources"].get("ai", {}).get("model_profiles")
    candidates = dict(runtime.backends)
    if runtime.backend is not None:
        candidates.setdefault("default", runtime.backend)
    for name, backend in candidates.items():
        if getattr(backend, "model", None) != requested:
            continue
        if declared is not None and name not in declared:
            continue
        try:
            if runtime.profiles.profile_category(name) != "generation":
                continue
        except AiosError:
            continue
        return name
    raise _error("NOT_FOUND", "model", f"model not found: {requested}")


def _capabilities(runtime, profile):
    # Not `runtime.profile_capabilities`: that helper swallows select_backend errors,
    # including MODEL_NOT_RESIDENT, and would turn a residency refusal into a
    # capability refusal. The backend is selected once, here, and the error surfaces.
    return runtime.profiles.capabilities(runtime.select_backend(profile))


def _require_capability(runtime, profile, capability, field, setting):
    _require(capability in _capabilities(runtime, profile), "NOT_SUPPORTED", field,
             "model profile %r does not declare the '%s' capability, so %s cannot be "
             "honoured; add capabilities:[\"%s\"] to the profile or drop the setting"
             % (profile, capability, setting, capability))


def parse_chat(runtime, app, params):
    """Validate one Chat Completions request against the installation and profiles."""
    _require(isinstance(params, dict), "INVALID_ARGUMENT", "params",
             "request params must be an object")
    unknown = set(params) - CHAT_FIELDS
    if unknown:
        field = sorted(unknown)[0]
        raise _error("UNSUPPORTED_FIELD", field, f"unsupported parameter: {field}")

    if params.get("model") is not None:
        _string(params["model"], "model", 128)
    if params.get("model_profile") is not None:
        _string(params["model_profile"], "model_profile", 128)
    _require(not (params.get("model") and params.get("model_profile")),
             "INVALID_ARGUMENT", "model",
             "send either model or model_profile, not both")
    requested = params.get("model") or params.get("model_profile")
    profile = _resolve_profile(runtime, app, requested)

    if params.get("messages") is None:
        raise _error("INVALID_ARGUMENT", "messages", "messages is required")
    messages, images = parse_messages(params["messages"])

    max_tokens = None
    if params.get("max_tokens") is not None:
        max_tokens = _positive_int(params["max_tokens"], "max_tokens")
    if params.get("max_completion_tokens") is not None:
        _require(max_tokens is None, "INVALID_ARGUMENT", "max_completion_tokens",
                 "send either max_tokens or max_completion_tokens, not both")
        max_tokens = _positive_int(params["max_completion_tokens"], "max_completion_tokens")

    sampling = parse_sampling(params)
    if sampling:
        _require_capability(runtime, profile, "sampling", next(iter(sampling)),
                            "/".join(sorted(sampling)) + " sampling")
    if params.get("reasoning_effort") is not None:
        effort = _string(params["reasoning_effort"], "reasoning_effort", 16)
        _require(effort in ("low", "medium", "high"), "INVALID_ARGUMENT",
                 "reasoning_effort", "reasoning_effort must be low, medium or high")
    else:
        effort = None

    response_format, output_schema = (None, None)
    if params.get("response_format") is not None:
        response_format, output_schema = parse_response_format(params["response_format"])
    if params.get("output_schema") is not None:
        _require(response_format is None, "INVALID_ARGUMENT", "output_schema",
                 "send either response_format or output_schema, not both")
        output_schema = params["output_schema"]
        _require(isinstance(output_schema, dict), "INVALID_ARGUMENT", "output_schema",
                 "output_schema must be an object")
        check_schema(output_schema)
    if response_format is not None or output_schema is not None:
        # Even `response_format: text` is a field the backend must accept; a profile
        # that does not declare the capability would otherwise be handed one and
        # possibly reject the whole request.
        _require_capability(runtime, profile, "structured_output", "response_format",
                            "structured output")

    tools = parse_tools(params.get("tools"))
    tool_choice = None
    if params.get("tool_choice") is not None:
        tool_choice = parse_tool_choice(params["tool_choice"], tools or [])
    parallel = None
    if params.get("parallel_tool_calls") is not None:
        _require(tools, "INVALID_ARGUMENT", "parallel_tool_calls",
                 "parallel_tool_calls requires at least one tool definition")
        parallel = _boolean(params["parallel_tool_calls"], "parallel_tool_calls")
    if tools:
        _require_capability(runtime, profile, "tool_calling", "tools", "tool calling")
    if images:
        _require("media.read" in app["grants"], "PERMISSION_DENIED", "messages",
                 "media.read grant required for image input")
        _require_capability(runtime, profile, "vision", "messages", "image content")

    stream = params.get("stream", False)
    _boolean(stream, "stream")
    stream_options = None
    if params.get("stream_options") is not None:
        stream_options = _object(params["stream_options"], "stream_options",
                                 {"include_usage"})
        _require(stream, "INVALID_ARGUMENT", "stream_options",
                 "stream_options requires stream=true")
        if "include_usage" in stream_options:
            _boolean(stream_options["include_usage"], "stream_options.include_usage")

    session_id = None
    if params.get("session_id") is not None:
        session_id = _string(params["session_id"], "session_id", 128)
        _require(not tools and not parallel and tool_choice is None,
                 "INVALID_ARGUMENT", "session_id",
                 "session_id and tools are mutually exclusive")
        _require(len(messages) == 1 and messages[0]["role"] == "user",
                 "INVALID_ARGUMENT", "messages",
                 "with session_id, messages must contain exactly one user message")
        _require(bool(_prompt(messages)), "INVALID_ARGUMENT", "messages",
                 "with session_id, the user message must contain text")

    media = None
    if params.get("media") is not None:
        _require(not images, "INVALID_ARGUMENT", "media",
                 "send images either as media references or as image_url parts, not both")
        media = params["media"]
        _require(isinstance(media, list) and 1 <= len(media) <= 8,
                 "INVALID_ARGUMENT", "media", "media must list 1..8 media_id references")
        for index, media_id in enumerate(media):
            _string(media_id, f"media[{index}]", 128)

    idempotency_key = None
    if params.get("idempotency_key") is not None:
        idempotency_key = _string(params["idempotency_key"], "idempotency_key", 128)
    timeout_ms = 30000
    if params.get("timeout_ms") is not None:
        timeout_ms = params["timeout_ms"]
        _require(type(timeout_ms) is int and 100 <= timeout_ms <= 300000,
                 "INVALID_ARGUMENT", "timeout_ms",
                 "timeout_ms must be an integer in [100, 300000]")

    return {
        "model_profile": profile,
        "requested_model": requested,
        "messages": messages,
        "prompt": _prompt(messages),
        "max_tokens": max_tokens,
        "sampling": sampling,
        "reasoning_effort": effort,
        "response_format": response_format,
        "output_schema": output_schema,
        "tools": tools,
        "tool_choice": tool_choice,
        "parallel_tool_calls": parallel,
        "stream": stream,
        "stream_options": stream_options,
        "session_id": session_id,
        "media": media,
        "idempotency_key": idempotency_key,
        "timeout_ms": timeout_ms,
    }


def has_image_parts(messages):
    return any(isinstance(message.get("content"), list) and
               any(part.get("type") == "image_url" for part in message["content"])
               for message in messages or [])


def fingerprint_messages(messages):
    """Message material for the idempotency fingerprint, without image bytes.

    Image bytes are already represented by media digests on the `media` path; for
    inline data URLs the fingerprint carries a digest instead of the payload, so
    two different images still conflict on a reused key without storing megabytes
    of base64 in the tasks table.
    """
    material = []
    for message in messages:
        copy = {key: value for key, value in message.items()
                if key in ("role", "content", "tool_calls", "tool_call_id", "name")}
        content = copy.get("content")
        if isinstance(content, list):
            parts = []
            for part in content:
                if part.get("type") == "image_url":
                    url = (part.get("image_url") or {}).get("url", "")
                    parts.append({"type": "image_url",
                                  "digest": hashlib.sha256(url.encode()).hexdigest()})
                else:
                    parts.append(part)
            copy["content"] = parts
        material.append(copy)
    return material


def usage_object(value):
    """The OpenAI usage object, or None when the provider did not report one.

    `usage` has three required members in the OpenAI schema. A provider that reports
    only `completion_tokens` (the fixture does) is not upgraded with an invented
    prompt count: the object is omitted instead. That keeps "the provider told us"
    distinct from "we guessed", and keeps the payload valid for strict clients.
    """
    if not isinstance(value, dict):
        return None
    if not {"prompt_tokens", "completion_tokens"} <= set(value):
        return None
    prompt = value["prompt_tokens"]
    completion = value["completion_tokens"]
    total = value.get("total_tokens")
    if total is None:
        total = prompt + completion
    return {"prompt_tokens": prompt, "completion_tokens": completion,
            "total_tokens": total}


def _model_name(result, requested):
    return (result.get("model") if isinstance(result, dict) else None) or requested or "default"


def completion(task, requested_model=None):
    """Shape a terminal task into an OpenAI `chat.completion` object."""
    result = task.get("result") or {}
    calls = result.get("tool_calls") or []
    message = {"role": "assistant",
               "content": None if calls else (result.get("text") or "")}
    if calls:
        message["tool_calls"] = [
            {"id": call["id"], "type": "function",
             "function": {"name": call["name"],
                          "arguments": json.dumps(call["arguments"], ensure_ascii=False,
                                                  separators=(",", ":"))}}
            for call in calls]
    payload = {
        "id": "chatcmpl-" + task["id"],
        "object": "chat.completion",
        "created": int(task.get("updated") or task.get("created") or 0),
        "model": _model_name(result, requested_model),
        "choices": [{"index": 0, "message": message,
                     "finish_reason": "tool_calls" if calls else
                                      (result.get("finish_reason") or "stop"),
                     "logprobs": None}],
        "aios_task_id": task["id"],
        # AIOS extension: the platform never simulates silently. Only the fixture path
        # reports true here, so a client can tell a simulated answer apart without a
        # second system.info call.
        "aios_simulated": bool(result.get("simulated")),
    }
    usage = usage_object(result.get("usage"))
    if usage is not None:
        payload["usage"] = usage
    return payload


def chunk(task_id, model, created, *, role=None, text=None, finish_reason=None,
          usage=None, simulated=None):
    """One `chat.completion.chunk` frame.

    A usage-only frame carries no choice, matching the provider protocol: clients
    that requested `stream_options.include_usage` read token counts off a frame
    with an empty `choices` array.
    """
    delta = {}
    if role is not None:
        delta["role"] = role
    if text is not None:
        delta["content"] = text
    choices = []
    if delta or finish_reason is not None:
        choices.append({"index": 0, "delta": delta,
                        "finish_reason": finish_reason, "logprobs": None})
    payload = {
        "id": "chatcmpl-" + task_id,
        "object": "chat.completion.chunk",
        "created": int(created or 0),
        "model": model or "default",
        "choices": choices,
    }
    if usage is not None:
        payload["usage"] = usage
    if simulated is not None:
        payload["aios_simulated"] = bool(simulated)
    return payload

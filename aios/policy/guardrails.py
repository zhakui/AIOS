"""Guardrails: declarative, pure-function checks run before and after an agent.

They may only *block*; they never grant. That is the whole point of keeping them separate
from permissions - a guardrail that could widen authority would make the agent loop an
authority source and break M8 (identity from credentials).

The catalogue is closed. An unknown id is rejected at registration rather than ignored, so
a typo can never quietly disable a safety check (contracts/09-governance.md).
"""
import json

from ..infra.errors import AiosError, require, text

# A result that mentions any of these looks like a credential escaped upstream.
_CREDENTIAL_WORDS = ("password", "api_key", "secret", "token", "credential", "private_key")

MAX_INPUT_CHARS = 4000
MAX_OUTPUT_CHARS = 65536

GUARDRAILS = {
    "require_non_empty_input": lambda value: bool(str(value).strip()),
    "bound_input_size": lambda value: len(str(value)) <= MAX_INPUT_CHARS,
    "reject_credential_echo": lambda value: not _mentions_credentials(value),
    "bound_output_size": lambda value: len(json.dumps(value, ensure_ascii=False, default=str)) <= MAX_OUTPUT_CHARS,
}

STAGES = ("input", "output", "both")


def _mentions_credentials(value):
    """True when a stringified result looks like it leaked a credential."""
    if not isinstance(value, str):
        value = json.dumps(value, ensure_ascii=False, default=str)
    lowered = value.lower()
    return any(word in lowered for word in _CREDENTIAL_WORDS)


def validate_guardrails(guardrails):
    """Validate a declarative guardrail list; return it normalised."""
    if guardrails is None:
        return []
    require(isinstance(guardrails, list) and len(guardrails) <= 16, "INVALID_ARGUMENT",
            "guardrails must be a list of at most 16 entries")
    seen = []
    for item in guardrails:
        require(isinstance(item, dict) and set(item) <= {"id", "stage"}, "INVALID_ARGUMENT",
                "each guardrail needs exactly id and stage")
        identifier = text(item.get("id"), "guardrail.id", 64)
        require(identifier in GUARDRAILS, "INVALID_ARGUMENT", "unknown guardrail: " + identifier)
        require(identifier not in seen, "INVALID_ARGUMENT", "duplicate guardrail: " + identifier)
        seen.append(identifier)
        require(item.get("stage") in STAGES, "INVALID_ARGUMENT",
                "guardrail stage must be input, output or both")
    return list(guardrails)


def apply_guardrails(guardrails, stage, value):
    """Run the guardrails for ``stage``; raise ``GUARDRAIL_BLOCKED`` on the first failure."""
    for item in guardrails or []:
        if item.get("stage") not in (stage, "both"):
            continue
        if not GUARDRAILS[item["id"]](value):
            raise AiosError("GUARDRAIL_BLOCKED",
                            "guardrail %s blocked the %s stage" % (item["id"], stage))
    return value
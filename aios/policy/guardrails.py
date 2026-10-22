"""Guardrails: declarative, pure-function checks run before and after an agent.

They may only *block*; they never grant. That is the whole point of keeping them separate
from permissions - a guardrail that could widen authority would make the agent loop an
authority source and break M8 (identity from credentials).

The catalogue is closed. An unknown id is rejected at registration rather than ignored, so
a typo can never quietly disable a safety check (contracts/09-governance.md).
"""
import json
import re

from ..infra.errors import AiosError, require, text

# A result that mentions any of these looks like a credential escaped upstream.
_CREDENTIAL_WORDS = ("password", "api_key", "secret", "token", "credential", "private_key")

# The same words, matched as *names* rather than as bare substrings.
#
# The check was `word in lowered` - a plain substring test - so it matched inside
# longer words that are not credentials at all: "tokenizer" and "tokenized" (a
# vocabulary), "secretary" (a person). A guardrail that blocks ordinary English is a
# guardrail an operator learns to switch off, and one that is switched off protects
# nothing.
#
# The rule is about what follows the term:
#
# * a **singular** term must not be continued by a letter - so "tokenizer" and
#   "secretarial" are not matches. An underscore or a digit may follow, so
#   "private_key_id" and "user_password" still are.
# * a **plural** term must be the whole name - so "passwords" and "credentials" are
#   matches, and "tokens_used" (a count) is not.
#
# A prefix is not restricted, because a compound that ends in the term is a
# plausible way for a credential to be named - "authtoken", "db_secret" - and
# missing a leak is worse than flagging a name.
#
# `contracts/09-governance.md` documents this rule, so the two agree.
_CREDENTIAL_PATTERN = re.compile(
    # A singular term, not continued by a letter. A prefix is allowed, so a
    # credential under a compound name is still caught.
    r"(?:api_key|private_key|password|secret|credential|token)(?![A-Za-z])"
    # Or a plural, which has to be the *whole* name.
    #
    # The asymmetry with the singular is deliberate. "max_tokens" is a count of
    # tokens and "db_secrets" is a list of secrets, and the two are
    # indistinguishable from the words alone - so one of them has to be missed.
    # The count is missed: it is a field name the platform itself uses, and a
    # guardrail that blocks the platform's own vocabulary is one that gets
    # switched off. The list of secrets is caught in its singular form,
    # "db_secret", which is the spelling a credential travels under far more
    # often.
    r"|(?<![A-Za-z0-9_])(?:api_keys|private_keys|passwords|secrets|credentials|tokens)"
    r"(?![A-Za-z0-9_])",
    re.IGNORECASE,
)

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
    return _CREDENTIAL_PATTERN.search(value) is not None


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
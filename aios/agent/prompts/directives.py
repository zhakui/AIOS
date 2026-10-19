"""Optional output-budget directives.

These exist because a reasoning model spends a large part of its budget thinking, and part
of that thinking is wasted on narration - restating the question, announcing that it will
now consider three things, and closing with a paragraph about what it just did.

**These directives cannot bound anything.** A prompt is not a limit. It changes the odds,
not the ceiling. The ceiling is `max_tokens`, and the recovery is the truncation path; this
module only makes the odds better. Any document describing this feature as "guarantees no
truncation" is wrong.

Opt-in by asset, not forced by the platform (ADR-007): an application that genuinely needs
to emit a long report - an itinerary, an export - is not wrong, and a rule it cannot turn
off would be one it has to violate.

Rendered in a fixed order so the same declarations always produce the same text, and so a
digest identifies the instruction set that was in force for a given call.
"""
import hashlib

from ...infra.errors import require, text

# name -> directive text. Order here is the render order; it is fixed rather than
# declaration order so that reordering the list in an asset does not change the prompt.
BUDGET_DIRECTIVES = {
    "conclusion_first": (
        "Lead with the conclusion, then the evidence that supports it. Do not build up to "
        "the answer."),
    "no_restate": (
        "Do not restate the question, and do not restate material already given to you "
        "(earlier turns, retrieved sources, tool output)."),
    "no_thinking_meta": (
        "Do not narrate your own reasoning. No 'let me think', no 'first I'll consider', no "
        "closing summary of what you just did. Produce the answer itself."),
}

# Rendered in this order regardless of how the asset listed them.
DIRECTIVE_ORDER = ("conclusion_first", "no_restate", "no_thinking_meta")

MAX_DECLARED = len(BUDGET_DIRECTIVES)


def validate_directives(names):
    """Check a declared directive list, returning it as a canonical ordered tuple."""
    if names is None:
        return ()
    require(isinstance(names, list), "INVALID_ARGUMENT", "budget_directives must be a list")
    require(len(names) <= MAX_DECLARED, "INVALID_ARGUMENT",
            "budget_directives lists more directives than exist")
    chosen = set()
    for name in names:
        text(name, "budget directive", 64)
        require(name in BUDGET_DIRECTIVES, "INVALID_ARGUMENT",
                "unknown budget directive %r; available: %s"
                % (name, ", ".join(DIRECTIVE_ORDER)))
        chosen.add(name)
    return tuple(name for name in DIRECTIVE_ORDER if name in chosen)


def render_directives(names):
    """The directive block for a validated declaration, or "" when none was declared."""
    if not names:
        return ""
    body = " ".join(BUDGET_DIRECTIVES[name] for name in names)
    return "Output discipline:\n" + body + "\n\n"


def digest(names):
    """Identify the instruction set in force, so a length change can be attributed.

    Without this, "the answers got shorter" cannot be separated into "the prompt changed"
    and "the model changed" - the evaluation record carries `agent_digest`, which covers
    the author's document, but not the platform block computed at call time.
    """
    return hashlib.sha256("\x1f".join(names).encode()).hexdigest() if names else ""


__all__ = ["BUDGET_DIRECTIVES", "DIRECTIVE_ORDER", "MAX_DECLARED",
           "validate_directives", "render_directives", "digest"]
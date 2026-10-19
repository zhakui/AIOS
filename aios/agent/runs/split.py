"""Turning one truncated answer into a list of subtasks.

The premise of this module is a fact about language models that is worth stating plainly,
because everything else here follows from it: **how long an answer will be cannot be
predicted before it is written.** The same prompt produces 500 characters or 20,000
depending on how much the model has to work out. So nothing in here estimates a length,
and nothing in here is allowed to - a plan computed from a guess is a plan that will be
wrong in whichever direction was more expensive.

What can be known is what already happened: `finish_reason == "length"` says the budget ran
out. That is evidence, not a prediction, and it is the only thing that triggers a split
(ADR-008). The cost is honest and unavoidable - the first call was made, it was paid for,
and only its unread tail is thrown away. That number is recorded rather than absorbed.

Three strategies, all deterministic functions of their inputs:

* ``outline``   - one short model call proposes section titles, then each is written up.
* ``sections``  - split the input on its markdown headings.
* ``fixed``     - split the input into equal character runs.

None of them is clever. ``sections`` and ``fixed`` do not understand the argument and will
happily cut one in half, which is a real cost and a deliberate trade: knowing where to cut
is not the same problem as knowing how to cut.
"""
import re

from ...infra.errors import AiosError, integer, require, text
from ...infra.states import TERMINAL

STRATEGIES = ("outline", "sections", "fixed")

# Bounds on the declaration itself. A plan wider than this is not a plan, it is a fan-out
# with no ceiling, and the run budget would refuse it only after the work had started.
MIN_ITEMS = 2
MAX_ITEMS = 8
MAX_LEVELS = 2

DEFAULT_ITEMS = 4

# Heading levels that make a usable section boundary. Deeper than this is usually a
# sub-clause inside a paragraph, and cutting there produces fragments.
HEADING = re.compile(r"^(#{1,3})[ \t]+(\S.*)$", re.M)

# Read from a model response that is supposed to be a list of titles, one per line.
TITLE_LINE = re.compile(r"^\s*(?:\d+[.)]\s*)?(\S.*?)\s*$")


def validate(policy, field="split"):
    """Check a declared split policy, returning it in canonical form.

    Returns None when splitting is not enabled. Absent and disabled are the same thing to
    every caller, so they are normalised to one value here rather than tested twice.
    """
    if policy is None:
        return None
    require(isinstance(policy, dict), "INVALID_ARGUMENT", field + " must be an object")
    allowed = {"enabled", "max_items", "strategy", "max_levels", "merge"}
    require(set(policy) <= allowed, "INVALID_ARGUMENT", "unknown " + field + " field")
    if not policy.get("enabled"):
        return None
    strategy = policy.get("strategy", "outline")
    require(strategy in STRATEGIES, "INVALID_ARGUMENT",
            "split strategy must be one of: " + ", ".join(STRATEGIES))
    merge = policy.get("merge", "concat")
    require(merge in ("concat", "model"), "INVALID_ARGUMENT",
            "split merge must be 'concat' or 'model'")
    return {
        "max_items": integer(policy.get("max_items", DEFAULT_ITEMS), "split.max_items",
                             MIN_ITEMS, MAX_ITEMS),
        "strategy": strategy,
        "max_levels": integer(policy.get("max_levels", 1), "split.max_levels", 0, MAX_LEVELS),
        "merge": merge,
    }


def plan(policy, source, outline=None, evidence=None):
    """Expand a truncation into subtasks. Pure: same inputs, same plan, every time.

    ``source`` is the text being answered - the node's prompt. ``outline`` is the list of
    section titles a model proposed for it, or None; only the ``outline`` strategy reads it.
    ``evidence`` is what the truncated call reported (output characters, reasoning tokens).
    It is recorded for context and deliberately does not influence how many pieces there
    are, because the only honest estimate available is "it did not fit".

    Returns None when there is nothing worth splitting: no policy, or a source too short to
    cut. None rather than a one-item list keeps the caller's "did we split?" a plain
    truthiness test.
    """
    require(policy is not None, "INVALID_STATE", "plan called without a split policy")
    strategy = policy["strategy"]
    limit = policy["max_items"]
    evidence = evidence or {}

    if strategy == "outline":
        titles = [t for t in (outline or [])[:limit] if str(t).strip()]
        if len(titles) >= MIN_ITEMS:
            return _package("outline", titles, evidence, policy)
        # The outline did not come back usable. A structural split is still a recovery;
        # failing the run instead would discard an answer that was one cheap call away.
        strategy = "sections"

    if strategy == "sections":
        items = _sections(source, limit)
        if items:
            return _package("sections", items, evidence, policy)

    items = _fixed(source, limit)
    if len(items) < MIN_ITEMS:
        # Nothing to cut. One segment would be the same call this is recovering from.
        return None
    return _package("fixed", items, evidence, policy)


def _package(strategy, titles, evidence, policy):
    return {"strategy": strategy, "items": [str(t) for t in titles],
            "evidence": {"output_chars": evidence.get("output_chars"),
                         "reasoning_tokens": evidence.get("reasoning_tokens"),
                         "finish_reason": evidence.get("finish_reason")},
            "merge": policy.get("merge", "concat")}


def _sections(source, limit):
    """Cut on markdown headings, falling back to character runs when there are none."""
    body = text(source, "split source", 131072)
    marks = list(HEADING.finditer(body))
    if len(marks) < MIN_ITEMS:
        return []
    cuts = [m.start() for m in marks[:limit + 1]]
    if len(cuts) < MIN_ITEMS:
        return []
    out = []
    for index in range(len(cuts) - 1):
        chunk = body[cuts[index]:cuts[index + 1]].strip()
        if chunk:
            out.append(chunk)
    if cuts[-1] < len(body):
        tail = body[cuts[-1]:].strip()
        if tail:
            out.append(tail)
    return out[:limit]


def _fixed(body, limit):
    """Equal character runs. Dumber than splitting on meaning, and honest about it."""
    text_body = text(body, "split source", 131072)
    size = max(1, -(-len(text_body) // limit))
    return [text_body[at:at + size].strip() for at in range(0, len(text_body), size)][:limit]


def titles_from_model(text_body):
    """Parse a model answer into section titles.

    Separate from `plan` because it is the one piece that depends on what a model wrote,
    and it is therefore the piece most likely to need changing when models disagree about
    formatting. Bullet characters are stripped so "## Findings" and "Findings" are the same
    title downstream.
    """
    out = []
    for line in (text_body or "").splitlines():
        line = line.strip()
        if not line:
            continue
        match = TITLE_LINE.match(line)
        if not match:
            continue
        title = match.group(1).strip().lstrip("#").lstrip("-*0123456789.)").strip()
        if title and title not in out:
            out.append(title)
    return out


def prompt_for(item, index, total, source):
    """The instruction one subtask is given.

    Carries the whole source, not just the piece: a section cut out of an argument cannot
    be written up without knowing what the argument was, and re-fetching it would cost the
    call this is trying to avoid.
    """
    return ("You are writing section %d of %d of a longer answer. Write only this section, "
            "at a normal length, and do not restate the other sections.\n\n"
            "This section: %s\n\nFull material:\n%s" % (index, total, item, source))


__all__ = ["STRATEGIES", "TERMINAL", "MIN_ITEMS", "MAX_ITEMS", "MAX_LEVELS", "DEFAULT_ITEMS",
           "validate", "plan", "titles_from_model", "prompt_for"]

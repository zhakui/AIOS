"""Decide whether a model response was cut off, and if so why.

A reasoning model spends its `max_tokens` budget on thinking as well as on the answer, so a
request that asks for 80k of prose can be cut in half - or produce no prose at all. The
platform could only tell the difference by noticing that the answer was *empty*, which means
a response that was cut off with plenty of text in it looked exactly like a finished one.

`finish_reason` is the authoritative signal and this module refuses to let anything override
it: a supplier that reports the budget ran out is believed whether or not there is content,
and a supplier that reports a clean stop is believed without a second opinion from a
heuristic. The structural checks exist only for suppliers that send no signal at all, and
even then they look at the tail rather than the whole answer - parsing 100 KiB of prose on
every call to notice an unclosed bracket is a cost, and guessing that a sentence "looks
unfinished" is a worse one.
"""
from .errors import AiosError, require

__all__ = ["classify", "TAIL_WINDOW"]

# How much of the tail the structural check looks at. A response cut off mid-structure has
# its dangling delimiter within the last few hundred tokens; anything further back was
# already unclosed before the cut, and is not this call's problem.
TAIL_WINDOW = 4096

# Close enough that a caller can act on it: where the content stops, so a caller can tell
# whether it has anything usable.
_REASONS = ("length", "incomplete_structure")


def classify(text, finish_reason, max_tokens=None, completion_tokens=None):
    """Return ``{truncated, reason, break_at}`` for one model result.

    `text` may be empty: a reasoning model that spends the whole budget on thinking returns
    none at all, and that is the case the platform used to catch only by accident.
    """
    require(finish_reason is None or isinstance(finish_reason, str),
            "BACKEND_ERROR", "non-string finish_reason")
    body = text if isinstance(text, str) else ""

    if finish_reason == "length":
        return _verdict(True, "length", len(body))
    if finish_reason is not None:
        # A clean stop, or a refusal, or a content filter. The supplier answered, so this
        # function does not second-guess it with a bracket count.
        return _verdict(False, "", len(body))

    if body and _structure_open(body[-TAIL_WINDOW:]):
        return _verdict(True, "incomplete_structure", max(0, len(body) - TAIL_WINDOW))
    return _verdict(False, "", len(body))


def _verdict(truncated, reason, break_at):
    return {"truncated": truncated, "reason": reason, "break_at": break_at}


def _structure_open(tail):
    """Whether the tail is inside an unclosed brace, bracket, fence or string.

    Counted, not parsed: a document legitimately containing braces in prose still balances,
    and one cut off mid-object does not. Only the tail is examined, so an unbalanced
    delimiter from earlier in the answer is not mistaken for this call being truncated.
    """
    without_code = _drop_fenced(tail)
    if _fences_open(tail):
        return True
    if _odd(_unescaped_quotes(without_code)):
        return True
    return (_odd(without_code.count("{")) or _odd(without_code.count("["))) and _has_dangling(without_code)


def _drop_fenced(text):
    """Remove ``` blocks so a brace inside an example does not count."""
    out, inside = [], False
    for line in text.splitlines(keepends=True):
        if line.lstrip().startswith("```"):
            inside = not inside
            continue
        if not inside:
            out.append(line)
    return "".join(out)


def _fences_open(text):
    return text.count("```") % 2 == 1


def _unescaped_quotes(text):
    return len([c for i, c in enumerate(text)
                if c == '"' and (i == 0 or text[i - 1] != "\\")])


def _odd(count):
    return count % 2 == 1


def _has_dangling(text):
    """An odd brace count alone is not evidence; it has to be the last thing unclosed.

    A response that ends `see {docs}` has balanced delimiters. One that ends `{"a": 1` has
    not, and the tail is what tells them apart from a document that merely contains braces.
    """
    stripped = text.rstrip()
    return bool(stripped) and stripped[-1] in '{[",'
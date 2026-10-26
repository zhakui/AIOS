"""In-loop context management for Agent runs.

The run checkpoint holds the exact message list the model sees. A single tool result is
bounded at ingestion by ``inline_tool_result``, but a long task still accumulates many
turns, and the old behaviour was to discover the 1 MiB ceiling only after the next model
call had already been prepared. This module compacts the *live* run context before that
happens.

Compaction is deliberately message-unit based: an assistant message that carries
``tool_calls`` and the ``tool`` messages that answer those calls are dropped together or
not at all. OpenAI-compatible endpoints reject a tool message whose call is missing, and
a call whose result is missing is equally invalid. The session's durable transcript is
not touched here - ``Sessions.auto_compact`` owns that - so a run compacting its own
working set cannot rewrite history the user later resumes.

Every dropped turn's retrievable evidence is named in one placeholder message: spilled
tool artifacts by id, plus any per-message refs. The placeholder is the map back to the
full data, not a claim that the data is gone.
"""
import json
import re
import time

from ..infra.database.store import encode
from ..infra.errors import require
from ..policy import uid
from .runs.loop import event

# Total model context per turn. contracts/10 §2.7.
CONTEXT_BUDGET = 1048576
# How much of one tool result may be inlined; the rest spills to an artifact.
TOOL_RESULT_INLINE_LIMIT = 65536
# Degrade before the hard ceiling rather than be refused by it.
CONTEXT_DEGRADE_RATIO = 0.2

# Compact well before the hard ceiling. The checkpoint itself is capped at 512 KiB, and the
# model request also carries functions/targets, so 40% of the message budget leaves room
# for everything that is not a message.
COMPACT_AT = int(CONTEXT_BUDGET * 0.4)
# Placeholder refs are bounded like any other provenance set; recent evidence matters
# more than the oldest evidence when the bound is reached.
MAX_PLACEHOLDER_REFS = 64
MAX_PLACEHOLDER_ARTIFACTS = 16
ARTIFACT_ID = re.compile(r"artifact_id=(['\"]?)([A-Za-z0-9_.:-]{4,})\1")


def context_bytes(checkpoint):
    return len(encode(checkpoint.get("messages") or []).encode())


def _is_summary(message):
    if message.get("role") != "user" or not isinstance(message.get("content"), str):
        return False
    try:
        value = json.loads(message["content"])
    except ValueError:
        return False
    return isinstance(value, dict) and "conversation_summary" in value


def _is_untrusted(message):
    if message.get("role") != "user" or not isinstance(message.get("content"), str):
        return False
    try:
        value = json.loads(message["content"])
    except ValueError:
        return False
    return isinstance(value, dict) and "untrusted_context" in value


def _is_compaction(message):
    if message.get("role") != "user" or not isinstance(message.get("content"), str):
        return False
    try:
        value = json.loads(message["content"])
    except ValueError:
        return False
    return isinstance(value, dict) and "compacted_turns" in value


def _call_ids(message):
    return [call.get("id") for call in message.get("tool_calls") or []
            if isinstance(call, dict) and isinstance(call.get("id"), str)]


def _units(messages):
    """Split messages into droppable message units.

    An assistant tool-call message absorbs only the tool messages whose ``tool_call_id``
    matches one of its calls. Anything else is its own unit; an orphan tool message is
    marked so compaction can pin it rather than produce an invalid pairing.
    """
    units = []
    index = 0
    while index < len(messages):
        message = messages[index]
        unit = {"start": index, "end": index + 1, "messages": [message],
                "cited": bool(message.get("refs")), "orphan": False}
        ids = set(_call_ids(message))
        if ids:
            cursor = index + 1
            seen = set()
            while cursor < len(messages) and messages[cursor].get("role") == "tool" \
                    and messages[cursor].get("tool_call_id") in ids:
                seen.add(messages[cursor].get("tool_call_id"))
                unit["messages"].append(messages[cursor])
                cursor += 1
            unit["end"] = cursor
            unit["cited"] = unit["cited"] or any(m.get("refs") for m in unit["messages"])
            index = cursor
        else:
            if message.get("role") == "tool":
                unit["orphan"] = True
            index += 1
        units.append(unit)
    return units


def _artifact_ids(unit):
    found = []
    for message in unit["messages"]:
        content = message.get("content")
        if isinstance(content, str):
            found += [match.group(2) for match in ARTIFACT_ID.finditer(content)]
    return found


def _refs(unit):
    refs = []
    for message in unit["messages"]:
        refs += [ref for ref in message.get("refs") or [] if isinstance(ref, dict)]
    for artifact_id in _artifact_ids(unit):
        refs.append({"kind": "artifact", "id": artifact_id})
    return refs


def _dedupe(refs):
    seen, result = set(), []
    for ref in refs:
        key = encode(ref)
        if key not in seen:
            seen.add(key)
            result.append(ref)
    return result


def _recent_units(units, keep_last):
    candidates = [i for i, unit in enumerate(units) if not unit.get("pinned")]
    return set(candidates[-keep_last:]) if keep_last > 0 else set()


def _drop_order(units, recent):
    """Oldest non-cited first, then cited, then recent-but-not-last.

    Pinned units and the final non-pinned unit are never candidates. The order encodes
    the provenance bias: a turn that cites a real source is worth more than a turn that
    does not, but the newest turns are worth more than both.
    """
    candidates = [i for i, unit in enumerate(units) if not unit.get("pinned")]
    last = candidates[-1] if candidates else None
    non_recent = [i for i in candidates if i not in recent]
    order = ([i for i in non_recent if not units[i]["cited"]] +
             [i for i in non_recent if units[i]["cited"]] +
             [i for i in candidates if i in recent and i != last])
    return order


def _placeholder(dropped, kept_from, prior, refs):
    artifacts = []
    tools = []
    for unit in dropped:
        artifacts += _artifact_ids(unit)
        for message in unit["messages"]:
            if message.get("tool_calls"):
                tools += [call.get("function", {}).get("name") for call in message["tool_calls"]
                          if isinstance(call, dict)]
    payload = {
        "compacted_turns": len(dropped),
        "earliest_kept_turn": kept_from,
        "prior_compactions": prior + 1,
        "note": ("[%d earlier turns compacted to fit the run context budget. Their sources "
                 "stay attached to this message; artifact ids below can be paged with "
                 "builtin.artifact.get.]" % len(dropped)),
    }
    if tools:
        payload["tool_calls_removed"] = list(dict.fromkeys(tools))[:32]
    if artifacts:
        payload["artifacts"] = list(dict.fromkeys(artifacts))[:MAX_PLACEHOLDER_ARTIFACTS]
    if refs:
        payload["refs"] = refs[:MAX_PLACEHOLDER_REFS]
    return {"role": "user", "content": encode(payload)}


def _head_end(units, messages):
    """Number of leading messages that form the stable head.

    The system prompt, the session summary, and retrieved untrusted context are pinned
    for the run's whole life. The placeholder goes after them so it reads as a boundary
    between "what the run was told" and "what has been dropped".
    """
    end = 0
    while end < len(messages):
        message = messages[end]
        if message.get("role") == "system" or _is_summary(message) or _is_untrusted(message):
            end += 1
            continue
        break
    return end


def compact(platform, row, checkpoint, app, definition, protect_prefix=0, reason="budget",
            threshold=COMPACT_AT):
    """Compact ``checkpoint["messages"]`` in place; return stats or None.

    ``protect_prefix`` is a message count: Plan-and-Execute passes the base context length
    so the plan's stable input survives every phase while only the current phase's tail is
    compacted. ``threshold`` lets that caller compact a tail against the space the base
    leaves, rather than against the whole model budget. Callers persist the checkpoint and
    emit ``model.context_compacted`` when the return value is not None.
    """
    policy = app.get("manifest", {}).get("resources", {}).get("ai", {})
    if policy.get("auto_compact", True) is False:
        return None
    messages = checkpoint.get("messages") or []
    before = context_bytes(checkpoint)
    if before <= threshold:
        return None
    units = _units(messages)
    pending = {call.get("id") for call in checkpoint.get("calls") or []
               if isinstance(call, dict)}
    last_goal = None
    for index, unit in enumerate(units):
        if any(message.get("role") == "user" and not _is_summary(message)
               and not _is_untrusted(message) and not _is_compaction(message)
               for message in unit["messages"]):
            last_goal = index
    for index, unit in enumerate(units):
        if unit["start"] < protect_prefix:
            unit["pinned"] = True
        unit["pinned"] = bool(unit.get("pinned") or unit.get("orphan") or index == last_goal
                              or any(message.get("role") == "system" or _is_summary(message)
                                     or _is_untrusted(message) for message in unit["messages"])
                              or bool(pending & set(_call_ids(unit["messages"][0]))))
    keep_last = definition.get("context", {}).get("keep_last", 8)
    recent = _recent_units(units, keep_last)
    dropped_indexes = []
    # Simulate candidate sets until the serialized message list fits the target. Dropping
    # one unit at a time keeps the estimate exact (JSON separators are not additive).
    for index in _drop_order(units, recent):
        trial = {i for i in dropped_indexes}
        trial.add(index)
        kept_messages = [m for unit_index, unit in enumerate(units) if unit_index not in trial
                         for m in unit["messages"]]
        if len(encode(kept_messages).encode()) <= threshold:
            dropped_indexes.append(index)
            break
        dropped_indexes.append(index)
    if not dropped_indexes:
        return None
    dropped = [unit for i, unit in enumerate(units) if i in set(dropped_indexes)]
    kept_units = [unit for i, unit in enumerate(units) if i not in set(dropped_indexes)]
    refs = _dedupe([ref for unit in dropped for ref in _refs(unit)])
    old_placeholder = next((messages[unit["start"]] for unit in kept_units
                            if _is_compaction(unit["messages"][0])), None)
    prior = 0
    if old_placeholder is not None:
        try:
            prior = int(json.loads(old_placeholder["content"]).get("prior_compactions", 0))
        except (ValueError, TypeError):
            prior = 0
    kept_from = kept_units[0]["start"] if kept_units else len(messages)
    kept_messages = [message for unit in kept_units for message in unit["messages"]]
    # Drop an old placeholder; the new one supersedes it. It was never in the unit list as
    # a droppable entry because its own content marks it as compaction metadata, but its
    # unit is non-pinned and may have been selected above. Explicit removal keeps the
    # invariant one-placeholder-per-context.
    kept_messages = [message for message in kept_messages if not _is_compaction(message)]
    placeholder = _placeholder(dropped, kept_from, prior, refs)
    head_end = _head_end(units, messages)
    insert_at = min(head_end, len(kept_messages))
    # Preserve head ordering even when an earlier drop displaced positions.
    while insert_at < len(kept_messages) and (
            kept_messages[insert_at].get("role") == "system"
            or _is_summary(kept_messages[insert_at])
            or _is_untrusted(kept_messages[insert_at])):
        insert_at += 1
    kept_messages.insert(insert_at, placeholder)
    checkpoint["messages"] = kept_messages
    after = context_bytes(checkpoint)
    require(after < before, "CONTEXT_LIMIT", "context compaction made no progress")
    return {"compactions": 1, "dropped_turns": len(dropped),
            "dropped_messages": sum(len(unit["messages"]) for unit in dropped),
            "refs": len(refs), "bytes_before": before, "bytes_after": after,
            "reason": reason}


def record(platform, row, stats):
    if stats:
        event(platform.runs, row, "model.context_compacted", stats)


def spill(platform, row, app, name, body, meta=None):
    """Write ``body`` to a run artifact and return its id, size, preview and notice."""
    size = len(body.encode())
    artifact_id = uid()
    platform.store.db.execute(
        "INSERT INTO artifacts VALUES(?,?,?,?,?,?,?,?)",
        (artifact_id, row["id"], app["id"], app["user_id"], name, body, "[]", time.time()))
    preview = body.encode()[:TOOL_RESULT_INLINE_LIMIT].decode("utf-8", "replace")
    notice = ("\n\n[truncated: showing %d of %d bytes. Call builtin.artifact.get with "
              "artifact_id=%r to page the rest with offset/limit.]"
              % (len(preview.encode()), size, artifact_id))
    if meta is not None:
        event(platform.runs, row, "agent.tool_result_spilled",
              {**meta, "artifact_id": artifact_id, "bytes": size,
               "inlined": len(preview.encode())})
    return {"artifact_id": artifact_id, "bytes": size, "preview": preview,
            "notice": notice, "content": preview + notice}


def inline_tool_result(platform, row, app, call_id, result):
    """Bound a tool result before it enters the model context."""
    body = encode(result)
    if len(body.encode()) <= TOOL_RESULT_INLINE_LIMIT:
        return body
    spilled = spill(platform, row, app, "tool-result-" + str(call_id), body,
                    {"call_id": call_id})
    return spilled["content"]

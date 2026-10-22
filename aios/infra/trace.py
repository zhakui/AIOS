"""Opt-in execution trace for debugging the control plane.

Off unless something turns it on: `Core(..., debug=True)`, `--debug` on the CLI, or
`AIOS_DEBUG` in the environment. Off means one attribute test per traced event and nothing
else - no formatting, no ring append, no I/O - so a platform that is not being debugged pays
for this module with a single comparison at each call site.

Two sinks, because they answer different questions. A **sink** is for watching a run live:
it receives every event as it happens, and the CLI points it at stderr. A **ring** is for
asking afterwards: the last N events are kept in process order with a monotonic sequence, so
a failure can be dumped without a stream attached, and a test can assert on what a run
actually did. Both are bounded by the same limit.

What is traced is the *decisions* the platform makes - which router answered a method, which
step ran and why it returned WAIT, why a model call was reused rather than started, what a
lifecycle transition settled - rather than the data that flows through it. A channel and an
event name are a closed vocabulary so the log is greppable; a field whose *name* looks like a
credential is dropped rather than logged, on the assumption that a caller who names a field
`token` is about to hand one over.
"""
import json
import os
import sys
import threading
import time

__all__ = ["CHANNELS", "enable", "disable", "enabled", "trace", "recent", "clear", "limit"]

# The vocabulary. A channel names a subsystem; an event names a decision inside it. Both are
# matched literally by the greps this exists to support, so neither is free-form.
CHANNELS = frozenset({
    "auth",       # a credential was accepted, refused, or narrowed
    "dispatch",   # a method was routed, and to whom
    "error",      # an error that will surface to a caller
    "lifecycle",  # an installation changed state
    "model",      # a model call was started, reused, consumed or charged
    "network",    # an outbound request was admitted or refused
    "resource",   # a lease was granted, renewed or dropped
    "run",        # a run stepped, waited, or ended
    "session",    # a conversation turn was reserved or committed
    "vehicle",    # an admission rule was evaluated
})

# Field names that are dropped whatever they hold. The check is on the name because the value
# may be anything, and a redaction that inspects values cannot see a key it has not been
# shown the shape of.
PRIVATE_FIELDS = frozenset({
    "authorization", "credential", "credentials", "key", "password", "secret",
    "secrets", "token", "tokens",
})

# The tracing configuration is process-wide, not per thread.
#
# It used to be thread-local, which was invisible while every decision was made on the
# thread that had enabled tracing. It stopped being invisible the moment the platform
# grew a scheduler thread: the run engine's decisions - the step it entered, the model
# call it submitted, the run it finished - are all made on that thread, and a
# thread-local configuration meant the thread recorded nothing. The trace of a run came
# back with the dispatches that led to it and none of the run itself, which is exactly
# the part an operator needs.
#
# The ring is already shared between threads, and it is guarded by a lock, so the
# configuration belongs in the same place.
_config = None
_lock = threading.Lock()
_events = []
_sequence = 0
_max = 2000


def enable(sink=None, max_events=2000):
    """Start tracing. `sink` is called with each event dict; pass None for the ring only."""
    global _max, _sequence, _config
    with _lock:
        _max = max(int(max_events), 1)
        _sequence = 0
        del _events[:]
        _config = {"sink": sink}
        limit_now = _max
    trace("dispatch", "trace.enabled", sink="stderr" if sink else "ring-only",
          limit=limit_now)
    return True


def disable():
    """Stop tracing. The ring is kept: a caller who turns tracing off usually wants to read."""
    global _config
    if _config is not None:
        trace("dispatch", "trace.disabled")
    with _lock:
        sink = (_config or {}).get("sink")
        _config = None
    # A sink that owns a file handle closes it here. The handle was opened when the
    # sink was built and nothing else could close it, so every Core that turned
    # tracing on leaked one file descriptor for the life of the process.
    closer = getattr(sink, "close", None)
    if callable(closer):
        try:
            closer()
        except Exception:  # a broken close must not stop the trace from stopping
            pass
    return True


def enabled():
    return _config is not None


def clear():
    with _lock:
        del _events[:]


def _public(fields):
    """Drop credential-shaped fields and bound the size of what is left."""
    kept = {}
    for name, value in fields.items():
        if name in PRIVATE_FIELDS:
            kept[name] = "<redacted>"
            continue
        if isinstance(value, str) and len(value) > 240:
            value = value[:240] + "...(%d chars)" % len(value)
        elif isinstance(value, dict):
            value = _public(value)
        kept[name] = value
    return kept


def trace(channel, event, **fields):
    """Record one decision. Returns the event, so a caller can pass it straight to a sink."""
    config = _config
    if config is None:
        return None
    if channel not in CHANNELS:
        raise ValueError(f"unknown trace channel: {channel!r}; "
                         f"expected one of {sorted(CHANNELS)}")
    record = {"seq": None, "at": round(time.time(), 6), "channel": channel, "event": event,
              **_public(fields)}
    with _lock:
        global _sequence
        _sequence += 1
        record["seq"] = _sequence
        _events.append(record)
        while len(_events) > _max:
            del _events[0]
    sink = config.get("sink")
    if sink is not None:
        try:
            sink(record)
        except Exception:  # a broken sink must never take a run down
            pass
    return record


def recent(channel=None, event=None, since_seq=0):
    """The ring, oldest first. Filterable by channel, event prefix, or sequence."""
    with _lock:
        records = list(_events)
    chosen = [r for r in records if r["seq"] > since_seq]
    if channel is not None:
        chosen = [r for r in chosen if r["channel"] == channel]
    if event is not None:
        chosen = [r for r in chosen if r["event"].startswith(event)]
    return chosen


def limit():
    return _max


def format(record):
    """One line per event, for a stderr sink."""
    fields = {k: v for k, v in record.items()
              if k not in ("seq", "at", "channel", "event")}
    body = " ".join(f"{k}={_shorten(v)}" for k, v in sorted(fields.items()))
    return f"[aios {record['seq']:>6} {record['channel']}/{record['event']}] {body}".rstrip()


def _shorten(value):
    if isinstance(value, (dict, list)):
        text = json.dumps(value, ensure_ascii=False, default=str)
    else:
        text = str(value)
    return text if len(text) <= 120 else text[:117] + "..."


def stderr_sink():
    """A sink that writes to stderr. Used by `--debug`."""
    def write(record):
        sys.stderr.write(format(record) + "\n")
        sys.stderr.flush()
    return write


def environment_sink():
    """A sink for `AIOS_DEBUG=stderr|file:<path>`; None when the variable is unset.

    The file handle is opened once and closed when tracing is turned off. It used to be
    opened here and never closed at all: the handle was held for the life of the
    process, so every `Core(..., debug=True)` leaked one file descriptor, and a test
    that built several Cores in one process exhausted its descriptors.
    """
    setting = (os.environ.get("AIOS_DEBUG") or "").strip()
    if not setting or setting in ("0", "off", "no"):
        return None
    if setting == "stderr":
        return stderr_sink()
    if setting.startswith("file:"):
        path = setting[len("file:"):].strip()
        handle = open(path, "a", encoding="utf-8")

        def write(record):
            handle.write(format(record) + "\n")
            handle.flush()

        # The sink is a closure, so the handle has nowhere to be closed from the
        # outside. It is closed when tracing is disabled, which is the one moment the
        # platform knows the sink is finished with.
        write.close = handle.close
        return write
    return None

"""SSE data plane: POST /v1/stream streams a task's deltas or a run's trace.

Two modes share one connection contract and one authentication rule:

* ``{"task_id": ...}`` streams ``task.delta`` frames, as before.
* ``{"run_id": ..., "cursor": 0}`` streams the retained ``run_events`` tree. It reuses
  ``run.events`` for both visibility and redaction, so a streaming caller sees exactly
  what a polling caller sees. If the 200-event retention cap has trimmed events at or
  before the requested cursor, it emits one ``lagged`` frame instead of pretending the
  trace is complete (DDS-045, extended for runs).
"""
import json
import time

from ..infra.errors import AiosError, require

# A heartbeat keeps intermediaries from reaping an idle stream and tells the client
# the server is still there; the comment form is what SSE defines for that.
HEARTBEAT_SECONDS = 15.0
# Terminal states a task can reach; anything else keeps the stream open.
TERMINAL = {"succeeded", "failed", "cancelled", "timed_out", "interrupted"}


def _sse_frame(event, data):
    return f"event: {event}\ndata: {json.dumps(data, separators=(',', ':'))}\n\n"


def stream_response(handler, core, token, body):
    """The whole POST /v1/stream behaviour: authenticate, admit, then stream frames."""
    task_id = body.get("task_id") if isinstance(body, dict) else None
    run_id = body.get("run_id") if isinstance(body, dict) else None
    require((task_id is None) != (run_id is None), "INVALID_ARGUMENT",
            "exactly one of task_id or run_id is required")
    if task_id is not None:
        require(isinstance(task_id, str) and 0 < len(task_id) <= 128,
                "INVALID_ARGUMENT", "task_id required (1..128 characters)")
        return _task_stream(handler, core, token, task_id)
    require(isinstance(run_id, str) and 0 < len(run_id) <= 128,
            "INVALID_ARGUMENT", "run_id required (1..128 characters)")
    cursor = body.get("cursor", 0)
    require(isinstance(cursor, int) and not isinstance(cursor, bool) and cursor >= 0,
            "INVALID_ARGUMENT", "cursor must be a non-negative integer")
    return _run_stream(handler, core, token, run_id, cursor)


def _start(handler):
    handler.send_response(200)
    handler.send_header("Content-Type", "text/event-stream; charset=utf-8")
    handler.send_header("Cache-Control", "no-store")
    handler.send_header("X-Content-Type-Options", "nosniff")
    handler.end_headers()

    def emit(event, data):
        handler.wfile.write(_sse_frame(event, data).encode("utf-8"))
        handler.wfile.flush()
    return emit


def _task_stream(handler, core, token, task_id):
    # Authentication follows /v1/rpc's rule, and so does the visibility check: the
    # task must belong to this caller, and the caller must still hold ai.generate.
    with core.store.lock:
        app = core._authenticate(token)
        require(app is not None, "PERMISSION_DENIED", "application credential required")
        task = core.runtime.get(app, task_id)
    emit = _start(handler)

    def terminal_frame(state, result=None, error=None):
        payload = {"task_id": task_id, "state": state}
        if result is not None:
            payload["result"] = result
        if error is not None:
            payload["error"] = error
        emit("done", payload)

    # One loop, no early exit. The task may already carry deltas and even be terminal by
    # the time the stream opens - a late caller is owed the same frames a polling caller
    # saw (DDS-045: one frame sequence, two transports), so the loop's first pass replays
    # whatever exists, and the terminal check below fires on a settled task exactly as it
    # does on one that settles mid-stream.
    cursor = 0
    last_beat = time.monotonic()
    while not core.closing:
        rows = core.store.db.execute(
            "SELECT seq,data FROM events WHERE type='task.delta' AND seq>? ORDER BY seq",
            (cursor,)).fetchall()
        emitted = False
        for row in rows:
            data = json.loads(row["data"])
            if data.get("task_id") != task_id:
                cursor = row["seq"]
                continue
            cursor = row["seq"]
            emit("delta", {"text": data.get("text", "")})
            emitted = True
        with core.store.lock:
            task = core.runtime.get(app, task_id)
        if task["state"] in TERMINAL:
            # The task row and the delta rows are written by different statements, so a
            # terminal state can be visible while deltas committed since this pass's
            # SELECT - the exact window the flake lived in. Before the terminal frame,
            # one more sweep of anything that landed since; then the frame is the last
            # write on the connection and nothing can be owed after it.
            rows = core.store.db.execute(
                "SELECT seq,data FROM events WHERE type='task.delta' AND seq>? ORDER BY seq",
                (cursor,)).fetchall()
            for row in rows:
                data = json.loads(row["data"])
                if data.get("task_id") == task_id:
                    cursor = row["seq"]
                    emit("delta", {"text": data.get("text", "")})
            terminal_frame(task["state"], task.get("result"), task.get("error"))
            return
        if not emitted and time.monotonic() - last_beat >= HEARTBEAT_SECONDS:
            emit("beat", {"t": int(time.time())})
            last_beat = time.monotonic()
        if not emitted:
            # No busy-spin: delta cadence is the model's, so polling the table a few
            # times a second is plenty and keeps the shared connection free for others.
            time.sleep(0.2)
        else:
            last_beat = time.monotonic()


def _run_stream(handler, core, token, run_id, cursor):
    # Validate ownership before the 200: once SSE headers are out, a NOT_FOUND can only
    # be reported as a terminal frame. `run.get` is the same path /v1/rpc uses.
    core.dispatch(token, "run.get", {"run_id": run_id})
    emit = _start(handler)
    emitted_any = False
    lagged = False
    last_beat = time.monotonic()

    def call(method, params):
        try:
            return core.dispatch(token, method, params)
        except AiosError as error:
            if error.code == "NOT_FOUND":
                return None
            raise

    try:
        while not core.closing:
            page = call("run.events", {"run_id": run_id, "cursor": cursor})
            if page is None:
                emit("done", {"run_id": run_id, "state": "forgotten"})
                return
            first = page.get("first", 0)
            if not lagged and first and cursor + 1 < first:
                # The retention cap deleted events the caller asked for. Say so once; a
                # later cursor can still be replayed from what remains.
                emit("lagged", {"first_available": first, "resume_hint": "run.events"})
                lagged = True
            for event in page["events"]:
                cursor = event["cursor"]
                emit("run", event)
                emitted_any = True
            if len(page["events"]) >= 100:
                # A full page means there may be more immediately; drain before checking state.
                continue
            view = call("run.get", {"run_id": run_id})
            if view is None:
                emit("done", {"run_id": run_id, "state": "forgotten"})
                return
            if view["state"] in TERMINAL:
                # The state row and the terminal event are separate writes. One bounded
                # final sweep closes that window before `done` becomes the last frame.
                time.sleep(0.05)
                tail = call("run.events", {"run_id": run_id, "cursor": cursor})
                if tail is not None:
                    for event in tail["events"]:
                        cursor = event["cursor"]
                        emit("run", event)
                        emitted_any = True
                    if len(tail["events"]) >= 100:
                        continue
                emit("done", {"run_id": run_id, **view})
                return
            if time.monotonic() - last_beat >= HEARTBEAT_SECONDS:
                emit("beat", {"t": int(time.time())})
                last_beat = time.monotonic()
            time.sleep(0.2)
    except AiosError as error:
        # Permissions can be revoked while a long stream is open. Headers are already
        # sent, so the only honest close is a terminal frame carrying the reason.
        emit("done", {"run_id": run_id, "state": "unavailable", "error": error.as_dict()})


# ---- binary hardware streams -------------------------------------------------
# `POST /v1/hardware/stream` is one chunked HTTP response carrying AIOS wire frames.
# The framing (magic/version/type/sequence/header/payload) lives in control/streams.py;
# this module only writes chunks. Keeping HTTP framing here means the control plane never
# learns about chunked transfer encoding, and the SDK never learns about provider handles.

MAX_HARDWARE_FRAME = 8 * 1024 * 1024
MAX_UPLOAD_METADATA = 1024 * 1024


def _write_chunk(wfile, payload):
    wfile.write(("%x" % len(payload)).encode("ascii") + b"\r\n" + payload + b"\r\n")
    wfile.flush()


def _begin_hardware_stream(handler):
    handler.send_response(200)
    handler.send_header("Content-Type", "application/x-aios-frames")
    handler.send_header("Transfer-Encoding", "chunked")
    handler.send_header("Cache-Control", "no-store")
    handler.send_header("X-Content-Type-Options", "nosniff")
    handler.end_headers()


def _end_hardware_stream(handler):
    try:
        handler.wfile.write(b"0\r\n\r\n")
        handler.wfile.flush()
    except (BrokenPipeError, ConnectionResetError, OSError):
        pass


def hardware_stream_response(handler, core, token, body):
    """Downlink: validate before 200, then emit gap/data/stats/end frames."""
    session = core.open_hardware_stream(token, body)
    _begin_hardware_stream(handler)
    try:
        for frame in session.frames():
            _write_chunk(handler.wfile, frame.encode())
    except (BrokenPipeError, ConnectionResetError, OSError):
        # The consumer went away; the finally block ends the stream and releases the
        # provider instead of leaving a queue with nobody to drain it.
        pass
    except AiosError as error:
        try:
            from ..control.streams import ERROR, Frame
            _write_chunk(handler.wfile, Frame(
                ERROR, 0, int(time.time() * 1000),
                {"code": error.code, "message": error.message}).encode())
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass
    finally:
        _end_hardware_stream(handler)
        session.close()


def read_http_chunk(rfile, limit):
    """Read one HTTP/1.1 chunk. Returns None at the terminating zero chunk."""
    line = rfile.readline(4096)
    if not line:
        return None
    if not line.endswith(b"\r\n"):
        raise AiosError("INVALID_ARGUMENT", "invalid chunk size line")
    value = line[:-2].split(b";", 1)[0].strip()
    try:
        size = int(value, 16)
    except ValueError as error:
        raise AiosError("INVALID_ARGUMENT", "invalid chunk size") from error
    if size == 0:
        # Consume trailers up to the blank line. This endpoint accepts none.
        while True:
            trailer = rfile.readline(4096)
            if not trailer or trailer in (b"\r\n", b"\n"):
                break
        return None
    if size > limit:
        raise AiosError("QUOTA_EXCEEDED", "HTTP chunk exceeds the stream frame limit")
    data = rfile.read(size)
    if len(data) != size:
        raise AiosError("INVALID_ARGUMENT", "incomplete HTTP chunk")
    if rfile.read(2) != b"\r\n":
        raise AiosError("INVALID_ARGUMENT", "HTTP chunk is not CRLF terminated")
    return data


def hardware_upload_response(handler, core, token, body, first_chunk=None):
    """Uplink: write framed audio chunks to a player, then acknowledge stats/end.

    The request body is chunked. Its first chunk is the JSON metadata body (already read
    by the caller when `first_chunk` is None); every later chunk is one AIOS frame or a
    prefix of one. A clean client half-close keeps the player open; a protocol error or
    disconnect closes it.
    """
    session = core.open_hardware_stream(token, body)
    _begin_hardware_stream(handler)
    clean = False
    try:
        from ..control.streams import FRAME, END, ERROR, Frame, HEADER_BYTES, decode_frame
        import struct as _struct
        buffer = b""
        while True:
            chunk = read_http_chunk(handler.rfile, MAX_HARDWARE_FRAME + 65536)
            if chunk is None:
                break
            buffer += chunk
            while len(buffer) >= HEADER_BYTES:
                # Header byte 7 is the JSON-header length; byte 6 is the flags byte.
                payload_len = _struct.unpack("!I", buffer[20:24])[0]
                total = HEADER_BYTES + buffer[7] + payload_len
                if len(buffer) < total:
                    break
                raw, buffer = buffer[:total], buffer[total:]
                frame = decode_frame(raw)
                if frame.type == END:
                    # A client may finish with an explicit end frame. It ends upload
                    # only; the player itself stays open until player.close.
                    clean = True
                    buffer = b""
                    break
                if frame.type != FRAME:
                    raise AiosError("INVALID_ARGUMENT",
                                    "uplink accepts only frame or end frames")
                session.registry.write_upload(session.stream, frame.payload)
            if clean:
                break
        if buffer:
            raise AiosError("INVALID_ARGUMENT", "uplink ended with a partial frame")
        clean = True
        for frame in session.registry.uplink_result_frames(session.stream):
            _write_chunk(handler.wfile, frame.encode())
    except AiosError as error:
        clean = False
        try:
            from ..control.streams import ERROR, Frame
            _write_chunk(handler.wfile, Frame(
                ERROR, 0, int(time.time() * 1000),
                {"code": error.code, "message": error.message}).encode())
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass
    except (BrokenPipeError, ConnectionResetError, OSError):
        clean = False
    finally:
        _end_hardware_stream(handler)
        if clean:
            session.detach()
        else:
            session.close()

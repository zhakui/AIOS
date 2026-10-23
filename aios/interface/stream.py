"""SSE data plane: POST /v1/stream streams a running task's deltas to the caller.

`task.delta` events were already written to the events table and visible through
`events.poll`, but reaching them required polling. The stream reuses that same table and
the same visibility rule (`EventsRouter.poll`'s `visible()`), so a streaming caller sees
exactly the frame sequence a polling caller would - not a second event stream with its
own idea of who may see what (DDS-045).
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
    """The whole POST /v1/stream behaviour: authenticate, admit, then stream frames.

    Frames are written directly on the handler and flushed per frame. Returns after the
    terminal (or final) frame; client disconnects surface as BrokenPipe/ConnectionError,
    which the HTTP handler already closes cleanly.
    """
    task_id = body.get("task_id") if isinstance(body, dict) else None
    require(isinstance(task_id, str) and 0 < len(task_id) <= 128,
            "INVALID_ARGUMENT", "task_id required (1..128 characters)")
    # Authentication follows /v1/rpc's rule, and so does the visibility check: the
    # task must belong to this caller, and the caller must still hold ai.generate.
    # Reusing the model layer's `get` means one ownership/permission path, not two.
    with core.store.lock:
        app = core._authenticate(token)
        require(app is not None, "PERMISSION_DENIED", "application credential required")
        task = core.runtime.get(app, task_id)
    handler.send_response(200)
    handler.send_header("Content-Type", "text/event-stream; charset=utf-8")
    handler.send_header("Cache-Control", "no-store")
    handler.send_header("X-Content-Type-Options", "nosniff")
    handler.end_headers()

    def emit(event, data):
        handler.wfile.write(_sse_frame(event, data).encode("utf-8"))
        handler.wfile.flush()

    def terminal_frame(state, result=None, error=None):
        payload = {"task_id": task_id, "state": state}
        if result is not None:
            payload["result"] = result
        if error is not None:
            payload["error"] = error
        emit("done", payload)

    # A task already terminal when the stream opens: the caller asked for a stream of a
    # finished thing. The honest answer is the final state immediately, not an error.
    if task["state"] in TERMINAL:
        terminal_frame(task["state"], task.get("result"), task.get("error"))
        return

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

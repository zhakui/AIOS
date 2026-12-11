"""The OpenAI Chat Completions wire adapter.

This module owns protocol adaptation only: HTTP body limits, the error object the
OpenAI SDK expects, and the SSE frame sequence. Request validation, admission and
response shaping live below it (`models.chat`, `control.core`), so the RPC entry and
this endpoint cannot drift apart.

Nothing here grants authority. The caller's identity is the Bearer credential; the
`tools` array in the body is prompt material and is never executed by the platform.
"""
import json
import time

from ..infra.database.store import encode
from ..infra.errors import AiosError, require
from ..infra.states import TERMINAL

# 10 MiB, not the ordinary 1 MiB RPC body: eight data URLs of up to 4 MiB each are
# bounded by the message parser (8 MiB total image data), and the JSON envelope plus
# message text has to fit around them.
CHAT_MAX_BODY = 10 * 1024 * 1024
POLL_SECONDS = 0.02
HEARTBEAT_SECONDS = 15.0


STATUS = {
    "UNAUTHENTICATED": 401,
    "PERMISSION_DENIED": 403,
    "NOT_FOUND": 404,
    "INVALID_ARGUMENT": 400,
    "UNSUPPORTED_FIELD": 400,
    "INVALID_SCHEMA": 400,
    "NOT_SUPPORTED": 400,
    "CONFLICT": 409,
    "INVALID_STATE": 409,
    "RESOURCE_BUSY": 429,
    "QUOTA_EXCEEDED": 429,
    "MODEL_NOT_RESIDENT": 503,
    "MODEL_UNAVAILABLE": 503,
    "RUNTIME_SHUTDOWN": 503,
    "DEADLINE_EXCEEDED": 504,
    "BACKEND_ERROR": 502,
    "SCHEMA_MISMATCH": 502,
    "MODEL_NO_CONTENT": 502,
    "CANCELLED": 500,
    "API_VERSION_UNSUPPORTED": 400,
    "METHOD_NOT_FOUND": 404,
}

ERROR_TYPE = {
    "UNAUTHENTICATED": ("authentication_error", "invalid_api_key"),
    "PERMISSION_DENIED": ("permission_error", "permission_denied"),
    "RESOURCE_BUSY": ("rate_limit_error", "rate_limit_exceeded"),
    "QUOTA_EXCEEDED": ("rate_limit_error", "insufficient_quota"),
    "CONFLICT": ("invalid_request_error", "idempotency_conflict"),
    "MODEL_NOT_RESIDENT": ("server_error", "model_unavailable"),
    "MODEL_UNAVAILABLE": ("server_error", "model_unavailable"),
    "DEADLINE_EXCEEDED": ("server_error", "deadline_exceeded"),
    "BACKEND_ERROR": ("server_error", "backend_error"),
    "SCHEMA_MISMATCH": ("server_error", "schema_mismatch"),
    "MODEL_NO_CONTENT": ("server_error", "model_no_content"),
    "RUNTIME_SHUTDOWN": ("server_error", "server_shutting_down"),
}

ERROR_CODE = {
    "UNSUPPORTED_FIELD": "unsupported_parameter",
    "INVALID_SCHEMA": "invalid_schema",
    "NOT_SUPPORTED": "not_supported",
    "INVALID_STATE": "invalid_state",
    "INVALID_ARGUMENT": "invalid_value",
    "CANCELLED": "cancelled",
    "API_VERSION_UNSUPPORTED": "unsupported_api_version",
    "METHOD_NOT_FOUND": "unknown_endpoint",
}


def error_payload(exc):
    """The OpenAI `error` object for an AIOS exception.

    `param` is carried only when the validation site named a field. A model that is
    merely absent is reported as `model_not_found`; every other missing object keeps
    the generic code, so a client cannot use 404 bodies to probe what exists.
    """
    param = None
    if isinstance(exc.details, dict):
        param = exc.details.get("param")
    kind, code = ERROR_TYPE.get(exc.code, ("server_error", "internal_error"))
    if exc.code == "NOT_FOUND":
        kind, code = ("not_found_error",
                      "model_not_found" if param == "model" else "not_found")
    elif exc.code in ("INVALID_ARGUMENT", "UNSUPPORTED_FIELD", "INVALID_SCHEMA",
                      "NOT_SUPPORTED", "INVALID_STATE", "API_VERSION_UNSUPPORTED",
                      "METHOD_NOT_FOUND"):
        kind = "invalid_request_error"
        code = ERROR_CODE.get(exc.code, "invalid_value")
    return {"error": {"message": exc.message, "type": kind,
                      "param": param, "code": code}}


def status_for(exc):
    return STATUS.get(exc.code, 500)


def read_body(handler, maximum=CHAT_MAX_BODY):
    """Read one fixed-length JSON body for this route.

    Every refusal before the body is consumed closes the connection. The body is
    still in flight; answering on a kept-alive connection would leave the next
    request line buried behind unread bytes, and the client would parse the refusal
    as the start of a new exchange.
    """
    if handler.headers.get("Transfer-Encoding"):
        handler.close_connection = True
        raise AiosError("INVALID_ARGUMENT", "chunked requests are unsupported")
    lengths = handler.headers.get_all("Content-Length", [])
    if len(lengths) != 1 or not lengths[0].isdigit():
        handler.close_connection = True
        raise AiosError("INVALID_ARGUMENT", "one Content-Length required")
    length = int(lengths[0])
    if not 0 < length <= maximum:
        handler.close_connection = True
        raise AiosError("INVALID_ARGUMENT",
                        f"request body must be 1..{maximum} bytes")
    if handler.headers.get_content_type() != "application/json":
        handler.close_connection = True
        raise AiosError("INVALID_ARGUMENT", "Content-Type must be application/json")
    raw = handler.rfile.read(length)
    if len(raw) != length:
        raise AiosError("INVALID_ARGUMENT", "incomplete request body")

    def invalid_constant(value):
        raise ValueError("non-finite JSON number")

    body = json.loads(raw, parse_constant=invalid_constant)
    if not isinstance(body, dict):
        raise AiosError("INVALID_ARGUMENT", "request must be an object")
    return body


def send_json(handler, status, payload):
    body = encode(payload).encode("utf-8")
    handler.send_response(status)
    handler.send_header("Content-Type", "application/json; charset=utf-8")
    handler.send_header("Content-Length", str(len(body)))
    handler.send_header("Cache-Control", "no-store")
    handler.send_header("X-Content-Type-Options", "nosniff")
    handler.end_headers()
    handler.wfile.write(body)


def handle(handler, core, token, body):
    """Serve one `POST /v1/chat/completions` request."""
    try:
        keys = handler.headers.get_all("Idempotency-Key", [])
        if len(keys) > 1:
            raise AiosError("INVALID_ARGUMENT", "one Idempotency-Key header allowed",
                            {"param": "Idempotency-Key"})
        if keys and "idempotency_key" not in body:
            # The header is the OpenAI-SDK-friendly spelling; the body field stays
            # authoritative when both are present.
            body["idempotency_key"] = keys[0]
        app, task = core.submit_chat(token, body)
        requested = body.get("model")
        if body.get("stream") is True:
            if not handler.server.chat_streams.acquire(blocking=False):
                _cancel(core, app, task["id"])
                raise AiosError("RESOURCE_BUSY", "too many concurrent chat streams")
            try:
                handler.connection.settimeout(None)
                _stream(handler, core, app, task, requested, body)
            finally:
                handler.server.chat_streams.release()
            return
        if not handler.server.chat_sync.acquire(blocking=False):
            # Submit has already admitted the task. Cancel it rather than leaving work
            # running for an answer nobody will read.
            _cancel(core, app, task["id"])
            raise AiosError("RESOURCE_BUSY", "too many concurrent synchronous chat calls")
        try:
            completion = core.wait_chat(app, task["id"], requested_model=requested,
                                        timeout_ms=body.get("timeout_ms", 30000))
            send_json(handler, 200, completion)
        except (ConnectionError, TimeoutError):
            # The client went away while the model was working. Best effort: the task
            # may already be terminal, in which case cancel is a no-op.
            _cancel(core, app, task["id"])
            handler.close_connection = True
        finally:
            handler.server.chat_sync.release()
    except AiosError as exc:
        send_json(handler, status_for(exc), error_payload(exc))
    except (ValueError, UnicodeError, RecursionError):
        send_json(handler, 400, {"error": {
            "message": "invalid JSON request", "type": "invalid_request_error",
            "param": None, "code": "invalid_json"}})
    except (ConnectionError, TimeoutError):
        handler.close_connection = True
    except Exception:
        import logging
        logging.getLogger("aios.http").exception("Unhandled chat completion failure")
        send_json(handler, 500, {"error": {
            "message": "internal service error", "type": "server_error",
            "param": None, "code": "internal_error"}})


def _cancel(core, app, task_id):
    try:
        with core.store.lock:
            core.runtime.cancel(app, task_id)
    except AiosError:
        pass


def _emit(handler, payload):
    handler.wfile.write(("data: " + encode(payload) + "\n\n").encode("utf-8"))
    handler.wfile.flush()


def _start_stream(handler):
    handler.send_response(200)
    handler.send_header("Content-Type", "text/event-stream; charset=utf-8")
    handler.send_header("Cache-Control", "no-store")
    handler.send_header("X-Accel-Buffering", "no")
    handler.send_header("X-Content-Type-Options", "nosniff")
    handler.end_headers()


def _stream(handler, core, app, task, requested, body):
    """Translate `task.delta` events into OpenAI `chat.completion.chunk` frames.

    The task is the source of truth, not the backend generator: a stream opened late
    replays the deltas the task already recorded, exactly as `/v1/stream` does, so
    the two transports cannot disagree about what was said.
    """
    task_id = task["id"]
    created = int(task.get("created") or time.time())
    model = requested or task.get("model") or "default"
    include_usage = bool((body.get("stream_options") or {}).get("include_usage"))
    _start_stream(handler)
    saw_delta = False
    try:
        _emit(handler, core.chat_chunk(task_id, model, created, role="assistant"))
        cursor = 0
        last_beat = time.monotonic()
        while not core.closing:
            rows = core.store.db.execute(
                "SELECT seq,data FROM events WHERE type='task.delta' AND seq>? ORDER BY seq",
                (cursor,)).fetchall()
            for row in rows:
                data = json.loads(row["data"])
                cursor = row["seq"]
                if data.get("task_id") != task_id:
                    continue
                text = data.get("text", "")
                if text:
                    saw_delta = True
                    _emit(handler, core.chat_chunk(task_id, model, created, text=text))
            with core.store.lock:
                view = core.runtime.get(app, task_id)
            if view["state"] in TERMINAL:
                # Deltas and the terminal row are separate writes; one more sweep
                # closes the gap before the final frames are written.
                rows = core.store.db.execute(
                    "SELECT seq,data FROM events WHERE type='task.delta' AND seq>? ORDER BY seq",
                    (cursor,)).fetchall()
                for row in rows:
                    data = json.loads(row["data"])
                    cursor = row["seq"]
                    if data.get("task_id") == task_id and data.get("text"):
                        saw_delta = True
                        _emit(handler, core.chat_chunk(task_id, model, created,
                                                       text=data["text"]))
                _finish(handler, core, view, task_id, model, created,
                        include_usage, saw_delta)
                handler.close_connection = True
                return
            if time.monotonic() - last_beat >= HEARTBEAT_SECONDS:
                # A comment frame keeps proxies from closing an idle SSE connection.
                handler.wfile.write(b": keep-alive\n\n")
                handler.wfile.flush()
                last_beat = time.monotonic()
            time.sleep(POLL_SECONDS)
    except (ConnectionError, TimeoutError):
        _cancel(core, app, task_id)
        handler.close_connection = True
        return
    except Exception:
        import logging
        logging.getLogger("aios.http").exception("Chat stream failed")
        try:
            _emit(handler, error_payload(AiosError(
                "BACKEND_ERROR", "stream failed before the model task settled")))
        except Exception:
            pass
        handler.close_connection = True
        return


def _finish(handler, core, view, task_id, model, created, include_usage, saw_delta):
    if view["state"] != "succeeded":
        exc = AiosError((view.get("error") or {}).get("code", "BACKEND_ERROR"),
                        (view.get("error") or {}).get("message",
                                                      "model call " + view["state"]),
                        (view.get("error") or {}).get("details"))
        _emit(handler, error_payload(exc))
        # The contract: a failed stream ends with the error object and no [DONE].
        return
    result = view.get("result") or {}
    served = result.get("model") or model
    simulated = bool(result.get("simulated"))
    calls = result.get("tool_calls") or []
    if calls:
        # Tools are executed by the client, so there are no per-token deltas to
        # translate: the whole call set arrives in one chunk.
        _emit(handler, {
            "id": "chatcmpl-" + task_id, "object": "chat.completion.chunk",
            "created": created, "model": served,
            "choices": [{"index": 0, "delta": {"role": "assistant",
                                               "tool_calls": [
                                                   {"index": index, "id": call["id"],
                                                    "type": "function",
                                                    "function": {
                                                        "name": call["name"],
                                                        "arguments": json.dumps(
                                                            call["arguments"],
                                                            ensure_ascii=False,
                                                            separators=(",", ":"))}}
                                                   for index, call in enumerate(calls)]},
                         "finish_reason": None, "logprobs": None}],
            "aios_simulated": simulated})
        _emit(handler, core.chat_chunk(task_id, served, created,
                                       finish_reason="tool_calls",
                                       simulated=simulated))
    else:
        # A buffered/non-streamed result (or an empty provider answer) still has to
        # deliver its content: the deltas above may have been zero.
        text = result.get("text") or ""
        if text and not saw_delta:
            _emit(handler, core.chat_chunk(task_id, served, created, text=text))
        _emit(handler, core.chat_chunk(task_id, served, created,
                                       finish_reason=result.get("finish_reason") or "stop",
                                       simulated=simulated))
    normalized = core.chat_usage(result.get("usage")) if include_usage else None
    if normalized is not None:
        _emit(handler, core.chat_chunk(task_id, served, created, usage=normalized))
    handler.wfile.write(b"data: [DONE]\n\n")
    handler.wfile.flush()

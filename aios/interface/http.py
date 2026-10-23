import json
import logging
import threading
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from ..infra.errors import AiosError
from ..infra.database.store import encode

LOG = logging.getLogger("aios.http")
MAX_BODY = 1048576


class Server(ThreadingHTTPServer):
    daemon_threads = False
    block_on_close = True

    def __init__(self, address, core):
        self.core = core
        self.slots = threading.BoundedSemaphore(32)
        self.stopping = threading.Event()
        super().__init__(address, Handler)
        self.core.supervisor.endpoint = f"http://127.0.0.1:{self.server_port}"
        # The scheduler is the Core's, not the server's. The server used to run its own
        # reaper thread ticking the core every 100ms, which meant two schedulers once
        # the Core owned one - and the tick lock, which exists to stop two threads
        # stepping the same run at once, was carrying a load that should never have been
        # possible.

    def process_request(self, request, client_address):
        if not self.slots.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except Exception:
            self.slots.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self.slots.release()

    def server_close(self):
        self.stopping.set()
        super().server_close()


class Handler(BaseHTTPRequestHandler):
    server_version = "AIOS/0.1"

    def setup(self):
        super().setup()
        self.connection.settimeout(10)

    def log_message(self, format, *args):
        # Do not log credentials, request bodies, prompts or raw request paths.
        pass

    def _send(self, status, result):
        body = encode(result).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path == "/healthz":
            self._send(200, {"status": "ok", "api_version": "1"})
        else:
            self._send(404, {"error": {"code": "NOT_FOUND"}})

    def do_POST(self):
        request_id = None
        try:
            if urllib.parse.urlsplit(self.path).path == "/v1/packages":
                return self._upload_package()
            if urllib.parse.urlsplit(self.path).path == "/v1/stream":
                return self._stream()
            if self.path != "/v1/rpc":
                raise AiosError("NOT_FOUND", "endpoint not found")
            if self.headers.get("Transfer-Encoding"):
                raise AiosError("INVALID_ARGUMENT", "chunked requests are unsupported")
            lengths = self.headers.get_all("Content-Length", [])
            if len(lengths) != 1 or not lengths[0].isdigit():
                raise AiosError("INVALID_ARGUMENT", "one Content-Length required")
            length = int(lengths[0])
            if not 0 < length <= MAX_BODY:
                raise AiosError("INVALID_ARGUMENT", "request body must be 1..1048576 bytes")
            if self.headers.get_content_type() != "application/json":
                raise AiosError("INVALID_ARGUMENT", "Content-Type must be application/json")
            raw = self.rfile.read(length)
            if len(raw) != length:
                raise AiosError("INVALID_ARGUMENT", "incomplete request body")
            def invalid_constant(value):
                raise ValueError("non-finite JSON number")
            envelope = json.loads(raw, parse_constant=invalid_constant)
            if not isinstance(envelope, dict):
                raise AiosError("INVALID_ARGUMENT", "request must be an object")
            request_id = envelope.get("id")
            if not isinstance(request_id, str) or not 0 < len(request_id) <= 128:
                request_id = None
                raise AiosError("INVALID_ARGUMENT", "id must be a string of 1..128 characters")
            if envelope.get("api_version") != "1":
                raise AiosError("API_VERSION_UNSUPPORTED", "supported API: 1")
            auth = self.headers.get_all("Authorization", [])
            if len(auth) != 1 or not auth[0].startswith("Bearer "):
                raise AiosError("UNAUTHENTICATED", "Bearer credential required")
            result = self.server.core.dispatch(auth[0][7:], envelope.get("method"), envelope.get("params", {}))
            self._send(200, {"id": request_id, "api_version": "1", "result": result})
        except AiosError as exc:
            status = {"UNAUTHENTICATED": 401, "PERMISSION_DENIED": 403, "NOT_FOUND": 404,
                      "RESOURCE_BUSY": 429, "QUOTA_EXCEEDED": 429}.get(exc.code, 400)
            self._send(status, {"id": request_id, "api_version": "1", "error": exc.as_dict()})
        except (ValueError, UnicodeError, RecursionError):
            self._send(400, {"id": request_id, "api_version": "1",
                             "error": {"code": "INVALID_ARGUMENT", "message": "invalid JSON request"}})
        except (ConnectionError, TimeoutError):
            self.close_connection = True
        except Exception:
            LOG.exception("Unhandled RPC failure")
            self._send(500, {"id": request_id, "api_version": "1",
                              "error": {"code": "INTERNAL", "message": "internal service error"}})

    def _stream(self):
        """POST /v1/stream: hand the connection to the SSE module (DDS-045).

        Body parsing and auth stay here so the error mapping above is the only one;
        the stream module owns only the frame loop.
        """
        auth = self.headers.get_all("Authorization", [])
        if len(auth) != 1 or not auth[0].startswith("Bearer "):
            raise AiosError("UNAUTHENTICATED", "Bearer credential required")
        lengths = self.headers.get_all("Content-Length", [])
        if len(lengths) != 1 or not lengths[0].isdigit() or self.headers.get("Transfer-Encoding"):
            raise AiosError("INVALID_ARGUMENT", "one fixed Content-Length required")
        length = int(lengths[0])
        if not 0 <= length <= MAX_BODY:
            raise AiosError("INVALID_ARGUMENT", "request body must be 0..1048576 bytes")
        if self.headers.get_content_type() != "application/json":
            raise AiosError("INVALID_ARGUMENT", "Content-Type must be application/json")
        raw = self.rfile.read(length) if length else b""
        try:
            body = json.loads(raw) if raw else {}
        except ValueError as error:
            raise AiosError("INVALID_ARGUMENT", "invalid JSON body") from error
        from .stream import stream_response
        # The stream writes frames for as long as the client stays connected - longer
        # than the 10s read timeout in `setup()`, which is about reads, not writes.
        self.connection.settimeout(None)
        stream_response(self, self.server.core, auth[0][7:], body)

    def _upload_package(self):
        auth = self.headers.get_all("Authorization", [])
        if len(auth) != 1 or not auth[0].startswith("Bearer "):
            raise AiosError("UNAUTHENTICATED", "Bearer credential required")
        token = auth[0][7:]
        with self.server.core.store.lock:
            if self.server.core._authenticate(token) is not None:
                raise AiosError("PERMISSION_DENIED", "administrator required")
        lengths = self.headers.get_all("Content-Length", [])
        if len(lengths) != 1 or not lengths[0].isdigit() or self.headers.get("Transfer-Encoding"):
            raise AiosError("INVALID_ARGUMENT", "one fixed Content-Length required")
        length = int(lengths[0])
        if not 0 < length <= 17825792 or self.headers.get_content_type() != "application/octet-stream":
            raise AiosError("INVALID_ARGUMENT", "invalid package upload size/type")
        data = self.rfile.read(length)
        if len(data) != length:
            raise AiosError("INVALID_ARGUMENT", "incomplete package")
        query = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
        if set(query) - {"grant", "grant_requested", "user"}:
            raise AiosError("INVALID_ARGUMENT", "unknown deployment option")
        result = self.server.core.deploy(token, data, query.get("grant", []),
                                         query.get("grant_requested") == ["1"], query.get("user", [None])[0])
        self._send(200, {"api_version": "1", "result": result})

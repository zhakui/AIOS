"""MCP client gateway: isolated per-installation connections, stdio and Streamable HTTP."""
import json
import os
import queue
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

from ...infra.errors import AiosError, require, text
from ...policy import permit
from ...infra.database.store import encode
from ...infra.egress import open_request

VERSIONS = {"2024-11-05", "2025-03-26", "2025-06-18"}


class Connection:
    def __init__(self, config):
        self.config = config
        self.lock = threading.Lock()
        self.sequence = 0
        self.process = None
        self.incoming = queue.Queue(maxsize=64)
        self.session = None
        self.version = "2025-06-18"
        self.initialized = False
        self.closed = False
        if config["transport"] == "stdio":
            env = {k: os.environ[k] for k in ("PATH", "SYSTEMROOT", "WINDIR", "TEMP", "TMP") if k in os.environ}
            for name in config.get("env", []):
                require(name in os.environ, "CREDENTIAL_UNAVAILABLE", "MCP environment variable missing")
                env[name] = os.environ[name]
            self.process = subprocess.Popen(config["command"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                            stderr=subprocess.DEVNULL, cwd=config.get("cwd"), env=env,
                                            start_new_session=os.name != "nt")
            self.reader = threading.Thread(target=self._read, daemon=True)
            self.reader.start()

    def _read(self):
        try:
            while not self.closed:
                line = self.process.stdout.readline(1048577)
                if not line:
                    self.incoming.put(None, timeout=1)
                    return
                require(len(line) <= 1048576, "MCP_PROTOCOL_ERROR", "MCP message too large")
                self.incoming.put(json.loads(line), timeout=1)
        except Exception:
            try:
                self.incoming.put(None, timeout=0.1)
            except queue.Full:
                pass

    def _write(self, message):
        require(not self.closed, "MCP_DISCONNECTED", "MCP connection closed")
        self.process.stdin.write((encode(message) + "\n").encode())
        self.process.stdin.flush()

    def _http(self, message, deadline):
        headers = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream",
                   "MCP-Protocol-Version": self.version}
        if self.session:
            headers["Mcp-Session-Id"] = self.session
        key = self.config.get("credential_env")
        if key:
            require(key in os.environ, "CREDENTIAL_UNAVAILABLE", "MCP credential unavailable")
            headers["Authorization"] = "Bearer " + os.environ[key]
        request = urllib.request.Request(self.config["url"], data=encode(message).encode(), headers=headers)
        with open_request(request, max(0.1, min(10, deadline - time.monotonic()))) as response:
            if response.headers.get("Mcp-Session-Id"):
                self.session = response.headers["Mcp-Session-Id"]
            if "id" not in message:
                require(response.status in (200, 202, 204), "MCP_PROTOCOL_ERROR", "notification rejected")
                return None
            if response.headers.get_content_type() == "text/event-stream":
                event, total = [], 0
                while time.monotonic() < deadline:
                    line = response.readline(262145)
                    total += len(line)
                    require(line and total <= 1048576, "MCP_PROTOCOL_ERROR", "MCP SSE ended or exceeded budget")
                    if line.strip() == b"":
                        if event:
                            item = json.loads(b"\n".join(event))
                            event = []
                            if item.get("id") == message["id"]:
                                return item
                    elif line.startswith(b"data:"):
                        event.append(line[5:].strip())
                raise AiosError("DEADLINE_EXCEEDED", "MCP SSE deadline")
            raw = response.read(1048577)
            require(len(raw) <= 1048576, "MCP_PROTOCOL_ERROR", "MCP response too large")
            item = json.loads(raw)
            require(isinstance(item, dict) and item.get("id") == message["id"], "MCP_PROTOCOL_ERROR", "MCP response ID mismatch")
            return item

    def _exchange(self, method, params, deadline, cancelled, notification=False):
        self.sequence += 1
        message = {"jsonrpc": "2.0", "method": method, "params": params}
        if not notification:
            message["id"] = self.sequence
        require(not cancelled(), "CANCELLED", "MCP invocation cancelled")
        if self.process:
            self._write(message)
            if notification:
                return None
            while time.monotonic() < deadline:
                if cancelled():
                    self._write({"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": message["id"], "reason": "AIOS cancellation"}})
                    raise AiosError("CANCELLED", "MCP invocation cancelled")
                try:
                    item = self.incoming.get(timeout=min(0.1, max(0.01, deadline - time.monotonic())))
                except queue.Empty:
                    continue
                require(isinstance(item, dict), "MCP_DISCONNECTED", "MCP server exited or sent invalid JSON")
                if "method" in item:
                    if "id" in item:
                        result = {"roots": []} if item["method"] == "roots/list" else {} if item["method"] == "ping" else None
                        self._write({"jsonrpc": "2.0", "id": item["id"], **({"result": result} if result is not None else {"error": {"code": -32601, "message": "client capability not enabled"}})})
                    continue
                if item.get("id") == message["id"]:
                    break
            else:
                raise AiosError("DEADLINE_EXCEEDED", "MCP request deadline")
        else:
            item = self._http(message, deadline)
            if notification:
                return None
        require(item.get("jsonrpc") == "2.0" and "error" not in item, "MCP_REMOTE_ERROR", encode(item.get("error", {}))[:1024])
        require("result" in item, "MCP_PROTOCOL_ERROR", "MCP result missing")
        return item["result"]

    def request(self, method, params, timeout, cancelled):
        deadline = time.monotonic() + timeout
        require(self.lock.acquire(timeout=timeout), "RESOURCE_BUSY", "MCP connection busy")
        try:
            if not self.initialized:
                result = self._exchange("initialize", {"protocolVersion": self.version,
                    "capabilities": {"roots": {"listChanged": False}}, "clientInfo": {"name": "aios", "version": "0.3.0"}}, deadline, cancelled)
                require(result.get("protocolVersion") in VERSIONS, "MCP_VERSION_UNSUPPORTED", "MCP protocol version not supported")
                self.version = result["protocolVersion"]
                self._exchange("notifications/initialized", {}, deadline, cancelled, True)
                self.initialized = True
            result = self._exchange(method, params, deadline, cancelled)
            require(not cancelled(), "CANCELLED", "MCP result revoked")
            return result
        except AiosError:
            self.close()
            raise
        except Exception as error:
            self.close()
            raise AiosError("MCP_TRANSPORT_ERROR", "MCP transport failed") from error
        finally:
            self.lock.release()

    def close(self):
        self.closed = True
        if self.process:
            if self.process.poll() is None:
                if os.name == "nt":
                    subprocess.run(["taskkill", "/PID", str(self.process.pid), "/T", "/F"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5)
                else:
                    import signal
                    os.killpg(self.process.pid, signal.SIGKILL)
                self.process.wait(timeout=5)
            self.reader.join(timeout=2)
            self.process.stdin.close()
            self.process.stdout.close()


class MCP:
    def __init__(self, platform):
        self.platform = platform
        self.store = platform.core.store
        self.connections = {}
        self.lock = threading.Lock()

    def configure(self, params):
        server_id = text(params.get("server_id"), "server_id", 128)
        config = params.get("config")
        allowed = {"transport", "command", "cwd", "env", "url", "credential_env", "allowed_installations", "allowed_tools", "read_only_tools", "resource_prefixes", "allowed_prompts", "permissions"}
        require(isinstance(config, dict) and set(config) <= allowed, "INVALID_ARGUMENT", "invalid MCP config")
        require(config.get("transport") in ("stdio", "http"), "INVALID_ARGUMENT", "MCP transport must be stdio/http")
        if config["transport"] == "stdio":
            require(isinstance(config.get("command"), list) and 1 <= len(config["command"]) <= 32 and all(isinstance(s, str) and s and "\0" not in s for s in config["command"]), "INVALID_ARGUMENT", "MCP command must be an argv array")
        else:
            url = urllib.parse.urlsplit(text(config.get("url"), "url", 2048))
            require(url.scheme in ("http", "https") and url.hostname and not url.username and not url.password and not url.fragment, "INVALID_ARGUMENT", "invalid MCP endpoint")
        for field in ("allowed_installations", "allowed_tools", "read_only_tools", "resource_prefixes", "allowed_prompts", "permissions", "env"):
            require(isinstance(config.get(field, []), list) and all(isinstance(s, str) for s in config.get(field, [])), "INVALID_ARGUMENT", "invalid MCP list: " + field)
        require(config.get("allowed_installations"), "INVALID_ARGUMENT", "explicit installation allowlist required")
        for installation in config["allowed_installations"]:
            require(self.store.db.execute("SELECT 1 FROM apps WHERE id=?", (installation,)).fetchone(), "NOT_FOUND", "MCP installation not registered")
        old = self.store.db.execute("SELECT revision FROM mcp_servers WHERE id=?", (server_id,)).fetchone()
        self.store.db.execute("INSERT OR REPLACE INTO mcp_servers VALUES(?,?,?)", (server_id, encode(config), old[0] + 1 if old else 1))
        self.disconnect(server_id=server_id)
        return {"server_id": server_id, "revision": old[0] + 1 if old else 1}

    def config(self, app, server_id):
        permit(app, "mcp.call")
        row = self.store.db.execute("SELECT * FROM mcp_servers WHERE id=?", (text(server_id, "server_id", 128),)).fetchone()
        require(row is not None, "NOT_FOUND", "MCP server not configured")
        config = json.loads(row["config"])
        require(app["id"] in config["allowed_installations"], "PERMISSION_DENIED", "MCP server not allowed for this installation")
        permit(app, *config.get("permissions", []))
        return {**config, "id": server_id, "revision": row["revision"]}

    def list(self, app):
        permit(app, "mcp.call")
        result = []
        for row in self.store.db.execute("SELECT * FROM mcp_servers"):
            if app["id"] in json.loads(row["config"])["allowed_installations"]:
                result.append({"server_id": row["id"], "revision": row["revision"], "transport": json.loads(row["config"])["transport"]})
        return result

    def call(self, app, config, method, params, timeout, cancelled):
        with self.store.lock:
            current = self.platform.core._resolve_app(app["id"], app["user_id"])
            require(current["token_hash"] == app["token_hash"], "REVOKED", "MCP credential rotated")
            policy = app["manifest"]["resources"].get("network", {})
            status = self.platform.core.network.status(app)
            # MCP traffic draws on the same daily budget as network.request, so the same
            # request-count ceiling applies. Counting it here too is what stops an app from
            # bypassing the cap by routing everything through an MCP server.
            require(status["remaining_requests"] is None or status["remaining_requests"] > 0, "QUOTA_EXCEEDED",
                    "MCP request budget exhausted (%d of %d requests used); resets at %s"
                    % (status["used_requests"], status["max_requests"], status["resets_at"]))
            reserve = min(policy.get("max_response_bytes", 262144), status["budget_bytes"] - status["used_or_reserved_bytes"])
            require(reserve > 0, "QUOTA_EXCEEDED", "MCP response budget exhausted")
            # Name the columns: a positional INSERT silently depends on the table's column
            # count and breaks whenever the accounting gains a column.
            self.store.db.execute(
                "INSERT INTO network_usage(app_id,user_id,period,bytes,requests) VALUES(?,?,?,?,1) "
                "ON CONFLICT(app_id,user_id,period) DO UPDATE SET bytes=bytes+excluded.bytes, "
                "requests=requests+1",
                (app["id"], app["user_id"], status["period"], reserve))
        used = reserve
        try:
            result = self._call(app, config, method, params, timeout, cancelled)
            used = len(encode(result).encode())
            require(used <= reserve, "QUOTA_EXCEEDED", "MCP result exceeds reserved payload budget")
            return result
        finally:
            with self.store.lock:
                self.store.db.execute("UPDATE network_usage SET bytes=MAX(0,bytes-?) WHERE app_id=? AND user_id=? AND period=?", (max(0, reserve - used), app["id"], app["user_id"], status["period"]))

    def _call(self, app, config, method, params, timeout, cancelled):
        key = (app["id"], app["user_id"], config["id"], config["revision"])
        with self.lock:
            connection = self.connections.get(key)
            if connection is None or connection.closed:
                require(len([c for c in self.connections.values() if not c.closed]) < 16, "RESOURCE_BUSY", "MCP connection limit")
                connection = Connection(config)
                self.connections[key] = connection
        result = connection.request(method, params, timeout, cancelled)
        if method == "tools/list":
            result["tools"] = [t for t in result.get("tools", []) if t.get("name") in config.get("allowed_tools", [])]
        if method == "resources/list":
            result["resources"] = [r for r in result.get("resources", []) if self.uri_allowed(r.get("uri", ""), config)]
        if method == "prompts/list":
            result["prompts"] = [p for p in result.get("prompts", []) if p.get("name") in config.get("allowed_prompts", [])]
        require(len(encode(result).encode()) <= 262144, "QUOTA_EXCEEDED", "MCP result exceeds platform budget")
        return result

    @staticmethod
    def uri_allowed(uri, config):
        decoded = uri
        for _ in range(3):
            decoded = urllib.parse.unquote(decoded)
        return ".." not in urllib.parse.urlsplit(decoded).path.split("/") and "\\" not in decoded and any(uri.startswith(p) for p in config.get("resource_prefixes", []))

    def disconnect(self, owner=None, server_id=None):
        with self.lock:
            for key, connection in list(self.connections.items()):
                if (owner is None or key[0] == owner) and (server_id is None or key[2] == server_id):
                    connection.close()
                    self.connections.pop(key, None)

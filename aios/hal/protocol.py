"""The external Provider host protocol: a process boundary with a real cancel.

An in-process Python provider cannot be stopped once it is inside a call; its worker
thread is abandoned at the deadline. A provider that runs in its own process can be
stopped, which is what a QNX/vendor gateway or a Linux HAL daemon eventually needs.

The transport is deliberately small: a length-prefixed JSON control frame over stdio.
Messages carry one request id and one response; the provider never receives the platform's
credentials or proxy settings. ``read_frame``/``read_chunk`` payloads are base64 because
the control channel is JSON; a future fd/memfd transport can replace the payload field
without changing the control contract.

This module is a client, not a supervisor of a specific OS service. Starting a process
with a dedicated user, systemd units and rlimit policy belongs to the deployment layer.
The client still enforces protocol version, deadline, crash detection and backoff restart.
"""
import base64
import json
import os
import queue
import shlex
import struct
import subprocess
import threading
import time

from ..infra.errors import AiosError, require

PROTOCOL_VERSION = 1
MAX_CONTROL_FRAME = 16 * 1024 * 1024
_LENGTH = struct.Struct("!I")

# A provider process must not inherit platform or model credentials, nor the operator's
# proxy configuration: a provider is a device adapter, not a second caller of external
# services. `PATH`, locale and the temp/home directory are enough to start.
_PROXY_KEYS = frozenset({
    "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY", "FTP_PROXY",
    "http_proxy", "https_proxy", "all_proxy", "no_proxy", "ftp_proxy",
})
_CREDENTIAL_KEYS = frozenset({
    "AIOS_TOKEN_FILE", "CREDENTIALS_DIRECTORY", "SSH_AUTH_SOCK", "GPG_AGENT_INFO",
    "DBUS_SESSION_BUS_ADDRESS", "KUBECONFIG", "AWS_SHARED_CREDENTIALS_FILE",
    "GOOGLE_APPLICATION_CREDENTIALS", "AZURE_CONFIG_DIR",
})
_SENSITIVE_MARKERS = (
    "TOKEN", "SECRET", "PASSWORD", "PASSWD", "CREDENTIAL", "API_KEY", "PRIVATE_KEY",
)


def scrubbed_environment(environ=None):
    """A provider environment with platform/credential/proxy variables removed."""
    source = dict(os.environ if environ is None else environ)
    result = {}
    for key, value in source.items():
        upper = key.upper()
        if upper.startswith(("AIOS_", "OPENAI_", "ANTHROPIC_")):
            continue
        if upper in _PROXY_KEYS or upper in _CREDENTIAL_KEYS:
            continue
        if any(marker in upper for marker in _SENSITIVE_MARKERS):
            continue
        result[key] = value
    return result


def _read_exact(stream, size):
    chunks = []
    remaining = size
    while remaining:
        chunk = stream.read(remaining)
        if not chunk:
            return None
        chunks.append(chunk)
        remaining -= len(chunk)
    return b"".join(chunks)


class ExternalProviderClient:
    """One external provider process, exposed through the in-process provider protocols."""

    def __init__(self, command, name="external", cwd=None, environ=None,
                 timeout_s=5.0, max_restarts=3, restart_delay_s=0.25):
        if isinstance(command, str):
            command = shlex.split(command)
        require(isinstance(command, (list, tuple)) and command and
                all(isinstance(part, str) and part for part in command),
                "INVALID_ARGUMENT", "command must be a non-empty argument list")
        require(type(timeout_s) in (int, float) and 0 < timeout_s <= 60,
                "INVALID_ARGUMENT", "timeout_s must be 0..60")
        require(type(max_restarts) is int and 0 <= max_restarts <= 10,
                "INVALID_ARGUMENT", "max_restarts must be 0..10")
        require(type(restart_delay_s) in (int, float) and 0 <= restart_delay_s <= 30,
                "INVALID_ARGUMENT", "restart_delay_s must be 0..30")
        self.command = tuple(command)
        self.name = name
        self.simulated = False
        self.cwd = cwd
        self.timeout_s = float(timeout_s)
        self.max_restarts = max_restarts
        self.restart_delay_s = float(restart_delay_s)
        self._environ = scrubbed_environment(environ)
        self._lock = threading.RLock()
        self._call_lock = threading.Lock()
        self._proc = None
        self._generation = 0
        self._restarts = 0
        self._closed = False
        self._failure = None
        self._inbox = queue.Queue()
        self._hello = None
        self._capabilities = []

    # ---- process lifecycle -------------------------------------------------
    def start(self):
        with self._call_lock:
            with self._lock:
                self._ensure_started_locked()
        return self

    def _ensure_started_locked(self):
        if self._closed:
            raise AiosError("COMPONENT_UNAVAILABLE", "external provider is closed")
        process = self._proc
        if process is not None and process.poll() is None:
            return
        # `_generation > 0` means a provider did run. That process is now dead or was
        # killed for a timeout, so this spawn is a restart and counts against the
        # budget; otherwise a provider that times out every call would be respawned
        # forever and `max_restarts` would mean nothing.
        if self._generation > 0:
            if self._restarts >= self.max_restarts:
                raise AiosError("COMPONENT_UNAVAILABLE",
                                "external provider %s is unavailable after %d restarts"
                                % (self.name, self._restarts))
            self._restarts += 1
            delay = self.restart_delay_s * (2 ** (self._restarts - 1))
            if delay:
                time.sleep(delay)
        self._spawn_locked()

    def _spawn_locked(self):
        # A crashed process may have left responses behind; they cannot answer a request
        # from the new process.
        while True:
            try:
                self._inbox.get_nowait()
            except queue.Empty:
                break
        try:
            process = subprocess.Popen(
                list(self.command), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                stderr=subprocess.PIPE, cwd=self.cwd, env=dict(self._environ),
                start_new_session=(os.name != "nt"), bufsize=0)
        except (OSError, ValueError) as error:
            raise AiosError("COMPONENT_UNAVAILABLE",
                            "external provider %s could not start: %s"
                            % (self.name, type(error).__name__)) from error
        self._generation += 1
        generation = self._generation
        self._proc = process
        self._failure = None
        threading.Thread(target=self._drain_stderr, args=(process,),
                         name="aios-provider-stderr", daemon=True).start()
        threading.Thread(target=self._reader, args=(process, generation),
                         name="aios-provider-reader", daemon=True).start()
        hello = self._transact_locked("hello", {
            "protocol": PROTOCOL_VERSION, "client": "aios", "api_version": "1",
        })
        require(isinstance(hello, dict), "PROTOCOL_MISMATCH",
                "provider hello must be an object")
        if hello.get("protocol") != PROTOCOL_VERSION:
            self._kill_locked()
            raise AiosError("PROTOCOL_MISMATCH",
                            "provider protocol %r is not %d"
                            % (hello.get("protocol"), PROTOCOL_VERSION))
        self._hello = hello
        capabilities = self._transact_locked("capabilities", {})
        require(isinstance(capabilities, list), "PROTOCOL_MISMATCH",
                "provider capabilities must be a list")
        self._capabilities = capabilities

    @staticmethod
    def _drain_stderr(process):
        try:
            while process.stderr and process.stderr.read(4096):
                pass
        except (OSError, ValueError):
            pass

    def _reader(self, process, generation):
        try:
            while True:
                raw = _read_exact(process.stdout, _LENGTH.size)
                if raw is None:
                    break
                size = _LENGTH.unpack(raw)[0]
                if size > MAX_CONTROL_FRAME:
                    self._inbox.put((generation, None, "PROTOCOL_MISMATCH"))
                    return
                body = _read_exact(process.stdout, size)
                if body is None:
                    break
                try:
                    message = json.loads(body)
                except ValueError:
                    self._inbox.put((generation, None, "PROTOCOL_MISMATCH"))
                    return
                if not isinstance(message, dict):
                    self._inbox.put((generation, None, "PROTOCOL_MISMATCH"))
                    return
                self._inbox.put((generation, message, None))
        except (OSError, ValueError):
            pass
        finally:
            self._inbox.put((generation, None, "EOF"))

    def _kill_locked(self):
        process = self._proc
        self._proc = None
        if process is None:
            return
        try:
            process.kill()
        except OSError:
            pass
        try:
            process.wait(timeout=1.0)
        except (subprocess.TimeoutExpired, OSError):
            pass
        for stream in (process.stdin, process.stdout, process.stderr):
            try:
                if stream is not None:
                    stream.close()
            except OSError:
                pass

    # ---- control frames ----------------------------------------------------
    def _send_locked(self, request_id, method, params):
        body = json.dumps({"id": request_id, "method": method, "params": params},
                          ensure_ascii=False, allow_nan=False).encode("utf-8")
        require(len(body) <= MAX_CONTROL_FRAME, "QUOTA_EXCEEDED",
                "provider control frame is too large")
        try:
            self._proc.stdin.write(_LENGTH.pack(len(body)) + body)
            self._proc.stdin.flush()
        except (AttributeError, OSError, ValueError) as error:
            self._kill_locked()
            raise AiosError("COMPONENT_UNAVAILABLE",
                            "external provider %s is not writable" % self.name) from error

    def _transact_locked(self, method, params, timeout_s=None):
        if self._proc is None:
            self._spawn_locked()
        generation = self._generation
        request_id = "%d-%d" % (generation, time.monotonic_ns())
        self._send_locked(request_id, method, params)
        deadline = time.monotonic() + (self.timeout_s if timeout_s is None else timeout_s)
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                # A real cancel: the provider cannot be allowed to keep a control-plane
                # thread after its deadline, and killing the process is the boundary.
                self._kill_locked()
                raise AiosError("PROVIDER_TIMEOUT",
                                "external provider %s did not answer %s in time"
                                % (self.name, method))
            try:
                got_generation, message, failure = self._inbox.get(timeout=remaining)
            except queue.Empty:
                continue
            if got_generation != generation:
                continue
            if failure == "EOF":
                self._kill_locked()
                raise AiosError("COMPONENT_UNAVAILABLE",
                                "external provider %s exited" % self.name)
            if failure:
                self._kill_locked()
                raise AiosError(failure, "external provider %s violated the protocol"
                                % self.name)
            if message.get("id") != request_id:
                # Responses are serialized by `_call_lock`; an id mismatch is a
                # protocol fault, not something to match heuristically.
                self._kill_locked()
                raise AiosError("PROTOCOL_MISMATCH",
                                "external provider %s answered the wrong request" % self.name)
            if message.get("ok") is True:
                return message.get("result")
            error = message.get("error") or {}
            code = error.get("code") if isinstance(error, dict) else None
            message_text = error.get("message") if isinstance(error, dict) else None
            if not isinstance(code, str) or not code:
                code = "PROVIDER_FAILED"
            if not isinstance(message_text, str):
                message_text = "external provider call failed"
            raise AiosError(code, message_text)

    def call(self, method, params=None, timeout_s=None):
        require(isinstance(method, str) and method, "INVALID_ARGUMENT",
                "provider method must be a string")
        with self._call_lock:
            with self._lock:
                self._ensure_started_locked()
            return self._transact_locked(method, params or {},
                                         timeout_s=timeout_s)

    def capabilities(self):
        with self._call_lock:
            with self._lock:
                self._ensure_started_locked()
                return list(self._capabilities)

    @property
    def hello(self):
        with self._lock:
            return dict(self._hello or {})

    @property
    def restarts(self):
        with self._lock:
            return self._restarts

    def close(self):
        with self._lock:
            if self._closed:
                return
            self._closed = True
            process = self._proc
            self._proc = None
        if process is None:
            return
        try:
            if process.poll() is None:
                body = json.dumps({"id": "shutdown", "method": "shutdown",
                                   "params": {}}).encode("utf-8")
                process.stdin.write(_LENGTH.pack(len(body)) + body)
                process.stdin.flush()
        except (OSError, ValueError, AttributeError):
            pass
        try:
            process.wait(timeout=0.5)
        except (subprocess.TimeoutExpired, OSError):
            try:
                process.kill()
            except OSError:
                pass
        for stream in (process.stdin, process.stdout, process.stderr):
            try:
                if stream is not None:
                    stream.close()
            except OSError:
                pass

    # ---- provider protocol surface ----------------------------------------
    @staticmethod
    def _payload(value, *keys):
        """Decode every `<name>_base64` field into `<name>` bytes.

        Providers name binary fields differently per method (`payload_base64` for a
        camera frame, `pcm_base64` for a recorder chunk); a decoder that handles only one
        name silently turns the other into an empty payload.
        """
        value = dict(value)
        for key in keys:
            if key not in value:
                continue
            raw = value.pop(key)
            require(isinstance(raw, str), "PROTOCOL_MISMATCH",
                    "provider %s is not a string" % key)
            try:
                value[key[:-len("_base64")]] = base64.b64decode(raw, validate=True)
            except Exception as error:
                raise AiosError("PROTOCOL_MISMATCH",
                                "provider %s is not valid base64" % key) from error
        return value

    def read_frame(self, handle, timeout_ms):
        value = self.call("read_frame", {"handle": handle, "timeout_ms": timeout_ms},
                          timeout_s=timeout_ms / 1000.0 + 1.0)
        if value is None:
            return None
        require(isinstance(value, dict), "PROTOCOL_MISMATCH",
                "provider frame must be an object or null")
        return self._payload(value, "payload_base64")

    def read_chunk(self, recorder_id, timeout_ms):
        value = self.call("read_chunk", {"recorder_id": recorder_id,
                                         "timeout_ms": timeout_ms},
                          timeout_s=timeout_ms / 1000.0 + 1.0)
        if value is None:
            return None
        require(isinstance(value, dict), "PROTOCOL_MISMATCH",
                "provider chunk must be an object or null")
        return self._payload(value, "payload_base64", "pcm_base64")

    def read_subscription(self, subscription_id, timeout_ms):
        return self.call("read_subscription",
                         {"subscription_id": subscription_id, "timeout_ms": timeout_ms},
                         timeout_s=timeout_ms / 1000.0 + 1.0)

    # Each method below is one provider-contract method; the names match the Python
    # protocols so an external host can be tested against the same contract.
    def read(self, signal): return self.call("read", {"signal": signal})
    def write(self, signal, value): return self.call("write", {"signal": signal, "value": value})
    def subscribe(self, filter=None): return self.call("subscribe", {"filter": filter})
    def unsubscribe(self, subscription_id): return self.call("unsubscribe", {"subscription_id": subscription_id})
    def submit_climate(self, temperature): return self.call("submit_climate", {"temperature": temperature})
    def command(self, command_id): return self.call("command", {"command_id": command_id})
    def confirm(self, command_id, success): return self.call("confirm", {"command_id": command_id, "success": success})
    def capture(self, options): return self.call("capture", {"options": options})
    def analyze(self, options): return self.call("analyze", {"options": options})
    def open_stream(self, options): return self.call("open_stream", {"options": options})
    def close_stream(self, handle): return self.call("close_stream", {"handle": handle})
    def open_player(self, options): return self.call("open_player", {"options": options})
    def play(self, player_id): return self.call("play", {"player_id": player_id})
    def pause(self, player_id): return self.call("pause", {"player_id": player_id})
    def stop(self, player_id): return self.call("stop", {"player_id": player_id})
    def seek(self, player_id, position_ms): return self.call("seek", {"player_id": player_id, "position_ms": position_ms})
    def set_volume(self, player_id, volume): return self.call("set_volume", {"player_id": player_id, "volume": volume})
    def close_player(self, player_id): return self.call("close_player", {"player_id": player_id})
    def open_recorder(self, options): return self.call("open_recorder", {"options": options})
    def close_recorder(self, recorder_id): return self.call("close_recorder", {"recorder_id": recorder_id})
    def write_player(self, player_id, chunk):
        return self.call("write_player", {"player_id": player_id,
                                          "payload_base64": base64.b64encode(chunk).decode("ascii")})
    def transcribe(self, content, mime):
        return self.call("transcribe", {"content_base64": base64.b64encode(content).decode("ascii"),
                                        "mime": mime})
    def synthesize(self, text): return self.call("synthesize", {"text": text})
    def play_media(self, options): return self.call("play_media", {"options": options})
    def get_fix(self): return self.call("get_fix", {})
    def route(self, options): return self.call("route", {"options": options})
    def search(self, options): return self.call("search", {"options": options})
    def geocode(self, options): return self.call("geocode", {"options": options})
    def reverse_geocode(self, options): return self.call("reverse_geocode", {"options": options})
    def snapshot(self, options): return self.call("snapshot", {"options": options})
    def status(self, interface=None): return self.call("status", {"interface": interface})


__all__ = ["ExternalProviderClient", "MAX_CONTROL_FRAME", "PROTOCOL_VERSION",
           "scrubbed_environment"]

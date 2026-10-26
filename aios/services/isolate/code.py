"""Controlled Python execution: a child process, a temporary cwd, and a scrubbed env.

This is the external boundary behind `builtin.code.execute`. It is deliberately not an
RPC method: an application can reach it only through the tool gate (`tool.invoke` plus
`code.execute`), where the permission and the audit hooks already live.

The isolation is process-level. POSIX rlimits, a private working directory and an audit
hook stop process creation, sockets, ctypes and SQLite from inside the child; they do not
give the child a separate network or filesystem namespace. The module documents that
limit instead of implying a container. Deployments that need the stronger guarantee run
this under systemd or a container runtime.
"""
import json
import os
import signal
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

from ...infra.errors import require
from ...infra.manifest import relative_path
from ...infra.database.store import encode

MAX_CODE = 65536
MAX_STDIN = 65536
MAX_FILES = 16
MAX_FILE_BYTES = 262144
MAX_WORKER_OUTPUT = 4 * 1048576
MAX_TIMEOUT_MS = 10000


def _environment(directory):
    # Only values the interpreter needs. No AIOS_*, OPENAI_*, credential or proxy
    # variables are inherited: the child must not be able to read the platform's secrets
    # out of its own environment.
    return {
        "PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
        "PYTHONIOENCODING": "utf-8",
        "PYTHONUTF8": "1",
        "PYTHONHASHSEED": "0",
        "LANG": "C.UTF-8",
        "HOME": directory,
        "TMPDIR": directory,
    }


def _kill(process):
    try:
        if os.name == "nt":
            subprocess.run(["taskkill", "/PID", str(process.pid), "/T", "/F"],
                           capture_output=True, timeout=5)
        else:
            os.killpg(process.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError, OSError, subprocess.TimeoutExpired):
        try:
            process.kill()
        except OSError:
            pass


def _read_bounded(stream, sink):
    total = 0
    try:
        while True:
            chunk = stream.read(65536)
            if not chunk:
                break
            if total < MAX_WORKER_OUTPUT:
                sink.append(chunk[:MAX_WORKER_OUTPUT - total])
                total += len(chunk)
    except (OSError, ValueError):
        pass


def run_code(code, timeout_ms=5000, stdin="", files=None, cancel=None):
    """Execute ``code`` and return a structured result; never raise to the run layer."""
    try:
        require(isinstance(code, str) and len(code.encode()) <= MAX_CODE,
                "INVALID_ARGUMENT", "code must be text of at most %d bytes" % MAX_CODE)
        require(isinstance(stdin, str) and len(stdin.encode()) <= MAX_STDIN,
                "INVALID_ARGUMENT", "stdin must be text of at most %d bytes" % MAX_STDIN)
        require(isinstance(timeout_ms, int) and not isinstance(timeout_ms, bool)
                and 100 <= timeout_ms <= MAX_TIMEOUT_MS, "INVALID_ARGUMENT",
                "timeout_ms must be 100..%d" % MAX_TIMEOUT_MS)
        files = files or {}
        require(isinstance(files, dict) and len(files) <= MAX_FILES,
                "INVALID_ARGUMENT", "files must be an object with at most %d entries" % MAX_FILES)
        for name, body in files.items():
            relative_path(name, "file name")
            require(isinstance(body, str) and len(body.encode()) <= MAX_FILE_BYTES,
                    "INVALID_ARGUMENT", "file content too large")
    except Exception as error:  # AiosError or a type error both become tool data.
        return {"error": "INVALID_ARGUMENT", "message": str(error)[:1024]}

    directory = tempfile.mkdtemp(prefix="aios-code-")
    process = None
    timed_out = cancelled = False
    try:
        for name, body in files.items():
            path = Path(directory) / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(body, encoding="utf-8")
        payload = encode({"code": code, "stdin": stdin, "timeout_ms": timeout_ms}).encode()
        worker = str(Path(__file__).with_name("code_worker.py"))
        process = subprocess.Popen(
            [sys.executable, "-I", "-S", worker],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            cwd=directory, env=_environment(directory),
            start_new_session=os.name != "nt")
        out_chunks, err_chunks = [], []
        readers = [threading.Thread(target=_read_bounded, args=(process.stdout, out_chunks),
                                    daemon=True),
                   threading.Thread(target=_read_bounded, args=(process.stderr, err_chunks),
                                    daemon=True)]
        for thread in readers:
            thread.start()

        def writer():
            try:
                process.stdin.write(payload)
                process.stdin.close()
            except (BrokenPipeError, OSError, ValueError):
                pass

        threading.Thread(target=writer, daemon=True).start()
        deadline = time.monotonic() + timeout_ms / 1000
        while process.poll() is None:
            if cancel is not None:
                try:
                    if cancel():
                        cancelled = True
                        _kill(process)
                        break
                except Exception:
                    pass
            if time.monotonic() >= deadline:
                timed_out = True
                _kill(process)
                break
            time.sleep(0.05)
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            _kill(process)
            process.wait(timeout=5)
        for thread in readers:
            thread.join(timeout=2)
        stdout = b"".join(out_chunks)
        stderr = b"".join(err_chunks)
        if cancelled:
            return {"error": "CANCELLED", "message": "code execution was cancelled"}
        if timed_out:
            return {"error": "TIMEOUT", "message": "code exceeded timeout_ms"}
        cpu_signal = -getattr(signal, "SIGXCPU", 10 ** 9)
        if not timed_out and not cancelled and process.returncode == cpu_signal:
            return {"error": "CPU_LIMIT", "message": "code exceeded its CPU budget"}
        try:
            result = json.loads(stdout.decode("utf-8"))
            require(isinstance(result, dict), "WORKER_FAILED", "worker output is not an object")
            return result
        except (ValueError, UnicodeDecodeError) as error:
            return {"error": "WORKER_FAILED",
                    "message": ("worker returned invalid JSON: %s; stderr=%s"
                                % (str(error)[:256],
                                   stderr.decode("utf-8", "replace")[:512]))}
    except Exception as error:  # noqa: BLE001 - the sandbox boundary reports, it does not throw
        return {"error": "SANDBOX_FAILED",
                "message": "%s: %s" % (type(error).__name__, str(error)[:1024])}
    finally:
        if process is not None and process.poll() is None:
            _kill(process)
        for stream in (getattr(process, "stdout", None), getattr(process, "stderr", None),
                       getattr(process, "stdin", None)):
            try:
                if stream:
                    stream.close()
            except OSError:
                pass
        try:
            import shutil
            shutil.rmtree(directory, ignore_errors=True)
        except Exception:
            pass


class CodeSandbox:
    """The `platform.code` seam; stateless so the bus can construct it without a core."""

    def run_code(self, code, timeout_ms=5000, stdin="", files=None, cancel=None):
        return run_code(code, timeout_ms, stdin, files, cancel)

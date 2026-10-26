"""Sandboxed Python executor.

This module is a *process*, not an importable helper: the parent starts it with
``python -I -S`` and an absolute script path, so neither the repository nor site-packages
are on its import path. It reads one JSON request from stdin and writes one JSON result to
stdout. The code it runs is untrusted by construction; every boundary here is a mitigation,
not a proof of safety.

Layers, outermost first:
  * a temporary working directory chosen by the parent, with a scrubbed environment;
  * POSIX rlimits (CPU, address space, file size, descriptors) or a Windows Job Object;
  * a CPython audit hook that refuses process creation, sockets, ctypes and SQLite;
  * bounded stdout/stderr capture so the child cannot turn output into a memory attack.

Network isolation is a process boundary, not a namespace: an unprivileged macOS process
cannot create a network namespace, so the audit hook is the only network control there.
Production deployments should run this under systemd or a container with no network.
"""
import io
import json
import math
import os
import signal
import sys

MAX_OUTPUT = 1048576
MAX_INPUT = 262144


class _Capture(io.TextIOBase):
    def __init__(self, limit=MAX_OUTPUT):
        self.limit = limit
        self.parts = []
        self.size = 0
        self.truncated = False

    def write(self, value):
        if not isinstance(value, str):
            value = str(value)
        room = self.limit - self.size
        if room > 0:
            piece = value[:room]
            self.parts.append(piece)
            self.size += len(piece.encode("utf-8", "replace"))
            if len(piece) < len(value):
                self.truncated = True
        else:
            self.truncated = True
        return len(value)

    def flush(self):
        return None

    def isatty(self):
        return False

    def getvalue(self):
        return "".join(self.parts)


def _limits(timeout_ms):
    seconds = max(1, math.ceil(timeout_ms / 1000) + 1)
    if os.name == "posix":
        import resource
        # Each cap is applied independently: a platform that refuses one (macOS refuses to
        # lower RLIMIT_AS below its infinite hard limit) must not veto the others.
        for name, value in (
                (resource.RLIMIT_CORE, (0, 0)),
                (resource.RLIMIT_CPU, (seconds, seconds + 1)),
                (resource.RLIMIT_AS, (536870912, 536870912)),
                (resource.RLIMIT_FSIZE, (8388608, 8388608))):
            try:
                resource.setrlimit(name, value)
            except (ValueError, OSError):
                pass
        # A file-size overrun should be an OSError the code can see, not SIGXFSZ.
        try:
            signal.signal(signal.SIGXFSZ, signal.SIG_IGN)
        except (AttributeError, ValueError):
            pass
        try:
            resource.setrlimit(resource.RLIMIT_NOFILE, (64, 64))
        except (ValueError, OSError):
            pass
    elif os.name == "nt":
        _windows_limits(seconds)


def _windows_limits(seconds):
    import ctypes
    from ctypes import wintypes

    class Basic(ctypes.Structure):
        _fields_ = [("process_time", ctypes.c_longlong), ("job_time", ctypes.c_longlong),
                    ("flags", wintypes.DWORD), ("min_ws", ctypes.c_size_t),
                    ("max_ws", ctypes.c_size_t), ("active", wintypes.DWORD),
                    ("affinity", ctypes.c_size_t), ("priority", wintypes.DWORD),
                    ("scheduling", wintypes.DWORD)]

    class IO(ctypes.Structure):
        _fields_ = [(name, ctypes.c_ulonglong) for name in
                    ("read_ops", "write_ops", "other_ops", "read_bytes", "write_bytes",
                     "other_bytes")]

    class Extended(ctypes.Structure):
        _fields_ = [("basic", Basic), ("io", IO), ("process_memory", ctypes.c_size_t),
                    ("job_memory", ctypes.c_size_t), ("peak_process", ctypes.c_size_t),
                    ("peak_job", ctypes.c_size_t)]

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
    kernel.CreateJobObjectW.restype = wintypes.HANDLE
    kernel.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int,
                                               ctypes.c_void_p, wintypes.DWORD]
    kernel.SetInformationJobObject.restype = wintypes.BOOL
    kernel.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    kernel.AssignProcessToJobObject.restype = wintypes.BOOL
    kernel.GetCurrentProcess.restype = wintypes.HANDLE
    job = kernel.CreateJobObjectW(None, None)
    limits = Extended()
    limits.basic.flags = 0x100 | 0x2  # per-process memory and CPU time
    limits.basic.process_time = seconds * 10000000
    limits.process_memory = 536870912
    if not job or not kernel.SetInformationJobObject(job, 9, ctypes.byref(limits),
                                                     ctypes.sizeof(limits)) \
            or not kernel.AssignProcessToJobObject(job, kernel.GetCurrentProcess()):
        raise OSError(ctypes.get_last_error(), "cannot enforce worker resource limits")
    globals()["_code_job"] = job


BLOCKED = {
    "subprocess.Popen", "os.system", "os.exec", "os.spawn", "os.posix_spawn",
    "os.fork", "os.forkpty", "os.kill", "os.killpg", "os.putenv", "os.unsetenv",
    "socket.__new__", "socket.bind", "socket.connect", "socket.connect_ex",
    "socket.getaddrinfo", "socket.gethostbyname", "socket.gethostbyaddr",
    "ctypes.dlopen", "ctypes.dlsym", "ctypes.dlsym_handle",
    "sqlite3.connect", "sqlite3.connect/handle",
}


def _install_audit_hook():
    def hook(event, args):
        if event in BLOCKED:
            raise PermissionError("sandbox does not permit %s" % event)
    sys.addaudithook(hook)


def _result(stdout, stderr, code=0, result=None):
    value = {"stdout": stdout, "stderr": stderr, "exit_code": code,
             "truncated": stdout_truncated or stderr_truncated}
    if result is not None:
        value["result"] = result
    return value


stdout_truncated = stderr_truncated = False
if __name__ == "__main__":
    request = json.loads(sys.stdin.buffer.read(MAX_INPUT + 1).decode("utf-8"))
    code = request.get("code", "")
    stdin_text = request.get("stdin", "")
    timeout_ms = int(request.get("timeout_ms", 5000))
    _limits(timeout_ms)
    output = sys.stdout
    error = sys.stderr
    capture_out, capture_err = _Capture(MAX_OUTPUT), _Capture(MAX_OUTPUT)
    sys.stdout = sys.__stdout__ = capture_out
    sys.stderr = sys.__stderr__ = capture_err
    sys.stdin = io.StringIO(stdin_text)
    _install_audit_hook()
    exit_code = 0
    error_text = None
    try:
        exec(compile(code, "<aios-code>", "exec"), {"__name__": "__main__", "__builtins__": __builtins__})
    except SystemExit as exc:
        value = exc.code
        exit_code = value if isinstance(value, int) else (0 if value is None else 1)
        if isinstance(value, str):
            capture_err.write(value)
    except BaseException as exc:  # noqa: BLE001 - report the sandboxed failure as data
        exit_code = 1
        error_text = "%s: %s" % (type(exc).__name__, str(exc)[:2048])
    stdout_truncated = capture_out.truncated
    stderr_truncated = capture_err.truncated
    result = _result(capture_out.getvalue(), capture_err.getvalue(), exit_code, error_text)
    output.write(json.dumps(result, ensure_ascii=False))
    output.flush()

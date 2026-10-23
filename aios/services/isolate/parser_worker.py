"""PDF extraction runs in a killable subprocess rather than the API/SQLite thread."""
import base64
import io
import json
import os
import subprocess
import sys

from ...infra.errors import AiosError, require


def parse_pdf_isolated(raw):
    try:
        result = subprocess.run([sys.executable, "-m", "aios.services.isolate.parser_worker"], input=base64.b64encode(raw),
                                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=10)
        require(result.returncode == 0 and len(result.stdout) <= 2097152, "INVALID_DOCUMENT", "PDF extraction failed or exceeded budget")
        return json.loads(result.stdout)
    except (subprocess.TimeoutExpired, ValueError) as error:
        raise AiosError("INVALID_DOCUMENT", "PDF extraction deadline/format failure") from error


def main():
    if os.name == "posix":
        import resource
        # macOS refuses to lower RLIMIT_AS below its infinite hard limit, and
        # RLIMIT_RSS alongside it; the CPU budget and Linux/Windows memory caps
        # still hold, so a platform that cannot enforce a cap is not a failure.
        for name, limit in ((resource.RLIMIT_CPU, (5, 5)), (resource.RLIMIT_AS, (536870912, 536870912))):
            try:
                resource.setrlimit(name, limit)
            except (ValueError, OSError):
                pass
    elif os.name == "nt":
        _windows_limits()
    from pypdf import PdfReader
    raw = base64.b64decode(sys.stdin.buffer.read(800001), validate=True)
    require(len(raw) <= 524288, "QUOTA_EXCEEDED", "PDF too large")
    reader = PdfReader(io.BytesIO(raw), strict=True)
    require(not reader.is_encrypted and len(reader.pages) <= 64, "INVALID_DOCUMENT", "encrypted PDF or too many pages")
    pages = []
    total = 0
    for index, page in enumerate(reader.pages):
        content = page.extract_text() or ""
        total += len(content)
        require(total <= 262144, "QUOTA_EXCEEDED", "PDF text budget exceeded")
        pages.append({"page": index + 1, "text": content})
    sys.stdout.buffer.write(json.dumps(pages, ensure_ascii=False).encode())


def _windows_limits():
    import ctypes
    from ctypes import wintypes
    class Basic(ctypes.Structure):
        _fields_ = [("process_time", ctypes.c_longlong), ("job_time", ctypes.c_longlong),
                    ("flags", wintypes.DWORD), ("min_ws", ctypes.c_size_t), ("max_ws", ctypes.c_size_t),
                    ("active", wintypes.DWORD), ("affinity", ctypes.c_size_t), ("priority", wintypes.DWORD), ("scheduling", wintypes.DWORD)]
    class IO(ctypes.Structure):
        _fields_ = [(name, ctypes.c_ulonglong) for name in ("read_ops", "write_ops", "other_ops", "read_bytes", "write_bytes", "other_bytes")]
    class Extended(ctypes.Structure):
        _fields_ = [("basic", Basic), ("io", IO), ("process_memory", ctypes.c_size_t),
                    ("job_memory", ctypes.c_size_t), ("peak_process", ctypes.c_size_t), ("peak_job", ctypes.c_size_t)]
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
    kernel.CreateJobObjectW.restype = wintypes.HANDLE
    kernel.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
    kernel.SetInformationJobObject.restype = wintypes.BOOL
    kernel.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    kernel.AssignProcessToJobObject.restype = wintypes.BOOL
    kernel.GetCurrentProcess.restype = wintypes.HANDLE
    job = kernel.CreateJobObjectW(None, None)
    limits = Extended()
    limits.basic.flags = 0x100 | 0x2  # per-process memory and CPU time
    limits.basic.process_time = 5 * 10000000
    limits.process_memory = 536870912
    if not job or not kernel.SetInformationJobObject(job, 9, ctypes.byref(limits), ctypes.sizeof(limits)) or not kernel.AssignProcessToJobObject(job, kernel.GetCurrentProcess()):
        raise OSError(ctypes.get_last_error(), "cannot enforce PDF worker resource limits")
    # Keep the job handle alive until this short-lived worker exits.
    globals()["_pdf_job"] = job


if __name__ == "__main__":
    main()

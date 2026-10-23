"""Development process guardian: EOF on the parent's pipe reaps the application tree.

When the parent passes AIOS_BUDGET_* environment variables, the guardian also applies
per-process POSIX rlimits to the child tree before spawning (DDS-047). Each budget field
reports which source enforced it - `rlimit` when the platform took the limit, `unavailable`
when it refused - on a single readiness line written to *stderr* before the child starts:
the child shares the guardian's stdout, so stdout is the child's output, not the guardian's.
The parent reads that line, so `admin.system.metrics` reports what was actually enforced.
"""
import os
import signal
import subprocess
import sys
import threading

try:
    import resource
except ImportError:  # pragma: no cover - Windows has no resource module
    resource = None

BUDGET_ENV = {"AIOS_BUDGET_MEMORY_LIMIT_MB": "memory_limit_mb",
              "AIOS_BUDGET_CPU_QUOTA_PERCENT": "cpu_quota_percent",
              "AIOS_BUDGET_TASKS_LIMIT": "tasks_limit"}


def _apply_budgets():
    """Set rlimits from AIOS_BUDGET_* and return {field: source}.

    Every limit is applied in its own try/except: a platform that refuses one cap
    (macOS refuses to lower RLIMIT_AS below its infinite hard limit - DDS-040) does
    not get to veto the caps it *can* take. Report honestly, per field.
    """
    budget = _env_budget()
    if os.name != "posix" or resource is None:
        return {field: "unavailable" for field in budget}
    sources = {}
    memory = budget.get("memory_limit_mb")
    if memory is not None:
        sources["memory_limit_mb"] = _set_rlimit(resource.RLIMIT_AS, int(memory) * 1024 * 1024)
    if "cpu_quota_percent" in budget:
        # A percent of one core is a wall-clock share the rlimit API cannot express
        # (CPU time is measured in seconds, not shares). Refusing beats pretending:
        # RLIMIT_CPU(0.5s) would mean "dies after half a second of work".
        sources["cpu_quota_percent"] = "unavailable"
    if "tasks_limit" in budget:
        # RLIMIT_NPROC caps the *user's* process count, not this tree's; per-tree
        # task limits need a cgroup, which is what systemd hosting is for.
        sources["tasks_limit"] = "unavailable"
    return sources


def _env_budget():
    return {field: os.environ[name] for name, field in BUDGET_ENV.items() if name in os.environ}


def _set_rlimit(name, limit):
    try:
        resource.setrlimit(name, (limit, limit))
        return "rlimit"
    except (ValueError, OSError):
        return "unavailable"


def main():
    budget = _apply_budgets()
    if budget:
        print(",".join(f"{field}={source}" for field, source in sorted(budget.items())),
              file=sys.stderr, flush=True)
    child = subprocess.Popen(sys.argv[1:], stdin=subprocess.DEVNULL, start_new_session=os.name != "nt")
    stopping = threading.Event()

    def parent_pipe():
        try:
            # Raw descriptor avoids holding BufferedReader's lock during interpreter exit.
            os.read(sys.stdin.fileno(), 1)
        finally:
            stopping.set()

    threading.Thread(target=parent_pipe, daemon=True).start()
    signal.signal(signal.SIGTERM, lambda *_: stopping.set())
    signal.signal(signal.SIGINT, lambda *_: stopping.set())
    try:
        while not stopping.wait(0.1):
            if child.poll() is not None:
                return child.returncode
    finally:
        if child.poll() is None:
            if os.name == "nt":
                subprocess.run(["taskkill", "/PID", str(child.pid), "/T", "/F"], capture_output=True, timeout=10)
            else:
                os.killpg(child.pid, signal.SIGTERM)
            try:
                child.wait(timeout=2)
            except subprocess.TimeoutExpired:
                if os.name != "nt":
                    os.killpg(child.pid, signal.SIGKILL)
                else:
                    child.kill()
                child.wait(timeout=5)
    return child.returncode or 0


if __name__ == "__main__":
    raise SystemExit(main())

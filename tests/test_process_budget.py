"""Development-host process budgets (DDS-047): enforced where the platform can, reported where it can't.

The guardian (`process_host.py`) applies POSIX rlimits and answers with one readiness line
naming, per budget field, what actually enforced it. The suite runs on macOS, where the
kernel refuses to lower RLIMIT_AS - which is exactly the case this design exists to be
honest about: a requested cap is not a cap in force, and `unavailable` is the true report.
"""
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from aios.services.isolate import process_host

REPO = Path(__file__).resolve().parents[1]


def guardian_env(**budgets):
    env = {k: v for k, v in os.environ.items() if not k.startswith("AIOS_BUDGET")}
    for key, value in budgets.items():
        env["AIOS_BUDGET_" + key.upper()] = str(value)
    return env


class GuardianBudgetTests(unittest.TestCase):
    """The guardian's readiness line, driven directly (no full app deployment).

    stdin is a pipe the test holds open for exactly the reason the supervisor does:
    the guardian reaps the whole tree when the parent's pipe hits EOF, and a test
    that leaves stdin closed would kill the guardian before its child runs.
    """

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()

    def tearDown(self):
        self.temp.cleanup()

    def run_guardian(self, script, **budgets):
        child = Path(self.temp.name) / "child.py"
        child.write_text(script)
        process = subprocess.Popen(
            [sys.executable, str(REPO / "aios" / "services" / "isolate" / "process_host.py"),
             sys.executable, str(child)],
            env=guardian_env(**budgets), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, text=True)
        # Closing stdin is the guardian's stop signal ("EOF on the parent's pipe reaps
        # the application tree"), so the test reads the readiness line (stderr), then
        # waits for the child's stdout to hit EOF - the child exiting on its own -
        # before closing stdin. Killing a still-running child is what the guardian does
        # on parent death, and a test must not exercise that by accident.
        try:
            stderr_line = process.stderr.readline()
            stdout = process.stdout.read()
            process.stdin.close()
            stderr_rest = process.stderr.read()
            process.wait(timeout=30)
        finally:
            process.stdout.close()
            process.stderr.close()
            if process.stdin and not process.stdin.closed:
                process.stdin.close()
        return process.returncode, stdout, stderr_line + stderr_rest

    def readiness(self, stderr):
        return dict(field.split("=") for field in stderr.strip().split(",") if "=" in field)

    def test_readiness_line_reports_per_field_sources(self):
        code, out, err = self.run_guardian("print('child ran')\n", memory_limit_mb=512,
                                           cpu_quota_percent=50, tasks_limit=8)
        self.assertEqual(code, 0)
        # The readiness line always comes out when a budget was requested, and it is
        # the guardian's alone (stderr), not interleaved with the child's stdout.
        fields = self.readiness(err)
        self.assertEqual(set(fields), {"cpu_quota_percent", "memory_limit_mb", "tasks_limit"})
        self.assertIn(fields["memory_limit_mb"], ("rlimit", "unavailable"))
        # Shares of a core and per-tree task counts are not rlimit-expressible; the
        # honest report is unavailable, not a fabricated number.
        self.assertEqual(fields["cpu_quota_percent"], "unavailable")
        self.assertEqual(fields["tasks_limit"], "unavailable")
        self.assertIn("child ran", out)

    def test_enforced_memory_cap_actually_bounds_the_child(self):
        script = (
            "import resource\n"
            "print('RLIMIT_AS', resource.getrlimit(resource.RLIMIT_AS)[0])\n")
        code, out, err = self.run_guardian(script, memory_limit_mb=512)
        fields = self.readiness(err)
        if fields.get("memory_limit_mb") != "rlimit":
            self.skipTest("this platform refuses the RLIMIT_AS setting (macOS)")
        # The child ran under the cap: its own view of the limit is the enforced one.
        self.assertIn("RLIMIT_AS 536870912", out)

    def test_no_budget_means_no_readiness_line(self):
        code, out, err = self.run_guardian("print('plain')\n")
        self.assertEqual(code, 0)
        self.assertEqual(err, "")
        self.assertIn("plain", out)

    def test_budget_enforcement_is_reported_per_field_not_per_app(self):
        # DDS-040's discipline, now at the guardian: each field is reported by what
        # actually enforced it on this platform, mixed enforcement is normal.
        # (macOS accepts large RLIMIT_AS values but refuses lowering below the hard
        # limit - the unit test above pins the refusal reporting either way.)
        code, out, err = self.run_guardian("print('alive')\n", memory_limit_mb=512,
                                           cpu_quota_percent=50, tasks_limit=8)
        fields = self.readiness(err)
        self.assertEqual(fields["cpu_quota_percent"], "unavailable")
        self.assertEqual(fields["tasks_limit"], "unavailable")
        self.assertIn(fields["memory_limit_mb"], ("rlimit", "unavailable"))
        self.assertIn("alive", out)

    def test_apply_budgets_unit(self):
        os.environ.update({"AIOS_BUDGET_MEMORY_LIMIT_MB": "512",
                           "AIOS_BUDGET_CPU_QUOTA_PERCENT": "50",
                           "AIOS_BUDGET_TASKS_LIMIT": "8"})
        try:
            sources = process_host._apply_budgets()
        finally:
            for key in ("AIOS_BUDGET_MEMORY_LIMIT_MB", "AIOS_BUDGET_CPU_QUOTA_PERCENT",
                        "AIOS_BUDGET_TASKS_LIMIT"):
                os.environ.pop(key, None)
        self.assertEqual(sources["cpu_quota_percent"], "unavailable")
        self.assertEqual(sources["tasks_limit"], "unavailable")
        self.assertIn(sources["memory_limit_mb"], ("rlimit", "unavailable"))


if __name__ == "__main__":
    unittest.main()

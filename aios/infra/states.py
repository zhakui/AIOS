"""Terminal run and task states, declared once.

These were written out in five places - `runs/runs.py`, `models/tasks.py`,
`workflows/legacy_steps.py`, `interface/facades.py` and a verification tool - and one of them
was missing `interrupted`, so the same run could be judged finished or not depending on
which module asked. The set is a platform fact rather than a layer's, so it belongs on a
leaf that everything can import: this is the same reasoning that puts `SIGNAL_PERMISSIONS`
above the adapters.
"""
TERMINAL = frozenset({"succeeded", "failed", "cancelled", "timed_out", "interrupted"})

# States a run may sit in while it still has work to do, including paused for a checkpoint.
ACTIVE = frozenset({"queued", "running", "waiting", "waiting_approval", "compensating",
                    "paused", "suspended"})

__all__ = ["TERMINAL", "ACTIVE"]
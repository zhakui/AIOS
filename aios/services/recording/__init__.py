"""Evaluation metric recording: the internal write sink behind `evaluation.run`.

No application may call this. An evaluation records itself by running, and this persists
what that run came to, so it is `internal` while `services/evaluation/` - which answers
questions about the recorded rows - is `api`.
"""

from .recorder import Recorder, row_view

# internal - only the platform reaches this, and no application does.
EXPOSURE = "internal"

__all__ = ["Recorder", "row_view", "EXPOSURE"]
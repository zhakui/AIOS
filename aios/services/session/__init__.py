"""Conversation session state machine, attachments and compaction."""
from .sessions import Sessions

# internal - only the platform reaches this; api - an application may call it directly;
# external - it reaches outside the process, or something outside reaches in.
EXPOSURE = "api"

__all__ = ["Sessions", "EXPOSURE"]

"""Installation-scoped memory: revision, TTL and shared readers."""
from .memory import Memory

# internal - only the platform reaches this; api - an application may call it directly;
# external - it reaches outside the process, or something outside reaches in.
EXPOSURE = "api"

__all__ = ["Memory", "EXPOSURE"]

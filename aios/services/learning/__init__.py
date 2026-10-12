"""Advisory strategy preferences derived from finished run trajectories."""
from .learning import Learning

# internal - only the platform reaches this; api - an application may call it directly;
# external - it reaches outside the process, or something outside reaches in.
EXPOSURE = "internal"

__all__ = ["Learning", "EXPOSURE"]

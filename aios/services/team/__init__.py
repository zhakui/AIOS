"""The team.* namespace: messages posted into a running team."""
from .team import Team

# internal - only the platform reaches this; api - an application may call it directly;
# external - it reaches outside the process, or something outside reaches in.
EXPOSURE = "api"

__all__ = ["Team", "EXPOSURE"]

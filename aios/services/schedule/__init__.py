"""Periodic scheduling; the installation's authority is re-resolved when it fires."""
from .scheduler import Scheduler

# internal - only the platform reaches this; api - an application may call it directly;
# external - it reaches outside the process, or something outside reaches in.
EXPOSURE = "api"

__all__ = ["Scheduler", "EXPOSURE"]

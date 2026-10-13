"""The schedule.* namespace: periodic triggers and the authority they fire under."""
from .schedule import Schedule
from .scheduler import Scheduler

# internal - only the platform reaches this; api - an application may call it directly;
# external - it reaches outside the process, or something outside reaches in.
EXPOSURE = "api"

__all__ = ["Schedule", "Scheduler", "EXPOSURE"]

"""The schedule.* namespace: periodic triggers and the authority they fire under.

Split from the dispatcher so each namespace's methods have a file of their own,
and the bus stays a router: it decides which domain owns a call, and nothing else.

The class forwards every attribute of the bus, so a method here reads
`self.runs` or `self.permit` exactly as it did before it moved.
"""

import time

from ...infra.errors import AiosError


__all__ = ["Schedule"]


class Schedule:
    """The schedule.* namespace."""

    def __init__(self, bus):
        self._bus = bus

    def __getattr__(self, name):
        # Forward on lookup, not on construction: the bus wires its subsystems after it
        # builds these facades, so anything copied at __init__ time would be a snapshot
        # of the half-built bus.
        return getattr(self._bus, name)

    def handle(self, app, method, params):
        """Periodic schedules. A schedule holds no authority: it names a run kind, and the
        run is authorised by the owning installation's credential when it fires."""
        if method == "schedule.create":
            return self.scheduler.create(app, params)
        if method == "schedule.list":
            return self.scheduler.list(app, params)
        if method == "schedule.get":
            return self.scheduler.get(app, params)
        if method == "schedule.update":
            return self.scheduler.update(app, params)
        if method == "schedule.delete":
            return self.scheduler.delete(app, params)
        raise AiosError("METHOD_NOT_FOUND", "unknown schedule method")

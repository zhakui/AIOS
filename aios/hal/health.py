"""A per-provider circuit breaker.

The control plane has to distinguish "this device said no" from "this device is gone".
Repeated timeouts or backend failures open the breaker so later calls fail fast instead of
each paying the full deadline; after a cooldown one probe is allowed through, and a single
success closes it again.

The breaker stores the error *code*, never the message: a provider exception can quote a
path, a URL or a payload, and health is reported outside the process.
"""
import threading
import time

from ..infra.errors import require

CLOSED = "closed"
OPEN = "open"
HALF_OPEN = "half_open"


class CircuitBreaker:
    def __init__(self, failure_threshold=3, cooldown_s=2.0, clock=None):
        require(type(failure_threshold) is int and 1 <= failure_threshold <= 100,
                "INVALID_ARGUMENT", "failure_threshold must be 1..100")
        require(type(cooldown_s) in (int, float) and 0 <= cooldown_s <= 300,
                "INVALID_ARGUMENT", "cooldown_s must be 0..300")
        self.failure_threshold = failure_threshold
        self.cooldown_s = float(cooldown_s)
        self._clock = clock or time.monotonic
        self._lock = threading.Lock()
        self.state = CLOSED
        self.failures = 0
        self.calls = 0
        self.failures_total = 0
        self.timeouts_total = 0
        self.opened_at = None
        self.last_error = None
        self.last_success_at = None
        self._probe_in_flight = False

    def allow(self):
        """Whether one call may proceed; an expired open breaker becomes one probe."""
        with self._lock:
            if self.state == OPEN:
                if self.opened_at is not None and \
                        self._clock() - self.opened_at >= self.cooldown_s:
                    self.state = HALF_OPEN
                    self._probe_in_flight = True
                    return True
                return False
            if self.state == HALF_OPEN:
                # Exactly one request tests recovery; everyone else keeps failing fast
                # until that probe reports back.
                if self._probe_in_flight:
                    return False
                self._probe_in_flight = True
                return True
            return True

    def success(self):
        with self._lock:
            self.calls += 1
            self.state = CLOSED
            self.failures = 0
            self.opened_at = None
            self._probe_in_flight = False
            self.last_success_at = self._clock()

    def failure(self, code, timeout=False):
        with self._lock:
            self.calls += 1
            self.failures_total += 1
            if timeout:
                self.timeouts_total += 1
            self.failures += 1
            self.last_error = code
            # A failed probe reopens immediately; otherwise the threshold decides.
            if self.state == HALF_OPEN or self.failures >= self.failure_threshold:
                self.state = OPEN
                self.opened_at = self._clock()
            self._probe_in_flight = False

    def caller_error(self):
        """A rejected request is not evidence that the provider is unhealthy.

        It still proves the provider answered, so a half-open probe is considered
        recovered rather than being left in flight forever.
        """
        with self._lock:
            self.calls += 1
            if self.state == HALF_OPEN:
                self.state = CLOSED
                self.failures = 0
                self.opened_at = None
            self._probe_in_flight = False

    def snapshot(self):
        with self._lock:
            return {"state": self.state, "failures": self.failures,
                    "calls": self.calls, "failures_total": self.failures_total,
                    "timeouts_total": self.timeouts_total,
                    "opened_at": self.opened_at, "last_error": self.last_error,
                    "last_success_at": self.last_success_at}


__all__ = ["CLOSED", "CircuitBreaker", "HALF_OPEN", "OPEN"]

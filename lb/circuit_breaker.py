"""Circuit breaker: stop sending traffic to a backend that keeps returning errors.

Why the health checker is not enough: a backend can answer GET /health with
200 while every real request fails with 500 (say, its database is down). The
breaker watches the real requests instead.

    CLOSED  --(failure_threshold errors in a row)-->  OPEN
    OPEN    --(cooldown seconds pass)-->              HALF_OPEN
    HALF_OPEN --(one trial request succeeds)-->       CLOSED
    HALF_OPEN --(the trial request fails)-->          OPEN again

Same idea as an electrical circuit breaker: when it trips, no current flows
until someone tries switching it back on.
"""

import time

CLOSED, OPEN, HALF_OPEN = "closed", "open", "half_open"


class CircuitBreaker:
    def __init__(self, failure_threshold: int = 5, cooldown: float = 10.0, clock=time.monotonic):
        self.failure_threshold = failure_threshold  # 0 turns the breaker off
        self.cooldown = cooldown
        self.clock = clock  # tests pass a fake clock so they don't have to sleep
        self.state = CLOSED
        self.consecutive_failures = 0
        self.opened_at = 0.0
        self.trial_in_flight = False

    def can_accept(self) -> bool:
        """May the load balancer send a request to this backend right now?"""
        if self.failure_threshold <= 0 or self.state == CLOSED:
            return True
        if self.state == OPEN:
            if self.clock() - self.opened_at < self.cooldown:
                return False
            self.state = HALF_OPEN  # cooldown is over: allow one trial request
            self.trial_in_flight = False
        return not self.trial_in_flight  # HALF_OPEN: only one request at a time

    def on_dispatch(self) -> None:
        """Called when a request is actually sent to this backend."""
        if self.state == HALF_OPEN:
            self.trial_in_flight = True

    def record_success(self) -> None:
        self.state = CLOSED
        self.consecutive_failures = 0
        self.trial_in_flight = False

    def record_failure(self) -> None:
        if self.failure_threshold <= 0:
            return
        self.consecutive_failures += 1
        if self.state == HALF_OPEN or self.consecutive_failures >= self.failure_threshold:
            self.state = OPEN
            self.opened_at = self.clock()
            self.trial_in_flight = False

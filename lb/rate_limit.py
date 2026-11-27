"""Rate limiting with a token bucket per client IP.

Picture a bucket that holds up to `burst` tokens and is refilled at
`requests_per_second` tokens per second. Every request takes one token. If
the bucket is empty, the request gets 429 Too Many Requests.

So a client can send a short burst (up to `burst` requests at once), but over
time can't go faster than the refill rate. We don't need a timer to refill:
when a request arrives we add the tokens earned since the last request.
"""

import time

MAX_TRACKED_CLIENTS = 10_000


class TokenBucket:
    def __init__(self, rate: float, capacity: int, now: float):
        self.rate = rate
        self.capacity = capacity
        self.tokens = float(capacity)  # a new client starts with a full bucket
        self.updated = now

    def refill(self, now: float) -> None:
        self.tokens = min(self.capacity, self.tokens + (now - self.updated) * self.rate)
        self.updated = now

    def take(self, now: float) -> bool:
        self.refill(now)
        if self.tokens >= 1:
            self.tokens -= 1
            return True
        return False


class RateLimiter:
    def __init__(self, requests_per_second: float, burst: int, clock=time.monotonic):
        self.rate = requests_per_second
        self.burst = burst
        self.clock = clock
        self.buckets: dict[str, TokenBucket] = {}

    def allow(self, client: str) -> bool:
        now = self.clock()
        bucket = self.buckets.get(client)
        if bucket is None:
            if len(self.buckets) >= MAX_TRACKED_CLIENTS:
                self._forget_idle_clients(now)
            bucket = self.buckets[client] = TokenBucket(self.rate, self.burst, now)
        return bucket.take(now)

    def retry_after(self, client: str) -> int:
        """Whole seconds until this client has a token again (for the Retry-After header)."""
        bucket = self.buckets.get(client)
        if bucket is None or bucket.tokens >= 1:
            return 0
        return max(1, round((1 - bucket.tokens) / self.rate + 0.5))

    def _forget_idle_clients(self, now: float) -> None:
        """Drop buckets that have refilled completely: those clients are back to a fresh start
        anyway, so forgetting them changes nothing. Keeps memory bounded."""
        for client in list(self.buckets):
            bucket = self.buckets[client]
            bucket.refill(now)
            if bucket.tokens >= bucket.capacity:
                del self.buckets[client]

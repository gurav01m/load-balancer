import unittest

from lb import rate_limit
from lb.rate_limit import RateLimiter


class FakeClock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now


class RateLimiterTest(unittest.TestCase):
    def setUp(self):
        self.clock = FakeClock()
        self.limiter = RateLimiter(requests_per_second=2, burst=4, clock=self.clock)

    def test_burst_then_blocked(self):
        results = [self.limiter.allow("1.2.3.4") for _ in range(6)]
        self.assertEqual(results, [True, True, True, True, False, False])

    def test_refills_at_the_rate(self):
        for _ in range(4):
            self.limiter.allow("ip")
        self.assertFalse(self.limiter.allow("ip"))
        self.clock.now += 0.5  # 2 per second -> one new token after half a second
        self.assertTrue(self.limiter.allow("ip"))
        self.assertFalse(self.limiter.allow("ip"))

    def test_never_more_than_burst(self):
        self.clock.now += 1000  # a long quiet time does not let a client save up
        results = [self.limiter.allow("ip") for _ in range(6)]
        self.assertEqual(results.count(True), 4)

    def test_clients_are_independent(self):
        for _ in range(4):
            self.limiter.allow("a")
        self.assertFalse(self.limiter.allow("a"))
        self.assertTrue(self.limiter.allow("b"))

    def test_retry_after(self):
        for _ in range(4):
            self.limiter.allow("ip")
        self.assertEqual(self.limiter.retry_after("ip"), 1)
        self.assertEqual(self.limiter.retry_after("someone-new"), 0)

    def test_memory_stays_bounded(self):
        old_limit = rate_limit.MAX_TRACKED_CLIENTS
        rate_limit.MAX_TRACKED_CLIENTS = 10
        try:
            for i in range(10):
                self.limiter.allow(f"client-{i}")
            self.clock.now += 10  # everyone's bucket refills completely
            self.limiter.allow("newcomer")
            self.assertEqual(list(self.limiter.buckets), ["newcomer"])
        finally:
            rate_limit.MAX_TRACKED_CLIENTS = old_limit


if __name__ == "__main__":
    unittest.main()

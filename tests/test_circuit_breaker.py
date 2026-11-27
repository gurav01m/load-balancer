import unittest

from lb.circuit_breaker import CLOSED, HALF_OPEN, OPEN, CircuitBreaker


class FakeClock:
    def __init__(self):
        self.now = 100.0

    def __call__(self):
        return self.now


class CircuitBreakerTest(unittest.TestCase):
    def setUp(self):
        self.clock = FakeClock()
        self.breaker = CircuitBreaker(failure_threshold=3, cooldown=10, clock=self.clock)

    def fail(self, times):
        for _ in range(times):
            self.breaker.on_dispatch()
            self.breaker.record_failure()

    def test_starts_closed(self):
        self.assertEqual(self.breaker.state, CLOSED)
        self.assertTrue(self.breaker.can_accept())

    def test_opens_after_threshold(self):
        self.fail(2)
        self.assertEqual(self.breaker.state, CLOSED)
        self.fail(1)
        self.assertEqual(self.breaker.state, OPEN)
        self.assertFalse(self.breaker.can_accept())

    def test_success_resets_the_count(self):
        self.fail(2)
        self.breaker.record_success()
        self.fail(2)
        self.assertEqual(self.breaker.state, CLOSED)

    def test_half_open_after_cooldown_allows_one_trial(self):
        self.fail(3)
        self.clock.now += 9.9
        self.assertFalse(self.breaker.can_accept())
        self.clock.now += 0.2
        self.assertTrue(self.breaker.can_accept())
        self.assertEqual(self.breaker.state, HALF_OPEN)
        self.breaker.on_dispatch()
        self.assertFalse(self.breaker.can_accept())  # only one trial at a time

    def test_successful_trial_closes(self):
        self.fail(3)
        self.clock.now += 10
        self.breaker.can_accept()
        self.breaker.on_dispatch()
        self.breaker.record_success()
        self.assertEqual(self.breaker.state, CLOSED)
        self.assertTrue(self.breaker.can_accept())

    def test_failed_trial_opens_again(self):
        self.fail(3)
        self.clock.now += 10
        self.breaker.can_accept()
        self.fail(1)  # a single failure is enough in half-open
        self.assertEqual(self.breaker.state, OPEN)
        self.assertFalse(self.breaker.can_accept())  # and the cooldown starts over

    def test_threshold_zero_disables_it(self):
        breaker = CircuitBreaker(failure_threshold=0, clock=self.clock)
        for _ in range(100):
            breaker.record_failure()
        self.assertEqual(breaker.state, CLOSED)
        self.assertTrue(breaker.can_accept())


if __name__ == "__main__":
    unittest.main()

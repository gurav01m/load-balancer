import unittest

from lb.backend import Backend
from lb.config import HealthCheckConfig
from lb.health import HealthChecker
from tests.helpers import FakeBackend


class RecordTest(unittest.TestCase):
    """The threshold logic, tested without any network."""

    def setUp(self):
        self.backend = Backend("b1", "127.0.0.1", 9001)
        self.checker = HealthChecker([self.backend], HealthCheckConfig(unhealthy_threshold=2, healthy_threshold=2))

    def test_one_failure_is_not_enough(self):
        self.checker.record(self.backend, False)
        self.assertTrue(self.backend.healthy)

    def test_two_failures_mark_down(self):
        self.checker.record(self.backend, False)
        self.checker.record(self.backend, False)
        self.assertFalse(self.backend.healthy)

    def test_success_resets_failure_count(self):
        self.checker.record(self.backend, False)
        self.checker.record(self.backend, True)
        self.checker.record(self.backend, False)
        self.assertTrue(self.backend.healthy)

    def test_comes_back_after_enough_successes(self):
        self.backend.healthy = False
        self.checker.record(self.backend, True)
        self.assertFalse(self.backend.healthy)
        self.checker.record(self.backend, True)
        self.assertTrue(self.backend.healthy)


class CheckOneTest(unittest.IsolatedAsyncioTestCase):
    """The real network probe, against fake backends."""

    async def test_healthy_backend(self):
        fake = FakeBackend("b1")
        await fake.start()
        checker = HealthChecker([], HealthCheckConfig())
        self.assertTrue(await checker.check_one(Backend("b1", "127.0.0.1", fake.port)))
        await fake.stop()

    async def test_backend_returning_500_is_unhealthy(self):
        fake = FakeBackend("b1", health_status=500)
        await fake.start()
        checker = HealthChecker([], HealthCheckConfig())
        self.assertFalse(await checker.check_one(Backend("b1", "127.0.0.1", fake.port)))
        await fake.stop()

    async def test_nothing_listening_is_unhealthy(self):
        fake = FakeBackend("b1")
        await fake.start()
        await fake.stop()  # port is now free, so connecting is refused
        checker = HealthChecker([], HealthCheckConfig())
        self.assertFalse(await checker.check_one(Backend("b1", "127.0.0.1", fake.port)))


if __name__ == "__main__":
    unittest.main()

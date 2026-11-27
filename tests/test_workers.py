"""Multi-process mode: shared stats, and a real run with 2 worker processes."""

import asyncio
import json
import os
import socket
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from lb.config import parse_config
from lb.proxy import LoadBalancer
from lb.workers import SharedStats
from tests.helpers import FakeBackend, http_request

ROOT = Path(__file__).resolve().parent.parent


class SharedStatsTest(unittest.TestCase):
    def make_lb(self):
        config = parse_config({"backends": [{"name": "a", "port": 9001}, {"name": "b", "port": 9002}]})
        return LoadBalancer(config)

    def test_rows_are_added_up(self):
        shared = SharedStats(workers=2, n_backends=2)
        w0, w1 = self.make_lb(), self.make_lb()
        w0.total_requests, w1.total_requests = 3, 4
        w0.backends[0].total_requests, w1.backends[0].total_requests = 2, 5
        w0.backends[0].completed_requests, w0.backends[0].total_response_ms = 2, 20.0
        w1.backends[0].completed_requests, w1.backends[0].total_response_ms = 5, 80.0
        w1.backends[1].healthy = False  # only worker 1 has noticed b is down
        shared.publish(0, w0)
        shared.publish(1, w1)

        stats = shared.merged(w0.local_stats())
        self.assertEqual(stats["total_requests"], 7)
        self.assertEqual(stats["backends"][0]["total_requests"], 7)
        self.assertEqual(stats["backends"][0]["avg_response_ms"], round(100 / 7, 1))
        self.assertFalse(stats["backends"][1]["healthy"])
        self.assertEqual(stats["healthy_backends"], 1)

    def test_workers_that_have_not_started_are_ignored(self):
        shared = SharedStats(workers=4, n_backends=2)
        lb = self.make_lb()
        shared.publish(0, lb)
        stats = shared.merged(lb.local_stats())
        self.assertEqual(stats["healthy_backends"], 2)  # empty rows don't count as "down"


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@unittest.skipIf(sys.platform == "win32", "worker mode uses fork")
class MultiWorkerTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.fakes = [FakeBackend(f"b{i}") for i in (1, 2)]
        for fake in self.fakes:
            await fake.start()
        self.port = free_port()
        self.tmp = tempfile.TemporaryDirectory()
        config_path = Path(self.tmp.name) / "config.json"
        config_path.write_text(json.dumps({
            "listen": {"port": self.port},
            "workers": 2,
            "backends": [{"name": f.name, "port": f.port} for f in self.fakes],
            "health_check": {"interval": 0.2},
        }))
        self.lb = subprocess.Popen([sys.executable, "-m", "lb", "--config", str(config_path)],
                                   cwd=ROOT, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        for _ in range(100):
            try:
                await http_request(self.port, path="/lb/stats")
                break
            except OSError:
                await asyncio.sleep(0.05)

    async def asyncTearDown(self):
        if self.lb.poll() is None:
            self.lb.terminate()
            self.lb.wait()
        for fake in self.fakes:
            await fake.stop()
        self.tmp.cleanup()

    async def test_traffic_and_stats_across_workers(self):
        results = await asyncio.gather(*(http_request(self.port) for _ in range(40)))
        self.assertTrue(all(status == 200 for status, _ in results))
        self.assertEqual(sum(len(f.requests) for f in self.fakes), 40)

        await asyncio.sleep(0.6)  # every worker publishes its numbers twice a second
        _, body = await http_request(self.port, path="/lb/stats")
        stats = json.loads(body)
        self.assertEqual(stats["workers"], 2)
        self.assertEqual(stats["total_requests"], 40)  # the sum over both workers
        self.assertEqual(sum(b["total_requests"] for b in stats["backends"]), 40)

    async def test_sigterm_stops_all_workers(self):
        self.lb.terminate()  # SIGTERM to the master only
        self.lb.wait(timeout=5)
        await asyncio.sleep(0.2)
        with self.assertRaises(OSError):  # nobody is listening any more
            await http_request(self.port)


    async def test_workers_exit_if_the_master_is_killed(self):
        self.lb.kill()  # SIGKILL: the master gets no chance to clean up
        self.lb.wait()
        for _ in range(30):  # workers notice within about a second
            await asyncio.sleep(0.1)
            try:
                await http_request(self.port)
            except OSError:
                return
        self.fail("worker processes kept running after the master died")


if __name__ == "__main__":
    unittest.main()

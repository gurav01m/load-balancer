"""End-to-end tests: real load balancer, real sockets, fake backends."""

import asyncio
import json
import unittest
from collections import Counter

from lb.config import parse_config
from lb.proxy import LoadBalancer
from tests.helpers import FakeBackend, http_request


class ProxyTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.fakes = [FakeBackend(f"b{i}") for i in (1, 2, 3)]
        for fake in self.fakes:
            await fake.start()

    async def asyncTearDown(self):
        await self.lb.stop()
        for fake in self.fakes:
            if fake._server.is_serving():
                await fake.stop()

    async def start_lb(self, algorithm="round_robin", weights=(1, 1, 1), max_retries=1):
        config = parse_config({
            "listen": {"port": 0},
            "algorithm": algorithm,
            "max_retries": max_retries,
            "backends": [
                {"name": f.name, "port": f.port, "weight": w} for f, w in zip(self.fakes, weights)
            ],
            "health_check": {"interval": 0.1, "timeout": 0.5, "unhealthy_threshold": 1, "healthy_threshold": 1},
        })
        self.lb = LoadBalancer(config)
        await self.lb.start()

    async def send_many(self, n):
        results = [await http_request(self.lb.port) for _ in range(n)]
        return Counter(body.split(b"|")[0].decode() if status == 200 else status for status, body in results)

    async def test_round_robin_spreads_evenly(self):
        await self.start_lb()
        self.assertEqual(await self.send_many(9), {"b1": 3, "b2": 3, "b3": 3})

    async def test_weighted_follows_weights(self):
        await self.start_lb("weighted", weights=(3, 2, 1))
        self.assertEqual(await self.send_many(12), {"b1": 6, "b2": 4, "b3": 2})

    async def test_post_body_reaches_backend(self):
        await self.start_lb()
        status, body = await http_request(self.lb.port, "POST", "/upload", b"hello world")
        self.assertEqual(status, 200)
        self.assertTrue(body.endswith(b"|11"))
        raw = self.fakes[0].requests[-1]
        self.assertIn(b"X-Forwarded-For: 127.0.0.1", raw)
        self.assertIn(b"Connection: close", raw)

    async def test_dead_backend_is_retried_and_skipped(self):
        await self.start_lb()
        await self.fakes[1].stop()  # b2 dies before the health checker notices
        counts = await self.send_many(10)
        self.assertNotIn("b2", counts)
        self.assertEqual(sum(counts.values()), 10)  # every request still got a 200
        self.assertFalse(self.lb.backends[1].healthy)

    async def test_backend_comes_back_after_restart(self):
        await self.start_lb()
        await self.fakes[1].stop()
        await self.send_many(3)
        self.assertFalse(self.lb.backends[1].healthy)

        await self.fakes[1].start()  # same port as before
        await asyncio.sleep(0.4)  # a few health check rounds
        self.assertTrue(self.lb.backends[1].healthy)
        self.assertIn("b2", await self.send_many(6))

    async def test_all_backends_down_gives_503(self):
        await self.start_lb()
        for fake in self.fakes:
            await fake.stop()
        await asyncio.sleep(0.3)  # let the health checker mark them all down
        status, _ = await http_request(self.lb.port)
        self.assertEqual(status, 503)

    async def test_failures_beyond_retries_give_502(self):
        await self.start_lb(max_retries=0)
        self.lb._health_task.cancel()  # so only the proxy can notice b1 is dead
        await self.fakes[0].stop()
        status, _ = await http_request(self.lb.port)
        self.assertEqual(status, 502)

    async def test_stats_endpoint(self):
        await self.start_lb()
        await self.send_many(4)
        status, body = await http_request(self.lb.port, path="/lb/stats")
        self.assertEqual(status, 200)
        stats = json.loads(body)
        self.assertEqual(stats["algorithm"], "round_robin")
        self.assertEqual(stats["total_requests"], 4)
        self.assertEqual(sum(b["total_requests"] for b in stats["backends"]), 4)
        self.assertTrue(all(b["avg_response_ms"] > 0 for b in stats["backends"]))

    async def test_dashboard_is_served(self):
        await self.start_lb()
        status, body = await http_request(self.lb.port, path="/lb/dashboard")
        self.assertEqual(status, 200)
        self.assertIn(b"Load Balancer Dashboard", body)
        self.assertEqual(self.lb.total_requests, 0)  # dashboard is not proxied

    async def test_garbage_request_gives_400(self):
        await self.start_lb()
        reader, writer = await asyncio.open_connection("127.0.0.1", self.lb.port)
        writer.write(b"this is not http\r\n\r\n")
        response = await reader.read()
        writer.close()
        self.assertTrue(response.startswith(b"HTTP/1.1 400"))


if __name__ == "__main__":
    unittest.main()

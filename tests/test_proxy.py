"""End-to-end tests: real load balancer, real sockets, fake backends."""

import asyncio
import json
import unittest
from collections import Counter

from lb.config import parse_config
from lb.proxy import LoadBalancer
from tests.helpers import FakeBackend, KeepAliveClient, http_request


class ProxyTestCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.fakes = [FakeBackend(f"b{i}") for i in (1, 2, 3)]
        for fake in self.fakes:
            await fake.start()
        self.lb = None

    async def asyncTearDown(self):
        if self.lb:
            await self.lb.stop()
        for fake in self.fakes:
            if fake.is_running():
                await fake.stop()

    async def start_lb(self, weights=(1, 1, 1), **settings):
        data = {
            "listen": {"port": 0},
            "backends": [{"name": f.name, "port": f.port, "weight": w} for f, w in zip(self.fakes, weights)],
            "health_check": {"interval": 0.1, "timeout": 0.5, "unhealthy_threshold": 1, "healthy_threshold": 1},
        }
        data.update(settings)
        self.lb = LoadBalancer(parse_config(data))
        await self.lb.start()

    def stop_health_checks(self):
        for task in self.lb._tasks:
            task.cancel()

    async def send_many(self, n, **kwargs):
        results = [await http_request(self.lb.port, **kwargs) for _ in range(n)]
        return Counter(body.split(b"|")[0].decode() if status == 200 else status for status, body in results)

    def backend(self, name):
        return next(b for b in self.lb.backends if b.name == name)


class RoutingTest(ProxyTestCase):
    async def test_round_robin_spreads_evenly(self):
        await self.start_lb()
        self.assertEqual(await self.send_many(9), {"b1": 3, "b2": 3, "b3": 3})

    async def test_weighted_follows_weights(self):
        await self.start_lb(weights=(3, 2, 1), algorithm="weighted")
        self.assertEqual(await self.send_many(12), {"b1": 6, "b2": 4, "b3": 2})

    async def test_consistent_hash_is_sticky_per_session(self):
        await self.start_lb(algorithm="consistent_hash")
        for session in ("alice", "bob", "carol"):
            counts = await self.send_many(5, headers={"X-Session-Id": session})
            self.assertEqual(len(counts), 1, f"{session} was spread over {counts}")
        many = Counter()
        for i in range(30):
            many += await self.send_many(1, headers={"X-Session-Id": f"user-{i}"})
        self.assertEqual(len(many), 3)  # different sessions still use every backend

    async def test_consistent_hash_moves_only_the_dead_backends_sessions(self):
        await self.start_lb(algorithm="consistent_hash")
        sessions = [f"user-{i}" for i in range(30)]

        async def owners():
            return {s: next(iter(await self.send_many(1, headers={"X-Session-Id": s}))) for s in sessions}

        before = await owners()
        await self.fakes[1].stop()  # b2 dies
        after = await owners()
        for s in sessions:
            if before[s] != "b2":
                self.assertEqual(after[s], before[s], "a session on a healthy backend moved")
            else:
                self.assertNotEqual(after[s], "b2")

    async def test_post_body_and_headers_reach_backend(self):
        await self.start_lb()
        status, body = await http_request(self.lb.port, "POST", "/upload", b"hello world",
                                          headers={"Expect": "100-continue"})
        self.assertEqual(status, 200)
        self.assertTrue(body.endswith(b"|11"))
        raw = self.fakes[0].requests[-1]
        self.assertIn(b"X-Forwarded-For: 127.0.0.1", raw)
        self.assertIn(b"Connection: keep-alive", raw)  # LB asks the backend to keep the connection
        self.assertNotIn(b"Expect", raw)  # LB already has the whole body


class FailoverTest(ProxyTestCase):
    async def test_dead_backend_is_retried_and_skipped(self):
        await self.start_lb()
        await self.fakes[1].stop()  # b2 dies before the health checker notices
        counts = await self.send_many(10)
        self.assertNotIn("b2", counts)
        self.assertEqual(sum(counts.values()), 10)  # every request still got a 200
        self.assertFalse(self.backend("b2").healthy)

    async def test_backend_comes_back_after_restart(self):
        await self.start_lb()
        await self.fakes[1].stop()
        await self.send_many(3)
        self.assertFalse(self.backend("b2").healthy)

        await self.fakes[1].start()  # same port as before
        await asyncio.sleep(0.4)  # a few health check rounds
        self.assertTrue(self.backend("b2").healthy)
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
        self.stop_health_checks()  # so only the proxy can notice b1 is dead
        await self.fakes[0].stop()
        status, _ = await http_request(self.lb.port)
        self.assertEqual(status, 502)


class KeepAliveTest(ProxyTestCase):
    async def test_client_can_send_many_requests_on_one_connection(self):
        await self.start_lb()
        async with KeepAliveClient(self.lb.port) as client:
            names = []
            for _ in range(6):
                status, headers, body = await client.get("/")
                self.assertEqual(status, 200)
                self.assertEqual(headers["connection"], "keep-alive")
                names.append(body.split(b"|")[0])
        self.assertEqual(Counter(names), {b"b1": 2, b"b2": 2, b"b3": 2})

    async def test_http10_client_gets_connection_closed(self):
        await self.start_lb()
        reader, writer = await asyncio.open_connection("127.0.0.1", self.lb.port)
        writer.write(b"GET / HTTP/1.0\r\n\r\n")
        response = await reader.read()  # returns only because the LB closes the connection
        writer.close()
        self.assertIn(b"Connection: close", response)

    async def test_backend_connections_are_reused(self):
        await self.start_lb()
        await self.send_many(30)
        for fake in self.fakes:
            self.assertEqual(len(fake.requests), 10)
            self.assertEqual(fake.connections, 1)  # 10 requests, 1 TCP connection
        stats = self.lb.stats()
        self.assertEqual([b["connections_opened"] for b in stats["backends"]], [1, 1, 1])

    async def test_pool_size_zero_opens_a_connection_per_request(self):
        await self.start_lb(pool_size=0)
        await self.send_many(9)
        self.assertEqual([f.connections for f in self.fakes], [3, 3, 3])
        self.assertIn(b"Connection: close", self.fakes[0].requests[-1])

    async def test_chunked_response_is_passed_through(self):
        await self.start_lb()
        async with KeepAliveClient(self.lb.port) as client:
            status, headers, body = await client.get("/chunked")
            self.assertEqual(status, 200)
            self.assertEqual(body, b"5\r\nhello\r\n1\r\n \r\n5\r\nworld\r\n0\r\n\r\n")
            status, _, _ = await client.get("/")  # the connection is still in sync
            self.assertEqual(status, 200)

    async def test_backend_restart_does_not_break_pooled_connections(self):
        await self.start_lb()
        self.stop_health_checks()
        await self.send_many(3)  # every backend now has a parked connection
        await self.fakes[0].stop()
        await self.fakes[0].start()  # same port; the parked connection to b1 is now dead
        counts = await self.send_many(3)
        self.assertEqual(counts, {"b1": 1, "b2": 1, "b3": 1})
        self.assertTrue(self.backend("b1").healthy)
        self.assertEqual(self.backend("b1").failed_requests, 0)


    async def test_stale_pooled_connection_is_retried_on_a_fresh_one(self):
        await self.start_lb()
        self.stop_health_checks()
        self.fakes[0].drop_second_request = True
        counts = await self.send_many(6)  # b1 gets 2 requests; the 2nd hits a dying connection
        self.assertEqual(counts, {"b1": 2, "b2": 2, "b3": 2})
        self.assertEqual(self.fakes[0].connections, 2)  # it needed a fresh connection
        self.assertTrue(self.backend("b1").healthy)  # and was not blamed for it
        self.assertEqual(self.backend("b1").failed_requests, 0)


class ProtectionTest(ProxyTestCase):
    async def test_circuit_breaker_opens_and_recovers(self):
        await self.start_lb(circuit_breaker={"failure_threshold": 2, "cooldown": 0.3})
        self.fakes[1].status = 500  # b2 answers /health fine, but real requests fail
        counts = await self.send_many(12)
        self.assertEqual(counts[500], 2)  # b2 got 2 requests, then its circuit opened
        self.assertEqual(len(self.fakes[1].requests), 2)
        self.assertEqual(self.backend("b2").breaker.state, "open")
        self.assertTrue(self.backend("b2").healthy)  # the health check alone would not catch this

        self.fakes[1].status = 200  # b2 is fixed
        await asyncio.sleep(0.35)  # cooldown passes, one trial request will be allowed
        counts = await self.send_many(9)
        self.assertIn("b2", counts)
        self.assertEqual(self.backend("b2").breaker.state, "closed")

    async def test_rate_limit_returns_429(self):
        await self.start_lb(rate_limit={"requests_per_second": 1, "burst": 3})
        statuses = [(await http_request(self.lb.port))[0] for _ in range(5)]
        self.assertEqual(statuses, [200, 200, 200, 429, 429])
        status, _ = await http_request(self.lb.port, path="/lb/stats")
        self.assertEqual(status, 200)  # the LB's own pages are not limited
        self.assertEqual(self.lb.stats()["rate_limited"], 2)

    async def test_429_has_retry_after(self):
        await self.start_lb(rate_limit={"requests_per_second": 1, "burst": 1})
        async with KeepAliveClient(self.lb.port) as client:
            await client.get("/")
            status, headers, _ = await client.get("/")
        self.assertEqual(status, 429)
        self.assertEqual(headers["retry-after"], "1")


class EndpointTest(ProxyTestCase):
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
        self.assertTrue(all(b["circuit"] == "closed" for b in stats["backends"]))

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

    async def test_chunked_request_gives_411(self):
        await self.start_lb()
        reader, writer = await asyncio.open_connection("127.0.0.1", self.lb.port)
        writer.write(b"POST / HTTP/1.1\r\nTransfer-Encoding: chunked\r\n\r\n5\r\nhello\r\n0\r\n\r\n")
        response = await reader.read()
        writer.close()
        self.assertTrue(response.startswith(b"HTTP/1.1 411"))


if __name__ == "__main__":
    unittest.main()

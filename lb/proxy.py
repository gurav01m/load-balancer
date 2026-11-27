"""The load balancer itself: accept clients, pick a backend, pass bytes both ways.

Flow for one request:

    client --request--> LB  (read and buffer the full request)
                        LB  (rate limit check, then the algorithm picks a backend)
                        LB --request--> backend          (over a pooled keep-alive connection)
                        LB <--response headers-- backend
    client <--response-- LB <--response body-- backend  (streamed chunk by chunk)

Retry rule: if the backend fails before we have its response headers, nothing
has reached the client yet, so the same buffered request is retried on another
backend. Once we start answering the client it is too late to retry.

Keep-alive: both connections stay open for the next request when possible, so
a busy client and a busy backend don't pay for a new TCP handshake each time.
"""

import asyncio
import logging
import time
from pathlib import Path

from .algorithms import make_algorithm
from .backend import Backend
from .circuit_breaker import CircuitBreaker
from .config import Config
from .health import HealthChecker
from .httputil import (BadRequest, BadResponse, Request, build_response, copy_body, json_response,
                       read_request, read_response_head)
from .pool import ConnectionPool
from .rate_limit import RateLimiter

log = logging.getLogger("lb.proxy")

FIRST_REQUEST_TIMEOUT = 10.0  # a new client must send its first request within this time
STATS_PATH = "/lb/stats"
DASHBOARD_PATH = "/lb/dashboard"
DASHBOARD_HTML = (Path(__file__).parent / "static" / "dashboard.html").read_bytes()
STATS_PUBLISH_INTERVAL = 0.5


class BackendFailed(Exception):
    """The backend broke before we sent any response bytes to the client."""


class LoadBalancer:
    def __init__(self, config: Config, sock=None, worker_id: int = 0, shared_stats=None):
        self.config = config
        self.backends = config.backends
        breaker = config.circuit_breaker
        for b in self.backends:
            b.breaker = CircuitBreaker(breaker.failure_threshold, breaker.cooldown)
        self.pools = {
            b.name: ConnectionPool(b.host, b.port, config.pool_size, config.connect_timeout)
            for b in self.backends
        }
        self.algorithm = make_algorithm(config.algorithm, self.backends)
        self.health_checker = HealthChecker(self.backends, config.health_check)
        limit = config.rate_limit
        self.rate_limiter = RateLimiter(limit.requests_per_second, limit.burst) if limit else None
        self.total_requests = 0
        self.rate_limited = 0
        self.started_at = time.time()

        # Only set when running as one of several worker processes (see workers.py).
        self.sock = sock  # listening socket opened by the master process
        self.worker_id = worker_id
        self.shared_stats = shared_stats

        self._server = None
        self._tasks: list[asyncio.Task] = []

    # ---- start / stop -------------------------------------------------

    async def start(self) -> None:
        if self.sock is not None:
            self._server = await asyncio.start_server(self.handle_client, sock=self.sock)
        else:
            self._server = await asyncio.start_server(self.handle_client, self.config.host, self.config.port)
        self._tasks.append(asyncio.create_task(self.health_checker.run_forever()))
        if self.shared_stats is not None:
            self._tasks.append(asyncio.create_task(self._publish_stats_forever()))
        else:
            log.info(
                "listening on http://%s:%d using %s with %d backends",
                self.config.host, self.port, self.algorithm.name, len(self.backends),
            )

    @property
    def port(self) -> int:
        """The real port (useful when the config says port 0 = "any free port")."""
        return self._server.sockets[0].getsockname()[1]

    async def serve_forever(self) -> None:
        await self.start()
        async with self._server:
            await self._server.serve_forever()

    async def stop(self) -> None:
        for task in self._tasks:
            task.cancel()
        self._server.close()
        await self._server.wait_closed()
        for pool in self.pools.values():
            pool.clear()

    # ---- one client connection ----------------------------------------

    async def handle_client(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        """asyncio calls this once per client connection. With keep-alive, one
        connection can carry many requests, one after another."""
        client_ip = writer.get_extra_info("peername")[0]
        timeout = FIRST_REQUEST_TIMEOUT
        try:
            while True:
                request = await asyncio.wait_for(read_request(reader), timeout)
                if request is None:
                    break  # the client closed the connection
                keep_alive = await self.handle_request(request, writer, client_ip)
                await writer.drain()
                if not keep_alive:
                    break
                timeout = self.config.client_idle_timeout
        except BadRequest as e:
            writer.write(build_response(e.status, e.reason, f"{e}\n".encode()))
        except asyncio.IncompleteReadError:
            writer.write(build_response(400, "Bad Request", b"body shorter than Content-Length\n"))
        except (asyncio.TimeoutError, ConnectionError):
            pass  # idle too long, or the client went away; nothing useful to send
        except Exception:
            log.exception("unexpected error while handling a client")
        finally:
            writer.close()

    async def handle_request(self, request: Request, writer: asyncio.StreamWriter, client_ip: str) -> bool:
        """Answer one request. Returns True if the client connection can stay open."""
        keep_alive = request.wants_keep_alive()
        path = request.path.split("?", 1)[0]

        if path == STATS_PATH:
            writer.write(json_response(self.stats(), keep_alive))
            return keep_alive
        if path == DASHBOARD_PATH:
            writer.write(build_response(200, "OK", DASHBOARD_HTML, "text/html; charset=utf-8", keep_alive))
            return keep_alive

        if self.rate_limiter and not self.rate_limiter.allow(client_ip):
            self.rate_limited += 1
            retry_after = str(self.rate_limiter.retry_after(client_ip))
            writer.write(build_response(429, "Too Many Requests", b"rate limit exceeded\n",
                                        keep_alive=keep_alive, extra_headers={"Retry-After": retry_after}))
            return keep_alive

        self.total_requests += 1
        return await self.forward(request, writer, client_ip, keep_alive)

    # ---- talking to backends ------------------------------------------

    async def forward(self, request: Request, client_writer, client_ip: str, keep_alive: bool) -> bool:
        """Send the request to a backend, retrying on another one if it fails."""
        key = request.header(self.config.hash_header) or client_ip  # for consistent hashing
        tried: set[str] = set()
        for _ in range(1 + self.config.max_retries):
            candidates = [b for b in self.backends if b.name not in tried and b.available()]
            backend = self.algorithm.choose(candidates, key)
            if backend is None:
                break
            tried.add(backend.name)
            try:
                return await self._proxy_to(backend, request, client_writer, client_ip, keep_alive)
            except BackendFailed as e:
                backend.failed_requests += 1
                # Passive health check: stop using it now, don't wait for the
                # next active check. The health checker will add it back.
                backend.healthy = False
                backend.consecutive_successes = 0
                self.pools[backend.name].clear()
                log.warning("%s failed (%s), marked DOWN, retrying elsewhere", backend.name, e)

        if not tried:
            client_writer.write(build_response(503, "Service Unavailable", b"no available backends\n",
                                               keep_alive=keep_alive))
        else:
            client_writer.write(build_response(502, "Bad Gateway", b"all backends failed\n",
                                               keep_alive=keep_alive))
        return keep_alive

    async def _proxy_to(self, backend: Backend, request: Request, client_writer, client_ip: str,
                        keep_alive: bool) -> bool:
        pool = self.pools[backend.name]
        started = time.perf_counter()
        backend.active_connections += 1
        backend.total_requests += 1
        backend.breaker.on_dispatch()
        try:
            # Step 1: send the request and wait for the response headers.
            # Failing here is safe to retry: the client has seen nothing yet.
            try:
                reader, writer, head = await self._send_request(pool, request, client_ip)
            except BackendFailed:
                backend.breaker.record_failure()
                raise

            if head.status >= 500:
                backend.server_errors += 1
                backend.breaker.record_failure()
            else:
                backend.breaker.record_success()

            # Step 2: pass the response on. If the body only ends when the
            # backend closes the socket, the client can't find its end either,
            # so the client connection must be closed afterwards too.
            body_end_known = head.body_end_is_known(request.method)
            client_keep_alive = keep_alive and body_end_known
            try:
                client_writer.write(head.to_client_bytes(client_keep_alive))
                await copy_body(reader, client_writer, head, request.method, self.config.read_timeout)
            except BaseException:
                writer.close()  # half-copied response: this backend connection is unusable
                raise
            pool.release(reader, writer, reusable=body_end_known and head.backend_keeps_alive())

            backend.completed_requests += 1
            backend.total_response_ms += (time.perf_counter() - started) * 1000
            return client_keep_alive
        finally:
            backend.active_connections -= 1

    async def _send_request(self, pool: ConnectionPool, request: Request, client_ip: str):
        """Send the request and read the response headers. Raises BackendFailed."""
        for attempt in (1, 2):
            try:
                reader, writer, reused = await pool.acquire()
            except (OSError, asyncio.TimeoutError) as e:
                raise BackendFailed(f"connect: {e!r}")
            try:
                writer.write(request.to_backend_bytes(client_ip, keep_alive=pool.max_idle > 0))
                await writer.drain()
                head = await asyncio.wait_for(read_response_head(reader), self.config.read_timeout)
                if head is None:
                    raise ConnectionError("closed without a response")
                return reader, writer, head
            except (OSError, asyncio.TimeoutError, asyncio.IncompleteReadError, BadResponse) as e:
                writer.close()
                if reused and attempt == 1 and not isinstance(e, asyncio.TimeoutError):
                    # A parked connection that the backend had already closed (for
                    # example, it restarted). Not the backend's fault: drop the other
                    # parked connections too and try once more on a fresh one.
                    pool.clear()
                    continue
                raise BackendFailed(f"{e!r}")

    # ---- stats --------------------------------------------------------

    def local_stats(self) -> dict:
        backends = []
        for b in self.backends:
            info = b.to_dict()
            info["connections_opened"] = self.pools[b.name].opened
            backends.append(info)
        return {
            "algorithm": self.algorithm.name,
            "workers": self.config.workers,
            "uptime_seconds": round(time.time() - self.started_at, 1),
            "total_requests": self.total_requests,
            "rate_limited": self.rate_limited,
            "healthy_backends": sum(b.healthy for b in self.backends),
            "backends": backends,
        }

    def stats(self) -> dict:
        """With several workers, add up every worker's numbers (see workers.py)."""
        if self.shared_stats is None:
            return self.local_stats()
        self.shared_stats.publish(self.worker_id, self)
        return self.shared_stats.merged(self.local_stats())

    async def _publish_stats_forever(self) -> None:
        while True:
            self.shared_stats.publish(self.worker_id, self)
            await asyncio.sleep(STATS_PUBLISH_INTERVAL)

"""The load balancer itself: accept a client, pick a backend, pass bytes both ways.

Flow for one request:

    client --request--> LB  (read and buffer the full request)
                        LB  (algorithm picks a healthy backend)
                        LB --request--> backend
    client <--response-- LB <--response-- backend  (streamed chunk by chunk)

If the chosen backend cannot be reached, or closes the socket before sending
anything, the LB marks it down and retries the same buffered request on
another backend. Once response bytes reach the client it is too late to retry.
"""

import asyncio
import logging
import time
from pathlib import Path

from .algorithms import make_algorithm
from .backend import Backend
from .config import Config
from .health import HealthChecker
from .httputil import BadRequest, Request, build_response, json_response, read_request

log = logging.getLogger("lb.proxy")

CHUNK_SIZE = 64 * 1024
CLIENT_READ_TIMEOUT = 10.0
STATS_PATH = "/lb/stats"
DASHBOARD_PATH = "/lb/dashboard"
DASHBOARD_HTML = (Path(__file__).parent / "static" / "dashboard.html").read_bytes()


class BackendFailed(Exception):
    """The backend broke before we sent any response bytes to the client."""


class LoadBalancer:
    def __init__(self, config: Config):
        self.config = config
        self.backends = config.backends
        self.algorithm = make_algorithm(config.algorithm)
        self.health_checker = HealthChecker(self.backends, config.health_check)
        self.total_requests = 0
        self.started_at = time.time()
        self._server = None
        self._health_task = None

    # ---- start / stop -------------------------------------------------

    async def start(self) -> None:
        self._server = await asyncio.start_server(self.handle_client, self.config.host, self.config.port)
        self._health_task = asyncio.create_task(self.health_checker.run_forever())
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
        self._health_task.cancel()
        self._server.close()
        await self._server.wait_closed()

    # ---- per client ---------------------------------------------------

    def healthy_backends(self) -> list[Backend]:
        return [b for b in self.backends if b.healthy]

    async def handle_client(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        """asyncio calls this once for every new client connection."""
        client_ip = writer.get_extra_info("peername")[0]
        try:
            request = await asyncio.wait_for(read_request(reader), CLIENT_READ_TIMEOUT)
            if request is None:
                return
            if request.path == STATS_PATH:
                writer.write(json_response(self.stats()))
            elif request.path == DASHBOARD_PATH:
                writer.write(build_response(200, "OK", DASHBOARD_HTML, "text/html; charset=utf-8"))
            else:
                self.total_requests += 1
                await self.forward(request, writer, client_ip)
            await writer.drain()
        except (BadRequest, asyncio.IncompleteReadError) as e:
            writer.write(build_response(400, "Bad Request", f"{e}\n".encode()))
        except (asyncio.TimeoutError, ConnectionError):
            pass  # client was too slow or went away; nothing useful to send
        except Exception:
            log.exception("unexpected error while handling a client")
        finally:
            writer.close()

    async def forward(self, request: Request, client_writer: asyncio.StreamWriter, client_ip: str) -> None:
        """Send the request to a backend, retrying on another one if it fails."""
        tried: list[Backend] = []
        for _ in range(1 + self.config.max_retries):
            candidates = [b for b in self.healthy_backends() if b not in tried]
            backend = self.algorithm.choose(candidates)
            if backend is None:
                break
            tried.append(backend)
            try:
                await self._proxy_to(backend, request, client_writer, client_ip)
                return
            except BackendFailed as e:
                backend.failed_requests += 1
                # Passive health check: stop using it now, don't wait for the
                # next active check. The health checker will add it back.
                backend.healthy = False
                backend.consecutive_successes = 0
                log.warning("%s failed (%s), marked DOWN, retrying elsewhere", backend.name, e)

        if not tried:
            client_writer.write(build_response(503, "Service Unavailable", b"no healthy backends\n"))
        else:
            client_writer.write(build_response(502, "Bad Gateway", b"all backends failed\n"))

    async def _proxy_to(self, backend: Backend, request: Request, client_writer, client_ip: str) -> None:
        # Step 1: connect and get the first bytes back. Any failure here is
        # safe to retry, because the client has not seen anything yet.
        started = time.perf_counter()
        try:
            b_reader, b_writer = await asyncio.wait_for(
                asyncio.open_connection(backend.host, backend.port), self.config.connect_timeout
            )
        except (OSError, asyncio.TimeoutError) as e:
            raise BackendFailed(f"connect: {e!r}")

        backend.active_connections += 1
        backend.total_requests += 1
        try:
            try:
                b_writer.write(request.to_backend_bytes(client_ip))
                await b_writer.drain()
                first = await asyncio.wait_for(b_reader.read(CHUNK_SIZE), self.config.read_timeout)
            except (OSError, asyncio.TimeoutError) as e:
                raise BackendFailed(f"read: {e!r}")
            if not first:
                raise BackendFailed("closed without a response")

            # Step 2: stream the rest of the response to the client as it
            # arrives, so big responses never have to fit in memory.
            client_writer.write(first)
            while chunk := await b_reader.read(CHUNK_SIZE):
                client_writer.write(chunk)
                await client_writer.drain()
            backend.completed_requests += 1
            backend.total_response_ms += (time.perf_counter() - started) * 1000
        finally:
            backend.active_connections -= 1
            b_writer.close()

    # ---- stats --------------------------------------------------------

    def stats(self) -> dict:
        return {
            "algorithm": self.algorithm.name,
            "uptime_seconds": round(time.time() - self.started_at, 1),
            "total_requests": self.total_requests,
            "healthy_backends": len(self.healthy_backends()),
            "backends": [b.to_dict() for b in self.backends],
        }

"""Active health checks.

Every few seconds, send GET /health to every backend at the same time.
A backend that fails `unhealthy_threshold` checks in a row is taken out of
rotation; once it passes `healthy_threshold` checks in a row it is put back.
Thresholds stop one slow reply from flapping a backend in and out.
"""

import asyncio
import logging

from .backend import Backend
from .config import HealthCheckConfig

log = logging.getLogger("lb.health")


class HealthChecker:
    def __init__(self, backends: list[Backend], config: HealthCheckConfig):
        self.backends = backends
        self.config = config

    async def check_one(self, backend: Backend) -> bool:
        """True if the backend answered the health URL with status 200 in time."""
        try:
            return await asyncio.wait_for(self._probe(backend), self.config.timeout)
        except (OSError, asyncio.TimeoutError):
            return False

    async def _probe(self, backend: Backend) -> bool:
        reader, writer = await asyncio.open_connection(backend.host, backend.port)
        try:
            writer.write(
                f"GET {self.config.path} HTTP/1.1\r\n"
                f"Host: {backend.address}\r\n"
                "Connection: close\r\n\r\n".encode()
            )
            await writer.drain()
            status_line = await reader.readline()  # e.g. b"HTTP/1.1 200 OK\r\n"
        finally:
            writer.close()
        parts = status_line.split()
        return len(parts) >= 2 and parts[1] == b"200"

    def record(self, backend: Backend, ok: bool) -> None:
        """Update a backend's counters after one check and flip its state if needed."""
        if ok:
            backend.consecutive_failures = 0
            backend.consecutive_successes += 1
            if not backend.healthy and backend.consecutive_successes >= self.config.healthy_threshold:
                backend.healthy = True
                log.info("%s is back UP, adding it to rotation", backend.name)
        else:
            backend.consecutive_successes = 0
            backend.consecutive_failures += 1
            if backend.healthy and backend.consecutive_failures >= self.config.unhealthy_threshold:
                backend.healthy = False
                log.warning("%s is DOWN, removing it from rotation", backend.name)

    async def run_once(self) -> None:
        # gather() runs all checks at the same time, so one slow backend
        # does not delay the checks of the others.
        results = await asyncio.gather(*(self.check_one(b) for b in self.backends))
        for backend, ok in zip(self.backends, results):
            self.record(backend, ok)

    async def run_forever(self) -> None:
        while True:
            await self.run_once()
            await asyncio.sleep(self.config.interval)

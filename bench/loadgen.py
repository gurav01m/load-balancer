"""Load generator for the benchmark.

Two kinds of client:
  - "close":      a new TCP connection for every request (like v1 of the LB)
  - "keep-alive": one connection per client, reused for all of its requests

A single Python process can only generate so much load, so measure() can
spread the clients over several processes. They all wait for the same start
time, so throughput = total requests / (last finish - common start).
"""

import asyncio
import math
import statistics
import time
from collections import Counter
from concurrent.futures import ProcessPoolExecutor

REQUEST_CLOSE = b"GET / HTTP/1.1\r\nHost: bench\r\nConnection: close\r\n\r\n"
REQUEST_KEEP_ALIVE = b"GET / HTTP/1.1\r\nHost: bench\r\n\r\n"


def backend_name(head: bytes) -> str:
    """'backend-1' for a 200 answer, 'error' otherwise."""
    if head.split(b" ", 2)[1] != b"200":
        return "error"
    for line in head.split(b"\r\n"):
        if line.lower().startswith(b"x-backend:"):
            return line.split(b":", 1)[1].strip().decode()
    return "unknown"


class WorkQueue:
    """Shared request counter: whichever client is free takes the next request,
    so a client stuck behind slow responses doesn't hold up the whole run."""

    def __init__(self, total: int):
        self.remaining = total

    def take(self) -> bool:
        if self.remaining <= 0:
            return False
        self.remaining -= 1
        return True


async def close_client(port: int, work: WorkQueue, latencies: list, served_by: Counter) -> None:
    while work.take():
        started = time.perf_counter()
        try:
            reader, writer = await asyncio.open_connection("127.0.0.1", port)
            writer.write(REQUEST_CLOSE)
            await writer.drain()
            response = await reader.read()  # the server closes when done
            writer.close()
            name = backend_name(response.partition(b"\r\n\r\n")[0])
        except (OSError, IndexError):
            name = "error"
        latencies.append((time.perf_counter() - started) * 1000)
        served_by[name] += 1


async def keep_alive_client(port: int, work: WorkQueue, latencies: list, served_by: Counter) -> None:
    reader = writer = None
    while work.take():
        started = time.perf_counter()
        try:
            if writer is None:
                reader, writer = await asyncio.open_connection("127.0.0.1", port)
            writer.write(REQUEST_KEEP_ALIVE)
            await writer.drain()
            head = await reader.readuntil(b"\r\n\r\n")
            length = 0
            for line in head.split(b"\r\n"):
                if line.lower().startswith(b"content-length:"):
                    length = int(line.split(b":")[1])
            await reader.readexactly(length)
            name = backend_name(head)
            if b"connection: close" in head.lower():
                writer.close()
                writer = None
        except (OSError, asyncio.IncompleteReadError, IndexError):
            name = "error"
            if writer is not None:
                writer.close()
            writer = None
        latencies.append((time.perf_counter() - started) * 1000)
        served_by[name] += 1
    if writer is not None:
        writer.close()


async def _load(port: int, total: int, concurrency: int, keep_alive: bool) -> tuple[list, Counter]:
    latencies: list[float] = []
    served_by: Counter = Counter()
    client = keep_alive_client if keep_alive else close_client
    work = WorkQueue(total)
    await asyncio.gather(*(client(port, work, latencies, served_by) for _ in range(concurrency)))
    return latencies, served_by


def _load_process(port: int, total: int, concurrency: int, keep_alive: bool, start_at: float):
    """Runs in a child process: wait for the common start time, run the load, report back."""
    time.sleep(max(0.0, start_at - time.time()))
    latencies, served_by = asyncio.run(_load(port, total, concurrency, keep_alive))
    return latencies, dict(served_by), time.time()


def measure(port: int, total: int, concurrency: int, keep_alive: bool = False, processes: int = 1) -> dict:
    if processes == 1:
        started = time.perf_counter()
        latencies, served_by = asyncio.run(_load(port, total, concurrency, keep_alive))
        return summarize(latencies, served_by, time.perf_counter() - started)

    start_at = time.time() + 1.5  # time for every child process to boot
    with ProcessPoolExecutor(processes) as pool:
        futures = [
            pool.submit(_load_process, port, total // processes, concurrency // processes, keep_alive, start_at)
            for _ in range(processes)
        ]
        results = [f.result() for f in futures]
    latencies = [x for r in results for x in r[0]]
    served_by = sum((Counter(r[1]) for r in results), Counter())
    return summarize(latencies, served_by, max(r[2] for r in results) - start_at)


def percentile(sorted_values: list[float], p: float) -> float:
    index = max(0, math.ceil(p / 100 * len(sorted_values)) - 1)
    return sorted_values[index]


def summarize(latencies: list[float], served_by: Counter, elapsed: float) -> dict:
    values = sorted(latencies)
    return {
        "requests": len(values),
        "errors": served_by.get("error", 0),
        "throughput": len(values) / elapsed,
        "avg": statistics.mean(values),
        "p50": percentile(values, 50),
        "p95": percentile(values, 95),
        "p99": percentile(values, 99),
        "served_by": dict(served_by),
    }

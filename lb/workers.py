"""Running the load balancer on several CPU cores.

One Python process can only keep one CPU core busy (the GIL). To use more
cores we copy what nginx does: the master process opens the listening socket
and then forks N worker processes. Each worker runs its own event loop and
calls accept() on that same socket; the kernel hands every new connection to
one of the waiting workers.

Each worker has its own counters, so /lb/stats from one worker would show only
part of the traffic. SharedStats fixes that with a table in shared memory:
one row per worker, written only by that worker (so no locks are needed), and
read by whichever worker answers /lb/stats.
"""

import asyncio
import logging
import multiprocessing
import os
import signal
import socket
import sys

from .config import Config
from .proxy import LoadBalancer

log = logging.getLogger("lb.workers")

WORKER_FIELDS = ("alive", "total_requests", "rate_limited")
BACKEND_FIELDS = (
    "total_requests", "active_connections", "failed_requests", "server_errors",
    "completed_requests", "total_response_ms", "healthy", "circuit_open", "connections_opened",
)
SUMMED_FIELDS = (
    "total_requests", "active_connections", "failed_requests", "server_errors", "connections_opened",
)


class SharedStats:
    def __init__(self, workers: int, n_backends: int):
        self.workers = workers
        self.row_size = len(WORKER_FIELDS) + n_backends * len(BACKEND_FIELDS)
        # RawArray is plain shared memory without a lock. It is created before
        # the fork, so every worker process sees the same memory.
        self.table = multiprocessing.RawArray("d", workers * self.row_size)

    def publish(self, worker_id: int, lb: LoadBalancer) -> None:
        """Write this worker's current numbers into its own row."""
        values = [1, lb.total_requests, lb.rate_limited]
        for b in lb.backends:
            values += [
                b.total_requests, b.active_connections, b.failed_requests, b.server_errors,
                b.completed_requests, b.total_response_ms, 1 if b.healthy else 0,
                0 if b.breaker.state == "closed" else 1, lb.pools[b.name].opened,
            ]
        start = worker_id * self.row_size
        self.table[start:start + len(values)] = values

    def merged(self, local: dict) -> dict:
        """Combine all workers' rows into one stats dict, shaped like LoadBalancer.local_stats()."""
        rows = [self.table[w * self.row_size:(w + 1) * self.row_size] for w in range(self.workers)]
        rows = [row for row in rows if row[0] == 1]  # skip workers that haven't published yet

        def column(backend_index: int, field: str) -> list[float]:
            offset = len(WORKER_FIELDS) + backend_index * len(BACKEND_FIELDS) + BACKEND_FIELDS.index(field)
            return [row[offset] for row in rows]

        backends = []
        for i, info in enumerate(local["backends"]):
            merged = dict(info)
            for field in SUMMED_FIELDS:
                merged[field] = int(sum(column(i, field)))
            completed = sum(column(i, "completed_requests"))
            merged["avg_response_ms"] = round(sum(column(i, "total_response_ms")) / completed, 1) if completed else 0.0
            merged["healthy"] = all(column(i, "healthy"))  # UP only when every worker agrees
            merged["circuit"] = "open" if any(column(i, "circuit_open")) else "closed"
            backends.append(merged)

        return {
            **local,
            "total_requests": int(sum(row[1] for row in rows)),
            "rate_limited": int(sum(row[2] for row in rows)),
            "healthy_backends": sum(b["healthy"] for b in backends),
            "backends": backends,
        }


def run_workers(config: Config) -> None:
    """Master process: open the socket, fork the workers, wait for them."""
    sock = socket.create_server((config.host, config.port), backlog=1024)
    shared = SharedStats(config.workers, len(config.backends))

    # "fork" makes each child a copy of this process, including the open
    # socket and the shared memory. (Linux and macOS only.)
    context = multiprocessing.get_context("fork")
    workers = [
        context.Process(target=_worker_main, args=(config, sock, i, shared, os.getpid()), name=f"worker-{i}")
        for i in range(config.workers)
    ]
    for worker in workers:
        worker.start()
    sock.close()  # the master never accepts connections itself
    log.info("listening on http://%s:%d using %s with %d backends and %d workers",
             config.host, config.port, config.algorithm, len(config.backends), config.workers)

    # Turn SIGTERM (e.g. from `kill` or Docker) into a normal exit, so the
    # finally block below still stops the workers.
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    try:
        for worker in workers:
            worker.join()
    except KeyboardInterrupt:
        pass
    finally:
        for worker in workers:
            if worker.is_alive():
                worker.terminate()
        for worker in workers:
            worker.join()


def _worker_main(config: Config, sock: socket.socket, worker_id: int, shared: SharedStats,
                 master_pid: int) -> None:
    async def serve_while_master_lives():
        lb = LoadBalancer(config, sock, worker_id, shared)
        await lb.start()
        # If the master is killed with SIGKILL it can't stop us, and we would
        # keep holding the port forever. When a parent dies, the child gets a
        # new parent, so a changed parent pid means "master is gone".
        while os.getppid() == master_pid:
            await asyncio.sleep(1)
        await lb.stop()

    try:
        asyncio.run(serve_while_master_lives())
    except KeyboardInterrupt:
        pass  # Ctrl+C reaches every process in the terminal; exit quietly

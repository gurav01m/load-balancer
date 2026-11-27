"""Benchmark:  python3 bench/benchmark.py

Experiment 1 - algorithms with one slow server.
    backend-1 and backend-2 answer in ~20 ms, backend-3 takes ~200 ms.
    Each algorithm gets the same load; we measure throughput and latency.

Experiment 2 - proxy overhead.
    One client, one request at a time, backends with no delay: calling a
    backend directly vs going through the load balancer.

Experiment 3 - connection reuse.
    New TCP connections everywhere (v1) vs pooled backend connections vs
    pooling plus keep-alive clients.

Experiment 4 - worker processes.
    The same keep-alive load with 1, 2, 3 and 4 worker processes.

Writes bench/results.md, bench/results.svg and bench/scaling.svg.
"""

import argparse
import json
import os
import platform
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from charts import algorithms_svg, scaling_svg
from loadgen import measure

ROOT = Path(__file__).resolve().parent.parent
OUT_DIR = ROOT / "bench"
LB_PORT = 9080
SLOW_SETUP = [  # name, port, weight, delay in seconds
    ("backend-1", 9001, 3, 0.02),
    ("backend-2", 9002, 3, 0.02),
    ("backend-3", 9003, 1, 0.20),
]
FAST_SETUP = [(f"backend-{i}", 9000 + i, 1, 0.0) for i in range(1, 7)]
ALGORITHMS = ["round_robin", "weighted", "least_connections"]


# ---- process helpers ---------------------------------------------------

def start_backends(setup: list) -> list[subprocess.Popen]:
    procs = [
        subprocess.Popen([sys.executable, str(ROOT / "demo" / "backend.py"), "--port", str(port),
                          "--name", name, "--delay", str(delay)], stdout=subprocess.DEVNULL)
        for name, port, _, delay in setup
    ]
    for _, port, _, _ in setup:
        wait_for_port(port)
    return procs


def start_lb(tmp: Path, setup: list, **settings) -> subprocess.Popen:
    config = {
        "listen": {"host": "127.0.0.1", "port": LB_PORT},
        "backends": [{"name": n, "port": p, "weight": w} for n, p, w, _ in setup],
        "health_check": {"interval": 1.0},
        **settings,
    }
    path = tmp / "config.json"
    path.write_text(json.dumps(config))
    proc = subprocess.Popen([sys.executable, "-m", "lb", "--config", str(path)],
                            cwd=ROOT, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    wait_for_port(LB_PORT)
    return proc


def stop(procs: list[subprocess.Popen]) -> None:
    for p in procs:
        p.terminate()
    for p in procs:
        p.wait()


def wait_for_port(port: int, timeout: float = 10.0) -> None:
    import socket
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            socket.create_connection(("127.0.0.1", port), timeout=0.2).close()
            return
        except OSError:
            time.sleep(0.05)
    raise RuntimeError(f"nothing listening on port {port}")


def median_run(runs: int, run) -> dict:
    """Run a measurement several times and keep the one with the median throughput.
    On a laptop, other programs and CPU frequency changes make single runs noisy."""
    results = sorted((run() for _ in range(runs)), key=lambda r: r["throughput"])
    return results[len(results) // 2]


def show(label: str, r: dict) -> None:
    print(f"  {label:<28} {r['throughput']:9.0f} req/s   avg {r['avg']:7.2f} ms   "
          f"p95 {r['p95']:7.2f} ms   errors {r['errors']}")


# ---- experiments -------------------------------------------------------

def experiment_algorithms(tmp: Path, total: int, concurrency: int) -> dict:
    results = {}
    backends = start_backends(SLOW_SETUP)
    try:
        for algorithm in ALGORITHMS:
            lb = start_lb(tmp, SLOW_SETUP, algorithm=algorithm)
            try:
                measure(LB_PORT, 30, 5)  # warm up
                results[algorithm] = measure(LB_PORT, total, concurrency)
            finally:
                stop([lb])
            show(algorithm, results[algorithm])
    finally:
        stop(backends)
    return results


def experiment_overhead(tmp: Path, total: int) -> dict:
    setup = FAST_SETUP[:3]
    backends = start_backends(setup)
    try:
        lb = start_lb(tmp, setup)
        try:
            measure(LB_PORT, 30, 1)
            direct = measure(setup[0][1], total, 1)
            via_lb = measure(LB_PORT, total, 1)
        finally:
            stop([lb])
    finally:
        stop(backends)
    show("direct to backend", direct)
    show("through LB", via_lb)
    return {"direct": direct, "via_lb": via_lb}


KEEP_ALIVE_MODES = {  # label -> (LB settings, clients use keep-alive?)
    "no reuse (v1)": ({"pool_size": 0}, False),
    "backend pool": ({"pool_size": 100}, False),
    "pool + client": ({"pool_size": 100}, True),
}


def experiment_keep_alive(tmp: Path, total: int) -> dict:
    setup = FAST_SETUP[:3]
    results = {}
    backends = start_backends(setup)
    try:
        for label, (settings, client_keep_alive) in KEEP_ALIVE_MODES.items():
            lb = start_lb(tmp, setup, **settings)
            try:
                measure(LB_PORT, 200, 10, client_keep_alive)
                results[label] = median_run(3, lambda: measure(LB_PORT, total, 32, client_keep_alive, processes=2))
            finally:
                stop([lb])
            show(label, results[label])
    finally:
        stop(backends)
    return results


def experiment_workers(tmp: Path, total: int, client_processes: int) -> dict:
    results = {}
    backends = start_backends(FAST_SETUP)
    try:
        for workers in (1, 2, 3, 4):
            lb = start_lb(tmp, FAST_SETUP, pool_size=100, workers=workers)
            try:
                time.sleep(0.5)  # let every worker start
                label = f"{workers} worker" + ("s" if workers > 1 else "")
                results[label] = median_run(
                    3, lambda: measure(LB_PORT, total, 16 * client_processes, True, processes=client_processes))
            finally:
                stop([lb])
            show(label, results[label])
    finally:
        stop(backends)
    return results


# ---- report ------------------------------------------------------------

def write_markdown(algos, overhead, keep_alive, workers, args) -> None:
    names = [b[0] for b in SLOW_SETUP]
    rr, lc = algos["round_robin"], algos["least_connections"]
    d, v = overhead["direct"], overhead["via_lb"]
    ka = list(keep_alive.values())
    w = list(workers.values())
    lines = [
        "# Benchmark results",
        "",
        f"Generated by `python3 bench/benchmark.py` on {time.strftime('%Y-%m-%d')}: "
        f"{platform.system()} {platform.machine()}, {os.cpu_count()} CPU cores, Python {platform.python_version()}. "
        "Clients, load balancer and backends all run on this one machine, so they compete for the same CPU.",
        "",
        "## Experiment 1: algorithms with one slow server",
        "",
        f"{args.requests} requests, {args.concurrency} concurrent clients. backend-1 and backend-2 take ~20 ms "
        "(weight 3), backend-3 takes ~200 ms (weight 1).",
        "",
        "| Algorithm | Throughput (req/s) | Avg (ms) | p50 (ms) | p95 (ms) | p99 (ms) | "
        + " | ".join(f"{n} share" for n in names) + " | Errors |",
        "|---" * (7 + len(names)) + "|",
    ]
    for algorithm, r in algos.items():
        shares = " | ".join(f"{100 * r['served_by'].get(n, 0) / r['requests']:.0f}%" for n in names)
        lines.append(f"| {algorithm} | {r['throughput']:.1f} | {r['avg']:.1f} | {r['p50']:.1f} | "
                     f"{r['p95']:.1f} | {r['p99']:.1f} | {shares} | {r['errors']} |")
    lines += [
        "",
        f"**What this shows:** round robin sends a third of the traffic to the slow server, so a third of the "
        f"clients wait 200 ms. Least connections was never told that backend-3 is slow: its requests stay open "
        f"longer, so it always has more active connections and gets picked less. That gave "
        f"{100 * (lc['throughput'] / rr['throughput'] - 1):.0f}% more throughput than round robin. Weighted round "
        "robin gets a similar result, but only because the weights were set by hand.",
        "",
        "p95 is about 200 ms for every algorithm because each one still sends more than 5% of requests to the "
        "slow server; the difference shows in the average and the throughput.",
        "",
        "![Algorithm charts](results.svg)",
        "",
        "## Experiment 2: proxy overhead",
        "",
        f"{d['requests']} requests, one at a time, backends with no delay, a new client connection each time.",
        "",
        "| Path | Avg (ms) | p50 (ms) | p95 (ms) |",
        "|---|---|---|---|",
        f"| Client -> backend | {d['avg']:.2f} | {d['p50']:.2f} | {d['p95']:.2f} |",
        f"| Client -> load balancer -> backend | {v['avg']:.2f} | {v['p50']:.2f} | {v['p95']:.2f} |",
        "",
        f"The load balancer adds about **{v['avg'] - d['avg']:.2f} ms** per request.",
        "",
        "## Experiment 3: connection reuse",
        "",
        f"{args.keep_alive_requests} requests from 32 clients (2 processes), 3 backends with no delay. "
        "Each row is the median of 3 runs.",
        "",
        "| Mode | Throughput (req/s) | Avg (ms) | p95 (ms) | Errors |",
        "|---|---|---|---|---|",
    ]
    for label, r in keep_alive.items():
        lines.append(f"| {label} | {r['throughput']:.0f} | {r['avg']:.2f} | {r['p95']:.2f} | {r['errors']} |")
    lines += [
        "",
        f"Reusing backend connections gave {ka[1]['throughput'] / ka[0]['throughput']:.1f}x the throughput of "
        f"opening a new one for every request; keep-alive clients on top of that gave "
        f"{ka[2]['throughput'] / ka[0]['throughput']:.1f}x. Every saved TCP handshake is a round trip and "
        "kernel work on both sides.",
        "",
        "## Experiment 4: worker processes",
        "",
        f"{args.worker_requests} keep-alive requests from {16 * args.client_processes} clients "
        f"({args.client_processes} processes), 6 backends with no delay. Each row is the median of 3 runs.",
        "",
        "| Workers | Throughput (req/s) | Avg (ms) | p95 (ms) | Errors |",
        "|---|---|---|---|---|",
    ]
    for label, r in workers.items():
        lines.append(f"| {label} | {r['throughput']:.0f} | {r['avg']:.2f} | {r['p95']:.2f} | {r['errors']} |")
    lines += [
        "",
        f"Going from 1 to {len(w)} workers raised throughput {w[-1]['throughput'] / w[0]['throughput']:.1f}x. "
        "It is less than linear because the client processes and the 6 Python backends run on the same "
        "machine and need CPU too; with one worker, the load balancer process sits at about 100% of one core, "
        "so it is the bottleneck that extra workers remove.",
        "",
        "![Connection reuse and worker charts](scaling.svg)",
        "",
    ]
    (OUT_DIR / "results.md").write_text("\n".join(lines))


def main() -> None:
    parser = argparse.ArgumentParser(description="Benchmark the load balancer")
    parser.add_argument("--requests", type=int, default=600, help="experiment 1")
    parser.add_argument("--concurrency", type=int, default=20, help="experiment 1")
    parser.add_argument("--keep-alive-requests", type=int, default=8000, help="experiment 3")
    parser.add_argument("--worker-requests", type=int, default=48000, help="experiment 4")
    parser.add_argument("--client-processes", type=int, default=6, help="experiment 4")
    args = parser.parse_args()

    with tempfile.TemporaryDirectory() as tmp_name:
        tmp = Path(tmp_name)
        print(f"Experiment 1: {args.requests} requests, {args.concurrency} concurrent, backend-3 is slow")
        algos = experiment_algorithms(tmp, args.requests, args.concurrency)
        print("\nExperiment 2: proxy overhead (1 client, no backend delay)")
        overhead = experiment_overhead(tmp, 300)
        print("\nExperiment 3: connection reuse")
        keep_alive = experiment_keep_alive(tmp, args.keep_alive_requests)
        print("\nExperiment 4: worker processes")
        workers = experiment_workers(tmp, args.worker_requests, args.client_processes)

    write_markdown(algos, overhead, keep_alive, workers, args)
    (OUT_DIR / "results.svg").write_text(algorithms_svg(algos, [b[0] for b in SLOW_SETUP], "backend-3"))
    (OUT_DIR / "scaling.svg").write_text(scaling_svg(keep_alive, workers))
    print(f"\nWrote {OUT_DIR / 'results.md'}, results.svg and scaling.svg")


if __name__ == "__main__":
    main()

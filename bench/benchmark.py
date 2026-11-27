"""Benchmark:  python3 bench/benchmark.py

Experiment 1 - algorithms with one slow server.
    backend-1 and backend-2 answer in ~20 ms, backend-3 takes ~200 ms
    (think: an old machine, or one that is busy). Each algorithm gets the
    same load, and we measure throughput and latency percentiles.

Experiment 2 - proxy overhead.
    One client, one request at a time, backends with no delay. Compares
    calling a backend directly with going through the load balancer.

Writes bench/results.md (tables) and bench/results.svg (charts).
"""

import argparse
import asyncio
import json
import math
import socket
import statistics
import subprocess
import sys
import tempfile
import time
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
OUT_DIR = ROOT / "bench"
LB_PORT = 9080
BACKENDS = [  # name, port, weight, delay in seconds
    ("backend-1", 9001, 3, 0.02),
    ("backend-2", 9002, 3, 0.02),
    ("backend-3", 9003, 1, 0.20),
]
ALGORITHMS = ["round_robin", "weighted", "least_connections"]


# ---- process helpers ---------------------------------------------------

def start_backends(delays: bool) -> list[subprocess.Popen]:
    procs = []
    for name, port, _, delay in BACKENDS:
        procs.append(subprocess.Popen(
            [sys.executable, str(ROOT / "demo" / "backend.py"), "--port", str(port),
             "--name", name, "--delay", str(delay if delays else 0)],
            stdout=subprocess.DEVNULL,
        ))
    for _, port, _, _ in BACKENDS:
        wait_for_port(port)
    return procs


def start_lb(algorithm: str, config_path: Path) -> subprocess.Popen:
    config = {
        "listen": {"host": "127.0.0.1", "port": LB_PORT},
        "algorithm": algorithm,
        "backends": [{"name": n, "port": p, "weight": w} for n, p, w, _ in BACKENDS],
        "health_check": {"interval": 1.0},
    }
    config_path.write_text(json.dumps(config))
    proc = subprocess.Popen([sys.executable, "-m", "lb", "--config", str(config_path)],
                            cwd=ROOT, stderr=subprocess.DEVNULL)
    wait_for_port(LB_PORT)
    return proc


def stop(procs: list[subprocess.Popen]) -> None:
    for p in procs:
        p.terminate()
    for p in procs:
        p.wait()


def wait_for_port(port: int, timeout: float = 10.0) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            socket.create_connection(("127.0.0.1", port), timeout=0.2).close()
            return
        except OSError:
            time.sleep(0.05)
    raise RuntimeError(f"nothing listening on port {port}")


# ---- load generator ----------------------------------------------------

async def one_request(port: int) -> tuple[float, str]:
    """Returns (latency in ms, name of the backend that answered or 'error')."""
    started = time.perf_counter()
    try:
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        writer.write(b"GET / HTTP/1.1\r\nHost: bench\r\nConnection: close\r\n\r\n")
        await writer.drain()
        response = await reader.read()
        writer.close()
    except OSError:
        return (time.perf_counter() - started) * 1000, "error"
    latency = (time.perf_counter() - started) * 1000
    if not response.startswith(b"HTTP/1.") or response.split()[1] != b"200":
        return latency, "error"
    for line in response.split(b"\r\n"):
        if line.lower().startswith(b"x-backend:"):
            return latency, line.split(b":", 1)[1].strip().decode()
    return latency, "unknown"


async def run_load(port: int, total: int, concurrency: int) -> dict:
    latencies: list[float] = []
    served_by: Counter = Counter()
    remaining = total

    async def client():
        nonlocal remaining
        while remaining > 0:
            remaining -= 1
            latency, backend = await one_request(port)
            latencies.append(latency)
            served_by[backend] += 1

    started = time.perf_counter()
    await asyncio.gather(*(client() for _ in range(concurrency)))
    elapsed = time.perf_counter() - started
    return summarize(latencies, served_by, elapsed)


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


# ---- experiments -------------------------------------------------------

def experiment_algorithms(total: int, concurrency: int, tmp: Path) -> dict:
    results = {}
    backends = start_backends(delays=True)
    try:
        for algorithm in ALGORITHMS:
            lb = start_lb(algorithm, tmp / f"{algorithm}.json")
            try:
                asyncio.run(run_load(LB_PORT, 30, 5))  # warm up
                results[algorithm] = asyncio.run(run_load(LB_PORT, total, concurrency))
            finally:
                stop([lb])
            r = results[algorithm]
            print(f"  {algorithm:<18} {r['throughput']:7.1f} req/s   avg {r['avg']:6.1f} ms   "
                  f"p95 {r['p95']:6.1f} ms   errors {r['errors']}")
    finally:
        stop(backends)
    return results


def experiment_overhead(total: int, tmp: Path) -> dict:
    backends = start_backends(delays=False)
    try:
        lb = start_lb("round_robin", tmp / "overhead.json")
        try:
            asyncio.run(run_load(LB_PORT, 30, 1))
            direct = asyncio.run(run_load(BACKENDS[0][1], total, 1))
            via_lb = asyncio.run(run_load(LB_PORT, total, 1))
        finally:
            stop([lb])
    finally:
        stop(backends)
    print(f"  direct to backend   avg {direct['avg']:.2f} ms   p95 {direct['p95']:.2f} ms")
    print(f"  through LB          avg {via_lb['avg']:.2f} ms   p95 {via_lb['p95']:.2f} ms")
    return {"direct": direct, "via_lb": via_lb}


# ---- reports -----------------------------------------------------------

def write_markdown(algos: dict, overhead: dict, total: int, concurrency: int) -> None:
    names = [b[0] for b in BACKENDS]
    lines = [
        "# Benchmark results",
        "",
        f"Generated by `python3 bench/benchmark.py` on {time.strftime('%Y-%m-%d')}.",
        "",
        "## Experiment 1: algorithms with one slow server",
        "",
        f"{total} requests, {concurrency} concurrent clients. backend-1 and backend-2 take ~20 ms "
        "(weight 3), backend-3 takes ~200 ms (weight 1).",
        "",
        "| Algorithm | Throughput (req/s) | Avg (ms) | p50 (ms) | p95 (ms) | p99 (ms) | "
        + " | ".join(f"{n} share" for n in names) + " | Errors |",
        "|---" * (7 + len(names)) + "|",
    ]
    for algorithm, r in algos.items():
        shares = " | ".join(f"{100 * r['served_by'].get(n, 0) / r['requests']:.0f}%" for n in names)
        lines.append(
            f"| {algorithm} | {r['throughput']:.1f} | {r['avg']:.1f} | {r['p50']:.1f} | "
            f"{r['p95']:.1f} | {r['p99']:.1f} | {shares} | {r['errors']} |"
        )
    rr, lc = algos["round_robin"], algos["least_connections"]
    lines += [
        "",
        f"**What this shows:** round robin sends a third of the traffic to the slow server, so a third of "
        f"the clients are stuck waiting 200 ms. Least connections never needed to be told that backend-3 is "
        f"slow: its requests stay open longer, so it always has more active connections and gets picked "
        f"less. That gave {100 * (lc['throughput'] / rr['throughput'] - 1):.0f}% more throughput than round robin. "
        "Weighted round robin gets a similar result, but only because we set the weights by hand.",
        "",
        "p95 is about 200 ms for every algorithm because each one still sends more than 5% of requests to "
        "the slow server; the difference shows in the average and the throughput.",
    ]
    d, v = overhead["direct"], overhead["via_lb"]
    lines += [
        "",
        "## Experiment 2: proxy overhead",
        "",
        f"{d['requests']} requests, one at a time, backends with no delay.",
        "",
        "| Path | Avg (ms) | p50 (ms) | p95 (ms) |",
        "|---|---|---|---|",
        f"| Client -> backend | {d['avg']:.2f} | {d['p50']:.2f} | {d['p95']:.2f} |",
        f"| Client -> load balancer -> backend | {v['avg']:.2f} | {v['p50']:.2f} | {v['p95']:.2f} |",
        "",
        f"The load balancer adds about **{v['avg'] - d['avg']:.2f} ms** per request "
        "(one extra TCP connection and a copy of the bytes).",
        "",
        "![Benchmark charts](results.svg)",
        "",
    ]
    (OUT_DIR / "results.md").write_text("\n".join(lines))


def bar_chart(parts: list[str], x0: int, title: str, values: dict[str, float], color: str, fmt: str) -> None:
    """One vertical bar chart: a bar per algorithm, value printed on top."""
    y0, chart_w, chart_h = 50, 250, 220
    top = max(values.values()) * 1.2
    parts.append(f'<text x="{x0}" y="28" font-size="14" font-weight="600" fill="#1f2328">{title}</text>')
    for t in range(5):
        y = y0 + chart_h - chart_h * t / 4
        parts.append(f'<line x1="{x0}" x2="{x0 + chart_w}" y1="{y:.1f}" y2="{y:.1f}" stroke="#d0d7de"/>')
        parts.append(f'<text x="{x0 - 6}" y="{y + 4:.1f}" text-anchor="end" fill="#656d76">{top * t / 4:.0f}</text>')
    slot = chart_w / len(values)
    for i, (label, value) in enumerate(values.items()):
        bar_h = chart_h * value / top
        x = x0 + i * slot + slot * 0.2
        y = y0 + chart_h - bar_h
        parts.append(f'<rect x="{x:.1f}" y="{y:.1f}" width="{slot * 0.6:.1f}" height="{bar_h:.1f}" fill="{color}" rx="2"/>')
        parts.append(f'<text x="{x + slot * 0.3:.1f}" y="{y - 6:.1f}" text-anchor="middle" font-weight="600" fill="#1f2328">{value:{fmt}}</text>')
        parts.append(f'<text x="{x + slot * 0.3:.1f}" y="{y0 + chart_h + 18}" text-anchor="middle" fill="#1f2328">{label}</text>')


def write_svg(algos: dict) -> None:
    """Three simple charts, drawn by hand so we need no plotting library."""
    names = [b[0] for b in BACKENDS]
    colors = {"backend-1": "#2f81f7", "backend-2": "#a371f7", "backend-3": "#f0883e"}
    short = {"round_robin": "round robin", "weighted": "weighted", "least_connections": "least conn."}
    width, height = 1080, 320
    parts = [
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" '
        f'font-family="system-ui, sans-serif" font-size="12">',
        f'<rect width="{width}" height="{height}" fill="#ffffff"/>',
    ]
    bar_chart(parts, 50, "Throughput, req/s (higher is better)",
              {short[a]: r["throughput"] for a, r in algos.items()}, "#2da44e", ".0f")
    bar_chart(parts, 400, "Average latency, ms (lower is better)",
              {short[a]: r["avg"] for a, r in algos.items()}, "#cf222e", ".0f")

    # Share of requests per backend (horizontal stacked bars).
    x1, bar_w, y0 = 730, 320, 50
    parts.append(f'<text x="{x1}" y="28" font-size="14" font-weight="600" fill="#1f2328">Where the requests went</text>')
    for i, (algorithm, r) in enumerate(algos.items()):
        y = y0 + 24 + i * 60
        parts.append(f'<text x="{x1}" y="{y - 6}" fill="#1f2328">{short[algorithm]}</text>')
        x = x1
        for n in names:
            share = r["served_by"].get(n, 0) / r["requests"]
            w = bar_w * share
            parts.append(f'<rect x="{x:.1f}" y="{y}" width="{w:.1f}" height="26" fill="{colors[n]}"/>')
            if share >= 0.08:
                parts.append(f'<text x="{x + w / 2:.1f}" y="{y + 17}" text-anchor="middle" fill="#ffffff">{share:.0%}</text>')
            x += w
    for j, n in enumerate(names):
        y = y0 + 210 + j * 18
        label = f"{n} ({'slow, 200 ms' if n == 'backend-3' else 'fast, 20 ms'})"
        parts.append(f'<rect x="{x1}" y="{y}" width="10" height="10" fill="{colors[n]}"/>')
        parts.append(f'<text x="{x1 + 16}" y="{y + 9}" fill="#1f2328">{label}</text>')

    parts.append("</svg>")
    (OUT_DIR / "results.svg").write_text("\n".join(parts))


def main() -> None:
    parser = argparse.ArgumentParser(description="Benchmark the load balancer")
    parser.add_argument("--requests", type=int, default=600)
    parser.add_argument("--concurrency", type=int, default=20)
    args = parser.parse_args()

    with tempfile.TemporaryDirectory() as tmp:
        print(f"Experiment 1: {args.requests} requests, {args.concurrency} concurrent, backend-3 is slow")
        algos = experiment_algorithms(args.requests, args.concurrency, Path(tmp))
        print("\nExperiment 2: proxy overhead (1 client, no backend delay)")
        overhead = experiment_overhead(300, Path(tmp))

    write_markdown(algos, overhead, args.requests, args.concurrency)
    write_svg(algos)
    print(f"\nWrote {OUT_DIR / 'results.md'} and {OUT_DIR / 'results.svg'}")


if __name__ == "__main__":
    main()

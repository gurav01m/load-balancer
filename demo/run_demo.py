"""End-to-end demo:  python demo/run_demo.py [--algorithm weighted]

1. Starts the 3 demo backends and the load balancer (ports from config.json).
2. Sends traffic and shows how it was spread across backends.
3. Kills backend-2 and sends more traffic: every request still succeeds.
4. Restarts backend-2 and shows the health checker adding it back.
"""

import argparse
import json
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CONFIG = json.loads((ROOT / "config.json").read_text())
LB_URL = f"http://{CONFIG['listen']['host']}:{CONFIG['listen']['port']}"
REQUESTS_PER_PHASE = 30
WORKERS = 6  # parallel clients, so least_connections has something to balance


def start_backend(backend: dict) -> subprocess.Popen:
    return subprocess.Popen(
        [sys.executable, str(ROOT / "demo" / "backend.py"), "--port", str(backend["port"]),
         "--name", backend["name"], "--delay", "0.05"],
        stdout=subprocess.DEVNULL,
    )


def wait_for_port(host: str, port: int, timeout: float = 5.0) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            socket.create_connection((host, port), timeout=0.2).close()
            return
        except OSError:
            time.sleep(0.05)
    raise RuntimeError(f"nothing listening on {host}:{port}")


def one_request(_) -> str:
    try:
        with urllib.request.urlopen(LB_URL + "/", timeout=5) as resp:
            return resp.headers["X-Backend"]
    except urllib.error.HTTPError as e:
        return f"HTTP {e.code}"
    except OSError:
        return "connection error"


def send_traffic(title: str) -> None:
    with ThreadPoolExecutor(WORKERS) as pool:
        counts = Counter(pool.map(one_request, range(REQUESTS_PER_PHASE)))
    print(f"\n== {title} ==")
    for name in [b["name"] for b in CONFIG["backends"]] + sorted(k for k in counts if k.startswith(("HTTP", "conn"))):
        n = counts.get(name, 0)
        print(f"  {name:<18} {'#' * n:<{REQUESTS_PER_PHASE}} {n}")
    errors = sum(n for k, n in counts.items() if not k.startswith("backend"))
    print(f"  -> {REQUESTS_PER_PHASE - errors}/{REQUESTS_PER_PHASE} requests succeeded")


def print_health() -> None:
    with urllib.request.urlopen(LB_URL + "/lb/stats", timeout=2) as resp:
        stats = json.load(resp)
    states = ", ".join(f"{b['name']}={'UP' if b['healthy'] else 'DOWN'}" for b in stats["backends"])
    print(f"  LB sees: {states}")


def wait_until_healthy(expected: int, timeout: float = 10.0) -> None:
    """Wait until the LB's health checker sees `expected` healthy backends."""
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(LB_URL + "/lb/stats", timeout=2) as resp:
                if json.load(resp)["healthy_backends"] == expected:
                    return
        except OSError:
            pass
        time.sleep(0.1)
    raise RuntimeError(f"LB never saw {expected} healthy backends")


def main() -> None:
    sys.stdout.reconfigure(line_buffering=True)  # keep our prints in order with the LB's logs
    parser = argparse.ArgumentParser()
    parser.add_argument("--algorithm", default=CONFIG["algorithm"],
                        choices=["round_robin", "least_connections", "weighted"])
    args = parser.parse_args()

    backends = {b["name"]: start_backend(b) for b in CONFIG["backends"]}
    lb = None
    try:
        for b in CONFIG["backends"]:
            wait_for_port(b["host"], b["port"])
        lb = subprocess.Popen([sys.executable, "-m", "lb", "--config", str(ROOT / "config.json"),
                               "--algorithm", args.algorithm], cwd=ROOT)
        wait_for_port(CONFIG["listen"]["host"], CONFIG["listen"]["port"])
        wait_until_healthy(len(CONFIG["backends"]))
        weights = ", ".join(f"{b['name']}={b['weight']}" for b in CONFIG["backends"])
        print(f"\nAlgorithm: {args.algorithm}   (weights: {weights})")

        send_traffic("Phase 1: all 3 backends up")
        print_health()

        print("\n>>> Killing backend-2 ...")
        backends["backend-2"].terminate()
        backends["backend-2"].wait()
        send_traffic("Phase 2: backend-2 is dead (failover + retry)")
        print_health()

        print("\n>>> Restarting backend-2 and waiting for the health checker ...")
        backend2 = next(b for b in CONFIG["backends"] if b["name"] == "backend-2")
        backends["backend-2"] = start_backend(backend2)
        started = time.time()
        wait_until_healthy(len(CONFIG["backends"]))
        print(f"  backend-2 re-added after {time.time() - started:.1f}s")
        print_health()
        send_traffic("Phase 3: backend-2 is back in rotation")
    finally:
        processes = [p for p in [lb, *backends.values()] if p is not None]
        for p in processes:
            p.terminate()
        for p in processes:
            p.wait()


if __name__ == "__main__":
    main()

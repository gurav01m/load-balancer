"""End-to-end demos:  python demo/run_demo.py [--scenario NAME] [--algorithm NAME]

Scenarios (ports come from config.json):
  failover         kill a backend, traffic moves; restart it, it comes back
  sticky           consistent hashing keeps each user on one backend
  circuit-breaker  a backend returns 500s while /health says OK; the breaker cuts it off
  rate-limit       one client sends too fast and gets 429 Too Many Requests
  all              every scenario, one after another
"""

import argparse
import json
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CONFIG = json.loads((ROOT / "config.json").read_text())
NAMES = [b["name"] for b in CONFIG["backends"]]
LB_URL = f"http://{CONFIG['listen']['host']}:{CONFIG['listen']['port']}"
REQUESTS_PER_PHASE = 30
PARALLEL_CLIENTS = 6  # so least_connections has something to balance


# ---- processes -----------------------------------------------------------

class Stack:
    """Starts the 3 demo backends and the load balancer, and stops them all at the end."""

    def __init__(self, **config_overrides):
        self.overrides = config_overrides
        self.backends: dict[str, subprocess.Popen] = {}
        self.lb = None
        self.tmp = tempfile.TemporaryDirectory()

    def __enter__(self):
        for b in CONFIG["backends"]:
            self.start_backend(b["name"])
        config_path = Path(self.tmp.name) / "config.json"
        config_path.write_text(json.dumps({**CONFIG, **self.overrides}))
        self.lb = subprocess.Popen([sys.executable, "-m", "lb", "--config", str(config_path)], cwd=ROOT)
        wait_for_port(CONFIG["listen"]["port"])
        wait_until_healthy(len(NAMES))
        return self

    def __exit__(self, *exc):
        processes = [p for p in [self.lb, *self.backends.values()] if p is not None]
        for p in processes:
            p.terminate()
        for p in processes:
            p.wait()
        self.tmp.cleanup()

    def start_backend(self, name: str, error_rate: float = 0.0) -> None:
        port = next(b["port"] for b in CONFIG["backends"] if b["name"] == name)
        self.backends[name] = subprocess.Popen(
            [sys.executable, str(ROOT / "demo" / "backend.py"), "--port", str(port), "--name", name,
             "--delay", "0.05", "--error-rate", str(error_rate)],
            stdout=subprocess.DEVNULL,
        )
        wait_for_port(port)

    def stop_backend(self, name: str) -> None:
        self.backends[name].terminate()
        self.backends[name].wait()


def wait_for_port(port: int, timeout: float = 10.0) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            socket.create_connection(("127.0.0.1", port), timeout=0.2).close()
            return
        except OSError:
            time.sleep(0.05)
    raise RuntimeError(f"nothing listening on port {port}")


def stats() -> dict:
    with urllib.request.urlopen(LB_URL + "/lb/stats", timeout=2) as resp:
        return json.load(resp)


def wait_until_healthy(expected: int, timeout: float = 10.0) -> None:
    """Wait until the LB sees `expected` healthy backends."""
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            if stats()["healthy_backends"] == expected:
                return
        except OSError:
            pass
        time.sleep(0.1)
    raise RuntimeError(f"LB never saw {expected} healthy backends")


# ---- traffic -------------------------------------------------------------

def one_request(headers: dict | None = None) -> str:
    """Returns the name of the backend that answered, or 'HTTP <code>'."""
    request = urllib.request.Request(LB_URL + "/", headers=headers or {})
    try:
        with urllib.request.urlopen(request, timeout=5) as resp:
            return resp.headers["X-Backend"]
    except urllib.error.HTTPError as e:
        return f"HTTP {e.code}"
    except OSError:
        return "connection error"


def send_traffic(title: str, n: int = REQUESTS_PER_PHASE, parallel: int = PARALLEL_CLIENTS) -> Counter:
    with ThreadPoolExecutor(parallel) as pool:
        counts = Counter(pool.map(lambda _: one_request(), range(n)))
    print(f"\n== {title} ==")
    for name in NAMES + sorted(k for k in counts if k not in NAMES):
        print(f"  {name:<18} {'#' * counts.get(name, 0):<{n}} {counts.get(name, 0)}")
    ok = sum(counts[name] for name in NAMES)
    print(f"  -> {ok}/{n} requests succeeded")
    return counts


def print_states() -> None:
    def state(b):
        return "DOWN" if not b["healthy"] else ("CIRCUIT-OPEN" if b["circuit"] != "closed" else "UP")
    print("  LB sees: " + ", ".join(f"{b['name']}={state(b)}" for b in stats()["backends"]))


# ---- scenarios -----------------------------------------------------------

def failover(algorithm: str) -> None:
    print(f"\n######## Failover   (algorithm: {algorithm}) ########")
    with Stack(algorithm=algorithm) as stack:
        send_traffic("Phase 1: all 3 backends up")
        print_states()

        print("\n>>> Killing backend-2 ...")
        stack.stop_backend("backend-2")
        send_traffic("Phase 2: backend-2 is dead (failover + retry)")
        print_states()

        print("\n>>> Restarting backend-2 and waiting for the health checker ...")
        stack.start_backend("backend-2")
        started = time.time()
        wait_until_healthy(len(NAMES))
        print(f"  backend-2 re-added after {time.time() - started:.1f}s")
        send_traffic("Phase 3: backend-2 is back in rotation")


def sticky(_algorithm: str) -> None:
    print("\n######## Sticky sessions   (algorithm: consistent_hash) ########")
    users = ["alice", "rahul", "rohan", "priya", "zara", "yash"]  # chosen to land on all 3 backends

    def where_is_everyone() -> dict:
        result = {}
        for user in users:
            seen = Counter(one_request({"X-Session-Id": user}) for _ in range(5))
            result[user] = ", ".join(f"{name} x{n}" for name, n in seen.items())
        return result

    with Stack(algorithm="consistent_hash") as stack:
        before = where_is_everyone()
        print("\n== 5 requests per user, all backends up ==")
        for user in users:
            print(f"  {user:<6} -> {before[user]}")

        victim = before[users[0]].split()[0]
        print(f"\n>>> Killing {victim} (where {users[0]} lives) ...")
        stack.stop_backend(victim)
        after = where_is_everyone()
        print(f"\n== Same users after {victim} died ==")
        for user in users:
            note = "moved (its backend died)" if before[user] != after[user] else "unchanged"
            print(f"  {user:<6} -> {after[user]:<16} {note}")


def circuit_breaker(algorithm: str) -> None:
    print(f"\n######## Circuit breaker   (algorithm: {algorithm}) ########")
    breaker = {"failure_threshold": 3, "cooldown": 3.0}
    with Stack(algorithm=algorithm, circuit_breaker=breaker) as stack:
        print("\n>>> Restarting backend-3 in a broken state: every request -> 500, but /health -> 200")
        stack.stop_backend("backend-3")
        stack.start_backend("backend-3", error_rate=1.0)
        wait_until_healthy(len(NAMES))
        send_traffic("Phase 1: backend-3 is broken", parallel=1)
        print_states()
        print("  (backend-3 failed 3 times in a row, so the breaker stopped sending it traffic,")
        print("   even though its health check still passes)")

        print("\n>>> Fixing backend-3 and waiting for the 3 s cooldown ...")
        stack.stop_backend("backend-3")
        stack.start_backend("backend-3")
        time.sleep(breaker["cooldown"] + 0.5)
        send_traffic("Phase 2: one trial request succeeds, the circuit closes", parallel=1)
        print_states()


def rate_limit(algorithm: str) -> None:
    print(f"\n######## Rate limiting   (algorithm: {algorithm}) ########")
    limit = {"requests_per_second": 5, "burst": 10}
    with Stack(algorithm=algorithm, rate_limit=limit):
        print("\n  Limit: burst of 10, then 5 requests per second per client IP")
        send_traffic("Phase 1: one client sends 30 requests as fast as it can", parallel=1)
        print("\n>>> Waiting 2 seconds (the bucket refills 5 tokens per second) ...")
        time.sleep(2)
        send_traffic("Phase 2: the refilled bucket lets about 10 more through", n=15, parallel=1)
        print(f"  LB counted {stats()['rate_limited']} rate-limited requests")


SCENARIOS = {
    "failover": failover,
    "sticky": sticky,
    "circuit-breaker": circuit_breaker,
    "rate-limit": rate_limit,
}


def main() -> None:
    sys.stdout.reconfigure(line_buffering=True)  # keep our prints in order with the LB's logs
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--scenario", default="failover", choices=[*SCENARIOS, "all"])
    parser.add_argument("--algorithm", default=CONFIG["algorithm"],
                        choices=["round_robin", "least_connections", "weighted", "consistent_hash"])
    args = parser.parse_args()

    names = list(SCENARIOS) if args.scenario == "all" else [args.scenario]
    for name in names:
        SCENARIOS[name](args.algorithm)


if __name__ == "__main__":
    main()

"""Live terminal dashboard:  python -m lb.dashboard --url http://127.0.0.1:8080

Polls /lb/stats once a second and redraws a table. Requests per second is
worked out from how much total_requests grew since the last poll.
"""

import argparse
import json
import time
import urllib.request

CLEAR_SCREEN = "\033[2J\033[H"
GREEN, RED, YELLOW, DIM, RESET = "\033[32m", "\033[31m", "\033[33m", "\033[2m", "\033[0m"
BAR_WIDTH = 30


def fetch_stats(url: str) -> dict:
    with urllib.request.urlopen(url + "/lb/stats", timeout=2) as resp:
        return json.load(resp)


def render(stats: dict, rps: dict[str, float]) -> str:
    backends = stats["backends"]
    total = sum(b["total_requests"] for b in backends) or 1
    lines = [
        f"Load balancer  |  algorithm: {stats['algorithm']}  |  workers: {stats['workers']}  |  "
        f"uptime: {stats['uptime_seconds']}s  |  requests: {stats['total_requests']}  |  "
        f"rate-limited: {stats['rate_limited']}  |  healthy: {stats['healthy_backends']}/{len(backends)}",
        "",
        f"{'BACKEND':<12} {'STATUS':<6} {'W':>2} {'ACTIVE':>6} {'TOTAL':>7} {'FAILED':>6} {'REQ/S':>6}  SHARE",
    ]
    for b in backends:
        if not b["healthy"]:
            status = f"{RED}DOWN{RESET}"  # health check failed
        elif b["circuit"] != "closed":
            status = f"{YELLOW}OPEN{RESET}"  # circuit breaker tripped by 5xx errors
        else:
            status = f"{GREEN}UP  {RESET}"
        share = b["total_requests"] / total
        bar = "#" * round(share * BAR_WIDTH)
        lines.append(
            f"{b['name']:<12} {status}   {b['weight']:>2} {b['active_connections']:>6} {b['total_requests']:>7} "
            f"{b['failed_requests']:>6} {rps.get(b['name'], 0):>6.1f}  {bar:<{BAR_WIDTH}} {share:5.1%}"
        )
    lines += ["", f"{DIM}Ctrl+C to quit{RESET}"]
    return "\n".join(lines)


def main() -> None:
    parser = argparse.ArgumentParser(description="Live dashboard for the load balancer")
    parser.add_argument("--url", default="http://127.0.0.1:8080")
    parser.add_argument("--interval", type=float, default=1.0)
    args = parser.parse_args()

    previous: dict[str, int] = {}
    last_time = time.time()
    try:
        while True:
            try:
                stats = fetch_stats(args.url)
            except OSError as e:
                print(f"{CLEAR_SCREEN}cannot reach {args.url}: {e}")
                time.sleep(args.interval)
                continue
            now = time.time()
            elapsed = max(now - last_time, 1e-6)
            rps = {}
            for b in stats["backends"]:
                rps[b["name"]] = (b["total_requests"] - previous.get(b["name"], b["total_requests"])) / elapsed
                previous[b["name"]] = b["total_requests"]
            last_time = now
            print(CLEAR_SCREEN + render(stats, rps), flush=True)
            time.sleep(args.interval)
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()

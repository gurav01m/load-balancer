# Load Balancer from Scratch

[![CI](https://github.com/gurav01m/load-balancer/actions/workflows/ci.yml/badge.svg)](https://github.com/gurav01m/load-balancer/actions/workflows/ci.yml)
![Python](https://img.shields.io/badge/python-3.10%2B-blue)
![Dependencies](https://img.shields.io/badge/dependencies-none-brightgreen)

An HTTP reverse-proxy load balancer written in Python using only the standard library (`asyncio`, `multiprocessing`). Nothing to install.

It spreads requests across backend servers, keeps connections alive and pooled, runs on several CPU cores, pins users to one server with consistent hashing, removes dead or misbehaving servers automatically, and protects them with rate limiting.

![Web dashboard: backend-2 is down, backend-3 has its circuit open, traffic flows to backend-1](docs/dashboard.jpg)

*The live dashboard with 2 worker processes. backend-2 was killed, so the health checker marked it DOWN. backend-3 still answers `/health` but returns 500 for real requests, so the circuit breaker cut it off. backend-1 served 696 requests over just 4 pooled TCP connections.*

## Features

**Routing**
- 4 algorithms: round robin, least connections, smooth weighted round robin, and **consistent hashing** (sticky sessions by `X-Session-Id` header or client IP)

**Reliability**
- **Active health checks** remove dead backends and add them back when they recover
- **Passive failure detection + retry**: a request that fails before any response bytes are sent is retried on another backend
- **Circuit breaker** stops traffic to a backend that keeps returning 5xx errors, even when its health check passes
- **Rate limiting** per client IP with a token bucket (`429 Too Many Requests` with `Retry-After`)

**Performance**
- **HTTP keep-alive** on both sides, with a **connection pool** per backend (2.6x the throughput of a new connection per request)
- **Multi-core**: a master process forks N worker processes that share one listening socket, like nginx (1.5x with 4 workers on a laptop)
- Correct HTTP/1.1 message framing: `Content-Length`, `Transfer-Encoding: chunked`, and close-delimited bodies

**Observability and engineering**
- Live **web dashboard** (`/lb/dashboard`), terminal dashboard, and JSON stats (`/lb/stats`) that add up across workers through **shared memory**
- **Benchmark suite** with 4 experiments and charts
- **83 tests** (unit and end-to-end), **GitHub Actions** CI on Python 3.10 to 3.14, **Docker Compose** setup with a smoke test

## Architecture

```mermaid
flowchart LR
    C[Clients] -->|keep-alive| SOCK

    subgraph LB["Load balancer"]
        direction TB
        M[Master process<br/>workers.py] -. forks .-> W1 & W2
        SOCK((shared listening socket))
        SOCK --> W1 & W2
        subgraph W1["Worker 1 (asyncio event loop)"]
            direction TB
            RL[Rate limiter] --> ALG[Algorithm]
            ALG --> CB[Circuit breakers<br/>+ health state]
            CB --> POOL[Connection pools]
            HC[Health checker] -.-> CB
        end
        W2["Worker 2 ... N<br/>(same)"]
        W1 & W2 -. own row .-> SHM[(Shared memory<br/>stats table)]
    end

    POOL -->|pooled connections| B1[backend-1] & B2[backend-2] & B3[backend-3]
    HC -. GET /health .-> B1 & B2 & B3
    D[Dashboard] -. /lb/stats .-> SHM
```

### What happens on one request

1. A worker reads the request from the client connection (request line, headers, `Content-Length` body).
2. `/lb/stats` and `/lb/dashboard` are answered by the load balancer itself. Everything else is checked against the client's **token bucket**. If the bucket is empty, the client gets `429`.
3. The **algorithm** picks a backend among those that are healthy and whose circuit is not open. For consistent hashing the key is the `X-Session-Id` header, or the client IP.
4. The request goes out over a **pooled keep-alive connection** to that backend, with `X-Forwarded-For` added.
5. The worker reads the response headers. If the backend could not be reached or closed without answering, it is marked DOWN and step 3 repeats with another backend. If a *pooled* connection turned out to be stale, the request is retried once on a fresh connection to the same backend, without blaming it.
6. A 5xx status counts as a failure for the circuit breaker, anything else as a success.
7. The body is streamed to the client, using `Content-Length` or chunked framing to find where it ends. The backend connection goes back to the pool, and the client connection waits for the next request.

### Design choices

| Choice | Why |
| --- | --- |
| `asyncio`, one thread per worker | Thousands of idle keep-alive connections cost almost nothing. Since only one coroutine runs at a time, counters like `active_connections` need no locks. |
| Pre-fork workers sharing one socket | One Python process uses one core (GIL). The master opens the socket and forks; the kernel hands each new connection to one worker. This is the same model nginx uses. |
| Stats in shared memory, one row per worker | Each worker writes only its own row, so no locks are needed. Whichever worker answers `/lb/stats` adds the rows up. |
| Workers exit if the master dies | If the master is killed with SIGKILL, it can't stop its children. Workers notice their parent PID changed and shut down instead of holding the port forever. |
| Parse response framing instead of "read until close" | Keep-alive needs to know exactly where each response ends; otherwise the next response on the same connection gets mixed up. |
| Retry stale pooled connections once | A backend may close an idle connection at the same moment we reuse it. That is a race, not a backend failure, so it must not mark the backend DOWN. |
| Buffer the request, stream the response | Buffering the (usually small) request makes retrying on another backend possible. Streaming the (possibly large) response keeps memory flat. |
| Consistent hashing with 100 virtual nodes and md5 | When a backend dies, only its own users move. With `hash % n`, almost everyone would move. Virtual nodes even out the shares. md5 gives the same hash in every process; Python's `hash()` does not. |
| Token bucket, refilled lazily | No timers: each request adds the tokens earned since the client's last request. Allows short bursts but caps the average rate. Full buckets are forgotten to bound memory. |
| Circuit breaker on top of health checks | `/health` can say "ok" while every real request fails, for example when the database is down. The breaker watches real responses: CLOSED, then OPEN after N errors, then HALF_OPEN with one trial request after a cooldown. |
| Smooth weighted round robin | Same idea nginx uses. Weights 5,1,1 give `A A B A C A A`, not `A A A A A B C`. |

## Benchmark results

`python3 bench/benchmark.py` runs four experiments on one machine and writes [bench/results.md](bench/results.md). The numbers below are from a 10-core MacBook. The clients, the load balancer and the backends all share the same CPU.

**1. Algorithms with one slow server.** backend-1 and backend-2 take ~20 ms, backend-3 takes ~200 ms. 600 requests, 20 concurrent clients.

| Algorithm | Throughput (req/s) | Avg latency (ms) | Traffic to slow backend-3 |
| --- | --- | --- | --- |
| round_robin | 224 | 85.2 | 33% |
| weighted (3, 3, 1) | 362 | 50.8 | 14% |
| least_connections | **487** | **37.8** | 7% |

![Algorithm charts](bench/results.svg)

Least connections was never told that backend-3 is slow. Its requests stay open longer, so it always has more active connections and gets picked less often. That gave **117% more throughput than round robin**.

**2. Proxy overhead.** With one request at a time, the load balancer adds **about 0.13 ms** (0.18 ms direct vs 0.31 ms through the LB).

**3. Connection reuse and 4. worker processes.** Backends with no delay, keep-alive clients. Each number is the median of 3 runs.

| Connection reuse | req/s | | Workers | req/s |
| --- | --- | --- | --- | --- |
| new connection every time (v1) | 9,381 | | 1 | 25,440 |
| pooled backend connections | 15,738 | | 2 | 34,173 |
| pool + keep-alive clients | **24,375** (2.6x) | | 4 | **37,578** (1.5x) |

![Connection reuse and worker charts](bench/scaling.svg)

With one worker, the load balancer process sits at about 100% of one core, so it is the bottleneck. Adding workers removes it. The gain is less than linear because 6 client processes and 6 Python backends run on the same 10 cores.

## Project layout

```
lb/
  backend.py          Backend dataclass: address, weight, health, counters
  config.py           Load and validate config.json
  algorithms.py       RoundRobin, LeastConnections, WeightedRoundRobin, ConsistentHash
  httputil.py         HTTP/1.1 parsing and body framing (Content-Length, chunked)
  pool.py             Keep-alive connection pool per backend
  health.py           Active health checker
  circuit_breaker.py  CLOSED -> OPEN -> HALF_OPEN state machine
  rate_limit.py       Token bucket per client IP
  proxy.py            The load balancer: accept, limit, pick, forward, retry, stats
  workers.py          Master/worker processes and shared-memory stats
  dashboard.py        Terminal dashboard
  static/dashboard.html   Web dashboard (plain HTML + JS)
  __main__.py         CLI: python -m lb
demo/
  backend.py          Demo backend (keep-alive, optional delay and error rate)
  run_demo.py         Scripted demos: failover, sticky, circuit-breaker, rate-limit
bench/
  benchmark.py        The 4 experiments and the report
  loadgen.py          Multi-process load generator (new-connection or keep-alive clients)
  charts.py           Hand-drawn SVG charts
tests/                83 unit and end-to-end tests
config.json, config.docker.json, Dockerfile, docker-compose.yml, .github/workflows/ci.yml
```

## Running it

Needs Python 3.10 or newer on Linux or macOS (worker mode uses `fork`). Run everything from the project root.

### Demos

```bash
python3 demo/run_demo.py --scenario all
```

Each scenario starts its own backends and load balancer, and prints what happened:

| Scenario | What you see |
| --- | --- |
| `failover` | backend-2 is killed, every request still succeeds; it is restarted and rejoins in ~0.3 s |
| `sticky` | 6 users each stick to one backend; when backend-2 dies, only its 2 users move |
| `circuit-breaker` | backend-3 returns 500 while `/health` says OK; after 3 errors its circuit opens; once fixed, a trial request closes it |
| `rate-limit` | one client sends 30 requests as fast as it can; the burst of 10 plus a few refilled tokens pass, the rest get 429 |

Run one with `--scenario sticky`, and pick the algorithm with `--algorithm least_connections`.

### With Docker

```bash
docker compose up --build
```

Then open `http://localhost:8080/lb/dashboard` in your browser. Stop and start a backend from another terminal to see failover:

```bash
docker compose stop backend-2
```

```bash
docker compose start backend-2
```

Choose the algorithm and the number of worker processes with environment variables:

```bash
ALGORITHM=least_connections WORKERS=4 docker compose up --build
```

### Running each piece by hand

Start three backends, each in its own terminal (`--delay` makes one slow, `--error-rate 1` makes one broken):

```bash
python3 demo/backend.py --port 8001 --name backend-1
```

```bash
python3 demo/backend.py --port 8002 --name backend-2
```

```bash
python3 demo/backend.py --port 8003 --name backend-3 --delay 0.2
```

Start the load balancer with 4 worker processes:

```bash
python3 -m lb --config config.json --algorithm least_connections --workers 4
```

Open `http://127.0.0.1:8080/lb/dashboard` in your browser and press **Send 50 requests**, or use the terminal dashboard:

```bash
python3 -m lb.dashboard --url http://127.0.0.1:8080
```

Sticky sessions with consistent hashing (start the LB with `--algorithm consistent_hash`):

```bash
for i in $(seq 5); do curl -s -H "X-Session-Id: alice" http://127.0.0.1:8080/; done
```

### Benchmark

```bash
python3 bench/benchmark.py
```

Takes about a minute. It uses ports 9001-9006 and 9080, so it can run next to the demo.

## Configuration

See [config.json](config.json). Every key is optional except `backends`.

| Key | Default | Meaning |
| --- | --- | --- |
| `listen.host`, `listen.port` | `127.0.0.1`, `8080` | Where the load balancer listens |
| `algorithm` | `round_robin` | `round_robin`, `least_connections`, `weighted` or `consistent_hash` |
| `workers` | `1` | Worker processes (one per CPU core is a good start) |
| `backends[].weight` | `1` | Share of traffic for `weighted` |
| `max_retries` | `1` | Other backends to try after the first one fails |
| `connect_timeout`, `read_timeout` | `2`, `10` | Seconds to wait for a backend to accept, and to respond |
| `pool_size` | `16` | Idle keep-alive connections kept per backend per worker (`0` = new connection every time) |
| `client_idle_timeout` | `15` | Seconds an idle keep-alive client may wait before its connection is closed |
| `hash_header` | `X-Session-Id` | Header used as the key for `consistent_hash` (falls back to the client IP) |
| `health_check.path`, `.interval`, `.timeout` | `/health`, `2`, `1` | What to request, how often, and how long to wait |
| `health_check.unhealthy_threshold`, `.healthy_threshold` | `2`, `1` | Failed or passed checks in a row before a backend is removed or added back |
| `circuit_breaker.failure_threshold`, `.cooldown` | `5`, `10` | Errors in a row that open the circuit (`0` = off), and seconds before a trial request |
| `rate_limit` | `null` (off) | e.g. `{"requests_per_second": 50, "burst": 100}` per client IP |

## Tests

```bash
python3 -m unittest -v
```

| File | Covers |
| --- | --- |
| `test_algorithms.py` | Pick order, weight ratios, smoothness; consistent hashing is stable, fair, and moves only a dead backend's keys |
| `test_httputil.py` | Request parsing, keep-alive rules, hop-by-hop headers, Content-Length, chunked and close-delimited bodies, HEAD |
| `test_circuit_breaker.py` | Every state transition, with a fake clock |
| `test_rate_limit.py` | Burst, refill rate, per-client buckets, bounded memory, `Retry-After` |
| `test_health.py` | Thresholds, and real probes against healthy, failing and missing backends |
| `test_config.py` | Defaults and validation errors |
| `test_proxy.py` | End-to-end: routing, sticky sessions, failover, retries, `502`/`503`, keep-alive clients, connection reuse, chunked pass-through, stale pooled connections, circuit breaker, rate limiting, `400`/`411`, stats, dashboard |
| `test_workers.py` | Shared stats arithmetic; a real 2-worker run; SIGTERM stops all workers; workers exit if the master is SIGKILLed |

On every push, GitHub Actions runs the tests, all four demos and a short benchmark on Python 3.10 to 3.14. It also starts the Docker Compose stack with 2 workers and checks traffic spread, stats across workers, failover and the dashboard.

## Limitations and ideas for later

- Each worker has its own rate-limit buckets, health checker and least-connections counts. With 4 workers a client can get up to 4x the configured rate. Sharing that state would need shared memory or an external store like Redis.
- The master does not restart a worker that crashes.
- No TLS termination, HTTP/2 or WebSockets. Request bodies must use `Content-Length`; chunked uploads get `411`.
- Possible next steps: an admin API to add and remove backends at runtime, hot reload of the config file, retry only for idempotent methods, and Prometheus metrics.

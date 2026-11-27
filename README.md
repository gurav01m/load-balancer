# Load Balancer from Scratch

An HTTP reverse-proxy load balancer written in Python using only the standard library (`asyncio`). Nothing to install.

It sits in front of several backend servers, spreads incoming requests across them, notices when one dies, and stops sending it traffic until it recovers.

## Features

- **3 algorithms**: round robin, least connections, smooth weighted round robin (choose one in the config)
- **Active health checks**: every backend is pinged on `/health`; dead ones are removed and re-added automatically
- **Passive failure detection and retry**: if a backend refuses a connection or closes before replying, it is marked down at once and the request is retried on another backend
- **Stats endpoint**: `GET /lb/stats` returns live JSON
- **Terminal dashboard**: live table with status, active connections, requests per second and traffic share
- **JSON config file** listing backends, weights, timeouts and health check settings
- **33 tests** (unit and end-to-end) using the built-in `unittest`

## Architecture

```mermaid
flowchart LR
    C1[Client] --> LB
    C2[Client] --> LB
    C3[Client] --> LB

    subgraph LB["Load balancer (one asyncio event loop)"]
        direction TB
        P[Proxy<br/>proxy.py] --> A[Algorithm<br/>algorithms.py]
        H[Health checker<br/>health.py] -. marks UP / DOWN .-> S[(Backend state<br/>backend.py)]
        A --> S
        P -. passive DOWN on failure .-> S
        P --> ST["/lb/stats"]
    end

    LB --> B1[backend-1 :8001]
    LB --> B2[backend-2 :8002]
    LB --> B3[backend-3 :8003]
    H -. GET /health .-> B1 & B2 & B3
    D[Dashboard<br/>dashboard.py] -. polls .-> ST
```

### What happens on one request

1. `handle_client` reads the full request from the client (request line, headers, body) into memory.
2. The algorithm picks one of the **healthy** backends.
3. The proxy opens a connection to it and sends the request with `X-Forwarded-For` and `Connection: close` added.
4. It waits for the first bytes of the response. If the connection is refused, times out, or closes with nothing sent, the backend is marked DOWN and step 2 repeats with the remaining backends (up to `max_retries` times).
5. Once bytes arrive, the response is streamed to the client in 64 KB chunks until the backend closes the socket.
6. If no backend is healthy the client gets `503`; if every try failed it gets `502`.

### Design choices

| Choice | Why |
| --- | --- |
| `asyncio`, one thread | Thousands of idle connections cost almost nothing, and since only one coroutine runs at a time, counters like `active_connections` need no locks. |
| Buffer the request, stream the response | Buffering the (usually small) request makes retrying on another backend possible. Streaming the (possibly large) response keeps memory flat. |
| `Connection: close` to backends | "Read until the socket closes" is then the whole response, so the proxy does not need to parse `Content-Length` or chunked encoding. The cost is a new TCP connection per request (no connection pooling). |
| Health check thresholds | Requiring 2 failures in a row stops one slow reply from flapping a backend in and out of rotation. |
| Smooth weighted round robin | Same idea nginx uses. Weights 5,1,1 give `A A B A C A A`, not `A A A A A B C`, so the heavy backend never gets a burst. |

## Project layout

```
lb/
  backend.py      Backend dataclass: address, weight, health and counters
  config.py       Load and validate config.json
  algorithms.py   RoundRobin, LeastConnections, WeightedRoundRobin
  httputil.py     Minimal HTTP request parser and response builder
  health.py       Background health checker
  proxy.py        The load balancer: accept, pick, forward, retry, stats
  dashboard.py    Live terminal dashboard
  __main__.py     CLI: python -m lb
demo/
  backend.py      Tiny demo backend server
  run_demo.py     Scripted demo: traffic spread, failover, recovery
tests/            Unit and end-to-end tests
config.json       Example config with 3 backends
```

## Running it

Needs Python 3.10 or newer. Run everything from the project root.

### One-command demo

```bash
python3 demo/run_demo.py
```

It starts 3 backends and the load balancer, sends traffic, kills `backend-2`, sends more traffic, then restarts it. Sample output:

```
== Phase 1: all 3 backends up ==
  backend-1          ##########                     10
  backend-2          ##########                     10
  backend-3          ##########                     10
  -> 30/30 requests succeeded

>>> Killing backend-2 ...
WARNING lb.proxy: backend-2 failed (connect: ConnectionRefusedError(...)), marked DOWN, retrying elsewhere

== Phase 2: backend-2 is dead (failover + retry) ==
  backend-1          ###############                15
  backend-2                                         0
  backend-3          ###############                15
  -> 30/30 requests succeeded

>>> Restarting backend-2 and waiting for the health checker ...
INFO    lb.health: backend-2 is back UP, adding it to rotation
```

Try the other algorithms too:

```bash
python3 demo/run_demo.py --algorithm weighted
```

```bash
python3 demo/run_demo.py --algorithm least_connections
```

With weights 5, 3, 1 the weighted run sends about 17, 10 and 3 of 30 requests.

### Running each piece by hand

Start three backends, each in its own terminal:

```bash
python3 demo/backend.py --port 8001 --name backend-1
```

```bash
python3 demo/backend.py --port 8002 --name backend-2
```

```bash
python3 demo/backend.py --port 8003 --name backend-3
```

Start the load balancer:

```bash
python3 -m lb --config config.json --algorithm round_robin
```

Open the dashboard in another terminal:

```bash
python3 -m lb.dashboard --url http://127.0.0.1:8080
```

Send traffic and watch the dashboard. Stop one backend with Ctrl+C to see it go DOWN, start it again to see it come back:

```bash
for i in $(seq 100); do curl -s http://127.0.0.1:8080/; done
```

Stats as JSON:

```bash
curl http://127.0.0.1:8080/lb/stats
```

## Configuration

```json
{
  "listen": { "host": "127.0.0.1", "port": 8080 },
  "algorithm": "round_robin",
  "backends": [
    { "name": "backend-1", "host": "127.0.0.1", "port": 8001, "weight": 5 }
  ],
  "max_retries": 1,
  "connect_timeout": 2.0,
  "read_timeout": 10.0,
  "health_check": {
    "path": "/health",
    "interval": 1.0,
    "timeout": 1.0,
    "unhealthy_threshold": 2,
    "healthy_threshold": 1
  }
}
```

| Key | Meaning |
| --- | --- |
| `algorithm` | `round_robin`, `least_connections` or `weighted` |
| `weight` | Share of traffic for the `weighted` algorithm (ignored by the others) |
| `max_retries` | How many other backends to try after the first one fails |
| `connect_timeout` / `read_timeout` | Seconds to wait for a backend to accept, and to send its first bytes |
| `health_check.unhealthy_threshold` | Failed checks in a row before a backend is removed |
| `health_check.healthy_threshold` | Passed checks in a row before it is added back |

## Tests

```bash
python3 -m unittest -v
```

- `test_algorithms.py`: pick order, weight ratios, smoothness, empty lists
- `test_config.py`: defaults and validation errors
- `test_health.py`: threshold logic, and real probes against healthy, failing and missing backends
- `test_proxy.py`: end-to-end with fake backends: even spread, weights, POST bodies, `X-Forwarded-For`, retry on a dead backend, recovery after restart, `503`, `502`, `400`, and `/lb/stats`

## Limitations and ideas for later

- One request per client connection (no HTTP keep-alive) and no connection pooling to backends
- No HTTPS termination
- Request bodies must use `Content-Length` (chunked uploads are not supported)
- Possible next steps: keep-alive, consistent hashing for sticky sessions, rate limiting, hot reload of the config file

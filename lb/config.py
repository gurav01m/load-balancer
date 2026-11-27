"""Reads the JSON config file and turns it into Python objects."""

import json
from dataclasses import dataclass, field

from .backend import Backend

ALGORITHM_NAMES = ("round_robin", "least_connections", "weighted", "consistent_hash")


@dataclass
class HealthCheckConfig:
    path: str = "/health"  # URL the checker requests on every backend
    interval: float = 2.0  # seconds between two rounds of checks
    timeout: float = 1.0  # a check slower than this counts as a failure
    unhealthy_threshold: int = 2  # failures in a row before a backend is removed
    healthy_threshold: int = 1  # successes in a row before it is added back


@dataclass
class RateLimitConfig:
    requests_per_second: float = 50.0  # steady rate allowed per client IP
    burst: int = 100  # extra requests a client may send at once before being limited


@dataclass
class CircuitBreakerConfig:
    failure_threshold: int = 5  # errors in a row that open the circuit (0 = breaker off)
    cooldown: float = 10.0  # seconds to wait before letting one trial request through


@dataclass
class Config:
    backends: list[Backend]
    host: str = "127.0.0.1"
    port: int = 8080
    algorithm: str = "round_robin"
    workers: int = 1  # processes sharing the listening socket (one per CPU core)
    max_retries: int = 1  # extra backends to try if the first one fails
    connect_timeout: float = 2.0
    read_timeout: float = 10.0  # max wait for the backend's response
    pool_size: int = 16  # idle keep-alive connections kept per backend (0 = new connection every time)
    client_idle_timeout: float = 15.0  # close a keep-alive client after this many idle seconds
    hash_header: str = "X-Session-Id"  # consistent_hash uses this header, or the client IP if missing
    health_check: HealthCheckConfig = field(default_factory=HealthCheckConfig)
    circuit_breaker: CircuitBreakerConfig = field(default_factory=CircuitBreakerConfig)
    rate_limit: RateLimitConfig | None = None  # None = no rate limiting


def parse_config(data: dict) -> Config:
    """Build a Config from an already-loaded dict, checking for common mistakes."""
    raw_backends = data.get("backends") or []
    if not raw_backends:
        raise ValueError("config needs at least one backend")

    backends = []
    for i, item in enumerate(raw_backends):
        weight = int(item.get("weight", 1))
        if weight < 1:
            raise ValueError(f"backend {i}: weight must be 1 or more")
        backends.append(
            Backend(
                name=item.get("name", f"backend-{i + 1}"),
                host=item.get("host", "127.0.0.1"),
                port=int(item["port"]),
                weight=weight,
            )
        )
    names = [b.name for b in backends]
    if len(set(names)) != len(names):
        raise ValueError("backend names must be unique")

    algorithm = data.get("algorithm", "round_robin")
    if algorithm not in ALGORITHM_NAMES:
        raise ValueError(f"unknown algorithm {algorithm!r}, pick one of {ALGORITHM_NAMES}")

    workers = int(data.get("workers", 1))
    if workers < 1:
        raise ValueError("workers must be 1 or more")

    rate_limit = data.get("rate_limit")
    listen = data.get("listen", {})
    return Config(
        backends=backends,
        host=listen.get("host", "127.0.0.1"),
        port=int(listen.get("port", 8080)),
        algorithm=algorithm,
        workers=workers,
        max_retries=int(data.get("max_retries", 1)),
        connect_timeout=float(data.get("connect_timeout", 2.0)),
        read_timeout=float(data.get("read_timeout", 10.0)),
        pool_size=int(data.get("pool_size", 16)),
        client_idle_timeout=float(data.get("client_idle_timeout", 15.0)),
        hash_header=data.get("hash_header", "X-Session-Id"),
        health_check=HealthCheckConfig(**data.get("health_check", {})),
        circuit_breaker=CircuitBreakerConfig(**data.get("circuit_breaker", {})),
        rate_limit=RateLimitConfig(**rate_limit) if rate_limit else None,
    )


def load_config(path: str) -> Config:
    with open(path) as f:
        return parse_config(json.load(f))

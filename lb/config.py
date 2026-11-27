"""Reads the JSON config file and turns it into Python objects."""

import json
from dataclasses import dataclass, field

from .backend import Backend

ALGORITHM_NAMES = ("round_robin", "least_connections", "weighted")


@dataclass
class HealthCheckConfig:
    path: str = "/health"  # URL the checker requests on every backend
    interval: float = 2.0  # seconds between two rounds of checks
    timeout: float = 1.0  # a check slower than this counts as a failure
    unhealthy_threshold: int = 2  # failures in a row before a backend is removed
    healthy_threshold: int = 1  # successes in a row before it is added back


@dataclass
class Config:
    backends: list[Backend]
    host: str = "127.0.0.1"
    port: int = 8080
    algorithm: str = "round_robin"
    max_retries: int = 1  # extra backends to try if the first one fails
    connect_timeout: float = 2.0
    read_timeout: float = 10.0  # max wait for the backend's first response bytes
    health_check: HealthCheckConfig = field(default_factory=HealthCheckConfig)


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

    algorithm = data.get("algorithm", "round_robin")
    if algorithm not in ALGORITHM_NAMES:
        raise ValueError(f"unknown algorithm {algorithm!r}, pick one of {ALGORITHM_NAMES}")

    listen = data.get("listen", {})
    return Config(
        backends=backends,
        host=listen.get("host", "127.0.0.1"),
        port=int(listen.get("port", 8080)),
        algorithm=algorithm,
        max_retries=int(data.get("max_retries", 1)),
        connect_timeout=float(data.get("connect_timeout", 2.0)),
        read_timeout=float(data.get("read_timeout", 10.0)),
        health_check=HealthCheckConfig(**data.get("health_check", {})),
    )


def load_config(path: str) -> Config:
    with open(path) as f:
        return parse_config(json.load(f))

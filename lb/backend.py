"""A Backend is one server that the load balancer can send requests to."""

from dataclasses import dataclass, field

from .circuit_breaker import CircuitBreaker


@dataclass(eq=False)  # two Backend objects are equal only if they are the same object
class Backend:
    name: str
    host: str
    port: int
    weight: int = 1  # only used by the weighted algorithm

    # Live state. Each worker process runs on one asyncio thread,
    # so these counters never need locks.
    healthy: bool = True
    active_connections: int = 0  # requests being served right now
    total_requests: int = 0  # requests sent to this backend so far
    failed_requests: int = 0  # requests where this backend did not answer at all
    server_errors: int = 0  # requests it answered with a 5xx status
    completed_requests: int = 0  # requests fully answered
    total_response_ms: float = 0.0  # summed over completed requests, for the average

    # Health checker bookkeeping.
    consecutive_failures: int = 0
    consecutive_successes: int = 0

    # Weighted round robin bookkeeping (see algorithms.py).
    current_weight: int = 0

    # Replaced by the load balancer with one built from the config.
    breaker: CircuitBreaker = field(default_factory=CircuitBreaker)

    @property
    def address(self) -> str:
        return f"{self.host}:{self.port}"

    @property
    def avg_response_ms(self) -> float:
        if self.completed_requests == 0:
            return 0.0
        return self.total_response_ms / self.completed_requests

    def available(self) -> bool:
        """Can a new request go here? Healthy, and its circuit breaker allows it."""
        return self.healthy and self.breaker.can_accept()

    def to_dict(self) -> dict:
        """The public view of this backend, used by the /lb/stats endpoint."""
        return {
            "name": self.name,
            "address": self.address,
            "weight": self.weight,
            "healthy": self.healthy,
            "circuit": self.breaker.state,
            "active_connections": self.active_connections,
            "total_requests": self.total_requests,
            "failed_requests": self.failed_requests,
            "server_errors": self.server_errors,
            "avg_response_ms": round(self.avg_response_ms, 1),
        }

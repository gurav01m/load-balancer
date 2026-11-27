"""Load balancing algorithms.

Each algorithm has one method, choose(backends), which gets the list of
backends that are allowed right now (healthy, not already tried) and
returns one of them, or None if the list is empty.
"""

from .backend import Backend


class RoundRobin:
    """Take turns: 1, 2, 3, 1, 2, 3, ..."""

    name = "round_robin"

    def __init__(self):
        self._counter = 0

    def choose(self, backends: list[Backend]) -> Backend | None:
        if not backends:
            return None
        # The modulo keeps this correct even when the list shrinks or grows
        # because a backend went down or came back.
        backend = backends[self._counter % len(backends)]
        self._counter += 1
        return backend


class LeastConnections:
    """Pick the backend that is serving the fewest requests right now.

    Good when some requests are slow: a busy backend gets fewer new ones.
    Ties are broken by total requests, so idle backends still share the work.
    """

    name = "least_connections"

    def choose(self, backends: list[Backend]) -> Backend | None:
        if not backends:
            return None
        return min(backends, key=lambda b: (b.active_connections, b.total_requests))


class WeightedRoundRobin:
    """Round robin where a backend with weight 5 gets 5x the traffic of weight 1.

    Uses the "smooth weighted round robin" idea (the same one nginx uses):
    every pick, each backend's current_weight grows by its weight; the
    largest one wins and then pays back the total. With weights 5, 1, 1 this
    gives A A B A C A A instead of A A A A A B C, so a heavy backend never
    gets a long burst of requests in a row.
    """

    name = "weighted"

    def choose(self, backends: list[Backend]) -> Backend | None:
        if not backends:
            return None
        total = sum(b.weight for b in backends)
        best = None
        for b in backends:
            b.current_weight += b.weight
            if best is None or b.current_weight > best.current_weight:
                best = b
        best.current_weight -= total
        return best


ALGORITHMS = {cls.name: cls for cls in (RoundRobin, LeastConnections, WeightedRoundRobin)}


def make_algorithm(name: str):
    if name not in ALGORITHMS:
        raise ValueError(f"unknown algorithm {name!r}, pick one of {list(ALGORITHMS)}")
    return ALGORITHMS[name]()

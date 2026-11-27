"""Load balancing algorithms.

Each algorithm has one method, choose(backends, key), which gets the list of
backends that are allowed right now (healthy, circuit not open, not already
tried) and returns one of them, or None if the list is empty. `key` identifies
the client (session header or IP); only consistent hashing uses it.
"""

import bisect
import hashlib

from .backend import Backend


class RoundRobin:
    """Take turns: 1, 2, 3, 1, 2, 3, ..."""

    name = "round_robin"

    def __init__(self):
        self._counter = 0

    def choose(self, backends: list[Backend], key: str = "") -> Backend | None:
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

    def choose(self, backends: list[Backend], key: str = "") -> Backend | None:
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

    def choose(self, backends: list[Backend], key: str = "") -> Backend | None:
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


def stable_hash(text: str) -> int:
    """A hash that is the same in every process and every run.

    Python's built-in hash() of a string changes each time Python starts (hash
    randomization), so two worker processes would disagree. md5 is used here
    only to mix bits well, not for security.
    """
    return int.from_bytes(hashlib.md5(text.encode()).digest()[:8], "big")


class ConsistentHash:
    """Sticky sessions: the same client key always goes to the same backend.

    Every backend is placed on a ring at VIRTUAL_NODES pseudo-random points.
    A key is hashed onto the ring and goes to the first backend point found
    walking clockwise. When a backend dies, only the keys that landed on its
    points move (to the next backend on the ring); everyone else stays put.
    With plain `hash(key) % n`, removing one backend would move almost all keys.

    Virtual nodes: with one point per backend, the gaps between points (and so
    the traffic shares) would be very uneven. 100 points each evens it out.
    """

    name = "consistent_hash"
    VIRTUAL_NODES = 100

    def __init__(self, all_backends: list[Backend]):
        ring = [(stable_hash(f"{b.name}#{i}"), b) for b in all_backends for i in range(self.VIRTUAL_NODES)]
        ring.sort(key=lambda point: point[0])
        self.ring = ring
        self.points = [h for h, _ in ring]  # sorted, so bisect can binary-search it

    def choose(self, backends: list[Backend], key: str = "") -> Backend | None:
        if not backends:
            return None
        allowed = {b.name for b in backends}
        start = bisect.bisect(self.points, stable_hash(key))
        for i in range(len(self.ring)):  # walk clockwise, skipping backends that are not allowed
            _, backend = self.ring[(start + i) % len(self.ring)]
            if backend.name in allowed:
                return backend
        return backends[0]


ALGORITHMS = {cls.name: cls for cls in (RoundRobin, LeastConnections, WeightedRoundRobin, ConsistentHash)}


def make_algorithm(name: str, all_backends: list[Backend]):
    if name not in ALGORITHMS:
        raise ValueError(f"unknown algorithm {name!r}, pick one of {list(ALGORITHMS)}")
    if name == ConsistentHash.name:
        return ConsistentHash(all_backends)  # it builds its ring from the full backend list
    return ALGORITHMS[name]()

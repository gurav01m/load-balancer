import unittest
from collections import Counter

from lb.algorithms import LeastConnections, RoundRobin, WeightedRoundRobin, make_algorithm
from lb.backend import Backend


def make_backends(*weights):
    return [Backend(name=f"b{i + 1}", host="127.0.0.1", port=9000 + i, weight=w) for i, w in enumerate(weights)]


class RoundRobinTest(unittest.TestCase):
    def test_takes_turns(self):
        backends = make_backends(1, 1, 1)
        rr = RoundRobin()
        picks = [rr.choose(backends).name for _ in range(6)]
        self.assertEqual(picks, ["b1", "b2", "b3", "b1", "b2", "b3"])

    def test_keeps_working_when_list_shrinks(self):
        backends = make_backends(1, 1, 1)
        rr = RoundRobin()
        rr.choose(backends)
        smaller = backends[:2]
        picks = {rr.choose(smaller).name for _ in range(4)}
        self.assertEqual(picks, {"b1", "b2"})

    def test_empty_list_returns_none(self):
        self.assertIsNone(RoundRobin().choose([]))


class LeastConnectionsTest(unittest.TestCase):
    def test_picks_fewest_active(self):
        backends = make_backends(1, 1, 1)
        backends[0].active_connections = 5
        backends[1].active_connections = 1
        backends[2].active_connections = 3
        self.assertEqual(LeastConnections().choose(backends).name, "b2")

    def test_tie_goes_to_fewest_total(self):
        backends = make_backends(1, 1, 1)
        backends[0].total_requests = 10
        backends[1].total_requests = 2
        backends[2].total_requests = 7
        self.assertEqual(LeastConnections().choose(backends).name, "b2")

    def test_empty_list_returns_none(self):
        self.assertIsNone(LeastConnections().choose([]))


class WeightedRoundRobinTest(unittest.TestCase):
    def test_traffic_matches_weights(self):
        backends = make_backends(5, 3, 1)
        wrr = WeightedRoundRobin()
        counts = Counter(wrr.choose(backends).name for _ in range(90))
        self.assertEqual(counts, {"b1": 50, "b2": 30, "b3": 10})

    def test_is_smooth(self):
        # With weights 5,1,1 the heavy backend should never get 5 picks in a row.
        backends = make_backends(5, 1, 1)
        wrr = WeightedRoundRobin()
        picks = "".join(wrr.choose(backends).name[1] for _ in range(7))
        self.assertEqual(picks, "1121311")  # A A B A C A A

    def test_equal_weights_behave_like_round_robin(self):
        backends = make_backends(1, 1, 1)
        wrr = WeightedRoundRobin()
        picks = [wrr.choose(backends).name for _ in range(6)]
        self.assertEqual(picks, ["b1", "b2", "b3", "b1", "b2", "b3"])

    def test_empty_list_returns_none(self):
        self.assertIsNone(WeightedRoundRobin().choose([]))


class FactoryTest(unittest.TestCase):
    def test_known_names(self):
        self.assertIsInstance(make_algorithm("round_robin"), RoundRobin)
        self.assertIsInstance(make_algorithm("least_connections"), LeastConnections)
        self.assertIsInstance(make_algorithm("weighted"), WeightedRoundRobin)

    def test_unknown_name_raises(self):
        with self.assertRaises(ValueError):
            make_algorithm("random")


if __name__ == "__main__":
    unittest.main()

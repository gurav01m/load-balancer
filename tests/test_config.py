import unittest
from pathlib import Path

from lb.config import load_config, parse_config

ROOT = Path(__file__).resolve().parent.parent


class ConfigTest(unittest.TestCase):
    def test_project_config_file_loads(self):
        config = load_config(str(ROOT / "config.json"))
        self.assertEqual(len(config.backends), 3)
        self.assertEqual(config.port, 8080)

    def test_defaults(self):
        config = parse_config({"backends": [{"port": 9001}]})
        self.assertEqual(config.algorithm, "round_robin")
        self.assertEqual(config.max_retries, 1)
        self.assertEqual(config.backends[0].name, "backend-1")
        self.assertEqual(config.backends[0].weight, 1)
        self.assertEqual(config.health_check.path, "/health")

    def test_no_backends_is_an_error(self):
        with self.assertRaises(ValueError):
            parse_config({"backends": []})

    def test_unknown_algorithm_is_an_error(self):
        with self.assertRaises(ValueError):
            parse_config({"backends": [{"port": 9001}], "algorithm": "random"})

    def test_zero_weight_is_an_error(self):
        with self.assertRaises(ValueError):
            parse_config({"backends": [{"port": 9001, "weight": 0}]})


if __name__ == "__main__":
    unittest.main()

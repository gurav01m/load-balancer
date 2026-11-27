"""Command line entry point:  python -m lb --config config.json"""

import argparse
import asyncio
import logging

from .algorithms import ALGORITHMS
from .config import load_config
from .proxy import LoadBalancer


def main() -> None:
    parser = argparse.ArgumentParser(description="HTTP load balancer")
    parser.add_argument("--config", default="config.json", help="path to the JSON config file")
    parser.add_argument("--algorithm", choices=list(ALGORITHMS), help="override the algorithm in the config")
    parser.add_argument("--port", type=int, help="override the listen port in the config")
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)-7s %(name)s: %(message)s", datefmt="%H:%M:%S")

    config = load_config(args.config)
    if args.algorithm:
        config.algorithm = args.algorithm
    if args.port is not None:
        config.port = args.port

    try:
        asyncio.run(LoadBalancer(config).serve_forever())
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()

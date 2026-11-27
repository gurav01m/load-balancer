"""Command line entry point:  python -m lb --config config.json"""

import argparse
import asyncio
import logging

from .algorithms import ALGORITHMS
from .config import load_config
from .proxy import LoadBalancer
from .workers import run_workers


def main() -> None:
    parser = argparse.ArgumentParser(description="HTTP load balancer")
    parser.add_argument("--config", default="config.json", help="path to the JSON config file")
    parser.add_argument("--algorithm", choices=list(ALGORITHMS), help="override the algorithm in the config")
    parser.add_argument("--port", type=int, help="override the listen port in the config")
    parser.add_argument("--workers", type=int, help="override the number of worker processes")
    args = parser.parse_args()

    config = load_config(args.config)
    if args.algorithm:
        config.algorithm = args.algorithm
    if args.port is not None:
        config.port = args.port
    if args.workers:
        config.workers = args.workers

    who = "%(processName)s " if config.workers > 1 else ""
    logging.basicConfig(level=logging.INFO, datefmt="%H:%M:%S",
                        format=f"%(asctime)s %(levelname)-7s {who}%(name)s: %(message)s")

    if config.workers > 1:
        run_workers(config)
        return
    try:
        asyncio.run(LoadBalancer(config).serve_forever())
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()

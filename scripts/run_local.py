#!/usr/bin/env python3
"""Run the whole system on your machine, no Docker needed.

    python scripts/run_local.py            # balancer on :5000, 3 servers on :9001-9003
    python scripts/run_local.py -n 5

Servers are plain subprocesses; the balancer can add/remove/respawn them exactly
as it would containers. Ctrl-C stops everything.
"""
import argparse
import logging
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "balancer"))

from app import create_app          # noqa: E402
from config import Config           # noqa: E402
from spawner import LocalProcessSpawner  # noqa: E402


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("-n", type=int, default=3, help="initial servers (default 3)")
    ap.add_argument("--port", type=int, default=5000, help="balancer port (default 5000)")
    args = ap.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)-7s %(name)s: %(message)s")
    logging.getLogger("werkzeug").setLevel(logging.WARNING)

    spawner = LocalProcessSpawner()
    names = []
    for _ in range(args.n):
        name = spawner.suggest_name(names)
        names.append(name)
        spawner.spawn(name)

    cfg = Config(initial_servers=names, spawn_mode="local")
    app = create_app(cfg, spawner)
    print(f"\nBalancer: http://localhost:{args.port}/home?id=42   (servers: {', '.join(names)})\n")
    try:
        app.run(host="127.0.0.1", port=args.port, threaded=True)
    finally:
        app.config["shutdown"]()


if __name__ == "__main__":
    main()

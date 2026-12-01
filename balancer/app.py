"""Load balancer HTTP API.

    GET    /<path>?id=N   route to a backend via consistent hashing (e.g. /home)
    GET    /rep           list the replicas currently serving
    POST   /add           {"n": 2, "hostnames": ["server4"]}   add servers
    DELETE /rm            {"n": 1, "hostnames": ["server4"]}   remove servers
    GET    /stats         ring + per-server counters (for debugging / analysis)
    GET    /health        liveness of the balancer itself
"""
from __future__ import annotations

import logging
import os
import random
import threading
from typing import List, Optional

import requests
from flask import Flask, Response, jsonify, request

from config import Config
from hashring import HashRing
from pool import Pool
from spawner import Spawner, make_spawner, valid_name

log = logging.getLogger("lb")

HOP_BY_HOP = {
    "connection", "keep-alive", "proxy-authenticate", "proxy-authorization", "te",
    "trailers", "transfer-encoding", "upgrade", "content-length", "content-encoding",
}


def _fail(message: str, code: int):
    return jsonify(message=message, status="failure"), code


def create_app(cfg: Optional[Config] = None, spawner: Optional[Spawner] = None) -> Flask:
    cfg = cfg or Config()
    ring = HashRing(cfg.ring_slots, cfg.virtual_nodes, cfg.hash_name)
    spawner = spawner or make_spawner(cfg.spawn_mode, cfg.server_image, cfg.docker_network)
    pool = Pool(cfg, ring, spawner)

    app = Flask(__name__)
    app.config["pool"], app.config["ring"], app.config["cfg"] = pool, ring, cfg
    stats = {"requests": 0, "errors": 0, "retries": 0}
    stats_lock = threading.Lock()

    def bump(key: str) -> None:
        with stats_lock:  # += on a dict is not atomic across threads
            stats[key] += 1

    for name in cfg.initial_servers:
        if not valid_name(name):
            raise ValueError(f"invalid INITIAL_SERVERS entry {name!r}")
        pool.register(name, managed=spawner.can_spawn)
    if cfg.start_background:
        pool.start()

    # ------------------------------------------------------------------ auth
    def authorized() -> bool:
        if not cfg.admin_token:
            return True
        return request.headers.get("Authorization", "") == f"Bearer {cfg.admin_token}"

    # ---------------------------------------------------------------- routes
    @app.get("/rep")
    def rep():
        names = pool.up_names()
        return jsonify(message={"N": len(names), "replicas": names, "down": pool.down_names()},
                       status="successful")

    @app.get("/health")
    def health():
        return jsonify(status="ok", servers_up=len(pool.up_names()))

    @app.get("/stats")
    def get_stats():
        return jsonify(
            ring=ring.describe(),
            ownership={k: round(v, 4) for k, v in ring.ownership().items()},
            backends=pool.snapshot(),
            totals=dict(stats),
        )

    def _parse_body():
        data = request.get_json(silent=True)
        if not isinstance(data, dict):
            return None, _fail("<Error> Body must be a JSON object", 400)
        hostnames = data.get("hostnames", [])
        if not isinstance(hostnames, list) or not all(valid_name(h) for h in hostnames):
            return None, _fail("<Error> 'hostnames' must be a list of valid names "
                               "(letters, digits, '.', '_', '-', ':'; max 63 chars)", 400)
        if len(set(hostnames)) != len(hostnames):
            return None, _fail("<Error> Duplicate hostnames", 400)
        return data, None

    @app.post("/add")
    def add():
        if not authorized():
            return _fail("<Error> Unauthorized", 401)
        data, err = _parse_body()
        if err:
            return err
        hostnames: List[str] = data.get("hostnames", [])
        n = data.get("n", len(hostnames))
        if not isinstance(n, int) or isinstance(n, bool) or n < 1:
            return _fail("<Error> 'n' must be a positive integer", 400)
        if len(hostnames) > n:
            return _fail("<Error> Length of hostname list is more than newly added instances", 400)
        existing = set(pool.names())
        clash = [h for h in hostnames if h in existing]
        if clash:
            return _fail(f"<Error> Already registered: {', '.join(clash)}", 409)

        names = list(hostnames)
        try:
            taken = existing | set(names)
            while len(names) < n:  # invent names for the remainder
                fresh = spawner.suggest_name(taken)
                names.append(fresh)
                taken.add(fresh)
        except ValueError as exc:
            return _fail(f"<Error> {exc}", 400)

        added: List[str] = []
        try:
            for name in names:
                pool.add_server(name, spawn=True)
                added.append(name)
        except TimeoutError as exc:
            for name in added:  # all-or-nothing
                pool.remove_server(name)
            return _fail(f"<Error> {exc}", 500)
        log.info("ADD   %s", ", ".join(added))
        return jsonify(message={"N": len(pool.up_names()), "replicas": pool.up_names(), "added": added},
                       status="successful")

    @app.delete("/rm")
    def rm():
        if not authorized():
            return _fail("<Error> Unauthorized", 401)
        data, err = _parse_body()
        if err:
            return err
        hostnames: List[str] = list(data.get("hostnames", []))
        for sid in data.get("ids", []):  # convenience: {"ids": [2]} -> "server2"
            if not isinstance(sid, int) or isinstance(sid, bool):
                return _fail("<Error> 'ids' must be a list of integers", 400)
            hostnames.append(f"server{sid}")
        n = data.get("n", len(hostnames))
        if not isinstance(n, int) or isinstance(n, bool) or n < 1:
            return _fail("<Error> 'n' must be a positive integer", 400)
        if len(hostnames) > n:
            return _fail("<Error> Length of hostname list is more than removable instances", 400)
        existing = pool.names()
        unknown = [h for h in hostnames if h not in existing]
        if unknown:
            return _fail(f"<Error> Unknown server(s): {', '.join(unknown)}", 404)
        if n > len(existing):
            return _fail(f"<Error> Cannot remove {n} servers; only {len(existing)} exist", 400)

        victims = list(hostnames)
        pool_left = [h for h in existing if h not in victims]
        victims += random.sample(pool_left, n - len(victims))
        for name in victims:
            pool.remove_server(name)
        log.info("RM    %s", ", ".join(victims))
        return jsonify(message={"N": len(pool.up_names()), "replicas": pool.up_names(), "removed": victims},
                       status="successful")

    @app.get("/", defaults={"path": ""})
    @app.get("/<path:path>")
    def route(path: str):
        key = request.args.get("id") or str(random.getrandbits(48))
        candidates = ring.lookup_n(key, cfg.max_attempts)
        if not candidates:
            bump("errors")
            return _fail("<Error> No servers available", 503)
        bump("requests")

        last_error = "unknown"
        for attempt, name in enumerate(candidates):
            backend = pool.get(name)
            if backend is None:
                continue
            try:
                upstream = pool.http.get(
                    f"{backend.url}/{path}", params=list(request.args.items(multi=True)), timeout=cfg.request_timeout,
                    headers={"X-Forwarded-For": request.remote_addr or ""},
                )
            except requests.RequestException as exc:
                # Passive health check: a refused connection is evidence. Count it
                # and fail over to the next server clockwise on the ring.
                last_error = exc.__class__.__name__
                pool.record_failure(name)
                bump("retries")
                log.warning("request to %s failed (%s); attempt %d/%d", name, last_error,
                            attempt + 1, len(candidates))
                continue
            pool.count_served(name)
            resp = Response(upstream.content, status=upstream.status_code)
            for k, v in upstream.headers.items():
                if k.lower() not in HOP_BY_HOP:
                    resp.headers[k] = v
            resp.headers["X-Served-By"] = name
            return resp

        bump("errors")
        return _fail(f"<Error> All {len(candidates)} candidate servers failed ({last_error})", 502)

    app.config["shutdown"] = lambda: (pool.stop(), spawner.shutdown())
    return app


def main() -> None:  # used by `make local` and `python app.py`
    logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO"),
                        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s")
    app = create_app()
    try:
        app.run(host="0.0.0.0", port=int(os.environ.get("PORT", "5000")), threaded=True)
    finally:
        app.config["shutdown"]()


if __name__ == "__main__":
    main()

"""The server pool: who exists, who is healthy, who is on the ring.

State machine for each backend::

              1 success                       FALL consecutive failures
   starting ------------> up  <---------------------------------------+
                           |                                           |
                           +---------------- down <--------------------+
                                              |  ^
                                              |  | RISE consecutive successes
                                              +--+

Only backends in state ``up`` are on the hash ring. Requiring several
consecutive failures (``FALL``) stops one dropped packet from evicting a
healthy server; requiring several successes (``RISE``) stops a flapping server
from bouncing in and out of the ring.
"""
from __future__ import annotations

import logging
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Dict, List, Optional

import requests

from config import Config
from hashring import HashRing
from spawner import Spawner

log = logging.getLogger("lb.pool")


@dataclass
class Backend:
    name: str
    url: str
    state: str = "starting"  # starting | up | down
    fails: int = 0
    oks: int = 0
    served: int = 0
    managed: bool = False  # True if our spawner can restart it
    last_respawn: float = 0.0
    since: float = field(default_factory=time.time)


class Pool:
    def __init__(self, cfg: Config, ring: HashRing, spawner: Spawner):
        self.cfg = cfg
        self.ring = ring
        self.spawner = spawner
        self._lock = threading.RLock()
        self._backends: Dict[str, Backend] = {}
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        # Reused connections: much faster than a new TCP handshake per request.
        self.http = requests.Session()
        adapter = requests.adapters.HTTPAdapter(pool_connections=32, pool_maxsize=128, max_retries=0)
        self.http.mount("http://", adapter)
        self._probe_pool = ThreadPoolExecutor(max_workers=16, thread_name_prefix="probe")
        self._respawn_pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="respawn")

    # ---- naming ----------------------------------------------------------- #
    def url_for(self, name: str) -> str:
        host = name if ":" in name else f"{name}:{self.cfg.backend_port}"
        return f"http://{host}"

    # ---- registry --------------------------------------------------------- #
    def register(self, name: str, managed: Optional[bool] = None) -> Backend:
        """Track a backend. It joins the ring once its first heartbeat succeeds."""
        with self._lock:
            b = self._backends.get(name)
            if b is None:
                b = Backend(name, self.url_for(name))
                self._backends[name] = b
            b.managed = self.spawner.can_spawn if managed is None else managed
            return b

    def unregister(self, name: str) -> bool:
        with self._lock:
            b = self._backends.pop(name, None)
        self.ring.remove(name)
        return b is not None

    def names(self) -> List[str]:
        with self._lock:
            return sorted(self._backends)

    def up_names(self) -> List[str]:
        return self.ring.members()

    def down_names(self) -> List[str]:
        with self._lock:
            return sorted(n for n, b in self._backends.items() if b.state != "up")

    def get(self, name: str) -> Optional[Backend]:
        return self._backends.get(name)

    # ---- state transitions ------------------------------------------------ #
    def record_success(self, name: str) -> None:
        with self._lock:
            b = self._backends.get(name)
            if not b:
                return
            b.fails = 0
            b.oks += 1
            needed = 1 if b.state == "starting" else self.cfg.rise
            if b.state != "up" and b.oks >= needed:
                self._mark_up(b)

    def record_failure(self, name: str) -> None:
        with self._lock:
            b = self._backends.get(name)
            if not b:
                return
            b.oks = 0
            b.fails += 1
            if b.state == "up" and b.fails >= self.cfg.fall:
                self._mark_down(b)

    def _mark_up(self, b: Backend) -> None:
        b.state, b.since = "up", time.time()
        self.ring.add(b.name)
        log.info("UP    %s joined the ring (%d servers)", b.name, len(self.ring))

    def _mark_down(self, b: Backend) -> None:
        b.state, b.since = "down", time.time()
        self.ring.remove(b.name)
        log.warning("DOWN  %s removed from the ring (%d servers left)", b.name, len(self.ring))

    def count_served(self, name: str) -> None:
        b = self._backends.get(name)
        if b:
            with self._lock:
                b.served += 1

    # ---- probing ---------------------------------------------------------- #
    def probe(self, name: str) -> bool:
        b = self.get(name)
        if not b:
            return False
        try:
            r = self.http.get(b.url + "/heartbeat", timeout=self.cfg.heartbeat_timeout)
            return r.status_code == 200
        except requests.RequestException:
            return False

    def probe_all(self) -> None:
        """One health-check round: probe everyone in parallel, then update state."""
        names = self.names()
        results = list(self._probe_pool.map(self.probe, names))
        for name, ok in zip(names, results):
            (self.record_success if ok else self.record_failure)(name)
        self._maybe_respawn()

    def _maybe_respawn(self) -> None:
        if not (self.cfg.auto_respawn and self.spawner.can_spawn):
            return
        now = time.time()
        with self._lock:
            due = [
                b for b in self._backends.values()
                if b.state == "down" and b.managed and now - b.last_respawn >= self.cfg.respawn_cooldown
            ]
            for b in due:
                b.last_respawn = now
        for b in due:
            self._respawn_pool.submit(self._respawn, b.name)

    def _respawn(self, name: str) -> None:
        # Same name => same ring positions => the new server takes back exactly
        # the keys the dead one used to own.
        log.warning("RESPAWN %s", name)
        try:
            self.spawner.spawn(name)
        except Exception:
            log.exception("respawn of %s failed (will retry after cooldown)", name)

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                self.probe_all()
            except Exception:
                log.exception("health-check round failed")
            with self._lock:
                warming = any(b.state == "starting" for b in self._backends.values())
            # Poll quickly while servers are still booting, then settle down.
            self._stop.wait(0.5 if warming else self.cfg.heartbeat_interval)

    def start(self) -> None:
        if self._thread is None:
            self._thread = threading.Thread(target=self._loop, name="heartbeat", daemon=True)
            self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._probe_pool.shutdown(wait=False)
        self._respawn_pool.shutdown(wait=False)

    # ---- admin operations ------------------------------------------------- #
    def wait_until_up(self, name: str, timeout: float) -> bool:
        deadline = time.time() + timeout
        while time.time() < deadline:
            if self.probe(name):
                self.record_success(name)
                return True
            if self.spawner.alive(name) is False:  # crashed on startup: don't wait it out
                return False
            time.sleep(0.25)
        return False

    def add_server(self, name: str, spawn: bool) -> None:
        """Register (and optionally start) a server, waiting until it is healthy."""
        self.register(name)
        if spawn and self.spawner.can_spawn:
            self.spawner.spawn(name)
        if not self.wait_until_up(name, self.cfg.spawn_timeout):
            self.unregister(name)
            if spawn and self.spawner.can_spawn:
                self.spawner.kill(name)
            raise TimeoutError(f"{name} did not become healthy "
                               f"(timeout {self.cfg.spawn_timeout}s, or its process exited at startup)")

    def remove_server(self, name: str, kill: bool = True) -> None:
        self.unregister(name)  # stop routing first ...
        if kill and self.spawner.can_spawn:
            self.spawner.kill(name)  # ... then stop the process

    def snapshot(self) -> List[dict]:
        with self._lock:
            return [
                {
                    "name": b.name, "url": b.url, "state": b.state,
                    "consecutive_failures": b.fails, "requests_served": b.served,
                    "managed": b.managed, "state_since": b.since,
                }
                for b in sorted(self._backends.values(), key=lambda x: x.name)
            ]

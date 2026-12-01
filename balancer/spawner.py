"""Starting and stopping backend servers.

Three interchangeable strategies, picked with ``SPAWN_MODE``:

* ``docker`` - the balancer talks to the Docker daemon through the mounted
               socket and runs/removes containers. Used by docker-compose.
* ``local``  - runs ``server/app.py`` as a subprocess on 127.0.0.1:<port>.
               Server names look like ``127.0.0.1:9001``. No Docker needed;
               used by ``make local`` and the integration tests.
* ``none``   - the balancer never starts anything; servers are managed by
               someone else and merely registered by name.
"""
from __future__ import annotations

import logging
import os
import re
import socket
import subprocess
import sys
import threading
from typing import Dict, Iterable, Optional

log = logging.getLogger("lb.spawner")

NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,62}$")


def valid_name(name: str) -> bool:
    """Server names end up in container names and URLs: whitelist strictly."""
    return isinstance(name, str) and bool(NAME_RE.match(name))


def server_id_for(name: str) -> str:
    """Value for the SERVER_ID env var: ``server4`` -> ``4``, ``127.0.0.1:9001`` -> ``9001``."""
    m = re.search(r"(\d+)$", name)
    return m.group(1) if m else name


class Spawner:
    can_spawn = False

    def spawn(self, name: str) -> None:  # pragma: no cover - interface
        raise NotImplementedError

    def kill(self, name: str) -> None:  # pragma: no cover - interface
        raise NotImplementedError

    def suggest_name(self, taken: Iterable[str]) -> str:  # pragma: no cover - interface
        raise NotImplementedError

    def alive(self, name: str) -> Optional[bool]:
        """False if we know the server's process/container has died, None if unknown."""
        return None

    def shutdown(self) -> None:
        pass


class NullSpawner(Spawner):
    """Servers are externally managed; the balancer only routes to them."""

    def spawn(self, name: str) -> None:
        pass

    def kill(self, name: str) -> None:
        pass

    def suggest_name(self, taken: Iterable[str]) -> str:
        raise ValueError("SPAWN_MODE=none cannot invent server names: pass 'hostnames' explicitly")


class DockerSpawner(Spawner):
    can_spawn = True
    LABEL = "lb.managed"

    def __init__(self, image: str, network: str, client=None):
        if client is None:
            import docker  # imported lazily so the other modes don't need the package

            client = docker.from_env()
            client.ping()
        self.client = client
        self.image = image
        self.network = network

    def spawn(self, name: str) -> None:
        self.kill(name)  # replace any stale/dead container with the same name
        log.info("docker: starting container %s (image=%s network=%s)", name, self.image, self.network)
        self.client.containers.run(
            self.image,
            name=name,
            hostname=name,
            detach=True,
            network=self.network,
            environment={"SERVER_ID": server_id_for(name)},
            labels={self.LABEL: "true"},
        )

    def kill(self, name: str) -> None:
        try:
            self.client.containers.get(name).remove(force=True)
            log.info("docker: removed container %s", name)
        except Exception as exc:  # NotFound is the normal case
            if exc.__class__.__name__ != "NotFound":
                log.warning("docker: could not remove %s: %s", name, exc)

    def alive(self, name: str) -> Optional[bool]:
        try:
            return self.client.containers.get(name).status not in ("exited", "dead")
        except Exception:
            return None

    def suggest_name(self, taken: Iterable[str]) -> str:
        used = {int(m.group(1)) for n in taken if (m := re.fullmatch(r"server(\d+)", n))}
        return f"server{max(used, default=0) + 1}"


class LocalProcessSpawner(Spawner):
    can_spawn = True

    def __init__(self, server_script: Optional[str] = None):
        here = os.path.dirname(os.path.abspath(__file__))
        self.script = server_script or os.path.normpath(os.path.join(here, "..", "server", "app.py"))
        self._procs: Dict[str, subprocess.Popen] = {}
        self._lock = threading.Lock()

    @staticmethod
    def _port(name: str) -> int:
        try:
            return int(name.rsplit(":", 1)[1])
        except (IndexError, ValueError):
            raise ValueError(f"local server names must look like 127.0.0.1:<port>, got {name!r}")

    def spawn(self, name: str) -> None:
        port = self._port(name)
        self.kill(name)
        env = dict(os.environ, SERVER_ID=str(port))
        log.info("local: starting %s", name)
        with self._lock:
            # explicit --port makes the process easy to find with `pkill -f`
            self._procs[name] = subprocess.Popen(
                [sys.executable, self.script, "--port", str(port), "--host", "127.0.0.1"], env=env,
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )

    def kill(self, name: str) -> None:
        with self._lock:
            proc = self._procs.pop(name, None)
        if proc and proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                proc.kill()

    def suggest_name(self, taken: Iterable[str]) -> str:
        """First free port at or above 9001.

        Deliberately NOT "highest used port + 1": the OS hands out ports from
        32768+ to outgoing connections, and a server started on one of those
        would intermittently fail to bind.
        """
        used = set()
        for n in taken:
            try:
                used.add(self._port(n))
            except ValueError:
                pass
        port = 9001
        while port in used or not _port_free(port):
            port += 1
        return f"127.0.0.1:{port}"

    def alive(self, name: str) -> Optional[bool]:
        with self._lock:
            proc = self._procs.get(name)
        return None if proc is None else proc.poll() is None

    def shutdown(self) -> None:
        for name in list(self._procs):
            self.kill(name)


def _port_free(port: int) -> bool:
    """True if we could bind 127.0.0.1:<port> right now."""
    with socket.socket() as sock:
        try:
            sock.bind(("127.0.0.1", port))
            return True
        except OSError:
            return False


def make_spawner(mode: str, image: str, network: str) -> Spawner:
    mode = (mode or "none").lower()
    if mode == "docker":
        try:
            return DockerSpawner(image, network)
        except Exception as exc:
            log.warning("SPAWN_MODE=docker but Docker is unavailable (%s); falling back to 'none'. "
                        "Is /var/run/docker.sock mounted?", exc)
            return NullSpawner()
    if mode == "local":
        return LocalProcessSpawner()
    if mode == "none":
        return NullSpawner()
    raise ValueError(f"unknown SPAWN_MODE {mode!r} (docker | local | none)")

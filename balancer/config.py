"""All tunables, read from environment variables (see README for the table)."""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from typing import List


def _env(name: str, default, cast=str):
    raw = os.environ.get(name)
    return default if raw in (None, "") else cast(raw)


def _bool(raw: str) -> bool:
    return raw.strip().lower() in ("1", "true", "yes", "on")


@dataclass
class Config:
    # ring
    ring_slots: int = field(default_factory=lambda: _env("RING_SLOTS", 65536, int))
    virtual_nodes: int = field(default_factory=lambda: _env("VIRTUAL_NODES", 200, int))
    hash_name: str = field(default_factory=lambda: _env("HASH_FUNC", "md5"))
    # backends
    initial_servers: List[str] = field(
        default_factory=lambda: [s.strip() for s in _env("INITIAL_SERVERS", "").split(",") if s.strip()]
    )
    backend_port: int = field(default_factory=lambda: _env("BACKEND_PORT", 5000, int))
    # health checking
    heartbeat_interval: float = field(default_factory=lambda: _env("HEARTBEAT_INTERVAL", 2.0, float))
    heartbeat_timeout: float = field(default_factory=lambda: _env("HEARTBEAT_TIMEOUT", 1.0, float))
    fall: int = field(default_factory=lambda: _env("HEALTH_FALL", 3, int))   # failures before DOWN
    rise: int = field(default_factory=lambda: _env("HEALTH_RISE", 2, int))   # successes before UP again
    # proxying
    request_timeout: float = field(default_factory=lambda: _env("REQUEST_TIMEOUT", 5.0, float))
    max_attempts: int = field(default_factory=lambda: _env("MAX_ATTEMPTS", 3, int))
    # spawning / self-healing
    spawn_mode: str = field(default_factory=lambda: _env("SPAWN_MODE", "none"))  # docker | local | none
    auto_respawn: bool = field(default_factory=lambda: _env("AUTO_RESPAWN", "true", _bool))
    respawn_cooldown: float = field(default_factory=lambda: _env("RESPAWN_COOLDOWN", 10.0, float))
    spawn_timeout: float = field(default_factory=lambda: _env("SPAWN_TIMEOUT", 20.0, float))
    server_image: str = field(default_factory=lambda: _env("SERVER_IMAGE", "lb-server:latest"))
    docker_network: str = field(default_factory=lambda: _env("DOCKER_NETWORK", "lb_net"))
    # admin
    admin_token: str = field(default_factory=lambda: _env("ADMIN_TOKEN", ""))
    # set False in tests to drive the health checker by hand
    start_background: bool = True

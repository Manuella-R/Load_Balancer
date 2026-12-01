"""End-to-end: real backend processes, real HTTP, real failure + recovery."""
import socket
import time
from collections import Counter

import pytest

from app import create_app
from config import Config
from spawner import LocalProcessSpawner


def free_ports(n):
    socks = [socket.socket() for _ in range(n)]
    for s in socks:
        s.bind(("127.0.0.1", 0))
    ports = [s.getsockname()[1] for s in socks]
    for s in socks:
        s.close()
    return ports


def wait_for(cond, timeout=15, step=0.1):
    end = time.time() + timeout
    while time.time() < end:
        if cond():
            return True
        time.sleep(step)
    return False


@pytest.fixture
def lb():
    ports = free_ports(3)
    names = [f"127.0.0.1:{p}" for p in ports]
    spawner = LocalProcessSpawner()
    cfg = Config(
        initial_servers=names, spawn_mode="local", heartbeat_interval=0.2, heartbeat_timeout=0.5,
        fall=2, rise=2, respawn_cooldown=1.0, spawn_timeout=15, request_timeout=2,
    )
    for n in names:
        spawner.spawn(n)
    app = create_app(cfg, spawner)
    client = app.test_client()
    assert wait_for(lambda: client.get("/rep").json["message"]["N"] == 3), "servers never became healthy"
    yield client, names, app
    app.config["shutdown"]()


def serve(client, ids):
    out = {}
    for i in ids:
        r = client.get(f"/home?id={i}")
        out[i] = (r.status_code, r.headers.get("X-Served-By"))
    return out


def test_routes_everything_and_is_sticky(lb):
    client, names, _ = lb
    first = serve(client, range(600))
    again = serve(client, range(600))
    assert all(code == 200 for code, _ in first.values())
    assert first == again                                # same id -> same server
    counts = Counter(s for _, s in first.values())
    assert set(counts) == set(names) and min(counts.values()) > 80
    body = client.get("/home?id=5").json
    assert body["status"] == "successful" and body["message"].startswith("Hello from Server: ")


def test_unknown_path_is_forwarded_404(lb):
    client, _, _ = lb
    r = client.get("/nope?id=1")
    assert r.status_code == 404 and r.json["status"] == "failure"


def test_add_then_remove_moves_only_expected_keys(lb):
    client, names, _ = lb
    before = serve(client, range(800))
    r = client.post("/add", json={"n": 1})               # auto-named + auto-spawned
    assert r.status_code == 200, r.json
    new = r.json["message"]["added"][0]
    assert r.json["message"]["N"] == 4
    after = serve(client, range(800))
    moved = [i for i in before if before[i] != after[i]]
    assert moved and all(after[i][1] == new for i in moved)
    assert 0.10 < len(moved) / 800 < 0.40

    r = client.delete("/rm", json={"hostnames": [new]})
    assert r.status_code == 200 and r.json["message"]["N"] == 3
    assert serve(client, range(800)) == before          # exactly back to the start


def test_rm_random_when_hostnames_omitted(lb):
    client, _, _ = lb
    r = client.delete("/rm", json={"n": 1})
    assert r.status_code == 200 and len(r.json["message"]["removed"]) == 1
    assert client.get("/rep").json["message"]["N"] == 2


def test_validation_errors(lb):
    client, names, _ = lb
    assert client.post("/add", json={"n": 1, "hostnames": ["a", "b"]}).status_code == 400
    assert client.post("/add", json={"n": 1, "hostnames": ["bad name!"]}).status_code == 400
    assert client.post("/add", json={"n": 0}).status_code == 400
    assert client.post("/add", json={"n": 1, "hostnames": [names[0]]}).status_code == 409
    assert client.post("/add", data="notjson", content_type="text/plain").status_code == 400
    assert client.delete("/rm", json={"hostnames": ["ghost"]}).status_code == 404
    assert client.delete("/rm", json={"n": 9}).status_code == 400


def test_add_rolls_back_when_server_never_becomes_healthy():
    class DeadSpawner(LocalProcessSpawner):
        def spawn(self, name):          # pretends to start something, but nothing listens
            self.spawn_calls = getattr(self, "spawn_calls", []) + [name]

    sp = DeadSpawner()
    app = create_app(Config(spawn_mode="local", start_background=False, spawn_timeout=0.6), sp)
    c = app.test_client()
    r = c.post("/add", json={"n": 2, "hostnames": ["127.0.0.1:9"]})
    assert r.status_code == 500 and "did not become healthy" in r.json["message"]
    assert c.get("/rep").json["message"] == {"N": 0, "replicas": [], "down": []}   # rolled back


def test_add_failure_leaves_no_ghost_server():
    cfg = Config(spawn_mode="none", start_background=False, spawn_timeout=0.5)
    app = create_app(cfg)
    c = app.test_client()
    assert c.get("/home").status_code == 503
    assert c.post("/add", json={"n": 1}).status_code == 400      # none-mode can't invent names
    assert c.post("/add", json={"hostnames": ["127.0.0.1:1"]}).status_code == 500
    assert c.get("/rep").json["message"] == {"N": 0, "replicas": [], "down": []}


def test_failover_then_eviction_then_respawn(lb):
    client, names, app = lb
    spawner = app.config["pool"].spawner
    victim = names[1]
    pool = app.config["pool"]
    events = []                                   # record transitions instead of racing them
    orig_down, orig_up = pool._mark_down, pool._mark_up
    pool._mark_down = lambda b: (events.append(("down", b.name)), orig_down(b))
    pool._mark_up = lambda b: (events.append(("up", b.name)), orig_up(b))
    before = serve(client, range(500))
    owned = [i for i, (_, s) in before.items() if s == victim]
    assert owned

    spawner.kill(victim)                                  # crash it

    # 1) Immediately: every request still succeeds (passive fail-over).
    right_after = serve(client, owned[:25])        # fast: the respawn needs ~1s to boot
    assert all(code == 200 for code, _ in right_after.values())
    assert all(s != victim for _, s in right_after.values())
    during = serve(client, range(500))             # may span eviction + respawn: still no errors
    assert all(code == 200 for code, _ in during.values())

    # 2) It was evicted from the ring ...
    assert wait_for(lambda: ("down", victim) in events)
    # 3) ... and auto-respawn brought the SAME name back, so keys return home.
    assert wait_for(lambda: ("up", victim) in events, timeout=20)
    assert events.index(("down", victim)) < events.index(("up", victim))
    assert victim in client.get("/rep").json["message"]["replicas"]
    assert serve(client, range(500)) == before


def test_no_respawn_when_disabled():
    ports = free_ports(2)
    names = [f"127.0.0.1:{p}" for p in ports]
    sp = LocalProcessSpawner()
    for n in names:
        sp.spawn(n)
    cfg = Config(initial_servers=names, spawn_mode="local", auto_respawn=False,
                 heartbeat_interval=0.2, fall=2, rise=2)
    app = create_app(cfg, sp)
    c = app.test_client()
    try:
        assert wait_for(lambda: c.get("/rep").json["message"]["N"] == 2)
        sp.kill(names[0])
        assert wait_for(lambda: c.get("/rep").json["message"]["N"] == 1)
        time.sleep(2)
        assert c.get("/rep").json["message"]["N"] == 1
        sp.spawn(names[0])                                # operator restarts it by hand
        assert wait_for(lambda: c.get("/rep").json["message"]["N"] == 2)   # re-admitted by RISE
    finally:
        app.config["shutdown"]()


def test_admin_token():
    cfg = Config(spawn_mode="none", start_background=False, admin_token="s3cret", spawn_timeout=0.5)
    c = create_app(cfg).test_client()
    assert c.post("/add", json={"hostnames": ["x"]}).status_code == 401
    assert c.delete("/rm", json={"n": 1}).status_code == 401
    assert c.get("/rep").status_code == 200                              # reads stay open
    r = c.post("/add", json={"hostnames": ["127.0.0.1:1"]}, headers={"Authorization": "Bearer s3cret"})
    assert r.status_code == 500                                          # authorised (then fails: nothing listening)


def test_stats_and_health(lb):
    client, names, _ = lb
    serve(client, range(50))
    s = client.get("/stats").json
    assert s["totals"]["requests"] == 50
    assert sum(b["requests_served"] for b in s["backends"]) == 50
    assert abs(sum(s["ownership"].values()) - 1) < 1e-3
    assert client.get("/health").json["servers_up"] == 3


def test_add_fails_fast_when_the_server_process_crashes(tmp_path):
    crasher = tmp_path / "crash.py"
    crasher.write_text("import sys; sys.exit(3)")
    sp = LocalProcessSpawner(server_script=str(crasher))
    app = create_app(Config(spawn_mode="local", start_background=False, spawn_timeout=15), sp)
    t0 = time.time()
    r = app.test_client().post("/add", json={"n": 1})
    assert r.status_code == 500
    assert time.time() - t0 < 5          # did not wait out the 15 s timeout


def test_suggested_local_ports_avoid_the_ephemeral_range():
    sp = LocalProcessSpawner()
    name = sp.suggest_name(["127.0.0.1:50000", "127.0.0.1:50001"])
    assert 9001 <= int(name.rsplit(":", 1)[1]) < 20000

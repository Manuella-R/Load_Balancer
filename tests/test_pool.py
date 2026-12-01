"""Health state machine, tested without any network (probe is faked)."""
import pytest

from config import Config
from hashring import HashRing
from pool import Pool
from spawner import Spawner, valid_name, server_id_for, DockerSpawner


class FakeSpawner(Spawner):
    can_spawn = True

    def __init__(self):
        self.spawned, self.killed = [], []

    def spawn(self, name): self.spawned.append(name)
    def kill(self, name): self.killed.append(name)
    def suggest_name(self, taken): return "server%d" % (len(list(taken)) + 1)


def make_pool(**kw):
    cfg = Config(start_background=False, fall=3, rise=2, respawn_cooldown=0, **kw)
    sp = FakeSpawner()
    return Pool(cfg, HashRing(), sp), sp


def test_starting_to_up_after_one_success():
    pool, _ = make_pool()
    pool.register("s1")
    assert pool.up_names() == []
    pool.record_success("s1")
    assert pool.up_names() == ["s1"]


def test_needs_fall_failures_to_go_down():
    pool, _ = make_pool()
    pool.register("s1"); pool.record_success("s1")
    pool.record_failure("s1"); pool.record_failure("s1")
    assert pool.up_names() == ["s1"]           # 2 < FALL=3: still serving
    pool.record_failure("s1")
    assert pool.up_names() == [] and pool.down_names() == ["s1"]


def test_success_resets_failure_streak():
    pool, _ = make_pool()
    pool.register("s1"); pool.record_success("s1")
    for _ in range(2):
        pool.record_failure("s1")
    pool.record_success("s1")
    for _ in range(2):
        pool.record_failure("s1")
    assert pool.up_names() == ["s1"]


def test_needs_rise_successes_to_come_back():
    pool, _ = make_pool()
    pool.register("s1"); pool.record_success("s1")
    for _ in range(3):
        pool.record_failure("s1")
    pool.record_success("s1")
    assert pool.up_names() == []               # 1 < RISE=2
    pool.record_success("s1")
    assert pool.up_names() == ["s1"]


def test_respawn_only_for_down_managed_servers():
    pool, sp = make_pool()
    pool.register("s1"); pool.register("ext", managed=False)
    for n in ("s1", "ext"):
        pool.record_success(n)
        for _ in range(3):
            pool.record_failure(n)
    pool._maybe_respawn()
    pool._respawn_pool.shutdown(wait=True)
    assert sp.spawned == ["s1"]


def test_removed_server_is_forgotten_and_not_respawned():
    pool, sp = make_pool()
    pool.register("s1"); pool.record_success("s1")
    pool.remove_server("s1")
    pool.probe_all = lambda: None
    pool._maybe_respawn()
    assert sp.killed == ["s1"] and pool.names() == [] and pool.up_names() == []


def test_unknown_server_events_are_ignored():
    pool, _ = make_pool()
    pool.record_success("ghost"); pool.record_failure("ghost")
    assert pool.names() == []


@pytest.mark.parametrize("name,ok", [
    ("server1", True), ("127.0.0.1:9001", True), ("a_b-c.d", True),
    ("", False), ("-x", False), ("a b", False), ("a;rm -rf /", False),
    ("x" * 64, False), ("../etc", False), (None, False), (5, False),
])
def test_valid_name(name, ok):
    assert valid_name(name) is ok


def test_server_id_for():
    assert server_id_for("server4") == "4"
    assert server_id_for("127.0.0.1:9001") == "9001"
    assert server_id_for("alpha") == "alpha"


class FakeContainers:
    def __init__(self): self.run_calls, self.removed, self.existing = [], [], {"old"}
    def run(self, image, **kw): self.run_calls.append((image, kw))
    def get(self, name):
        if name not in self.existing:
            class NotFound(Exception): pass
            raise NotFound()
        existing = self.existing
        class C:
            def remove(self_inner, force): existing.discard(name); self.removed.append(name)
        return C()


class FakeDocker:
    def __init__(self): self.containers = FakeContainers()


def test_docker_spawner_with_fake_client():
    client = FakeDocker()
    sp = DockerSpawner("img:1", "lb_net", client=client)
    sp.spawn("old")        # existing container is removed first
    sp.spawn("server7")    # nothing to remove: NotFound is swallowed
    assert client.containers.removed == ["old"]
    image, kw = client.containers.run_calls[0]
    assert image == "img:1" and kw["name"] == "old" and kw["network"] == "lb_net"
    assert kw["environment"] == {"SERVER_ID": "old"} and kw["labels"] == {"lb.managed": "true"}
    assert client.containers.run_calls[1][1]["environment"] == {"SERVER_ID": "7"}
    assert sp.suggest_name(["server1", "server3", "other"]) == "server4"

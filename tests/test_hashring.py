import statistics as st
from collections import Counter

import pytest

from hashring import HashRing, server_number


def make(names, **kw):
    r = HashRing(**kw)
    for n in names:
        r.add(n)
    return r


def owners(ring, n=5000):
    return {str(i): ring.lookup(str(i)) for i in range(n)}


def test_empty_ring():
    r = HashRing()
    assert r.lookup("1") is None
    assert r.lookup_n("1", 3) == []
    assert r.ownership() == {}


def test_single_server_gets_everything():
    r = make(["a"])
    assert {r.lookup(str(i)) for i in range(200)} == {"a"}
    assert r.ownership() == {"a": 1.0}


def test_deterministic_and_history_independent():
    a = make(["s1", "s2", "s3"])
    b = make(["s3", "s1", "s2"])
    c = make(["s1", "s2", "s3", "s4"])
    c.remove("s4")
    assert a._snap == b._snap == c._snap


def test_remove_then_readd_restores_exact_ring():
    r = make(["s1", "s2", "s3"])
    before = r._snap
    r.remove("s2")
    r.add("s2")
    assert r._snap == before


def test_add_only_moves_keys_to_the_new_server():
    r = make(["s1", "s2", "s3"])
    before = owners(r)
    r.add("s4")
    after = owners(r)
    moved = [k for k in before if before[k] != after[k]]
    assert all(after[k] == "s4" for k in moved)          # nobody else reshuffles
    assert 0.10 < len(moved) / len(before) < 0.40        # ~1/4 expected


def test_remove_only_moves_the_removed_servers_keys():
    r = make(["s1", "s2", "s3", "s4"])
    before = owners(r)
    r.remove("s3")
    after = owners(r)
    for k in before:
        if before[k] != "s3":
            assert after[k] == before[k]
        else:
            assert after[k] != "s3"


def test_lookup_n_distinct_and_matches_failover():
    r = make(["s1", "s2", "s3", "s4"])
    agree = 0
    for i in range(300):
        key = str(i)
        chain = r.lookup_n(key, 3)
        assert len(chain) == len(set(chain)) == 3
        assert chain[0] == r.lookup(key)
        # The 2nd candidate is who would own the key if the 1st were removed.
        # Exception (rare): the removed server was shadowing another server's
        # colliding vnode, which reappears on removal. Harmless for fail-over.
        r2 = make([s for s in r.members() if s != chain[0]])
        agree += r2.lookup(key) == chain[1]
    assert agree >= 0.97 * 300


def test_lookup_n_capped_by_server_count():
    r = make(["s1", "s2"])
    assert len(r.lookup_n("7", 5)) == 2


def test_ownership_sums_to_one_and_matches_sampling():
    r = make(["s1", "s2", "s3"])
    own = r.ownership()
    assert sum(own.values()) == pytest.approx(1.0)
    counts = Counter(r.lookup(str(i)) for i in range(20000))
    for name, frac in own.items():
        assert counts[name] / 20000 == pytest.approx(frac, abs=0.03)


def test_md5_is_reasonably_balanced():
    r = make(["server1", "server2", "server3"])
    counts = [Counter(r.lookup(str(i)) for i in range(10000))[f"server{i}"] for i in (1, 2, 3)]
    assert st.pstdev(counts) / st.mean(counts) < 0.25
    assert min(counts) > 2000


def test_collisions_shadow_instead_of_moving_other_servers():
    """Tiny ring => lots of collisions. Removing a server must still move only its keys."""
    r = make(["a", "b", "c", "d"], slots=64, vnodes=16)
    assert r.describe()["shadowed_vnodes"] > 0
    before = owners(r, 500)
    r.remove("c")
    after = owners(r, 500)
    for k in before:
        if before[k] != "c":
            assert after[k] == before[k]


def test_collision_winner_is_alphabetically_first():
    r = HashRing(slots=1, vnodes=3)        # every vnode lands on slot 0
    r.set_members(["zeta", "alpha"])
    assert r.lookup("123") == "alpha"
    assert r.describe()["virtual_nodes"] == 1


def test_set_members_and_contains():
    r = HashRing()
    r.set_members(["x", "y"])
    assert "x" in r and len(r) == 2


def test_quadratic_hash_is_badly_skewed_on_a_big_ring():
    """Documents WHY md5 is the default: vnode slots cluster near zero."""
    r = HashRing(slots=65536, vnodes=50, hash_name="quadratic")
    for n in ("server1", "server2", "server3"):
        r.add(n)
    assert max(r.ownership().values()) > 0.6


def test_server_number():
    assert server_number("server3") == 3
    assert server_number("127.0.0.1:9001") == 9001
    assert server_number("alpha") == server_number("alpha")


def test_bad_arguments():
    with pytest.raises(ValueError):
        HashRing(slots=0)
    with pytest.raises(ValueError):
        HashRing(hash_name="nope")

"""Consistent-hash ring.

Pure Python, no Flask / Docker / network imports, so it can be unit-tested and
simulated in isolation (see ``tests/test_hashring.py`` and ``scripts/``).

Design
------
* The ring has ``slots`` positions numbered ``0 .. slots-1`` (default 65536).
* Every server owns ``vnodes`` *virtual nodes* (default 100). Each virtual node
  is placed at a slot given by a hash of (server name, replica number).
* A request key is hashed to a slot and served by the first virtual node found
  walking clockwise (towards higher slot numbers, wrapping around).
* If two virtual nodes land on the same slot, the server whose name sorts first
  keeps it and the other virtual node is simply *shadowed* (unused).

Why shadowing instead of linear probing
---------------------------------------
Probing ("slot taken? try the next one") makes a server's final positions depend
on which *other* servers exist. Removing server B could then shift server C's
displaced virtual nodes, and keys that never belonged to B would move. That
breaks the core promise of consistent hashing: *removing a server only moves
that server's keys*. With shadowing, a server's positions are a pure function
of its own name, so nothing else can ever move. On a 65 536-slot ring with
a few hundred virtual nodes, collisions are rare, so shadowing costs ~nothing.

Lookups are lock-free: a rebuilt ring is an immutable snapshot (two parallel
tuples) swapped in with a single attribute assignment, which is atomic in
CPython. Readers never block on writers.
"""

from __future__ import annotations

import bisect
import hashlib
import re
import threading
import zlib
from typing import Dict, Iterable, List, Optional, Tuple


# --------------------------------------------------------------------------- #
# Hash functions
# --------------------------------------------------------------------------- #
def server_number(name: str) -> int:
    """Stable integer identity for a server name.

    ``server3`` -> 3, ``127.0.0.1:9001`` -> 9001. Names without trailing digits
    fall back to a CRC32 so they still get a stable number. Only the
    quadratic hash needs this; MD5 hashes the name text directly.
    """
    m = re.search(r"(\d+)$", name)
    return int(m.group(1)) if m else zlib.crc32(name.encode())


def _request_number(key: str) -> int:
    return int(key) if key.lstrip("-").isdigit() else zlib.crc32(key.encode())


class Md5Hasher:
    """Well-mixed hashing: output bits look random regardless of the input."""

    name = "md5"

    def __init__(self, slots: int):
        self.slots = slots

    @staticmethod
    def _h(text: str) -> int:
        digest = hashlib.md5(text.encode(), usedforsecurity=False).digest()
        return int.from_bytes(digest[:8], "big")

    def request(self, key: str) -> int:
        return self._h("req:" + key) % self.slots

    def vnode(self, server: str, j: int) -> int:
        return self._h(f"srv:{server}#{j}") % self.slots


class QuadraticHasher:
    """The textbook polynomial hashes, kept for comparison (analysis A-4).

        H(i)    = i^2 + 2i + 17           (request i)
        Phi(i,j)= i^2 + j^2 + 2j + 25     (server i, replica j)

    Cheap, but low bits of polynomials of sequential integers are very
    regular, so slot usage clusters. Do not use this in production.
    """

    name = "quadratic"

    def __init__(self, slots: int):
        self.slots = slots

    def request(self, key: str) -> int:
        i = _request_number(key)
        return (i * i + 2 * i + 17) % self.slots

    def vnode(self, server: str, j: int) -> int:
        i = server_number(server)
        return (i * i + j * j + 2 * j + 25) % self.slots


HASHERS = {"md5": Md5Hasher, "quadratic": QuadraticHasher}


# --------------------------------------------------------------------------- #
# The ring
# --------------------------------------------------------------------------- #
class HashRing:
    def __init__(self, slots: int = 65536, vnodes: int = 100, hash_name: str = "md5"):
        if slots < 1 or vnodes < 1:
            raise ValueError("slots and vnodes must be >= 1")
        if hash_name not in HASHERS:
            raise ValueError(f"unknown hash {hash_name!r}; choose from {sorted(HASHERS)}")
        self.slots = slots
        self.vnodes = vnodes
        self.hasher = HASHERS[hash_name](slots)
        self._members: set = set()
        self._write_lock = threading.Lock()
        # Immutable snapshot: (sorted slot positions, owner of each position)
        self._snap: Tuple[Tuple[int, ...], Tuple[str, ...]] = ((), ())

    # ---- membership ------------------------------------------------------- #
    def members(self) -> List[str]:
        return sorted(self._members)

    def __len__(self) -> int:
        return len(self._members)

    def __contains__(self, name: str) -> bool:
        return name in self._members

    def add(self, name: str) -> bool:
        """Add a server. Returns False if it was already present."""
        with self._write_lock:
            if name in self._members:
                return False
            self._snap = self._build(self._members | {name})
            self._members.add(name)
            return True

    def remove(self, name: str) -> bool:
        """Remove a server. Returns False if it was not present."""
        with self._write_lock:
            if name not in self._members:
                return False
            self._snap = self._build(self._members - {name})
            self._members.discard(name)
            return True

    def set_members(self, names: Iterable[str]) -> None:
        with self._write_lock:
            names = set(names)
            self._snap = self._build(names)
            self._members = names

    def _build(self, names: Iterable[str]) -> Tuple[Tuple[int, ...], Tuple[str, ...]]:
        taken: Dict[int, str] = {}
        for name in sorted(names):  # sorted => the collision winner is deterministic
            for j in range(self.vnodes):
                taken.setdefault(self.hasher.vnode(name, j), name)
        positions = tuple(sorted(taken))
        return positions, tuple(taken[p] for p in positions)

    # ---- lookups ---------------------------------------------------------- #
    def lookup(self, key: str) -> Optional[str]:
        """Server responsible for ``key`` (None if the ring is empty)."""
        positions, owners = self._snap
        if not positions:
            return None
        idx = bisect.bisect_left(positions, self.hasher.request(str(key)))
        return owners[idx % len(positions)]

    def lookup_n(self, key: str, n: int) -> List[str]:
        """Up to ``n`` *distinct* servers in clockwise order from ``key``.

        The first entry equals ``lookup(key)``. The rest are the natural
        fail-over candidates: exactly who would own the key if the earlier
        ones were removed from the ring.
        """
        positions, owners = self._snap
        if not positions:
            return []
        idx = bisect.bisect_left(positions, self.hasher.request(str(key)))
        found: List[str] = []
        for step in range(len(positions)):
            owner = owners[(idx + step) % len(positions)]
            if owner not in found:
                found.append(owner)
                if len(found) == n:
                    break
        return found

    # ---- introspection ---------------------------------------------------- #
    def ownership(self) -> Dict[str, float]:
        """Fraction of the slot space each server owns (analytic, no sampling).

        A virtual node owns the arc from the previous virtual node (exclusive)
        up to itself (inclusive); the first one also owns the wrap-around.
        """
        positions, owners = self._snap
        if not positions:
            return {}
        share: Dict[str, int] = {}
        prev = positions[-1] - self.slots
        for pos, owner in zip(positions, owners):
            share[owner] = share.get(owner, 0) + (pos - prev)
            prev = pos
        return {name: share[name] / self.slots for name in sorted(share)}

    def describe(self) -> dict:
        positions, _ = self._snap
        wanted = len(self._members) * self.vnodes
        return {
            "slots": self.slots,
            "vnodes_per_server": self.vnodes,
            "hash": self.hasher.name,
            "servers": len(self._members),
            "virtual_nodes": len(positions),
            "shadowed_vnodes": wanted - len(positions),
        }

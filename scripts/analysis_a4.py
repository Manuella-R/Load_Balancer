#!/usr/bin/env python3
"""A-4: offline experiments on the hash ring itself (no servers needed).

  1. Hash functions: textbook quadratic vs MD5, same ring, same 10 000 requests.
  2. Virtual nodes: how imbalance shrinks as K grows (averaged over 200 random server sets).
  3. Why consistent hashing at all: keys that move when a 4th server joins,
     compared with the naive `hash(key) % N`.

    python scripts/analysis_a4.py
"""
import os
import random
import statistics as st
import sys
from collections import Counter

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "balancer"))
from hashring import HashRing, Md5Hasher  # noqa: E402
from loadlib import img_path  # noqa: E402

KEYS = 10_000
SERVERS = ["server1", "server2", "server3"]


def ring_of(names, slots, k, h):
    r = HashRing(slots, k, h)
    r.set_members(names)
    return r


def shares(r, names):
    c = Counter(r.lookup(str(i)) for i in range(KEYS))
    return [c.get(n, 0) for n in names]


def cv(vals):
    return 100 * st.pstdev(vals) / st.mean(vals)


def main() -> None:
    random.seed(1)

    # ---- 1. hash functions -------------------------------------------------
    configs = [("quadratic", 512, 9), ("quadratic", 512, 50), ("quadratic", 65536, 200),
               ("md5", 512, 9), ("md5", 512, 50), ("md5", 65536, 200)]
    print("1) Hash functions, 3 servers, 10 000 sequential request ids")
    print(f"{'hash':<10}{'slots':>7}{'K':>5}   {'server1':>8}{'server2':>8}{'server3':>8}   {'CV%':>6}")
    res1 = []
    for h, slots, k in configs:
        vals = shares(ring_of(SERVERS, slots, k, h), SERVERS)
        res1.append((f"{h}\n{slots}\nK={k}", vals))
        print(f"{h:<10}{slots:>7}{k:>5}   {vals[0]:>8}{vals[1]:>8}{vals[2]:>8}   {cv(vals):>6.1f}")

    # ---- 2. virtual-node sweep --------------------------------------------
    print("\n2) Imbalance vs virtual nodes per server (md5, 65536 slots, 200 random server sets)")
    print(f"{'K':>5}  {'3 servers CV%':>14}  {'6 servers CV%':>14}   fit ~ 72/sqrt(K)")
    ks = [1, 5, 10, 25, 50, 100, 200, 500]
    sweep = {3: [], 6: []}
    for k in ks:
        row = []
        for n in (3, 6):
            vals = []
            for _ in range(200):
                names = [f"node-{random.getrandbits(32):x}" for _ in range(n)]
                own = list(ring_of(names, 65536, k, "md5").ownership().values())
                own += [0.0] * (n - len(own))
                vals.append(cv(own))
            sweep[n].append(st.mean(vals))
            row.append(st.mean(vals))
        print(f"{k:>5}  {row[0]:>14.1f}  {row[1]:>14.1f}   {72 / k ** 0.5:>10.1f}")

    # ---- 3. movement on resize ---------------------------------------------
    keys = [str(i) for i in range(KEYS)]
    hasher = Md5Hasher(2 ** 32)
    mod3 = {k: hasher.request(k) % 3 for k in keys}
    mod4 = {k: hasher.request(k) % 4 for k in keys}
    modulo_moved = sum(mod3[k] != mod4[k] for k in keys) / KEYS
    r = ring_of(SERVERS, 65536, 100, "md5")
    before = {k: r.lookup(k) for k in keys}
    r.add("server4")
    after = {k: r.lookup(k) for k in keys}
    ring_moved = sum(before[k] != after[k] for k in keys) / KEYS
    bad = sum(before[k] != after[k] and after[k] != "server4" for k in keys)
    print("\n3) Adding a 4th server: keys that change server")
    print(f"   hash % N         : {modulo_moved:6.1%}   (theory: 1 - 1/4 = 75%)")
    print(f"   consistent hash  : {ring_moved:6.1%}   (theory: 1/4 = 25%)   moved to someone other than the new server: {bad}")

    # ---- plots ---------------------------------------------------------------
    fig, ax = plt.subplots(1, 3, figsize=(17, 4.8))
    w = 0.25
    for j in range(3):
        ax[0].bar([i + (j - 1) * w for i in range(len(res1))], [v[j] for _, v in res1], w, label=f"server{j+1}")
    ax[0].axhline(KEYS / 3, color="k", ls="--", lw=1)
    ax[0].set_xticks(range(len(res1)), [n for n, _ in res1], fontsize=8)
    ax[0].set(title="1) Hash function: requests per server", ylabel="requests")
    ax[0].legend(fontsize=8)
    ax[1].plot(ks, sweep[3], "o-", label="3 servers")
    ax[1].plot(ks, sweep[6], "s-", label="6 servers")
    ax[1].plot(ks, [72 / k ** .5 for k in ks], "k:", label="fit: 72/sqrt(K)")
    ax[1].set(title="2) More virtual nodes, less imbalance", xlabel="virtual nodes per server (K)",
              ylabel="CV %", xscale="log")
    ax[1].legend(); ax[1].grid(alpha=.3)
    ax[2].bar(["hash % N", "consistent\nhashing"], [modulo_moved * 100, ring_moved * 100], color=["#e45756", "#54a24b"])
    ax[2].set(title="3) Keys moved when going from 3 to 4 servers", ylabel="% of keys")
    for i, v in enumerate([modulo_moved, ring_moved]):
        ax[2].text(i, v * 100 + 1, f"{v:.0%}", ha="center")
    fig.tight_layout()
    fig.savefig(img_path("a4_hash_analysis.png"), dpi=130)
    print("\nsaved", img_path("a4_hash_analysis.png"))


if __name__ == "__main__":
    main()

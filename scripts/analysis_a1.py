#!/usr/bin/env python3
"""A-1: send N requests (ids 0..N-1) and show how evenly they spread.

    python scripts/analysis_a1.py [--url http://localhost:5000] [-n 10000]
"""
import argparse
import asyncio
import json

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt

from loadlib import fire, img_path, replicas, summarize


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", default="http://localhost:5000")
    ap.add_argument("-n", type=int, default=10000)
    ap.add_argument("--concurrency", type=int, default=64)
    ap.add_argument("--out", default="a1_load_distribution.png")
    a = ap.parse_args()

    print(f"replicas: {replicas(a.url)}")
    counts, failed, lat = asyncio.run(fire(a.url, range(a.n), a.concurrency))
    s = summarize(counts)
    print(f"\n{'server':<22}{'requests':>10}{'share':>9}")
    for name in sorted(counts):
        print(f"{name:<22}{counts[name]:>10}{counts[name] / s['total']:>9.1%}")
    print(f"\nfailed: {failed}   CV: {s['cv_percent']:.1f}%   max/mean: {s['max_over_mean']:.2f}   "
          f"p50/p99 latency: {sorted(lat)[len(lat)//2]*1000:.1f}/{sorted(lat)[int(len(lat)*.99)]*1000:.1f} ms")

    names = sorted(counts)
    fig, ax = plt.subplots(figsize=(7, 4))
    bars = ax.bar(names, [counts[n] for n in names], color="#4c78a8")
    ax.axhline(s["mean"], color="#e45756", ls="--", label=f"ideal ({s['mean']:.0f})")
    ax.bar_label(bars)
    ax.set(title=f"A-1: {a.n} requests across {len(names)} servers (CV {s['cv_percent']:.1f}%)",
           ylabel="requests handled")
    ax.legend()
    fig.tight_layout()
    fig.savefig(img_path(a.out), dpi=130)
    print("saved", img_path(a.out))
    print(json.dumps({"counts": counts, **s}))


if __name__ == "__main__":
    main()

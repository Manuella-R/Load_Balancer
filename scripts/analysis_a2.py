#!/usr/bin/env python3
"""A-2: scale from N=2 to N=6 servers (automatically, via /add and /rm) and
measure how evenly 10 000 requests spread at each size.

    python scripts/analysis_a2.py [--url http://localhost:5000] [--min 2] [--max 6]

Note: the *average* requests per server is always total/N, so it says nothing
about balance. The interesting numbers are the CV and max/mean.
"""
import argparse
import asyncio

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt

from loadlib import api, fire, img_path, replicas, summarize


def scale_to(url: str, n: int, token: str) -> None:
    cur = len(replicas(url))
    if n > cur:
        r = api(url, "/add", "POST", {"n": n - cur}, token)
    elif n < cur:
        r = api(url, "/rm", "DELETE", {"n": cur - n}, token)
    else:
        return
    if r.get("status") != "successful":
        raise SystemExit(f"scaling to {n} failed: {r}")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", default="http://localhost:5000")
    ap.add_argument("--min", type=int, default=2)
    ap.add_argument("--max", type=int, default=6)
    ap.add_argument("-n", type=int, default=10000)
    ap.add_argument("--token", default="")
    ap.add_argument("--out", default="a2_scaling.png")
    a = ap.parse_args()

    rows = []
    print(f"{'N':>2} {'avg':>7} {'min':>6} {'max':>6} {'CV%':>6} {'max/mean':>9} {'failed':>7}")
    for n in range(a.min, a.max + 1):
        scale_to(a.url, n, a.token)
        counts, failed, _ = asyncio.run(fire(a.url, range(a.n), 64))
        s = summarize(counts)
        rows.append((n, counts, s))
        print(f"{n:>2} {s['mean']:>7.0f} {min(counts.values()):>6} {max(counts.values()):>6} "
              f"{s['cv_percent']:>6.1f} {s['max_over_mean']:>9.2f} {failed:>7}")

    fig, (l, r) = plt.subplots(1, 2, figsize=(11, 4))
    for n, counts, s in rows:
        vals = sorted(counts.values())
        l.scatter([n] * len(vals), vals, color="#4c78a8", zorder=3)
        l.plot([n - .25, n + .25], [s["mean"]] * 2, color="#e45756")
    l.set(title="Requests per server (dots) vs ideal (red)", xlabel="servers", ylabel="requests")
    l.grid(alpha=.3)
    r.plot([n for n, *_ in rows], [s["cv_percent"] for *_, s in rows], "o-", color="#f58518")
    r.set(title="Imbalance (coefficient of variation)", xlabel="servers", ylabel="CV %", ylim=(0, None))
    r.grid(alpha=.3)
    fig.tight_layout()
    fig.savefig(img_path(a.out), dpi=130)
    print("saved", img_path(a.out))


if __name__ == "__main__":
    main()

#!/usr/bin/env python3
"""A-3: kill a server under load and watch the balancer cope.

Sends a steady stream of requests, runs --kill-cmd at t=KILL_AT, and records
errors per second plus when the victim left and rejoined the ring.

    # docker-compose setup
    python scripts/analysis_a3.py --kill-cmd "docker kill {name}"
    # `make local` setup ({port} is the part after ':' of the server name;
    # the [s] stops pkill from matching its own shell)
    python scripts/analysis_a3.py --kill-cmd "pkill -f '[s]erver/app.py --port {port}'"
"""
import argparse
import asyncio
import subprocess
import time

import aiohttp
import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt

from loadlib import img_path, replicas


async def main_async(a):
    victim = a.victim or replicas(a.url)[0]
    port = victim.rsplit(":", 1)[-1]
    print(f"victim: {victim}   replicas before: {replicas(a.url)}")
    per_sec = {}                       # second -> [ok, fail]
    events = {}
    t0 = time.time()

    async def load(session):
        i = 0
        while time.time() - t0 < a.duration:
            sec = int(time.time() - t0)
            try:
                async with session.get(f"{a.url}/home", params={"id": i}) as r:
                    await r.read()
                    per_sec.setdefault(sec, [0, 0])[0 if r.status == 200 else 1] += 1
            except Exception:
                per_sec.setdefault(sec, [0, 0])[1] += 1
            i += 1
            await asyncio.sleep(1 / a.rate)

    async def watch(session):
        while time.time() - t0 < a.duration:
            try:
                async with session.get(f"{a.url}/rep") as r:
                    members = (await r.json())["message"]["replicas"]
                t = time.time() - t0
                if "killed" in events and "evicted" not in events and victim not in members:
                    events["evicted"] = t
                if "evicted" in events and "rejoined" not in events and victim in members:
                    events["rejoined"] = t
            except Exception:
                pass
            await asyncio.sleep(0.2)

    async def killer():
        await asyncio.sleep(a.kill_at)
        events["killed"] = time.time() - t0
        cmd = a.kill_cmd.format(name=victim, port=port)
        print(f"t={events['killed']:.1f}s  $ {cmd}")
        subprocess.run(cmd, shell=True, check=False)

    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=10)) as s:
        await asyncio.gather(*(load(s) for _ in range(a.workers)), watch(s), killer())
    return victim, per_sec, events


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", default="http://localhost:5000")
    ap.add_argument("--kill-cmd", default="docker kill {name}")
    ap.add_argument("--victim", default="")
    ap.add_argument("--duration", type=int, default=30)
    ap.add_argument("--kill-at", type=float, default=5)
    ap.add_argument("--rate", type=float, default=50, help="requests/s per worker")
    ap.add_argument("--workers", type=int, default=4)
    ap.add_argument("--out", default="a3_fault_tolerance.png")
    a = ap.parse_args()

    victim, per_sec, ev = asyncio.run(main_async(a))
    ok = sum(v[0] for v in per_sec.values())
    bad = sum(v[1] for v in per_sec.values())
    print(f"\nrequests ok: {ok}   failed: {bad}   ({100 * bad / max(ok + bad, 1):.3f}% failed)")
    for k in ("killed", "evicted", "rejoined"):
        print(f"{k:>9}: " + (f"t={ev[k]:.1f}s" if k in ev else "never"))

    secs = sorted(per_sec)
    fig, ax = plt.subplots(figsize=(9, 4))
    ax.bar(secs, [per_sec[s][0] for s in secs], color="#54a24b", label="ok")
    ax.bar(secs, [per_sec[s][1] for s in secs], bottom=[per_sec[s][0] for s in secs], color="#e45756", label="failed")
    for k, c in (("killed", "black"), ("evicted", "#f58518"), ("rejoined", "#4c78a8")):
        if k in ev:
            ax.axvline(ev[k], color=c, ls="--", label=k)
    ax.set(title=f"A-3: killing {victim} under load", xlabel="second", ylabel="requests/s")
    ax.legend(loc="lower right")
    fig.tight_layout()
    fig.savefig(img_path(a.out), dpi=130)
    print("saved", img_path(a.out))


if __name__ == "__main__":
    main()

"""Shared helpers for the analysis scripts."""
import asyncio
import json
import os
import statistics as st
import time
import urllib.request
from collections import Counter
from typing import Dict, Iterable, List, Tuple

import aiohttp

IMG_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "docs", "images")
os.makedirs(IMG_DIR, exist_ok=True)


def img_path(name: str) -> str:
    return os.path.normpath(os.path.join(IMG_DIR, name))


def api(url: str, path: str, method: str = "GET", body: dict = None, token: str = "") -> dict:
    """Tiny blocking JSON client for the balancer's admin API."""
    req = urllib.request.Request(url + path, method=method)
    if body is not None:
        req.data = json.dumps(body).encode()
        req.add_header("Content-Type", "application/json")
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:
        return {"http_error": e.code, **json.loads(e.read() or b"{}")}


def replicas(url: str) -> List[str]:
    return api(url, "/rep")["message"]["replicas"]


async def fire(url: str, ids: Iterable[int], concurrency: int = 64) -> Tuple[Counter, int, List[float]]:
    """Send GET /home?id=<id> for every id with bounded concurrency.

    Returns (requests per server, number of failed requests, latencies in seconds).
    A semaphore keeps `concurrency` requests in flight at all times (unlike
    gather-in-batches, which idles while it waits for each batch's slowest request).
    """
    counts: Counter = Counter()
    latencies: List[float] = []
    failures = 0
    sem = asyncio.Semaphore(concurrency)
    conn = aiohttp.TCPConnector(limit=concurrency)
    async with aiohttp.ClientSession(connector=conn, timeout=aiohttp.ClientTimeout(total=15)) as session:
        async def one(i: int):
            nonlocal failures
            async with sem:
                t0 = time.perf_counter()
                try:
                    async with session.get(f"{url}/home", params={"id": i}) as r:
                        await r.read()
                        if r.status == 200:
                            counts[r.headers.get("X-Served-By", "?")] += 1
                            latencies.append(time.perf_counter() - t0)
                        else:
                            failures += 1
                except Exception:
                    failures += 1
        await asyncio.gather(*(one(i) for i in ids))
    return counts, failures, latencies


def summarize(counts: Dict[str, int]) -> Dict[str, float]:
    vals = list(counts.values())
    mean = st.mean(vals)
    return {
        "servers": len(vals), "total": sum(vals), "mean": mean,
        "cv_percent": 100 * st.pstdev(vals) / mean if mean else 0.0,
        "max_over_mean": max(vals) / mean if mean else 0.0,
        "min_over_mean": min(vals) / mean if mean else 0.0,
    }

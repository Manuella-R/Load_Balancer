# Load Balancer — consistent hashing, health checks, self-healing

A small but complete HTTP load balancer written in Python (Flask). It spreads
requests over a pool of backend servers using a **consistent-hash ring with
virtual nodes**, detects dead servers with **heartbeats**, fails over
instantly, and can **start, stop and respawn servers** (as Docker containers, or
as plain processes if you don't have Docker).

> New to the ideas? Read **[explain.md](explain.md)** — it teaches the concepts and
> walks through what actually happens, using real numbers from this project.

## Features

| | |
|---|---|
| **Consistent hashing** | Adding or removing a server moves only the keys that must move (~1/N), never the rest. |
| **Virtual nodes** | 200 points per server on the ring evens out the load (about 5 % imbalance on average). |
| **Health checking** | Parallel heartbeats with hysteresis (3 failures to evict, 2 successes to re-admit). |
| **Instant failover** | A refused connection retries the next server on the ring in the same request: no client errors. |
| **Self-healing** | A dead server is respawned *under the same name*, so it takes back exactly its old keys. |
| **Dynamic scaling** | `POST /add` and `DELETE /rm` start/stop servers at runtime, all-or-nothing. |
| **Lock-free routing** | Lookups read an immutable ring snapshot; membership changes never block requests. |
| **Observability** | `/stats` shows ring ownership, per-server counters and health state. |

## Architecture

```
                         ┌────────────── load balancer (Flask + gunicorn, 1 process) ───────────────┐
 client ── GET /home?id=7 ──▶  hash("7") ─▶ ring lookup ─▶ "server2" ─▶ HTTP proxy ─────────────┐   │
                         │                                                                       │   │
                         │  heartbeat thread ── GET /heartbeat every 2 s ──▶ every server        │   │
                         │        │ state machine: starting → up ⇄ down                          │   │
                         │        └─ down? ─▶ remove from ring ─▶ respawn same name (Spawner)    │   │
                         └───────────────────────────────────────────────────────────────────────│───┘
                                                                                                 ▼
                                              server1        server2        server3   (+ any added later)
                                           Flask: /home, /heartbeat
```

```
.
├── balancer/
│   ├── hashring.py     consistent-hash ring (pure Python, no I/O)
│   ├── pool.py         health state machine, probing, respawn, proxy connection pool
│   ├── spawner.py      Docker / local-process / none spawners
│   ├── app.py          Flask routes (/rep /add /rm /stats /health + proxy)
│   ├── config.py       every tunable, read from environment variables
│   └── wsgi.py         gunicorn entrypoint
├── server/app.py       the backend: /home and /heartbeat
├── scripts/            run_local.py, analysis_a1..a4.py, loadlib.py
├── tests/              49 unit + integration tests
├── docs/               charts and raw output of the experiments
├── docker-compose.yml  3 servers + balancer
└── Makefile
```

## Quick start

### Option A — Docker

```bash
make up                                   # or: docker compose up --build -d
curl "http://localhost:5000/home?id=42"
curl  http://localhost:5000/rep
make down                                 # also removes servers the balancer created
```

### Option B — no Docker (plain processes)

```bash
pip install -r requirements-dev.txt
python scripts/run_local.py               # balancer on :5000, 3 servers on :9001+
curl "http://localhost:5000/home?id=42"
```

The same `/add`, `/rm` and respawn features work in this mode.

## API

All responses are JSON `{"message": ..., "status": "successful" | "failure"}` unless proxied.

### `GET /<path>?id=<key>` — route a request
The `id` is hashed to choose a server (same id → same server). Without `id`, a random key is used.
The response is the backend's, plus an `X-Served-By` header naming the server.

```bash
$ curl -i "localhost:5000/home?id=42"
HTTP/1.1 200 OK
X-Served-By: server2
{"message": "Hello from Server: 2", "status": "successful"}
```
`503` if no servers are up; `502` if every candidate server failed.

### `GET /rep` — current replicas
```json
{"message": {"N": 3, "replicas": ["server1","server2","server3"], "down": []}, "status": "successful"}
```
`replicas` are on the ring (serving); `down` are registered but not serving.

### `POST /add` — add servers
```bash
curl -X POST localhost:5000/add -H 'Content-Type: application/json' \
     -d '{"n": 2, "hostnames": ["server4"]}'     # 1 named, 1 auto-named
```
Starts each server, waits until it is healthy, then puts it on the ring. If any fails, all are rolled back.
Errors: `400` (bad names, `len(hostnames) > n`), `409` (already registered), `500` (never became healthy).

### `DELETE /rm` — remove servers
```bash
curl -X DELETE localhost:5000/rm -H 'Content-Type: application/json' \
     -d '{"n": 2, "hostnames": ["server4"]}'     # server4 + 1 random other
curl -X DELETE localhost:5000/rm -H 'Content-Type: application/json' -d '{"ids": [3]}'   # → "server3"
```
Takes the server off the ring first, then stops it. `404` for unknown names.

### `GET /stats` · `GET /health`
`/stats` returns ring parameters, each server's share of the ring (`ownership`), per-server request counters, health state and totals. `/health` is the balancer's own liveness check.

## Configuration

Environment variables (set under `load_balancer.environment` in `docker-compose.yml`):

| Variable | Default | Meaning |
|---|---|---|
| `INITIAL_SERVERS` | – | Comma-separated server names to register at startup |
| `RING_SLOTS` | `65536` | Size of the ring |
| `VIRTUAL_NODES` | `200` | Ring points per server. **The main balance knob**: imbalance ≈ 72 %/√K |
| `HASH_FUNC` | `md5` | `md5` or `quadratic` (the textbook polynomial hash, kept for comparison) |
| `BACKEND_PORT` | `5000` | Port servers listen on (ignored for names containing `:`) |
| `HEARTBEAT_INTERVAL` | `2` | Seconds between health-check rounds |
| `HEARTBEAT_TIMEOUT` | `1` | Seconds to wait for a heartbeat reply |
| `HEALTH_FALL` / `HEALTH_RISE` | `3` / `2` | Consecutive failures to evict / successes to re-admit |
| `REQUEST_TIMEOUT` | `5` | Seconds to wait for a backend response |
| `MAX_ATTEMPTS` | `3` | Servers tried per request before giving up |
| `SPAWN_MODE` | `none` | `docker`, `local` or `none` |
| `AUTO_RESPAWN` | `true` | Restart servers that go down |
| `RESPAWN_COOLDOWN` | `10` | Minimum seconds between respawn attempts per server |
| `SPAWN_TIMEOUT` | `20` | Seconds `/add` waits for a new server to become healthy |
| `SERVER_IMAGE` / `DOCKER_NETWORK` | `lb-server:latest` / `lb_net` | Docker mode only |
| `ADMIN_TOKEN` | – | If set, `/add` and `/rm` require `Authorization: Bearer <token>` |

To reproduce the original course spec (512 slots), use `RING_SLOTS=512 VIRTUAL_NODES=50`
(on a ring that small, collisions shadow 16 % of the virtual nodes with 3 servers and 35 % with 10, which hurts balance; see explain.md).
For pools of dozens of servers, raise `RING_SLOTS` too (40 servers × 200 vnodes shadows ~6 % at 65 536 slots).

## Tests

```bash
make test          # 49 tests, ~20 s, no Docker needed
```
Unit tests cover the ring (determinism, minimal key movement, failover order, collisions),
the health state machine, input validation and the Docker spawner (with a fake client).
Integration tests start real server processes and check routing stickiness, add/remove,
failover with zero errors, eviction, and respawn restoring the exact same key mapping.

## Experiments and results

All numbers below were produced by the scripts in `scripts/` (raw output in `docs/`).
Requests use sequential ids 0…9999 over HTTP, on a single shared CPU core.

### A-1 — load distribution (`make a1`)
3 servers, 10 000 requests: **33.0 % / 31.4 % / 35.6 %**, 0 failures (imbalance, as coefficient of variation: 5.2 %).

![A-1](docs/images/a1_load_distribution.png)

### A-2 — scaling from 2 to 6 servers (`make a2`)
The script scales the pool itself through `/add` and `/rm`:

| Servers | Avg/server | Min | Max | Imbalance (CV) | Failed |
|---:|---:|---:|---:|---:|---:|
| 2 | 5000 | 4894 | 5106 | 2.1 % | 0 |
| 3 | 3333 | 3198 | 3455 | 3.2 % | 0 |
| 4 | 2500 | 2333 | 2596 | 4.2 % | 0 |
| 5 | 2000 | 1884 | 2134 | 4.4 % | 0 |
| 6 | 1667 | 1528 | 1787 | 5.0 % | 0 |

(The *average* is always 10 000/N, so it says nothing about balance — the CV and min/max do.)

![A-2](docs/images/a2_scaling.png)

### A-3 — killing a server under load (`make a3`, or see below for local mode)
A server was killed at t = 5 s while ~160 requests/s were flowing.
**3 942 requests, 0 failed.** The server was evicted 0.1 s after the crash (the failed request itself is the evidence),
respawned under the same name, and rejoined the ring at t = 10.7 s.

```bash
# local mode: {port} is filled in by the script; the [s] stops pkill matching its own shell
python scripts/analysis_a3.py --kill-cmd "pkill -f '[s]erver/app.py --port {port}'"
```
![A-3](docs/images/a3_fault_tolerance.png)

### A-4 — hash functions, virtual nodes, resizing (`make a4`, offline)

| Hash | Slots | K | server1 | server2 | server3 | Imbalance |
|---|---:|---:|---:|---:|---:|---:|
| quadratic | 512 | 9 | 8435 | 470 | 1095 | 108.5 % |
| quadratic | 512 | 50 | 4923 | 1875 | 3202 | 37.4 % |
| quadratic | 65536 | 200 | 9776 | 65 | 159 | 136.7 % |
| md5 | 512 | 9 | 2398 | 3296 | 4306 | 23.4 % |
| md5 | 512 | 50 | 3283 | 3716 | 3001 | 8.8 % |
| **md5** | **65536** | **200** | **3673** | **3078** | **3249** | **7.5 %** |

Imbalance vs virtual nodes (md5, averaged over 200 random server sets): K=10 → 23 %, K=50 → 10 %, K=200 → 5 %, K=500 → 3 %.
Adding a 4th server moves **25.4 %** of keys with consistent hashing (all to the new server) versus **75 %** with `hash % N`.

![A-4](docs/images/a4_hash_analysis.png)

## Troubleshooting

* **`/rep` shows a server under `down`** — it failed heartbeats. `docker logs load_balancer` (or the terminal in local mode) shows `DOWN` / `RESPAWN` / `UP` events.
* **`/add` returns 500 "did not become healthy"** — the new container/process crashed or is slow to boot; raise `SPAWN_TIMEOUT`, check `docker logs <name>`.
* **`SPAWN_MODE=docker` but nothing spawns** — the balancer logs a warning and falls back to `none` if it can't reach Docker; check the `/var/run/docker.sock` mount.
* **Leftover containers after `docker compose down`** — use `make down`, which also removes balancer-created servers (label `lb.managed=true`).

## Security notes and limitations

* The Docker socket mount is **root-equivalent access to the host**. Don't expose port 5000 to untrusted networks, and set `ADMIN_TOKEN` to protect `/add` and `/rm`. Server names are whitelist-validated before reaching Docker or URLs.
* **One balancer process = single point of failure** and the ring lives in its memory (so it runs as one gunicorn worker with many threads). Real deployments put several balancers behind DNS/anycast or a cloud LB.
* Routing is **by key**, not by current load: a hot key stays on one server. See explain.md for bounded-load hashing as a next step.
* The Docker mode could not be exercised against a real Docker daemon in the environment where this was developed; its logic is tested with a fake client and, end to end, in local-process mode. Run `make up` and `make a1` to confirm on your machine.

## License
MIT — see `LICENSE`.

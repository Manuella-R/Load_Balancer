# Explain: how this load balancer works, and why

This is the "teach me" companion to the [README](README.md). It starts from the problem, builds up
the ideas one at a time, and then walks through what the code actually does. Every number quoted
comes from an experiment you can re-run (`make a4`, `make test`, …).

**Contents**
1. [The problem](#1-the-problem)
2. [The naive solution and why it breaks](#2-the-naive-solution-and-why-it-breaks)
3. [The hash ring](#3-the-hash-ring)
4. [Virtual nodes: fixing uneven load](#4-virtual-nodes-fixing-uneven-load)
5. [Slots and collisions (including a bug I hit)](#5-slots-and-collisions-including-a-bug-i-hit)
6. [Hash functions: why the "textbook" one failed](#6-hash-functions-why-the-textbook-one-failed)
7. [Life of a request](#7-life-of-a-request)
8. [Health checking and self-healing](#8-health-checking-and-self-healing)
9. [Concurrency: how it stays fast and correct](#9-concurrency-how-it-stays-fast-and-correct)
10. [Docker: what is really going on](#10-docker-what-is-really-going-on)
11. [Reading the experiments](#11-reading-the-experiments)
12. [Limits and where to go next](#12-limits-and-where-to-go-next)
13. [Exercises](#13-exercises) · [Glossary](#glossary)

---

## 1. The problem

One server can only handle so many requests. The fix is to run several identical servers and put a
**load balancer** in front: clients talk to one address, and the balancer decides *which* server
handles each request.

"Which?" sounds trivial. The simplest answers are round-robin (take turns) or random. Those spread
load fine, but they treat every request as unrelated to the last. Often that's wasteful or wrong:

* A server may **cache** data for a user. If that user's next request lands elsewhere, the cache is useless.
* A server may hold **session state** in memory.

So we want **stickiness**: the same key (user id, session id, URL…) should reach the same server
every time. The tool for that is a *hash*: `server = f(key)`.

## 2. The naive solution and why it breaks

The obvious function is `server = hash(key) % N`, where N is the number of servers. Same key, same
server, and a good hash spreads keys evenly.

The flaw shows up when N changes (you scale up, or a server dies). With 3 servers a key maps to
`hash % 3`; with 4 it maps to `hash % 4`. For most keys those are different numbers.

**Measured** (`make a4`, 10 000 keys, going from 3 to 4 servers): **75 %** of keys change server.
(Theory: a key stays only if `h mod 3 == h mod 4`, which happens 1 time in 4.) All those caches go
cold at once, and the backends behind them get slammed. That is the problem **consistent hashing** solves.

## 3. The hash ring

Instead of dividing by N, lay the hash space out as a **circle** (a ring) of positions `0 … slots-1`.

* Hash each **server's name** to a position and place it on the ring.
* Hash each **request key** to a position too.
* A key is served by the **first server you meet walking clockwise** from the key's position.

```
            0
        s3 ·───────· s1          key "7" hashes to 140
      ·                 ·        walking clockwise (increasing numbers) from 140
    ·                     ·      the first server we hit is s2 at 200  →  "7" is served by s2
   ·   ← slots wrap here →  ·
    ·                     ·
      ·       · k7→ ──▶ s2
        ·───────·
          s2
```

Now add a 4th server `s4`. It lands somewhere on the ring and takes over **only the arc between its
predecessor and itself**. Every other key still walks clockwise and still finds the same server it
did before. Remove a server and only *its* keys move, to the next server clockwise.

**Measured:** adding a 4th server moves **25.4 %** of keys (theory: 1/4), and **0** of them move
anywhere except the new server. That is the whole point.

### How the lookup is implemented
`HashRing` keeps two parallel sorted tuples: the occupied positions and who owns each. A lookup is:

```python
idx = bisect.bisect_left(positions, hash(key))      # binary search: first position >= hash
owner = owners[idx % len(positions)]                # % wraps past the end back to the start
```
Binary search is O(log n); measured cost is **about 1 µs per lookup** even with 8 000 points on the ring.

## 4. Virtual nodes: fixing uneven load

With one point per server, the ring is cut into arcs of random length. Random lengths are *very*
uneven: one server can easily own 60 % of the circle. (K=1 below: **68 %** imbalance.)

The fix is to give each server **K virtual nodes**: K different points, from hashing
`"server2#0"`, `"server2#1"`, … `"server2#199"`. A server now owns K small arcs scattered round
the ring instead of one big one. By the law of large numbers, many small random pieces add up to
something close to a fair share.

**Measured** (average over 200 random server sets, imbalance as coefficient of variation = std dev ÷ mean):

| K (vnodes per server) | 1 | 5 | 10 | 25 | 50 | 100 | **200** | 500 |
|---|---|---|---|---|---|---|---|---|
| 3 servers | 68 % | 30 % | 23 % | 15 % | 9.6 % | 7.2 % | **5.0 %** | 3.3 % |

It follows a clean law, **imbalance ≈ 72 % / √K**. Quadrupling K halves the imbalance. That
square root is why returns diminish: going from 200 to 500 buys ~2 points, not 10.

Virtual nodes have a second benefit. When a server dies, its K arcs are each inherited by *different*
neighbours, so its load spreads across all survivors instead of dumping onto one.

**Why K=200 is the default:** about 5 % imbalance for essentially free (growing a ring to 40 servers, one add at a time,
takes 137 ms in total; lookups stay at 1 µs).

> **Luck still matters for a specific set of names.** The 5 % is an *average* over many name sets.
> The exact names `server1, server2, server3` at K=100 happened to get 15 %; at K=200 they get 7.5 %.
> Ring positions come from hashing the names, so a given set is one draw from the lottery.
> More virtual nodes mean a better ticket.

## 5. Slots and collisions (including a bug I hit)

The ring has a finite number of **slots** (the original project used 512). Two virtual nodes can hash
to the same slot, which needs a rule.

### Attempt 1: linear probing (and why it was wrong)
The textbook rule is: if the slot is taken, move to the next free one. I built that first. My own tests then
failed: *removing one server moved keys that did not belong to it.*

The reason: probing makes a vnode's final position depend on **which other servers exist**. Say
`server3`'s vnode wanted slot 100, but `server2` already held it, so it was pushed to 101. Remove
`server2` and that vnode drops back to 100, and keys between 100 and 101 change owner even though
neither belonged to `server2`. The guarantee from section 3 ("only the removed server's keys move")
was silently broken.

### Attempt 2 (current): shadowing
If two vnodes land on the same slot, the one whose server name sorts first keeps it; the other is
**shadowed** (ignored). Now each server's positions are a pure function of its own name, so nothing
else can ever shift. The ring is also rebuilt from scratch, in sorted order, on every change, so it
depends only on *which servers exist*, never on the order they were added. Remove `server2` and
re-add it later, and the ring is **bit-for-bit identical** to before (there is a test for exactly that).

### What collisions cost, and why the default ring is bigger
Shadowed vnodes are wasted, so you want few collisions. That depends on slots versus vnodes (measured):

| slots | K | servers | vnodes wanted | shadowed |
|---:|---:|---:|---:|---:|
| 512 | 50 | 3 | 150 | **16 %** |
| 512 | 50 | 10 | 500 | **35 %** |
| 65 536 | 200 | 3 | 600 | 0.2 % |
| 65 536 | 200 | 10 | 2 000 | 1.6 % |
| 65 536 | 200 | 40 | 8 000 | 5.9 % |

(It's the birthday paradox: collisions grow with the *square* of the number of points.) So the default
is 65 536 slots; for pools much larger than ~40 servers, raise `RING_SLOTS` further.

One small, honest side effect: the *second* failover candidate usually, but not always, equals "who would own the
key if the first were removed". If the removed server was shadowing someone's vnode, that vnode reappears
(it happened for 3 keys out of 300 in testing). It is harmless: failover only needs *some* healthy server.

## 6. Hash functions: why the "textbook" one failed

The assignment this project grew out of suggests simple polynomials: request `i` hashes to
`i² + 2i + 17`, and virtual node `j` of server `i` to `i² + j² + 2j + 25`. They are cheap, and
**terrible** here (A-4, 3 servers, 10 000 sequential ids):

| hash | slots | K | server1 | server2 | server3 |
|---|---:|---:|---:|---:|---:|
| quadratic | 65 536 | 200 | **9 776** | 65 | 159 |
| md5 | 65 536 | 200 | 3 673 | 3 078 | 3 249 |

Why? Look at where the three servers' virtual nodes actually land (replica j = 5, 6, 7):

```
server1:  61   74   89
server2:  64   77   92
server3:  69   82   97
```
The server number only enters as `i²` (1, 4, 9), a tiny nudge. So the three servers' nodes sit in
**tight triples** (a few slots apart), and the triples spread out as `j²` grows. A key walks clockwise to
the next node, which is always the *first element of the next triple*, and that is `server1`'s.
`server1` therefore owns almost the whole gap in front of every triple, while `server2` and `server3`
own only the sliver inside it. This is also the likely cause of the 80 / 10 / 10 split in the project's
first README, though I couldn't confirm it, because that balancer's source was not in the repository.

**Lesson:** a hash function for load distribution must *mix* its input so that similar inputs give
unrelated outputs ("avalanche"). Polynomials of small sequential integers do the opposite. MD5 mixes
well (we use it for spreading, **not** for security; the code passes `usedforsecurity=False`). The
`quadratic` option stays in the code only so you can reproduce the failure (`HASH_FUNC=quadratic`).

## 7. Life of a request

`curl "localhost:5000/home?id=42"` does this (`balancer/app.py`, function `route`):

1. **Key.** Take `id` (or invent a random one).
2. **Candidates.** `ring.lookup_n(key, 3)`: the owner plus the next two *distinct* servers clockwise. Index 0 is the normal target; the others are insurance.
3. **Proxy.** Forward `GET /home?id=42` to candidate 0 using a pooled HTTP connection (no TCP handshake per request).
4. **If it fails** (connection refused/timeout): count it as health evidence, then try candidate 1, then 2. The client sees a normal answer.
5. **Reply.** Return the backend's body and status, plus `X-Served-By: <server>`.
6. If no candidate works: `502`. If the ring is empty: `503`.

Hop-by-hop headers (`Connection`, `Transfer-Encoding`, …) are stripped, because they describe a single
network hop, and the balancer's hop to the client is a different one.

## 8. Health checking and self-healing

A balancer that keeps sending traffic to a dead server is worse than none. Two mechanisms work together.

### Active checks: heartbeats
A background thread probes `GET /heartbeat` on **every server in parallel** every 2 s (parallel, so one hung
server's 1-second timeout doesn't delay checking the rest).

### Passive checks: real traffic
When a *real* request to a server fails, that is evidence too, and it arrives instantly instead of
waiting up to 2 s for the next heartbeat. It is counted exactly like a failed heartbeat.

### The state machine (`balancer/pool.py`)
```
 starting ──1 success──▶ up ──FALL=3 failures in a row──▶ down
                          ▲                                 │
                          └─────RISE=2 successes in a row───┘
```
Why **hysteresis** (several in a row, not just one)? A single dropped packet shouldn't evict a healthy
server, and a server that flaps on and off shouldn't bounce in and out of the ring, because every
membership change moves keys (and their caches). Evicting is quick; re-admitting is deliberately
more cautious.

Only servers in state `up` are on the ring.

### Respawn under the *same name*
When a managed server goes `down`, the balancer asks its spawner to start a replacement **with the same
name**. That matters: ring positions come from hashing the name, so the replacement lands on exactly
the same positions and takes back exactly the keys the dead one owned. The test suite asserts that after a
crash-and-respawn, every one of 500 keys maps to the same server as before.

### What A-3 showed (kill a server at t = 5 s under ~160 req/s)
```
t=5.0 s   killed                 ← requests to it start failing …
t=5.1 s   evicted from ring      ← … 3 failures arrive within 0.1 s under load (passive check)
          (those requests retried on the next server: the client saw 0 errors)
t≈6.7 s   respawn triggered      ← next heartbeat round sees it is down and restarts it
t=10.7 s  rejoined the ring      ← process boots, then RISE=2 heartbeats (2 s apart) confirm it
```
3 942 requests, 0 failures. Detection took 0.1 s because of passive checks, but re-admission took ~5.7 s,
mostly heartbeat spacing and the RISE rule: a deliberate trade for stability.

## 9. Concurrency: how it stays fast and correct

Many request threads read the ring while the heartbeat thread (or `/add`) changes it. Locking every read
would make them queue behind every change, so the ring uses **copy-on-write**:

* A change builds a brand-new immutable snapshot (two tuples) off to the side, then installs it with a single
  assignment. In CPython, assigning an attribute is atomic.
* Readers grab the current snapshot once and use it. They see either the old ring or the new one, never a half-built one, and they never wait.
* Writers do take a lock, but only against each other.

Other things that look small but matter:
* **One gunicorn worker, many threads.** The ring, health states and counters live in this process's memory. Two workers would each hold their own diverging copy.
* Shared counters (`requests`, `retries`) are updated under a lock, because `x += 1` on a shared dict is *not* atomic across threads.
* **Connection pooling** to the backends: reusing connections avoids a TCP handshake per request.

Performance, honestly: on a single shared CPU core the balancer sustained **531 req/s** while a backend
reached 2 577 req/s directly. Each proxied request costs two HTTP exchanges plus Flask overhead.
Swapping `requests` for raw `urllib3` was measured at only 1.2× faster on the upstream call, so it wasn't worth
the complexity. Real gains would come from a faster proxy (e.g. an async server or Nginx/Envoy) rather than from the hashing.

## 10. Docker: what is really going on

* **Images vs containers.** The `server/` Dockerfile builds an *image* (a frozen filesystem + start command). A *container* is a running instance. `docker-compose.yml` starts three containers from `lb-server:latest`.
* **User-defined network (`lb_net`).** Containers on the same user-defined bridge network can reach each other by container name: Docker runs a small DNS service. That's why the balancer can use `http://server1:5000` with no IP addresses. The network is given a fixed `name:` because Compose would otherwise prefix it with the project name and the balancer wouldn't find it.
* **The Docker socket.** `/var/run/docker.sock` is the API the Docker CLI uses to talk to the daemon. Mounting it into the balancer lets it run the equivalent of `docker run` and `docker rm -f`. That is how `/add` and respawn create containers. It is also **root-equivalent on the host**: anyone who can make the balancer start arbitrary containers can own the machine. Hence the name whitelist, the optional `ADMIN_TOKEN`, and the warning in the README. (The original compose file also set `privileged: true`, which is not needed for socket access and was removed.)
* **Health checks in Compose.** Servers declare a `healthcheck`; the balancer `depends_on` them being healthy, so it doesn't start probing servers that are still booting.
* **Labels.** Containers the balancer creates get the label `lb.managed=true`, so `make down` can find and delete them. Compose doesn't know about them.
* **`SPAWN_MODE`.** `docker` uses the socket; `local` runs `server/app.py` as a subprocess (identical logic, no Docker, which is how the integration tests run); `none` never starts anything.

## 11. Reading the experiments

* **Coefficient of variation (CV)** = standard deviation ÷ mean. It's imbalance as a percentage: 0 % is perfect. 5 % means a typical server is ~5 % above or below fair share.
* **Why "average per server" is a useless metric:** it is *always* total ÷ N. (A-2's `avg` column shows 5000, 3333, 2500…, which is just 10 000 ÷ N.) The informative columns are min, max, and CV.
* **Why the A-4 tables are noisy for one run** but smooth for the sweep: three servers is a tiny sample, so one draw can be lucky or unlucky. The sweep averages over 200 random sets to show the *typical* behaviour.
* **Sequential ids as test keys** are a hard test for weak hashes (they're maximally regular), which is exactly why they exposed the quadratic hash.

## 12. Limits and where to go next

* **Single point of failure.** One balancer process. Production setups run several, behind DNS, anycast, or a cloud load balancer. They'd need shared state or, better, a deterministic ring (this one *is* deterministic: two balancers with the same server list compute the same ring).
* **Load-blind.** The ring balances *keys*, not *work*. A very hot key hammers one server. Fixes: **bounded-load consistent hashing** (cap each server at ~1.25× average and spill extras clockwise) or splitting hot keys.
* **Weights.** Giving a bigger machine more virtual nodes (`K × weight`) is a one-line extension.
* **Replication.** Storing each key on the next R servers clockwise (what `lookup_n` already returns) is how Dynamo-style stores achieve durability.
* **Smarter health checks** (check a real endpoint's response, not only "is it up"), plus **circuit breakers** and **retry budgets** so a struggling backend isn't made worse by retries.
* **Only `GET` is proxied.** Adding other methods and request bodies is straightforward but changes retry safety (retrying a `POST` can double-apply it).
* **Not tested against a real Docker daemon here.** Everything else is exercised end to end.

## 13. Exercises

1. **Break it on purpose.** Run `HASH_FUNC=quadratic` and execute `make a1`. Explain the result using the triples diagram from section 6.
2. **Feel K.** Set `VIRTUAL_NODES=5`, run A-1, then 50, then 500. Plot CV against K and compare with 72/√K.
3. **Watch keys move.** In local mode, record `GET /home?id=i` for i in 0…999, call `/add`, record again, and count differences. Then `/rm` the new server: do you get the original mapping back? Why?
4. **Tune the failure detector.** Set `HEALTH_FALL=1`, `HEALTH_RISE=1` and pause a server for 1 s (`kill -STOP` / `kill -CONT`). What changes in the log? What did hysteresis protect you from?
5. **Add weights.** Give `/add` an optional `weight` and scale that server's virtual-node count. Verify with `/stats` that its ownership share is proportional.
6. **Bounded loads.** Implement the "spill clockwise if a server is over 1.25× average" rule on top of `lookup_n`, and measure how it changes the CV and the number of keys that move.

---

## Glossary

* **Load balancer**: a front door that distributes requests over several servers.
* **Hash function**: maps any input to a number; good ones spread similar inputs far apart.
* **Consistent hashing**: a key→server mapping where adding/removing a server only moves ~1/N of the keys.
* **Ring / slot**: the circular hash space and one position on it.
* **Virtual node (vnode)**: one of K points on the ring owned by a server.
* **Shadowing**: when two vnodes collide on a slot, one is ignored.
* **Heartbeat**: a periodic "are you alive?" request.
* **Hysteresis**: requiring several consecutive signals before changing state, to avoid flapping.
* **Passive health check**: using real traffic failures as evidence of a dead server.
* **Failover**: automatically retrying on another server when one fails.
* **Copy-on-write**: modifying a private copy and swapping it in, so readers never block.
* **Coefficient of variation (CV)**: standard deviation ÷ mean, used here as an imbalance score.
* **Spawner**: the component that starts/stops servers (Docker, local process, or none).

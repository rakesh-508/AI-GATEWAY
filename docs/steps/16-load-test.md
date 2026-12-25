# Step 16: Load test (G2): 50 concurrent streams, p95 gateway overhead < 50 ms

## The tool
| File | Job |
|---|---|
| `loadtest/mock_llm.py` | fake OpenAI-compatible LLM with FIXED timing (300 ms to first token, 20 chunks × 20 ms) |
| `loadtest/run.py` | sends the same load DIRECT to the mock and THROUGH the gateway; prints the difference, the per-stage breakdown (Server-Timing) and overhead from traces; PASS/FAIL |
| `Dockerfile` | one image for every service (gateway, control plane + UI, workers, agent, mock) |
| `docker-compose.loadtest.yml` | runs the test on Linux with CPU pinning (gateway on CPUs 0-1, mock + generator on 2-3) |

```bash
docker compose -f docker-compose.yml -f docker-compose.loadtest.yml up -d --build lt-mock lt-gateway lt-worker
docker compose -f docker-compose.yml -f docker-compose.loadtest.yml run --rm lt-run
```

Why a mock: a real provider adds 300 ms – 20 s of random delay and free-tier 429s, which would hide a
5 ms difference. Two independent measurements check each other: OUTSIDE (client: gateway − direct)
and INSIDE (the gateway's own `overhead_ms` per trace, and per-stage `Server-Timing`).

## What the load test found and fixed (real bugs)
| # | Finding | Fix |
|---|---|---|
| 1 | Auth used a FastAPI yield-dependency DB session, which is held until the response ENDS. For a stream that's the whole answer, so 50 streams queued for 30 connections (~1.3 s) | auth borrows a connection only for the lookup |
| 2 | One Postgres query per request for auth; under load the pool churned (open/close, SSL attempt, password handshake) | **auth cache** in gateway memory, validated by a Redis `auth:version` counter that the control plane / eval runner bump on every team/key change, so edits still apply on the next request |
| 3 | Provider HTTP client kept only 20 idle connections, so bursts opened new ones (a TLS handshake each in production) | keep up to 100 |
| 4 | Latency was measured from AFTER auth, so pool waits were invisible in traces | `ArrivalTimeMiddleware` (raw ASGI) stamps arrival; stream traces now get `overhead_ms` too |
| 5 | On Windows, `localhost` tries IPv6 first: **~2 s per new connection** | defaults use `127.0.0.1` (also made the test suite faster) |
| 6 | (found by a flaky test) cache `expires_at` used the app server's clock, checked against the DB clock | the DB computes it: `now() + make_interval(secs => ttl)` |
| + | no way to see where time goes | `Server-Timing` header on every stream: auth, ratelimit, budget, guardrails, route, provider_first_chunk |

## Results on this laptop (4 logical CPUs shared by everything)
| Run | Gateway overhead p50 | p95 | Note |
|---|---|---|---|
| Windows, before fixes | 18 ms* | 78 ms* | *blind spot: clock started after auth; client saw +1.6 s |
| Windows, honest clock | 273 ms | 719 ms | pool waits now visible |
| Docker/Linux, 2 workers | 187 ms | 456 ms | machine at 96–100% CPU |
| Docker/Linux, CPU pinned | **64 ms** | **222 ms** | best run, 0 errors, 37 streams/s |
| Docker/Linux, CPU pinned, busy laptop | 152 ms | 2934 ms | Redis timeouts: the VM itself starved |

**Verdict: not yet proven.** Identical runs vary 10× on this machine. The load generator, mock, Redis,
Postgres, Docker VM, editor and the gateway compete for 4 CPUs, so we measure the laptop. CPU
stages of our own code (PII, topics, routing, budget) are ~0.1 ms; the time is waiting for a CPU.

**Profile of the gateway (Linux, py-spy):** ~5–10 ms CPU per streamed answer. The biggest single item is
httpx/httpcore's per-read cancel scope (`WeakSet.add`, ~12% of samples): a cost for *every chunk* read from
the provider. Option if needed: stream from providers with `aiohttp` (C parser, no per-read scope).

**Plan:** run the same `docker-compose.loadtest.yml` on the deployed Linux server (dedicated CPUs) and
record that number in the README as the official G2 result.

## Official run on the AWS server (25 Dec 2026)

Server: EC2 c7i-flex.large (2 vCPU, 4 GB), Mumbai. `deploy/loadtest.yml` runs next to the live site, with
its own throwaway Postgres + Redis and the mock LLM: no quota used, live data untouched. Same image and
gateway command as production (2 workers). 1000 streams, 50 at a time, two runs each.

| | Before fixes | After fixes | Target |
|---|---|---|---|
| Gateway overhead (from its traces), p50 | 12–17 ms | **4–5 ms** | |
| **Gateway overhead (from its traces), p95** | 60–64 ms | **32–36 ms ✅** | < 50 ms |
| Gateway overhead, p99 | 101–212 ms | 70–80 ms | |
| Added first-token time seen by the load generator, p95 | +130–155 ms | +56 / +87 ms | < 50 ms |
| Errors / throughput | 0 / 61 per s | 0 / 65–66 per s | |

**What the server run found.** Overhead was time *waiting for the busy CPU*, not work: the key check took
8 ms typically but 46 ms at p95. Every await before the provider call is one more wait in the queue.
Two fixes:

1. **One Redis round trip instead of three before the provider call.**
   - The auth version is kept in memory, updated by Redis pub/sub (`AuthCache.watch`). If the listener
     is down, the gateway falls back to a GET per request.
   - The rate limit and the budget read share one pipeline (`LimitsCheck`). They use EVAL, not EVALSHA,
     because redis-py adds a SCRIPT EXISTS round trip to pipelines with registered scripts.
2. **Streams read with aiohttp instead of httpx.** Measured first: 2.1 vs 9 ms of CPU per 23-chunk stream.
   httpx is still used for non-streaming calls.

**Verdict.** The gateway's own p95 overhead is 32–36 ms, inside the target.

The outside number is still above 50 ms on this box, for two reasons:
- The load generator shares the same 2 vCPUs. While the gateway works, the generator slows down too,
  and the comparison counts that as gateway time. Two identical runs gave +56 and +87 ms.
- The outside number also includes time the inner one can't see: the request waiting in the socket
  before the app reads it, and writing the first chunk back.

A clean outside number needs the generator on its own machine.

## Interview line
"I measured it two ways (outside, against a direct baseline, and inside, with per-stage Server-Timing) so
each checks the other. It found a DB session held for whole streams, a DB query per request, and a small
keep-alive pool; all fixed. On my laptop the result is noise-bound, so the official number comes from
dedicated hardware. On the 2-vCPU AWS server, the inner p95 went from 60 to 32–36 ms after cutting two Redis
round trips and switching stream reading to aiohttp: both found by measuring, not guessing."

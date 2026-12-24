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

## Interview line
"I measured it two ways (outside, against a direct baseline, and inside, with per-stage Server-Timing) so
each checks the other. It found a DB session held for whole streams, a DB query per request, and a small
keep-alive pool; all fixed. On my laptop the result is noise-bound, so the official number comes from
dedicated hardware."

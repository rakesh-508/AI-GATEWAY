# Architecture

Tomato's gateway sits between 40 internal teams and the LLM providers. Every LLM call goes through it, so
it has to be fast and hard to break, and it must never give one team another team's data.
This document covers:
1. the parts;
2. the life of one request;
3. the data;
4. the four walkthrough questions;
5. the trade-offs.

## 1. The parts

```mermaid
flowchart LR
    subgraph Internet
        App["Team apps<br/>(OpenAI SDK)"]
        Admin["Admin<br/>(browser)"]
    end
    subgraph Server["One server · Docker Compose"]
        Caddy["Caddy<br/>HTTPS"]
        GW["Gateway<br/>:8000 ×2 workers"]
        CP["Control plane<br/>:8001 + React UI"]
        Agent["Refund agent<br/>:8002"]
        TW["Trace worker"]
        EW["Eval worker"]
        R[("Redis")]
        PG[("Postgres<br/>+ pgvector")]
    end
    Groq["Groq"]
    Gemini["Gemini"]

    App -->|"/v1/*"| Caddy
    Admin -->|"/ and /api/*"| Caddy
    Caddy --> GW
    Caddy --> CP
    CP -->|"/api/agent/*"| Agent
    Agent -->|"OpenAI SDK, Bearer key"| GW
    GW --> Groq
    GW --> Gemini
    GW <-->|"limits, budgets, exact cache,<br/>prompt pointers, auth version"| R
    GW -->|"XADD traces"| R
    R -->|"XREADGROUP"| TW
    TW --> PG
    GW <-->|"keys (cache miss), meaning cache"| PG
    CP <--> PG
    CP -->|"bump auth version,<br/>prompt pointers"| R
    EW <--> PG
    EW -->|"eval calls"| GW
```

| Service | Job | Why it is separate |
|---|---|---|
| **Gateway** | `/v1/chat/completions`: auth, limits, guardrails, cache, routing, resilience, streaming | the hot path; nothing slow is allowed inside it |
| **Control plane** | admin API + React UI: teams, keys, budgets, policies, prompts, evals, dashboard | admin work, like heavy dashboard queries, never slows LLM traffic |
| **Trace worker** | Redis Stream → Postgres, in batches | writing traces is kept off the request's time |
| **Eval worker** | runs eval jobs (Postgres queue, `SKIP LOCKED`) through the gateway | an eval takes minutes; it is a background job, not a web request |
| **Refund agent** | reference app (M8): official OpenAI SDK → gateway, 4 tools | a *customer* of the gateway, deployed like a real team's app |
| **Caddy** | the only public port (80/443): automatic HTTPS, path routing, no SSE buffering | one hardened front door |

**One codebase, one image, five app containers.** It is a modular monolith deployed as separate services:
- the hot path, admin and background work run, crash and scale independently;
- they share one database and are always the same version.

The pieces are already separate processes, so splitting further later is a deployment change, not a rewrite.

## 2. One request, step by step

```
 arrival (ASGI middleware stamps t0)
   │
 ① Auth           Bearer key → SHA-256 → in-memory cache (valid only if its auth version is current)
   │              miss → Postgres (connection borrowed and returned at once)
 ② Prompt         "prompt": {"id","version","variables"} → live version via Redis pointer, text cached forever
 ③ Limits         ONE Redis pipeline: sliding-window RPM (Lua) + this month's ₹/token spend   → 429
 ④ Blocked topics whole-word match on what the END USER wrote                                  → 400
 ⑤ PII redaction  phone / email / Aadhaar / PAN / GSTIN, also in Hindi words → [PHONE_1] …  (nothing after this sees PII)
 ⑤b A/B arm      team has a running experiment + routed request → hash(session/user) picks the arm
                  (no I/O: the experiment rides in the auth cache)
 ⑥ Cache          exact (Redis GET) → meaning (embed + pgvector, same team + same context)    → hit: done
 ⑦ Route          policy ranks the models: cheapest / fastest (live p50) / best_quality; the A/B arm's model goes first
 ⑧ Call           FallbackRunner: for each ranked model whose breaker allows it,
                  try (retry 5xx/network with backoff + jitter), else the next model
 ⑨ Answer         JSON-schema check + one repair try (non-stream) │ stream: pass chunks through
 ⑩ Charge         Redis HINCRBY the cost of the model that REALLY answered (stream: at the end)
 ⑪ Trace          put the trace on an in-memory queue  ← THE HOT PATH ENDS HERE
 ─────────────────────────────────────────────────────────────────────────────────
   background:    queue → Redis Stream (batched XADD) → trace worker → Postgres (batched, idempotent)
                  cache store after a miss (embedding + row) runs in the background too
                  shadow copy (G3): sampled requests → candidate model, one try, capped in flight → shadow_results
```

Every stage is timed. `Server-Timing` on each response and `overhead_ms` on each trace show where the
time went. The load test reads both.

**Patterns, where they earn their keep**

| Pattern | Where | Why |
|---|---|---|
| Adapter + Template Method | `providers/` | Groq and Gemini differ in small ways (error shapes, thinking tokens, signed tool calls); one adapter base handles the rest |
| Strategy | `routing/policies.py` | a new policy is one class; the router doesn't change |
| Chain of Responsibility | pre-call checks ③–⑤ | each check does one thing and can stop the request; adding one doesn't touch the service |
| Decorator | `RetryingProvider`, `CachedAuthenticator` | add retries / caching without changing the wrapped object |
| State | `CircuitBreaker` | CLOSED / OPEN / HALF_OPEN behave differently |
| Repository | `shared/repositories.py` | services don't write SQL; tests can swap storage |
| Registry / Factory | providers, policies | one line to add a provider |

## 3. Data

### Postgres (the record)

```
teams ──< api_keys                     teams ──< prompts ──< prompt_versions (immutable)
  │                                                  └──< prompt_promotions (history)
  ├──< traces (one row per LLM request) ──< trace_feedback (👍/👎)
  ├──< ab_tests (one running per team)
  ├──< shadow_tests (one running per team) ──< shadow_results
  ├──< eval_datasets ──< eval_cases
  │          └──< eval_runs ──< eval_results
  └──< cache_entries (pgvector 768-d, per team)        agent_orders (refund agent's demo shop)
```

| Table | Key columns |
|---|---|
| `teams` | `name`, `budget_inr`, `token_budget`, `blocked_topics[]`, `routing_policy`, `cache_enabled`, `cache_threshold`, `cache_ttl_s` |
| `api_keys` | `team_id`, `key_hash` (SHA-256, unique), `key_prefix` (shown in UI), `rpm_limit`, `is_active`. The plain key is shown once and never stored |
| `traces` | `id` = request id, `team_id`, `requested_model`, `policy`, `model`, `provider`, `status_code`, `error_code`, tokens, `cost_inr`, `latency_ms`, `provider_ms`, `overhead_ms`, `first_chunk_ms`, `cache_hit`, `fallback`, `attempts[]`, `pii_redacted{}`, `schema_status`, `prompt_name/version`, `session_id`, `ab_test_id`, `ab_arm`, redacted input/output previews |
| `prompts` / `prompt_versions` / `prompt_promotions` | `live_version` pointer; versions never change; every promote/rollback is logged with a reason |
| `eval_*` | dataset → cases (variables + expected) → runs (a job queue: `queued → running → done / failed`; a run stuck in `running` for 30 min is picked up again) → results (answer, score, cost, latency) |
| `ab_tests` | `team_id`, `control_model`, `variant_model`, `variant_percent` (1–99), `status` running/stopped; a partial unique index allows one running test per team |
| `shadow_tests` / `shadow_results` | candidate model + `sample_percent`; per copied request: both models, both latencies and ₹, `exact_match`, `similarity` (meaning), `text_similarity` (wording), redacted previews |
| `trace_feedback` | `request_id` (PK, one score per request, re-rating replaces it), `team_id`, `score` ±1, `comment` |
| `cache_entries` | `team_id`, `context_hash`, `embedding vector(768)`, `response`, `expires_at` (DB clock) |

### Redis (fast, shared between gateway workers)

| Key | What | Durability |
|---|---|---|
| `ratelimit:{key_id}` | sorted set of request times (sliding 60 s window, one Lua script) | expires after 60 s |
| `budget:{team}:{YYYY-MM}` | `inr_micro`, `tokens` (whole numbers: no float drift) | 40 days |
| `cache:exact:{team}:{sha}` / `cache:stats:{team}` | exact-match answers / hit-miss-skip counters | TTL per team |
| `prompt:live:{team}:{name}` | live version pointer (mirror of Postgres) | rebuilt from Postgres on a miss |
| `auth:version` + channel `auth:version:changed` | bumped on any team/key change; gateways keep it in memory via pub/sub | — |
| `traces` (Stream) + consumer group | traces in flight to the worker; `XAUTOCLAIM` recovers a dead worker's batch | capped length |
| `evalteam:{ip}:{hour}` | test-hook limit (30 teams/IP/hour) | 1 hour |

Redis runs with `appendonly yes` (budgets survive a restart) and `noeviction` (a budget key is never
silently dropped).

## 4. The walkthrough questions

### Where does the hot path end?
At ⑪: the moment the trace is put on an **in-memory queue**. That never waits and never raises; if the
queue is full, the trace is counted as dropped and the request still succeeds.

For a stream, the hot path lasts until the last chunk. The ₹ charge happens in the stream's `finally`,
so a broken or abandoned stream is still paid for.

Everything else is background work:
- XADD to the Redis Stream;
- the worker's batched, idempotent insert (`ON CONFLICT (id) DO NOTHING`, ack only after commit);
- storing a cache entry (embedding + row).

Before the provider call there is exactly **one** Redis round trip (③). The key check reads the auth
version from memory. On the 2-vCPU server, cutting from three round trips to one, plus aiohttp for
reading streams, took the p95 overhead from 60 ms to 32–36 ms.

### How does the circuit breaker open and close?
There is one breaker per provider, in each gateway process.

- **CLOSED → OPEN.** After 3 failures **in a row** (5xx, timeout, network, 429), the breaker opens.
  - Not counted: 400/404 (our mistake, not theirs) and chaos-header failures (fake, for one request only).
- **OPEN.** The router skips that provider at once, so users get the fallback model immediately instead of
  waiting for a timeout.
- **OPEN → HALF_OPEN.** After a 30 s cooldown, **one** test call is let through.
- **HALF_OPEN →** success closes the breaker (counter reset); failure reopens it and restarts the cooldown.

Retries sit *inside* one attempt: 1 retry, exponential backoff with jitter, only for 5xx and network errors (a timeout goes straight to the next model).
Fallback works *across* models, in the policy's order.

A stream can still fall back until its first chunk arrives. After that the 200 has been sent, so a failure
becomes an SSE error event, and it also counts towards the breaker.

Proof: the chaos header `X-Tomato-Chaos: fail-provider=groq` gives `X-Tomato-Fallback: true`,
`X-Tomato-Attempts: groq/…=chaos; gemini/…=ok`.

### How does the cache avoid serving a wrong answer?
- **Isolation.** Every lookup filters by `team_id`.
- **Same context.** The system prompt, earlier messages, model and parameters must hash to the same
  `context_hash`. Only the last user question is compared by meaning.
- **High threshold.** 0.95 by default, adjustable per team. Paraphrases score about 0.98; different
  questions score at most about 0.92.
- **Numbers guard.** "order 1042" vs "order 1043" scores 0.947 by meaning, but the numbers differ, so it is a miss.
- **Skip rules.** Streams, tool calls, requests where PII was redacted (two users' `[PHONE_1]` are different
  people), requests asking for variety (`temperature ≥ 1`, `n > 1`) and `X-Tomato-Cache: off` are never cached.
- **Only good answers are stored.** `finish_reason == "stop"`, non-empty, schema-valid. Every entry has a
  TTL, measured on the database clock.
- **Fails safe.** If the embedder or DB is slow or down, the cache is skipped and the request goes to an LLM.

Every hit is visible in `X-Tomato-Cache` / `X-Tomato-Cache-Similarity` and in the trace.

### What breaks first at 10× traffic?
In order:

1. **The free LLM quotas.** Groq/Gemini free-tier RPM and tokens-per-day run out long before our servers do.
   - Fix: paid tiers or more providers (one adapter each).
   - Fallback and the cache already absorb some of it.
2. **Gateway CPU on the single 2-vCPU box.** The G2 run shows overhead there is CPU *queueing*: per-chunk
   stream work and the event loop.
   - Fix: more gateway replicas behind a load balancer. The gateway is stateless: limits, budgets and
     cache live in Redis.
   - Breakers and the latency tracker are per process, which is acceptable: each replica learns independently.
3. **Postgres connections and trace writes.** 7 pools × 15 connections, against `max_connections` 200.
   - Fix: PgBouncer, a bigger worker batch, and moving traces to their own store, or partitioning by month.
4. **Single server = single point of failure.** Backups are on the same disk today.
   - Fix: managed Postgres (RDS) and Redis (ElastiCache); off-box backups.
   - This is only a `DATABASE_URL` / `REDIS_URL` change: the code doesn't change.

## 5. Trade-offs (and what I'd do next)

| Decision | Why | Cost / next step |
|---|---|---|
| Modular monolith, one DB | small team, 5-day build, strong consistency, one deploy | a service that outgrows it (traces first) gets its own store |
| Auth cached in memory, invalidated by a Redis version + pub/sub | no DB query and no Redis round trip per request | a change is seen ~1 ms later; 60 s TTL as a safety net; falls back to GET if pub/sub drops |
| Rate limits and budgets **fail open** if Redis is down | a Redis blip shouldn't take 40 teams offline | limits briefly unenforced; providers' own limits still apply |
| Budget checked before, charged after | no reservation round trip | in-flight requests can overshoot; next: reserve an estimate up front |
| Keyword topic blocking | predictable, ~0 ms, explainable | misses paraphrases; next: embedding classifier (embeddings already exist for the cache) |
| Regex PII with checksums (Verhoeff), plus Hindi / Hinglish / English number words | fast, no false hits on tracking numbers; a run of number words counts only if it spells a valid mobile or Aadhaar | misses free-text names/addresses; next: NER (e.g. Presidio) in the trace worker, off the hot path |
| JSON-schema repair: one retry | most fixable errors are fixed once; both tries are billed | streams can't be checked |
| httpx for calls, aiohttp for streams | httpx is simpler and easy to fake in tests; aiohttp reads streams with ~4× less CPU | two HTTP libraries |
| One EC2 box + Compose + Caddy | cheap (free-plan credits), HTTPS in one line, same images as ECS/K8s later | single point of failure, see 10× |

## Security notes

- **API keys.** SHA-256 hashed, shown once, revocable. A revoked key fails on the next request, because the
  auth version is bumped.
- **Admin API.** A single `ADMIN_TOKEN`, compared with `secrets.compare_digest`. Next: per-admin SSO.
- **Reviewer login.** An optional `REVIEWER_TOKEN` that can only look, plus chat with the demo refund agent and reset its
  orders. It is an allow list on the server, so a write route added later is refused by default; a test walks every route.
- **What is exposed.** Only Caddy is public. Postgres, Redis and the internal services are on a private
  Docker network.
- **Test hooks.** They are public on the live site, as the brief requires, but limited: each test team gets
  ₹5 unless given a budget, and each IP can create at most 30 per hour.
- **PII.** Redacted before providers, before the cache, and before traces.
- **Secrets.** They live only in `.env` (mode 600 on the server). They are never committed, and `.env` is
  git-ignored.

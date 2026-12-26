# Step 9: Async trace pipeline (M7, first half)

Every request leaves **one trace**: who called, which route and model, tokens, ₹, latency, cache hit, fallback, and redacted previews. Writing the trace **never slows or breaks the request**.

```
request ─► gateway ─► answer goes back immediately
              │
              └─ publish(trace)  →  in-memory queue        (put_nowait: microseconds, never waits)
                                        │ background task, batches of up to 200, one Redis round trip
                                        ▼
                              Redis Stream "traces"        (the queue between the two services)
                                        │ XREADGROUP, up to 500
                                        ▼
                              trace-worker process          uv run python -m tomato.traces.worker
                                        │ one INSERT … ON CONFLICT DO NOTHING, then XACK
                                        ▼
                              Postgres table "traces"       (read by the dashboard)
```

## Where the hot path ends

The request is finished once `publish()` has put the trace in the memory queue. Sending it to Redis, the worker and Postgres all happen **outside** the request.

## Files

| File | Job |
|---|---|
| [gateway/context.py](../../backend/src/tomato/gateway/context.py) | `RequestContext` is the "docket" each step writes on: policy, model, attempts, tokens, ₹, timings |
| [traces/model.py](../../backend/src/tomato/traces/model.py) | `build_trace()` turns the context into a trace dict, and **redacts PII again** |
| [traces/publisher.py](../../backend/src/tomato/traces/publisher.py) | `TracePublisher`: the memory queue plus a background task that writes to the Redis Stream |
| [traces/worker.py](../../backend/src/tomato/traces/worker.py) | `TraceWorker`, a separate process: Redis Stream → Postgres |
| [traces/queries.py](../../backend/src/tomato/traces/queries.py) | Dashboard numbers: p50/p95, error rate, cache hit rate, spend by team, recent traces |
| [migrations/versions/0002_traces.py](../../backend/migrations/versions/0002_traces.py) | The `traces` table, with indexes on `(created_at)` and `(team_id, created_at)` |
| [gateway/openai_routes.py](../../backend/src/tomato/gateway/openai_routes.py) | `finish()` sends exactly one trace per request (success, error or stream end), plus one log line |

## Reliability

| What goes wrong | What happens |
|---|---|
| Redis is slow or down | The request still succeeds. The batch is dropped and counted (`/healthz` → `traces.dropped`). |
| Queue full (Redis down for a long time) | Newest traces are dropped and counted. Requests never wait. |
| The worker is down | Traces wait in the Redis Stream (capped at about 100k by MAXLEN). The worker catches up when it restarts. |
| The worker crashes after reading, before writing | The messages stay *pending* in the consumer group, and another worker takes them over with `XAUTOCLAIM` after 60 s. |
| The same trace is delivered twice | `ON CONFLICT (id) DO NOTHING`, because the id is the request id. |
| A message is broken | It is logged and ACKed (skipped), so it can't block the queue. |
| Postgres is down | The worker retries every 2 s. Nothing is ACKed, so nothing is lost. |

**Trade-off:** we choose **losing a few traces** (only while Redis is down, or when the process crashes) over **slowing every request**. Budgets are not affected, because they're charged in Redis directly (Step 7).

## PII "in logs" (M5)

- `build_trace()` runs the PII redactor on every text field **again**. A request stopped early, for example by a blocked topic or a rate limit, never reached the guardrail, but its trace is still clean.
- The log line has **no prompt text**: `request=<id> team=… model=… status=… latency_ms=… cost_inr=… fallback=…`.
- Tests search the stream, the table and the logs for the raw phone number and email, and find 0 matches.

## Fields

- **Who:** `id` (= `X-Request-Id`), `created_at`, `team_id`, `team_name`, `api_key_id`.
- **Route:** `endpoint`, `requested_model`, `policy`, `routed`, `model`, `provider`, `stream`, `attempts`, `fallback`.
- **Result:** `status_code`, `error_code`, `error_message`, `schema_status`.
- **Cost:** `prompt_tokens`, `completion_tokens`, `total_tokens`, `cost_inr`.
- **Time:** `latency_ms`, `provider_ms`, `overhead_ms` (= gateway time; G2 load test; waiting for a provider call that failed counts as `provider_ms`), `first_chunk_ms`.
- **Other:** `cache_hit` (Step 10), `pii_redacted` (counts), `input_preview` and `output_preview` (redacted, 500 characters).

## Why these choices

- **Redis Streams, not pub/sub:** a stream keeps a message until a worker ACKs it, so a crash loses nothing. We already run Redis.
- **A separate worker process:** Postgres writes take milliseconds per batch and must not compete with live requests. More workers can be added (`consumer` names differ, and the group splits the work).
- **Postgres for traces:** it's enough at our scale, and the indexes make "last hour, by team" fast. At 10× traffic, the upgrade is ClickHouse (columnar, built for this kind of query) or monthly partitions.
- **No foreign key to teams:** traces are history. They must survive a team being deleted, and an insert must never fail because a team row is missing.

## Tests

`test_traces.py`, 13 tests:
- One trace per request, with the correct tokens and ₹.
- No raw PII in traces or logs.
- Failed requests are traced and redacted.
- Fallback is recorded.
- A stream's trace is sent when the stream ends.
- A request succeeds while Redis is down.
- A full queue never waits.
- The worker writes to Postgres and ACKs; duplicates are stored once; it takes over from a crashed worker; it skips broken messages.
- Dashboard numbers.

Suite: **193 passed, 1 xfailed**.

## Interview lines

- **Hot path:** "The hot path ends at `publish()`, a non-blocking put into an in-memory queue. A background task batches traces to a Redis Stream, and a separate worker writes them to Postgres."
- **Never blocks:** "If Redis is down, requests still succeed. We drop and count traces rather than slow users down."
- **No loss in the worker:** "Consumer groups with ACK-after-insert, XAUTOCLAIM for a crashed worker, and an idempotent insert keyed by the request id. That's at-least-once delivery with no duplicates stored."

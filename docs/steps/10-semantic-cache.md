# Step 10: Semantic cache (M4)

When a team asks a question it has asked before, even in different words, the gateway answers from the cache: **no LLM call, ₹0, a few ms instead of seconds**.

```
request → checks (rate, budget, topics, PII) → CACHE LOOKUP ─hit─► answer (X-Tomato-Cache: hit)
                                                    │ miss
                                                    ▼
                                         router → fallback → LLM → answer
                                                    └─► store in the background (the user doesn't wait)
lookup:
  1. EXACT    Redis, key = sha(team + context + question in lowercase)      ~0.3 ms, no embedding
  2. MEANING  Gemini embedding (~150 ms) → pgvector, nearest question in THIS team + THIS context
              hit if similarity ≥ team threshold AND the numbers match AND not expired
```

## Choosing the threshold: measured, not guessed

Gemini `gemini-embedding-001`, 768 dimensions, measured 23 Dec 2026:

| Pair | Default mode | **SEMANTIC_SIMILARITY** |
|---|---|---|
| "refund policy?" vs "Can you tell me your refund policy?" (same) | 0.795 | **0.979** |
| "reset my password?" vs "I forgot my password, how do I reset it?" (same) | 0.763 | **0.986** |
| "refund policy" vs "cancellation policy" (**different**) | 0.778 | **0.919** |
| "order 1042" vs "order 1043" (**different**) | 0.860 | **0.947** |
| "refund policy" vs "tell me a joke" | 0.528 | 0.694 |

- **The default mode can't be used.** A *different* question (cancellation, 0.778) scored higher than a *same* question (password, 0.763), so no threshold can separate them.
- **We use `taskType: SEMANTIC_SIMILARITY`** with a **default threshold of 0.95**. It sits between same questions (≥ 0.979) and different ones (≤ 0.947).
- **The 1042 vs 1043 case (0.947)** is too close to the threshold for comfort, so there's also a separate **numbers guard**.

## How it avoids serving a wrong answer (walkthrough question)

| Rule | Stops |
|---|---|
| **Per-team isolation:** every lookup filters by `team_id` | Team A getting team B's answer |
| **Exact context:** the model asked for, the team's policy, every earlier message (system prompt, history) and the settings (max_tokens, response_format…) are hashed and must match exactly | The same question asked in a different conversation, persona or format |
| **High threshold**, 0.95 by default, configurable per team | "Refund policy" answered with "cancellation policy" |
| **Numbers guard:** the digits in the two questions must be identical | "Order 1042" answered with order 1043's answer |
| **Skip rules:** streams, tools / tool messages, **personal** requests (PII was redacted), temperature ≥ 1, n > 1, `X-Tomato-Cache: off` | Live data, actions, one user's answer going to another user, apps that want variety |
| **Only good answers are stored:** `finish_reason: stop`, non-empty, schema-valid | Caching an answer that was cut off or broken |
| **TTL**, 1 hour by default, per team | Serving stale answers forever |

**"Personal" in detail:** after redaction, two users both become `[PHONE_1]`, so their questions look identical, but they're different people. Any request that had PII redacted is never cached.

## Failure behaviour

- If the embedder is slow (2 s timeout) or down, or Postgres is down, we skip the cache and the request goes to an LLM as usual.
- The cache never fails a request.

## Configuration

| Where | Field | Default |
|---|---|---|
| Team row | `cache_enabled` | true |
| Team row | `cache_threshold` | 0.95 |
| Team row | `cache_ttl_s` | 3600 |
| Settings | `SEMANTIC_CACHE` | true. This is the master switch for the whole gateway. |
| Settings | No Gemini key | Exact matches only (no embeddings) |

## Metrics

- **Hit rate:** `GET /v1/cache/stats` (with the team's key) returns `{"hits", "misses", "skips", "hit_rate"}`, where hit_rate = hits / (hits + misses).
- **Traces:** every trace has `cache_hit`, and the dashboard's `cache_hit_rate` comes from that.
- **Response headers:** `X-Tomato-Cache: hit | miss | skip:<reason>` and `X-Tomato-Cache-Similarity`.
- **Accounting:** a hit reports `usage` as 0 tokens and costs ₹0, because no provider billed anything.

## Files

- [cache/embeddings.py](../../backend/src/tomato/gateway/cache/embeddings.py): `Embedder` interface and `GeminiEmbedder`.
- [cache/policy.py](../../backend/src/tomato/gateway/cache/policy.py): what is cacheable, and the `CacheKey` (context hash, question, numbers).
- [cache/semantic.py](../../backend/src/tomato/gateway/cache/semantic.py): `SemanticCache` with lookup, background store and stats.
- [migrations/versions/0003_semantic_cache.py](../../backend/migrations/versions/0003_semantic_cache.py): the pgvector extension, the `cache_entries` table with a `vector(768)` column, and the team settings.

## Trade-offs

- **Embedding latency on a miss:** about 150 ms. Exact repeats skip it. Streams (and the G2 load test) never pay it, because they aren't cached.
- **Index:** a B-tree on `(team_id, context_hash, expires_at)`; pgvector then compares only those few rows. Once one context holds thousands of entries, the upgrade is an HNSW index.
- **Streams aren't cached:** a cached answer could be replayed as SSE chunks. That's a possible next step.

## Tests

`test_semantic_cache.py`, 21 tests: exact hits, semantic hits, every no-wrong-answer rule, TTL, threshold, per-team off switch, embedder down, hit-rate metric, and cache hits in traces. Suite: **214 passed, 1 xfailed**.

## Interview line

"An exact match in Redis comes first, then a meaning match with pgvector, always inside one team and one exact context. The threshold is 0.95, chosen from measured scores. On top of that, numbers must match, and personal, tool, stream and random requests are never cached. If the cache fails, the request simply goes to the LLM."

## Live test (run 23 Dec 2026, from `backend/` in Git Bash)

Setup: `uv run alembic upgrade head`, then the gateway (with `--reload`) and the trace worker running. Then paste these helpers:
```bash
newkey() { curl -s localhost:8000/api/eval/team -H "Content-Type: application/json" -d '{}' | python -c "import sys,json; print(json.load(sys.stdin)['api_key'])"; }
ask() { curl -s -o /dev/null -D - localhost:8000/v1/chat/completions -H "Authorization: Bearer $KEY" -H "Content-Type: application/json" ${3:+-H "$3"} -d "{\"model\": \"groq/gpt-oss-20b\", \"messages\": [{\"role\": \"user\", \"content\": \"$1\"}]${2:+, $2}}" | grep -iE "x-tomato-(cache|provider:|cost)"; echo ---; }
sql() { docker compose exec -T postgres psql -U tomato -d tomato -c "$1"; }
KEY=$(newkey); TEAM=$(docker compose exec -T postgres psql -U tomato -d tomato -tAc "SELECT team_id FROM api_keys WHERE key_prefix='${KEY:0:10}'")
```

| Section | Command | Expected `x-tomato-cache` |
|---|---|---|
| 1 | `ask "What is your refund policy?"` (×2), `ask "  what is your REFUND policy?  "`, `ask "Can you tell me your refund policy?"` | miss → hit 1.0000 → hit 1.0000 → hit ≈0.98 |
| 2 | `ask "What is your cancellation policy?"`, `ask "Where is order 1042?"`, `ask "Where is order 1043?"`, `ask "Where is order 1042?"` | miss, miss, miss (numbers differ), hit |
| 3 | `ask "What is your refund policy?" '"max_tokens": 2000'`; then the same question with a new team's key | miss (different settings); miss (other team) |
| 4 | the question with a phone number; `'"temperature": 1.2'`; `"" "X-Tomato-Cache: off"` | skip:personal, skip:random, skip:off |
| 5 | `curl -s localhost:8000/v1/cache/stats -H "Authorization: Bearer $KEY"` | `{"hits":4,"misses":5,"skips":3,"hit_rate":0.4444}` |
| 6 | `sql "SELECT question, hits, vector_dims(embedding) FROM cache_entries WHERE team_id='$TEAM';"` and `redis-cli --scan --pattern "cache:exact:$TEAM:*"` | rows with 768 dims; one Redis key per saved question |
| 7 | `sql "UPDATE teams SET cache_threshold = 0.99 …"`, then a TTL of 10 s, then `cache_enabled = false` | paraphrase miss; hit, then miss after 11 s; skip:disabled |

**Result in the trace table** (section 8, newest first):
```
 question                                 | provider | cache_hit | cost_inr |  ms
 What is your refund policy?              | groq     | f         | 0.026844 | 1464   ← cache disabled for the team
 What are your delivery hours?            | groq     | f         | 0.005144 | 1575   ← TTL (10 s) expired
 What are your delivery hours?            | cache    | t         | 0.000000 |    8   ← HIT: 8 ms, ₹0
 What are your delivery hours?            | groq     | f         | 0.007139 | 1194   ← first ask, saved
 Could you explain your refund policy?    | groq     | f         | 0.005254 | 1411   ← threshold 0.99: miss
 What is your refund policy?              | groq     | f         | 0.006759 |  436   ← X-Tomato-Cache: off
 What is your refund policy?              | groq     | f         | 0.013856 |  890   ← temperature 1.2
 My phone is [PHONE_1], what is your refu | groq     | f         | 0.013437 |  893   ← personal: skipped, PII redacted
```
- **Speed:** a hit takes **8 ms**; LLM calls take 436–1575 ms.
- **Cost:** a hit costs **₹0**.
- **Settings:** threshold, TTL and on/off changed behaviour with a DB update only, no deploy.
- **Why the same question costs different amounts on the LLM:** gpt-oss uses a different number of thinking tokens each time.

## Q&A from the walkthrough

- **Is everything in Redis?** No. Redis holds exact words → answer, plus the hit/miss counters. Postgres (pgvector) holds the question, its 768-number embedding and the answer. Redis can only find a key by its exact name, not by meaning.
- **Why call it a cache if pgvector does the matching?** A cache means "reuse a saved result instead of redoing slow or expensive work". Where it's stored doesn't matter. The semantic layer lives in Postgres.
- **Is the answer embedded too?** No. Only the question is turned into numbers, because we search by question. The answer is stored as normal JSON so it can be returned exactly as the LLM wrote it.
- **Why store the question's embedding?** So each new question needs only one Gemini call (for itself), and the comparison runs inside Postgres instead of re-embedding every saved question.
- **Is every LLM answer stored?** No. Only cacheable requests (not stream, tools, PII, temperature ≥ 1, or opted out) with complete, valid answers. The embedding made for the lookup is reused for storing.
- **Is the team id stored?** Yes: as a column in Postgres and inside the key name in Redis. Every lookup filters by it.
- **Hit rate** = hits ÷ (hits + misses). Skips are left out, because those requests were never allowed to use the cache.

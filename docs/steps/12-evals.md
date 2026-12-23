# Step 12: Eval runner (M6, second half)

**The question an eval answers:** *"Is prompt v2 better than v1, and on which model? How accurate, how fast, how expensive?"* It's answered with numbers, then the winner is promoted without a deploy.

```
CONTROL PLANE (admin)                          EVAL WORKER (separate process)              GATEWAY
 1. dataset: cases = variables + expected       python -m tomato.evals.worker
 2. POST /api/evals/runs  → status "queued"  ─► claims it (FOR UPDATE SKIP LOCKED)
    + a temporary team key (plaintext only       for v in versions × m in models × case:
      in Redis, 6 h)                               POST /v1/chat/completions ───────────► real routing, guardrails,
                                                     {"model": m, "prompt": {id, v, vars}}    budget, trace
                                                     X-Tomato-Cache: off                ◄── answer, ₹, latency, request id
                                                   score(answer, expected)
                                                 summary per (version, model) + winner
                                                 revoke the temporary key  → status "done"
 3. GET /api/evals/runs/{id}  → comparison table
 4. POST /api/evals/runs/{id}/promote → winner goes LIVE (Step 11 pointer, reason = the eval numbers)
```

## What a result looks like

| version | model | accuracy | p50 ms | p95 ms | ₹ total | tokens |
|---|---|---|---|---|---|---|
| 1 | groq/gpt-oss-20b | 0% | … | … | … | … |
| 2 | groq/gpt-oss-20b | **67%** | … | … | … | … |
| 1 | gemini/flash-lite | 33% | … | … | … | … |
| 2 | gemini/flash-lite | 33% | … | … | … | … |

**Winner:** highest accuracy → then lowest cost → then lowest p95 latency. Promoting it writes a reason like *"eval run 3f2a91c0: v2 67% on groq/gpt-oss-20b vs v1 33%"* into the prompt's history.

## Scorers ([evals/scoring.py](../../backend/src/tomato/evals/scoring.py), one per dataset)

| type | Correct when |
|---|---|
| `exact` | the whole answer equals `expected` (ignoring case and spaces) |
| `contains` (default) | `expected` appears anywhere in the answer |
| `starts_with` | the answer begins with `expected`, e.g. "APPROVE …" |
| `json_field` + `field` | the answer is JSON and `answer[field]` equals `expected` (dot paths allowed) |

- **Why rules and not an LLM judge:** they're free, instant, and score the same way every time, so a v1 vs v2 difference is real and not grader noise.
- **An LLM judge is the upgrade** for open-ended quality ("was it polite?").

## Design decisions

| Decision | Why |
|---|---|
| **Calls go through the gateway** | Evals measure what production really does: routing, guardrails, accounting. Eval spend counts against the team's budget, and every eval answer has a trace (`request_id`). |
| **`X-Tomato-Cache: off`** | We want the model's real answer, latency and cost, not a cached one. |
| **A fallback answer = an error** | If model A fails and the gateway answers with model B, that row would be about B. It's marked as an error and not scored, so a comparison of A contains only A's answers. |
| **Temporary key per run** | The worker needs to call as the team. The plaintext key lives only in Redis (6 h expiry), never in Postgres, and is revoked when the run ends. |
| **Postgres is the job queue** (`FOR UPDATE SKIP LOCKED`) | Runs are rare and long, and the run row already exists. Several workers never take the same run. No extra queue service. |
| **Crash recovery** | A run stuck in `running` for over 30 min is queued again when a worker starts. |
| **Guards** | `concurrency` (4 calls at once per run, gentle on free tiers); at most 2000 calls per run (protects the bill); the prompt and dataset must belong to the same team; versions and models are checked before queueing. |

## Tables (migration 0005)

- **`eval_datasets`:** team_id, name (unique per team), scorer.
- **`eval_cases`:** dataset_id, position, variables, expected.
- **`eval_runs`:** prompt_id, dataset_id, versions, models, status (queued → running → done | failed), api_key_id (the temporary key), summary (the comparison table), timestamps.
- **`eval_results`:** run_id, case_id, version, model, output, passed, latency_ms, cost_inr, total_tokens, error, request_id.

## API (control plane, admin token)

| Endpoint | Does |
|---|---|
| `POST /api/evals/datasets` | Create a dataset with its scorer and cases |
| `POST /api/evals/datasets/{id}/cases` | Add cases |
| `GET /api/evals/datasets/{id}` | One dataset with its cases |
| `POST /api/evals/runs` | Start a run → **202 queued** |
| `GET /api/evals/runs/{id}` | Status, comparison table and winner |
| `GET /api/evals/runs/{id}/results` | Every answer |
| `POST /api/evals/runs/{id}/promote` | Make the winner (or a chosen `version`) live |

## Tests

`test_evals.py`, 23 tests:
- scorers and percentiles;
- datasets;
- a full run with known accuracies (0%, 67%, 33%) and the winner;
- every answer has a trace;
- the temporary key is revoked;
- eval spend is in the budget;
- a fallback counts as an error;
- promote the winner, after which the next request uses v2;
- an unfinished run can't be promoted;
- bad runs are rejected;
- team mismatch is rejected;
- a crashed worker's run is queued again.

Suite: **272 passed, 1 xfailed**.

## Interview line

"An eval run is a background job. The worker sends every case × prompt version × model through the real gateway with the cache off, scores each answer with a fixed rule, and stores accuracy, p50/p95 latency and ₹ per combination. The winner is promoted with one call that moves the live pointer, and the eval numbers are saved as the reason. If the gateway falls back to another model, that answer is marked as an error, so the comparison stays clean."

## Found in the first live run (23 Dec 2026), and fixed

**Run 1** used versions 1 and 2, groq/gpt-oss-20b and gemini/flash-lite, 5 cases, concurrency 4:
```
v1 gemini/flash-lite    0%  errors 0
v1 groq/gpt-oss-20b     0%  errors 0
v2 gemini/flash-lite   20%  errors 3
v2 groq/gpt-oss-20b     0%  errors 5   ← every answer marked "answered by groq/gpt-oss-120b (fallback)"
```

**Diagnosis.** The traces were still queued in Redis (the trace worker was stopped), so I read them straight from the stream:
```
v2 groq/gpt-oss-20b  → gpt-oss-20b=rate_limited; gpt-oss-120b=ok
v2 gemini/flash-lite → flash-lite=rate_limited; gpt-oss-20b=rate_limited; gpt-oss-120b=ok
```

- **What happened:** 20 calls in about 4 seconds hit the Groq and Gemini **free-tier limits** (429).
- **The gateway did the right thing for production:** it fell back to another model, so the user still got an answer.
- **The eval runner did the right thing too:** it refused to score gpt-oss-120b's answers as gpt-oss-20b's.
- **The v2 answers were actually correct** ("APPROVE Cold food qualifies…"). They were just from the wrong model.

**The fix**
1. **A gateway header `X-Tomato-Fallback: off`:** use only the requested model, and return an error if it fails. The eval runner always sends it. Normal apps keep fallback.
2. **The eval runner retries the same model** on 429, 5xx or timeout, up to 4 tries, waiting **5 s → 10 s → 20 s** (+ jitter).
3. **The waits add up to 35 s on purpose.** That's longer than the **circuit breaker's 30 s cooldown**. With shorter waits (2 + 4 + 8 s), every retry bounced off the open breaker. A test caught this: after 3 failures, the breaker blocked the rest.
4. **Default concurrency dropped from 4 to 2**, because free tiers allow only a few requests per second.

**Interview line:** "The first real eval run showed free-tier 429s making the gateway fall back to another model. That's correct for users, but it would mix models in a comparison. The runner caught it, because it checks which model really answered. So evals now pin the model with `X-Tomato-Fallback: off` and wait and retry instead, with backoff longer than the circuit breaker's cooldown."

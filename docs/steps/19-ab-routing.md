# Step 19 (bonus): A/B routing with online metrics

## Goal
Answer "is model B better than model A **for our real users**?" by splitting live traffic, not just an
offline dataset (that is what evals in Step 12 do).

**Analogy:** a restaurant trying a new recipe. Half the tables get the new dish, half the old one.
The same table always gets the same dish, and diners can give a thumbs up or down. After enough tables,
the manager compares: complaints, speed, cost, happiness.

## How

```
POST /api/ab-tests {team, control_model, variant_model, variant_percent}   (admin, control plane)
   │  saved in ab_tests; bump auth version → every gateway reloads the team at once
   ▼
POST /v1/chat/completions  "model": "auto"
   │  ChatService._assign_ab_arm: unit = X-Tomato-Session or the OpenAI `user` field (else random)
   │  arm = sha256(experiment id + unit) → 0..99 < variant_percent ? variant : control   (sticky, no storage)
   │  the arm's model goes FIRST in the candidate list; fallback stays behind it
   ▼
response header  X-Tomato-AB: <name>:<arm>      trace row: ab_test_id, ab_arm
   ▼
POST /v1/feedback {request_id, score: 1 | -1, comment?}   (team key; stored in trace_feedback)
   ▼
GET /api/ab-tests/{id}  →  per arm: requests, p50/p95, error rate, fallback rate, ₹/request, tokens, 👍 rate
                          + verdict (two-proportion z-test, p < 0.05)
```

| Rule | Why |
|---|---|
| Only routed requests (`"auto"`, `"auto:<policy>"` or an unknown model) take part | if a team names a model, they meant it |
| Sticky by conversation or user | one person should not bounce between models mid-chat |
| New experiment = new hash seed | users are reshuffled, so old results don't leak into the new test |
| One running experiment per team | enforced by a partial unique index (`WHERE status='running'`) |
| Fallback stays on | an experiment must never make a request fail; the fallback rate is reported per arm instead |
| Arm is part of the cache key | otherwise the cache would serve control answers to the variant arm |
| Feedback is matched on request id **and** team | another team cannot rate (or skew) your experiment |

### Verdict
- Fewer than 30 requests in an arm → `collecting_data`.
- Variant errors significantly more → `keep_control`.
- With 20+ ratings per arm and a significant 👍 difference → the better-rated arm.
- Otherwise → `switch_to_variant` if ratings are equal and it is cheaper without being >10% slower, else `no_clear_winner`.

"Significant" = p < 0.05: less than a 5% chance the difference is luck.

## Where to see it
- Admin UI → **A/B tests**: start, watch the per-arm table and verdict, stop.
- MCP tool `ab_test_results(team_name)`: "how is the A/B test going for team X?"
- Traces: filter by `ab_arm`.

## Files
- `migrations/versions/0007_ab_tests.py`: `ab_tests`, `trace_feedback`, `traces.ab_test_id/ab_arm`
- `gateway/ab_testing.py`: `Experiment.arm_for(unit)`, loaded into `AuthContext`
- `gateway/chat_service.py`: `_assign_ab_arm`, arm model first in `_plan`
- `gateway/openai_routes.py`: `X-Tomato-AB` header, `POST /v1/feedback`
- `traces/ab_report.py`: SQL per arm + z-test + verdict
- `control_plane/ab_tests_api.py`, `frontend/src/pages/Experiments.tsx`, MCP `ab_test_results`
- `tests/test_ab_testing.py` (11 tests) + 1 MCP test

## Demo (local, real Groq + Gemini)
```
2) start experiment -> 201, 50% to gemini/flash-lite
   a second one for the same team -> 409 ab_test_running
3) 40 real chats with model=auto, 40 different conversations:
   control  18 requests, answered by groq/gpt-oss-20b (+ groq/gpt-oss-120b on fallback)
   variant  22 requests, answered by gemini/flash-lite
4) conv-7 asked 3 more times -> always groq-vs-gemini:variant
   a request naming groq/gpt-oss-120b -> no X-Tomato-AB, model=groq/gpt-oss-120b
6) control groq/gpt-oss-20b  p50=960ms  ₹0.00212/req  👍 94%
   variant gemini/flash-lite p50=1468ms ₹0.00072/req  👍 64%
   verdict: collecting_data (each arm needs 30 requests)
8) stopped; next request has no X-Tomato-AB (normal routing again)
```

## Trade-offs
- Hash-based assignment needs no storage and works across gateway replicas, but changing `variant_percent`
  mid-test would move users; so the percent is fixed (stop and start a new test instead).
- The z-test treats each request as independent; requests in one conversation aren't. Good enough to
  stop obvious mistakes, not a research-grade analysis.
- The control plane measures; it does not auto-promote. A human stops the test and changes the routing.

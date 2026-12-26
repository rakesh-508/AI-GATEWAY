# Step 20 (G3): shadow traffic and the comparison report

## Goal
"Could we move this team to a cheaper model?", answered on the team's **real** requests, with **zero risk**
to its users.

**Analogy:** a trainee chef cooks every 10th order next to the head chef. Only the head chef's plate goes
out. The manager tastes both and writes down: same dish? faster? cheaper?

| | Eval run (Step 12) | Shadow test (this step) | A/B test (Step 19) |
|---|---|---|---|
| Traffic | a fixed dataset | copies of real requests | real requests |
| Users see the new model? | no | **no** | yes, some of them |
| Measures | accuracy vs expected answers | agreement with production, speed, cost | errors, speed, cost, 👍 |
| Risk | none | none | some users get the new model |

A sensible order: eval → shadow → A/B → switch.

## How

```
POST /api/shadow-tests {team, candidate_model, sample_percent}   (admin; bumps the auth version)
   ▼
POST /v1/chat/completions   →  production answers  →  the user gets THIS answer   (X-Tomato-Shadow: name:model)
                                      │ after answering, sample_percent of the time:
                                      ▼ background task (ShadowRunner)
                     same payload (already PII-redacted) → candidate, ONE try
                                      ▼
                     compare: exact match · wording similarity · meaning similarity (embeddings)
                                      ▼
                     shadow_results row (both latencies, both costs, both answers redacted)
   ▼
GET /api/shadow-tests/{id}  →  agreement %, p50/p95 both, ₹ both, failures, 5 biggest disagreements, verdict
```

### Safety rules: a shadow must never hurt production
| Rule | Why |
|---|---|
| Runs after the answer, in the background | the user never waits for it |
| At most `SHADOW_MAX_IN_FLIGHT` (4) copies per process; more → skipped and counted, never queued | under load a queue would grow without limit and eat memory |
| One try: no retries, no fallback | a copy is only a sample; retries would double the provider load |
| The breaker is only **read**; copy only when CLOSED | `allow_request()` would take the half-open trial slot that real traffic needs to close the breaker |
| Failures are not reported to the breaker or the latency tracker | a shadow must not change how production routes |
| Never charged to the team's budget | the team didn't ask for it; the cost is recorded so the report can say "switching would cost X% less" |
| Not cached | the cache must only hold answers users actually got |
| The copy is the redacted payload | PII never reaches the candidate either |

**Not copied:** streams (the answer is assembled on the client; comparing needs a full answer), tool calls
(comparing tool calls needs a different scorer), cache hits (no production call to compare), eval traffic
(`X-Tomato-Fallback: off`), requests the candidate itself answered, providers the chaos header marks as failing.

### Comparing two answers
- **exact match**: the same text after trimming and lower-casing. Right for classification ("APPROVE").
- **wording similarity**: difflib over words, 0–1. Needs nothing external.
- **meaning similarity**: cosine of the two answers' Gemini embeddings. "Your refund is approved" vs
  "Refund approved" ≈ 0.98.
- **agrees** = exact, or meaning ≥ 0.90, or (no embedding) wording ≥ 0.70.

### Verdict
| Decision | When |
|---|---|
| `collecting_data` | fewer than 20 answered copies |
| `not_ready` | the candidate fails > 5% of copies, or agrees < 75% |
| `needs_review` | agrees 75–90%: read the disagreements |
| `looks_good` | agrees ≥ 90%; next step: an A/B test |

A bug the tests caught: in SQL, `similarity >= 0.9` is NULL (unknown) when there is no embedding, and
`NOT NULL` is still NULL, so that row was in neither the agreements nor the disagreements.
Fixed with `coalesce(..., false)`.

## Where to see it
- Admin UI → **Shadow tests**: start, the comparison, the disagreements side by side, stop.
- MCP tool `shadow_results(team_name)`.

## Files
- `migrations/versions/0008_shadow_traffic.py`: `shadow_tests`, `shadow_results`
- `gateway/shadow_config.py`: `ShadowConfig`, loaded into `AuthContext` (no lookup per request)
- `gateway/shadow.py`: `ShadowRunner` + compare functions; called from `ChatService.complete`
- `traces/shadow_report.py`: SQL + verdict
- `control_plane/shadow_tests_api.py`, `frontend/src/pages/Shadow.tsx`, MCP `shadow_results`
- `tests/test_shadow_traffic.py` (9 tests) + 1 MCP test

## Demo (local, real Groq + Gemini)
```
10 real requests (model=auto), each copied to gemini/flash-lite; users got Groq's answers:
  'APPROVE', 'REJECT', 'Bangalore', '51', 'धन्यवाद', 'noted', 'Jupiter', 'Yes.', 'Joyful', '366'
report: 10 copies, 0 failed; agrees 100% (exact 90%, meaning 0.998)
        p50 production 531 ms vs candidate 934 ms (+76%)
        ₹ production 0.0431 vs candidate 0.0088 (-80%)
        verdict: collecting_data (20 needed)
team billed ₹0.0431 = production only; the copies cost the platform ₹0.0088
stopped → next request has no X-Tomato-Shadow
```

## Trade-offs
- In-process background tasks, not a separate worker: no new service, but copies in flight are lost if a
  gateway restarts. Fine for sampling. At 10x, move them to a Redis Stream + a shadow worker.
- Copies use the provider's quota. On free tiers keep `sample_percent` small, or the copies could cause
  429s for real traffic on the same provider.
- Agreement is not correctness: if production is wrong, a candidate that "disagrees" may be right. That's
  why the report shows the disagreements, and why an A/B test with user feedback comes next.

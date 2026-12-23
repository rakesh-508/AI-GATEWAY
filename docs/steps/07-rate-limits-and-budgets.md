# Step 7: Rate limits and budgets

## In one line
Before a request reaches any provider, it passes a chain of checks: **rate limit** (per key, per minute)
and **budget** (per team, per month, in ₹ and tokens). After the answer, its real cost is charged.

## Why both limits
| | Budget | Rate limit |
|---|---|---|
| Protects | money | capacity (providers have their own limits, e.g. Groq about 1K RPM per model) |
| Time scale | the month | the last 60 seconds |
| Belongs to | **team** (one wallet shared by all its keys) | **key** (each app on its own) |
| When hit | blocked until the budget is raised or the month resets | wait `Retry-After` seconds |
| Error | 429 `insufficient_quota` / `budget_exceeded` | 429 `rate_limit_error` / `rate_limit_exceeded` + `Retry-After` |

Example: a team with a big budget has an app stuck in a loop sending 5,000 requests a minute. The budget
allows it, but the provider's limit would be hit for **every** team. The per-key rate limit stops it.

## Request flow
```
auth → [RateLimitCheck → BudgetCheck] → router → fallback → provider
            ↑ Chain of Responsibility: any check can stop the request (no provider call, ₹0 spent)
after the answer: cost = provider's tokens × price of the model that REALLY answered → UsageMeter.charge()
```

## Rate limit: sliding window log (`limits/rate_limiter.py`)
- Redis sorted set `ratelimit:{key_id}` holds the times of the key's recent requests.
- **One Lua script** (atomic): drop entries older than 60 s, count, then add and allow, or reject with `Retry-After` = when the oldest entry expires.
- Sliding window, not a per-clock-minute counter, so no "2× burst" at the minute boundary.
- Atomic, so two simultaneous requests can't both slip in at N−1.
- The key expires 60 s after the last request, so memory cleans itself up.

## Budget (`limits/budget.py`)
- Redis hash `budget:{team_id}:{YYYY-MM}` → `inr_micro` (₹ × 1,000,000, whole numbers so they add up exactly) and `tokens`.
- A new month (IST) is a new key, so budgets reset monthly. Keys expire after about 40 days.
- `NULL` budget means unlimited. `0` means blocked.
- Streams are charged when they end, even if they break midway (`finally`).
- A fallback is charged at the **fallback model's** price.
- Response header `X-Tomato-Cost-Inr` shows the cost of each request.

## Usage accounting: thinking tokens (a real bug we found and fixed)
| Provider | Where thinking tokens appear |
|---|---|
| Groq | **inside** `completion_tokens` (`completion_tokens_details.reasoning_tokens` is part of it) |
| Gemini | **outside**: only in `total_tokens` (e.g. prompt 31 + completion 12, total 288 → 245 hidden) |

Both bill thinking at the output price. `Usage.from_openai()` counts `total − prompt − completion` as extra
output. Before the fix, Gemini requests were undercharged by about 20×. Teams can limit thinking costs with
`max_tokens` and `reasoning_effort`, which pass through.

## Failure behaviour
- **Redis down → fail open** (rate limit and budget checks allow the request, with a warning). Taking all teams offline because a counter store is down is worse. Providers' limits still apply.
- **Charging fails** → logged. Step 9 traces store every request's cost in Postgres, so totals can be rebuilt.

## Known limits (be honest)
- **Overspend by in-flight requests:** requests already running when the budget runs out still finish. A fix would reserve an estimated cost first.
- **One key for many end users:** a single abusive user can use up the app's limit. Next step: per-user limits using OpenAI's `user` field.
- **At 10× traffic the providers break first:** their own limits. Mitigations: two providers with fallback, the semantic cache (Step 10), higher provider tiers, and more gateway copies sharing Redis.

## Questions you may be asked
- **"Why is the rate limit per key but the budget per team?"** Money is the team's, and traffic comes from individual apps. The brief also asks for exactly this.
- **"How do you stop two requests both getting the last slot?"** The check-and-add is one atomic Lua script in Redis.
- **"Does your token count match the provider's bill?"** Yes. We use the provider's own `usage`, counting Gemini's hidden thinking tokens as output, as Google bills them.
- **"What if Redis is down?"** We fail open and log it. Costs are still recorded in traces.

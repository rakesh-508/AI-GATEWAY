# Step 6: Resilience (retries, circuit breaker, fallback, chaos header)

## In one line
If a provider fails, the gateway retries brief hiccups once, stops calling providers that keep failing
(circuit breaker), and moves down the router's ranked list until a model answers.

## The flow for one request
```
Plan (from the router): 1. groq/20b  2. groq/120b  3. gemini/flash-lite  4. gemini/flash

for each model, in order:
    provider failing via X-Tomato-Chaos?     → skip  (attempt "chaos")
    provider's circuit breaker OPEN?          → skip  (attempt "breaker_open")
    call it, inside RetryingProvider (1 retry on 5xx/network, with backoff and jitter)
        ok    → done
        error → report to breaker, next model
nothing worked → 502 (or 400 if every provider rejected the request itself)
```
Response headers: `X-Tomato-Fallback: true|false` and
`X-Tomato-Attempts: groq/gpt-oss-20b=chaos; groq/gpt-oss-120b=chaos; gemini/flash-lite=ok`.

## The three layers
| Layer | File | Pattern | Rule |
|---|---|---|---|
| Retry | `resilience/retry.py` | **Decorator** (`RetryingProvider` wraps an adapter) | Retry 5xx and network errors, with backoff 0.2 s × 2ⁿ plus jitter. Never retry a timeout (the user already waited 30 s), 429 (go elsewhere) or 4xx (our fault). Streams retry only before the first chunk. |
| Circuit breaker | `resilience/circuit_breaker.py` | **State** | CLOSED → 3 failures in a row → OPEN (skip instantly) → 30 s → HALF_OPEN (one test call) → success: CLOSED, failure: OPEN |
| Fallback | `resilience/fallback.py` | — | Walk the ranked list; skip chaos and open breakers; the first success wins |
| Chaos header | `resilience/chaos.py` | — | `X-Tomato-Chaos: fail-provider=<name>[,<name>]` fails that provider for this request only |

## What the circuit breaker counts
| Outcome | Breaker | Why |
|---|---|---|
| 5xx, timeout, network, 429 | `record_failure` | the provider is struggling |
| 4xx (bad_request) | `record_success` | the provider is up; it only disliked the request |
| chaos | nothing | it's fake, so it mustn't block a healthy provider for everyone |
| failure mid-stream | `record_failure` | too late to fall back, but the breaker should know |

## Why fall back even on a 4xx?
A 4xx can be specific to one provider: an unsupported parameter, a revoked key, a renamed model. Only if
**every** provider rejects the request is it really the caller's fault, and then we return 400.

## Streaming
Fallback is possible only **before the first chunk**. `open_stream` walks the list until a model sends its
first chunk, and only then is the 200 sent. After that we're committed. A later failure becomes an error
event, then `[DONE]`.

## Settings (`.env`)
| Setting | Default | Meaning |
|---|---|---|
| `PROVIDER_TIMEOUT_S` | 30 | per-call read timeout before falling back |
| `RETRY_MAX_ATTEMPTS` | 2 | 1 try + 1 retry |
| `RETRY_BASE_DELAY_S` | 0.2 | first backoff wait (doubles) |
| `BREAKER_FAILURE_THRESHOLD` | 3 | failures in a row that open the breaker |
| `BREAKER_COOLDOWN_S` | 30 | time OPEN before one test call |

`GET /healthz` now shows each provider's breaker state.

## Trade-offs to be honest about
- **Breakers are per provider, per process, in memory.** Fast, and they reset safely on restart. With several gateway instances, each learns separately. A shared Redis breaker would make them agree, at the cost of a network hop.
- **Per provider, not per model.** A provider outage hits all its models, so per provider detects it fastest. The downside: if only one Gemini model is overloaded (as `gemini-3.8-flash` often is), its failures can open the breaker for `gemini-3.5-flash-lite` too.
- **No overall deadline yet.** In the worst case: 4 models × 30 s timeout. (Timeouts used to be retried too. A live test on 26 Dec showed a user waiting 60 s for two Gemini timeouts, so now they go straight to the next model.) The breaker makes repeat outages instant. A total request deadline would be a good next improvement.
- **During a fallback the team pays the fallback model's price.** Budgets (Step 7) still apply.

## Questions you may be asked
- **"How does the circuit breaker open and close?"** After 3 failures in a row it opens, and the provider is skipped instantly. After 30 s it's half-open and lets exactly one test call through. Success closes it; failure re-opens it for another 30 s.
- **"What happens with `X-Tomato-Chaos: fail-provider=groq`?"** Groq is treated as failing for that request only. The fallback moves to Gemini and the request succeeds. The breaker isn't affected.
- **"Why not retry a 429?"** The provider is telling us to slow down, and retrying makes it worse. We go to another provider instead.
- **"Why jitter?"** If many requests fail at the same moment, identical backoff would make them all retry together. Random waits spread them out.

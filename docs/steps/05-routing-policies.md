# Step 5: Routing policies

## In one line
When an app sends `"model": "auto"` (or a name we don't know), the **team's policy** sorts the menu of
models, and the top one answers. The sorted list is also the fallback order for Step 6.

## What a "team policy" is
Each team (Support, Reports, Legal...) saves one standing instruction in its `teams.routing_policy` column:

| Team | Cares about | Policy |
|---|---|---|
| Support | speed | `fastest` |
| Reports | cost | `cheapest` |
| Legal | accuracy | `best_quality` |

All three send the same `"model": "auto"`. Each gets a different model, because each team's policy differs.
The team never needs to know prices or quality. The gateway's catalog has those facts.

## The chain for one request
```
key → team → policy "best_quality"                       (auth, teams table)
"auto" is not a model name, so the policy chooses         (router.py)
policy sorts the catalog by quality → #1 "gemini/flash"   (policies.py + catalog.py)
"gemini/flash" → provider "gemini", "gemini-3.8-flash"    (catalog.py)
"gemini" → GeminiProvider → Google                        (registry.py)
```

## What the router does
| App sends | Result |
|---|---|
| a known model (`groq/gpt-oss-120b`) | that model first; the rest (in policy order) are fallbacks; `X-Tomato-Routed: false` |
| `auto` or an unknown name (`gpt-4o`) | ranked by the **team's** policy; `X-Tomato-Routed: true` |
| `auto:fastest` / `auto:cheapest` / `auto:best_quality` | ranked by that policy for this request only (the brief's "per-route policy") |

Only models whose provider has an API key configured are ever included.

## Files
| File | Job | Pattern |
|---|---|---|
| `routing/policies.py` | `CheapestPolicy`, `FastestPolicy`, `BestQualityPolicy`, each with `rank(models)` | **Strategy** |
| `routing/latency.py` | Measured speed per model (EWMA: new = 0.8 × old + 0.2 × latest), in memory | |
| `routing/router.py` | Request → `RoutePlan(policy, routed, candidates)` | |
| `eval_hooks.py` | `GET /api/eval/providers` → `{"providers": ["groq", "gemini"]}` | brief test hook |

- **Cheapest** uses a blended price: (3 × input + output) / 4, because chats usually have more input than output.
- **Fastest** uses measured latency, falling back to the catalog's `typical_latency_ms` until a model has been used.
- **Best quality** sorts by `quality`, with ties going to the cheaper model.

## Where the catalog's numbers come from (checked 23 Dec 2026)
| Model | Real model | $/1M in / out | Source |
|---|---|---|---|
| groq/gpt-oss-20b | openai/gpt-oss-20b | 0.17 / 0.36 | console.groq.com/docs/models |
| groq/gpt-oss-120b | openai/gpt-oss-120b | 0.33 / 0.71 | console.groq.com/docs/models |
| gemini/flash-lite | gemini-3.5-flash-lite | 0.30 / 2.50 | aistudio.google.com/docs/pricing |
| gemini/flash | gemini-3.8-flash | 0.75 / 3.75 (rises to 1.50 / 7.50 on 1 Jan 2027) | aistudio.google.com/docs/pricing |

- `quality` is **our estimate**, not measured. Step 12 (evals) will measure accuracy.
- `typical_latency_ms` comes from our test calls. It's only a starting guess.
- The catalog is in code today (loaded into memory at startup). Moving it to a Postgres table so admins can edit it without a deploy is planned with the admin UI.
- Our first guesses at prices were 2–6× too low, so check prices; don't assume them.

## Questions you may be asked
- **"How does `auto` pick a model?"** The team's policy (a Strategy) ranks the configured models using price, quality or measured latency. The first one answers, and the rest are the fallback order.
- **"What happens to an unknown model name?"** Same as `auto`: the brief requires routing by the team's policy.
- **"How does `fastest` know real speed?"** Every request's latency updates a moving average per model, so a provider that slows down drops in the ranking within a few requests.
- **"Where do quality scores come from?"** Today they're our estimate, and we say so. The eval runner (Step 12) measures accuracy per model, which is the proper source.

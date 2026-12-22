# Tomato AI Platform: build roadmap

The plan for building the gateway described in the brief, one small step at a time.
Every step has its own explanation file in [`docs/steps/`](steps/).

**Stack:** Python 3.12 (FastAPI) for the backend services, React (Vite) for the admin UI,
Postgres (with pgvector) for the database, Redis for rate limits and the trace queue.
**LLM providers:** Groq and Google Gemini.
**Deadline:** Sun 27 Dec 2026, 11:59 PM IST.

## The big picture

```
                   ┌─────────────────────────── control plane ───────────────────────────┐
  Admin UI (React) │  teams · API keys · budgets · routing policies · prompt registry      │
        │          └──────────────────────────────┬──────────────────────────────────────┘
        │                                         │ (reads config from Postgres)
        ▼                                         ▼
  Apps / agent ──► GATEWAY (data plane, hot path) ──► Groq / Gemini
                    auth → rate limit → budget → guardrails → cache → route → fallback
                                   │
                                   └─► Redis Stream (queue) ──► trace worker ──► Postgres (traces)
                                                                                     │
                                            eval runner (background jobs) ◄──────────┘
```

**Hot path** means the code that runs while a request waits for its answer. It must be fast.
Everything that can happen later (saving traces, running evals) is kept off the hot path.

## Services

| Service | What it does | Path |
|---|---|---|
| Gateway | OpenAI-compatible `/v1/chat/completions`, the hot path | `backend/src/tomato/gateway` |
| Control plane | Admin API: teams, keys, budgets, policies, prompts | `backend/src/tomato/control_plane` |
| Trace worker | Reads traces from the queue and saves them | `backend/src/tomato/trace_worker` |
| Eval runner | Runs prompt and model comparisons in the background | `backend/src/tomato/eval_runner` |
| Refund agent | Reference app that only calls LLMs through the gateway | `agent/` |
| Admin UI | React dashboard | `frontend/` |

All Python services share one package (`tomato`). Each service is a separate process with its own entry point.

## Steps

| # | Step | Brief items | Day |
|---|---|---|---|
| 1 | Project setup: folders, Docker (Postgres + Redis), gateway "hello world" | none | Tue 22 |
| 2 | Database and teams: data model, API keys, `POST /api/eval/team` | M1, test hook | Tue 22 |
| 3 | Providers: Groq and Gemini adapters, `/v1/chat/completions` (no streaming yet) | M1 | Wed 23 |
| 4 | Streaming (SSE) and tool calls | M1 | Wed 23 |
| 5 | Routing policies: cheapest, fastest, best quality; `model: "auto"`; `GET /api/eval/providers` | M2 | Wed 23 |
| 6 | Resilience: retries, backoff, fallback, circuit breaker, chaos header | M2 | Thu 24 |
| 7 | Rate limits and budgets: requests per minute, token and ₹ budgets, usage accounting | M3 | Thu 24 |
| 8 | Guardrails: PII redaction, blocked topics, JSON-schema repair | M5 | Thu 24 |
| 9 | Trace pipeline: gateway → Redis Stream → worker → Postgres | M7 | Fri 25 |
| 10 | Semantic cache: embeddings in pgvector, threshold, TTL, per-team isolation, hit rate | M4 | Fri 25 |
| 11 | Prompt registry: versions, variables, promote without deploy | M6 | Fri 25 |
| 12 | Eval runner: datasets, v1 vs v2 across 2 models, accuracy, latency, cost | M6 | Sat 26 |
| 13 | Reference refund agent with tools on a mock orders database | M8 | Sat 26 |
| 14 | Admin UI and dashboard: p50/p95, error rate, spend by team | M7, G1 | Sat 26 |
| 15 | Load test, deployment, README and ARCHITECTURE | G2, Engineering | Sun 27 |
| + | Bonus if time allows: MCP server, shadow traffic | Bonus, G3 | Sun 27 |

## Design rules we follow everywhere

**SOLID**
- **S: Single responsibility.** Each class does one job. The Groq adapter only talks to Groq. It doesn't also count tokens or check budgets.
- **O: Open/closed.** We add a new provider or routing policy by adding a new class, not by editing old ones.
- **L: Liskov substitution.** Any provider can replace any other provider, because they all follow the same interface.
- **I: Interface segregation.** Interfaces stay small. Something that only needs to read prompts doesn't get a "delete team" method.
- **D: Dependency inversion.** High-level code (the request pipeline) depends on interfaces, not on Groq or Postgres directly. Real objects are passed in from outside (FastAPI dependencies).

**Design patterns** (each one is explained in the step that introduces it)

| Pattern | Where |
|---|---|
| Adapter | Groq and Gemini adapters turn each provider's API into one common format |
| Strategy | Routing policies (cheapest, fastest, best quality) |
| Registry / Factory | Look up a provider or policy by name |
| Chain of Responsibility (pipeline) | Request checks: auth → rate limit → budget → guardrails → cache |
| Circuit Breaker (State) | Stop calling a provider that keeps failing, try again later |
| Decorator | Wrap a provider call with retries and timing, without changing the provider |
| Repository | All database access goes through repository classes |
| Producer–Consumer | Gateway puts traces on a queue; the worker saves them |
| Cache-aside | Check the cache first; on a miss, call the LLM and store the answer |

## Before submitting (from the brief)

- Repo is public, with commits across the 5 days
- No secrets in the repo or its history (`.env` is never committed)
- Live link works in an incognito window
- README.md: setup, `.env.example`, test logins, feature status, AI usage log
- ARCHITECTURE.md: diagram, data model, trade-offs
- Required endpoints and header names kept exactly

# Tomato AI Platform: the LLM gateway 40 teams ship on

[![CI](https://github.com/rakesh-508/AI-GATEWAY/actions/workflows/ci.yml/badge.svg)](https://github.com/rakesh-508/AI-GATEWAY/actions/workflows/ci.yml)

One OpenAI-compatible endpoint in front of Groq and Gemini. Teams get API keys, budgets in ₹, rate limits,
guardrails, a semantic cache, a prompt registry with evals, and full traces. Admins manage it from a web UI.

**Live:** https://3-6-66-101.sslip.io (AWS EC2, Mumbai; up until at least 31 Jan 2027)

- How it is built and why: [ARCHITECTURE.md](ARCHITECTURE.md).
- Step-by-step build notes, with decisions and test results: [docs/steps/](docs/steps/).

---

## Try it in two minutes (no login needed)

```bash
B=https://3-6-66-101.sslip.io

# 1. A fresh test team + key (optional: rpm, budget_inr, blocked_topics)
KEY=$(curl -s -X POST $B/api/eval/team -H 'content-type: application/json' -d '{"rpm":20}' | python -c "import sys,json;print(json.load(sys.stdin)['api_key'])")

# 2. Chat. "auto" (or any unknown model) is routed by the team's policy
curl -s $B/v1/chat/completions -H "Authorization: Bearer $KEY" -H 'content-type: application/json' \
  -d '{"model":"auto","messages":[{"role":"user","content":"Say hi in 5 words"}]}' -D - | grep -iE "^x-tomato|content"

# 3. Streaming
curl -sN $B/v1/chat/completions -H "Authorization: Bearer $KEY" -H 'content-type: application/json' \
  -d '{"model":"auto","stream":true,"messages":[{"role":"user","content":"Count to 5"}]}'

# 4. Chaos: make Groq fail for this request and watch the fallback (X-Tomato-Fallback: true)
curl -s -D - -o /dev/null $B/v1/chat/completions -H "Authorization: Bearer $KEY" \
  -H 'X-Tomato-Chaos: fail-provider=groq' -H 'content-type: application/json' \
  -d '{"model":"auto","messages":[{"role":"user","content":"hi"}]}' | grep -i x-tomato

# 5. Which providers are configured
curl -s $B/api/eval/providers
```

The official OpenAI SDK works unchanged: `OpenAI(base_url="https://3-6-66-101.sslip.io/v1", api_key=KEY)`.

## Test logins

| What | Login | Notes |
|---|---|---|
| **Admin UI** (dashboard, teams, playground, prompts, evals, traces, refund agent) | open the live link and enter the **reviewer token**: `reviewer-oUAmnmTObbm9FCLE` | sees every page, can use the Playground and chat with the refund agent, but can't change anything: the server answers 403. The admin token, which can change budgets, keys and prompts, is not in this public repo |
| **Demo team API key** | `tmt_Eanlw-3KXLACt-a5-yPj0cWQB3X43eUrjYCgOPDzAUM` | team `demo`, ₹20 budget, 30 requests/min, has the `refund-decision` prompt (v1, v2 live) and the `refund-cases` eval dataset |
| **Any number of test teams** | `POST /api/eval/team` (above) | each gets ₹5 unless `budget_inr` is given; max 1000 per IP per hour on the live site (default 30) |

The reviewer token is public and shows the request previews in the traces, so please don't send real personal data.

Things to try in the UI:
- **Playground** page: paste the demo key and send a message. Send it twice for a cache hit, tick "Pretend groq is
  down" for a fallback, or press "Send 10 at once" to push against the rate limit. It can also send
  the saved prompt `refund-decision`. Tick "Stream the answer" to watch the words arrive, with the time to the first words.
- **Refund agent** page: press the reset button first (refunds are only allowed within 48 hours of delivery, and
  the demo orders get older every day). Then send "I want a refund for order 1042, the food was cold". The refund agent works through the
  gateway, and its calls appear under **Traces**, filtered by session.
- **Prompts** page: the versions of `refund-decision` and its promotion history. An admin promotes v1 ↔ v2 here, and the
  next request uses it, with no deploy.
- **Evals** page: the results of past runs, per prompt version × model. An admin starts runs and promotes the winner here.
- To try the admin actions yourself, run it locally (below) with your own `ADMIN_TOKEN`.
- **Dashboard**: p50/p95 latency, error rate, spend by team and by model.

## Feature status

| # | Requirement | Status | Where |
|---|---|---|---|
| M1 | OpenAI-compatible gateway: `POST /v1/chat/completions`, Bearer auth, streaming (SSE), tool calls | ✅ | [03](docs/steps/03-providers-and-chat.md), [04](docs/steps/04-streaming-and-tools.md) |
| M2 | Routing (`cheapest` / `fastest` / `best_quality`: per team, or per request with `"model":"auto:fastest"`; `auto` / unknown models use the team's policy) and resilience: retries with backoff, per-provider circuit breaker, fallback, `X-Tomato-Chaos` | ✅ | [05](docs/steps/05-routing-policies.md), [06](docs/steps/06-resilience.md) |
| M3 | Per-team monthly budgets (₹ and tokens), per-key RPM (sliding window) | ✅ | [07](docs/steps/07-rate-limits-and-budgets.md) |
| M4 | Semantic cache: exact layer (Redis) + meaning layer (pgvector), per team, with guards against wrong answers | ✅ | [10](docs/steps/10-semantic-cache.md) |
| M5 | Guardrails: Indian PII redaction (phone, email, Aadhaar with Verhoeff, PAN, GSTIN), blocked topics, JSON-schema validation with one repair try | ✅ | [08](docs/steps/08-guardrails.md) |
| M6 | Prompt registry (immutable versions, promote/rollback without deploy) + eval runner (versions × models on accuracy, latency, ₹; promote the winner) | ✅ live run: v2 100% vs v1 0% on both models, winner v2 + groq/gpt-oss-20b | [11](docs/steps/11-prompt-registry.md), [12](docs/steps/12-evals.md) |
| M7 | Async traces (gateway → Redis Stream → worker → Postgres) + dashboard (p50/p95, error rate, spend by team) | ✅ | [09](docs/steps/09-traces.md), [14](docs/steps/14-admin-api.md), [15](docs/steps/15-admin-ui.md) |
| M8 | Reference refund agent through the gateway (official OpenAI SDK, 4 tools, money rules in code), traces visible | ✅ | [13](docs/steps/13-refund-agent.md) |
| G1 | Admin UI (React), with a playground for calling the gateway | ✅ | [15](docs/steps/15-admin-ui.md), [23](docs/steps/23-playground.md) |
| G2 | Load test: 50 concurrent streams, p95 overhead < 50 ms | ✅ gateway-measured p95 **32–36 ms** on the 2-vCPU server; ⚠ the outside view is noisier there (see below) | [16](docs/steps/16-load-test.md) |
| G3 | Shadow traffic: a sample of a team's real requests is copied to a candidate model in the background (never billed to the team, never slows the user); report: agreement with production, p50/p95 and ₹ of both, the biggest disagreements, a verdict; admin page + MCP tool | ✅ | [20](docs/steps/20-shadow-traffic.md) |
| Bonus | MCP server: 10 read-only tools ("which team spent the most yesterday?"), live at `/mcp` (admin or reviewer token) and over stdio | ✅ | [18](docs/steps/18-mcp-server.md) |
| Bonus | A/B routing with online metrics: sticky split of `auto` traffic between two models, 👍/👎 feedback, per-arm p50/p95, errors, ₹, verdict with significance test; admin page + MCP tool | ✅ | [19](docs/steps/19-ab-routing.md) |
| Bonus | Hindi PII | ✅ Devanagari digits (९८७६…); phone and Aadhaar numbers spoken digit by digit in Hindi, Hinglish or English ("नौ आठ सात…", "nau aath saat…", "double nine"); emails in Hindi words ("ravi एट gmail डॉट com", "at the rate"); Hindi blocked topics. Not covered: names and addresses | [21](docs/steps/21-hindi-pii.md) |

### G2 load test (official run on the live server)

The brief's definition: gateway overhead with provider time excluded. 1000 streams, 50 at a time, mock LLM
(no quota used), same image and gateway command as production:

| | p50 | p95 | p99 | errors |
|---|---|---|---|---|
| **Gateway overhead (its own traces)** | **4–5 ms** | **32–36 ms** | 70–80 ms | 0 |
| Added first-token time seen by the load generator | +7–8 ms | +56 / +87 ms | | 0 |

The gateway's own number is inside the 50 ms target. The outside number is higher on this server for
two reasons:
- The load generator and the mock LLM share the same 2 vCPUs as the gateway, so a busy gateway also slows
  the generator.
- The outside number includes time the gateway can't measure: the request waiting in the socket, and the
  first chunk being written back.

The first server run found two real costs:
- three Redis round trips before each provider call (now one);
- httpx's per-chunk CPU cost (stream reading moved to aiohttp, about 4× cheaper).

Before the fixes, the server run gave p95 60–64 ms. Details: [docs/steps/16-load-test.md](docs/steps/16-load-test.md).

## API contract

| Endpoint | Auth | Purpose |
|---|---|---|
| `POST /v1/chat/completions` | `Bearer <team key>` | OpenAI-compatible chat: `stream`, `tools`, `response_format` (json_object / json_schema), `prompt` (registry) |
| `GET /v1/models` | Bearer | the model catalog |
| `POST /v1/feedback` | `Bearer <team key>` | `{request_id, score: 1 \| -1, comment?}`: rate an answer (feeds A/B metrics) |
| `POST /api/eval/team` | none (test hook, `ENABLE_EVAL_HOOKS=true`) | body `{rpm?, budget_inr?, blocked_topics?}` → `{api_key}` |
| `GET /api/eval/providers` | none (test hook) | configured providers |
| `GET /healthz` | none | liveness |
| `/api/*` (teams, keys, prompts, evals, A/B tests, shadow tests, dashboard, traces, agent) | `Bearer <ADMIN_TOKEN>`, or `Bearer <REVIEWER_TOKEN>` to look only | control plane, used by the admin UI |
| `POST /mcp` | `Bearer <ADMIN_TOKEN>` or `<REVIEWER_TOKEN>` | MCP server (streamable HTTP): read-only platform questions |

**Request headers**
- `X-Tomato-Chaos: fail-provider=<name>`: the gateway treats that provider as failing for this one request.
- `X-Tomato-Session`: groups an agent's calls in the traces, and keeps a conversation in one A/B arm.

**Response headers** (`X-Tomato-*`):
- `Model`, `Provider`, `Policy`, `Routed`, `Fallback`, `Attempts`: which model answered and how it was chosen.
- `Cache`, `Cache-Similarity`: whether the cache answered, and how close the match was.
- `Cost-Inr`, `Provider-Latency-Ms`, `First-Chunk-Ms`: cost and timing.
- `AB`: `<experiment>:<control|variant>` when the request took part in an A/B test.
- `Shadow`: `<shadow test>:<candidate model>` when a copy of this request went to a shadow candidate (you still got production's answer).
- `Pii-Redacted`, `Schema`, `Prompt`: what the guardrails and the prompt registry did.

Also `X-Request-Id`, and `Server-Timing` (per-stage ms).

**Optional request headers:** `X-Tomato-Cache: off` skips the cache; `X-Tomato-Fallback: off` uses only the first-choice model (used by evals).

**Models**

| Model | Provider |
|---|---|
| `groq/gpt-oss-20b` | Groq |
| `groq/gpt-oss-120b` | Groq |
| `gemini/flash-lite` | Gemini |
| `gemini/flash` | Gemini |

Any other model name, or `auto`, is routed by the team's policy.

**Errors** use the OpenAI shape: `{"error": {"message", "type", "code"}}`. 429s carry `Retry-After`.

## Run it locally

Prerequisites: Docker, Python 3.12 + [uv](https://docs.astral.sh/uv/), Node 22.

```bash
git clone https://github.com/rakesh-508/AI-GATEWAY.git && cd AI-GATEWAY
cp .env.example .env            # add GROQ_API_KEY, GEMINI_API_KEY (free tiers) and an ADMIN_TOKEN
docker compose up -d            # Postgres (pgvector) on 5433, Redis on 6379

cd backend
uv sync
uv run alembic upgrade head
uv run python -m tomato.seed    # demo team, agent key (copy it into .env as AGENT_API_KEY), prompt, dataset

# one terminal each (or run them in the background)
uv run uvicorn tomato.gateway.app:app --port 8000
uv run uvicorn tomato.control_plane.app:app --port 8001
uv run uvicorn tomato.agent.app:app --port 8002
uv run python -m tomato.traces.worker
uv run python -m tomato.evals.worker

cd ../frontend && npm ci && npm run build   # the control plane then serves the UI at http://127.0.0.1:8001
```

- Tests (they use their own database, `tomato_test`): `cd backend && uv run pytest`. Result: **431 passed, 1 xfailed**. GitHub Actions runs the same suite on every push, against real Postgres + pgvector and Redis, plus the admin UI build and a no-secrets check ([ci.yml](.github/workflows/ci.yml)).
- Settings: see [.env.example](.env.example). Production uses [deploy/.env.production.example](deploy/.env.production.example).

## Deploy

One server, Docker Compose, Caddy for automatic HTTPS. Only ports 80/443 are public.

```bash
curl -fsSL https://raw.githubusercontent.com/rakesh-508/AI-GATEWAY/main/deploy/server-setup.sh | bash   # once
cd /opt/tomato && cp deploy/.env.production.example .env && nano .env
bash deploy/deploy.sh                                                                                   # every update
```

Nightly Postgres backups are kept for 7 days. Details: [docs/steps/17-deploy.md](docs/steps/17-deploy.md).

## Repository layout

```
backend/src/tomato/
  gateway/        the hot path: routes, auth, limits, guardrails, cache, routing, resilience, providers
  control_plane/  admin API + serves the React UI
  traces/         trace publisher (gateway side) and worker (Redis Stream → Postgres)
  prompts/        prompt registry service
  evals/          eval service, runner, worker
  agent/          reference refund agent
  mcp_server/     MCP server: read-only platform questions (HTTP at /mcp, or stdio)
  loadtest/       mock LLM + load generator (G2)
  shared/         settings, DB models, Redis, security
backend/migrations/   Alembic (0001–0008)
backend/tests/        pytest suite
frontend/             React 19 + TypeScript + Vite admin UI
deploy/               Caddyfile, server scripts, production env template, load-test compose
docs/steps/           23 build notes, one per step
```

## AI usage log

Built with **Claude Code** (Anthropic's coding agent) as a pair programmer, over 23 steps. Each step went
the same way:
1. Agree what the step should do.
2. Claude writes the code and its tests.
3. I review the code and run a live demo.
4. I approve the commit.

Each step's notes, decisions and test results are in [docs/steps/](docs/steps/).

**What the AI did**
- Wrote most of the code and tests.
- Proposed designs and patterns, which I reviewed for SOLID and simplicity.
- Profiled and load-tested the system.
- Wrote the deploy scripts and ran the AWS deployment over SSH.

**What I decided**
- Stack, scope and order of work.
- Every commit.
- Hosting (AWS, one server).
- What to build first: all mandatory items, then G1/G2. G3, MCP and A/B came last (days 4–5), once the mandatory items were live.
- What to test by hand on the live site (26 Dec), and which of the problems found there to fix before submitting.
- That secrets are never printed or committed. Keys move by script only, and `.env` and `.claude/` are
  git-ignored and checked before every commit.

**Where the AI was wrong, and what caught it.** Mostly tests and measurements, not review:
- **Load test (laptop).** The first run showed +1.6 s while the traces claimed 18 ms. The overhead clock
  started *after* auth, and a DB session was held for the whole stream. Both fixed.
- **Test flake: wrong clock.** Cache expiry compared the app clock with the DB clock. It now uses the DB clock.
- **Windows `localhost`.** It cost about 2 s per new connection; `127.0.0.1` everywhere now.
- **Seed script.** It promoted a prompt version the session had cached as missing. The local
  production trial caught it.
- **Server setup script.** The backup cron step failed on a fresh server (no crontab, plus `pipefail`).
- **Load test (AWS).** It showed overhead was CPU queueing, not work, so effort went into fewer Redis
  round trips and cheaper stream reading. A benchmark came first: aiohttp 2.1 ms vs httpx 9 ms CPU per stream.

**Found by testing the live site by hand (26 Dec), after all automated tests were green:**
- **The refund agent paid an invalid claim.** Late in a long chat, "I just changed my mind" was refunded (₹420) as
  "food arrived cold": the model skipped the policy and made up a reason. Now the code refuses a refund until the
  policy was read in the same turn, and pays only reasons from a fixed list.
- **Tool chats could not fall back from Groq to Gemini.** Gemini rejects earlier tool calls without its signature.
  It showed up when Groq hit its limit in the middle of a chat; the Gemini adapter now handles it.
- **A timeout was retried**, so a user waited 60 s instead of 30 s, and the wait was counted as gateway overhead.
- **UI bugs:** blank charts in the 7-day view, and a stale selection on the Prompts page.

## Known limits

- **One server.** Postgres and Redis run beside the app, and backups are on the same disk. See
  ARCHITECTURE.md, "What breaks first at 10×".
- **Budgets can overshoot.** They are checked before a call and charged after it, so requests already in
  flight can go slightly over budget.
- **Streams are not JSON-schema-checked.** The chunks are sent before the whole answer exists.
- **Topic matching is keyword-based** (whole words, plurals). It misses paraphrases. The planned upgrade is
  an embedding classifier.
- **Free LLM tiers.** Heavy use can hit Groq/Gemini limits (`groq/gpt-oss-20b`: 100 requests a day on our key).
  Fallback absorbs some of it; if every provider is at its limit, you get a 502 and can try again shortly.
- **The refund agent can't tell if a customer is lying.** The code limits the damage: at most ₹500, once per order.

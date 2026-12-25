# Step 17: Production deploy on AWS (one server, Docker Compose, Caddy)

## Goal

A live link that stays up until 31 Jan and works without me, in incognito, on HTTPS. It must keep the brief's exact endpoints and the test hooks (graders call them), without letting strangers burn our free LLM quota.

## Picture

```
Internet ──443──► Caddy (automatic HTTPS, Let's Encrypt)
                   │  /v1/*  /api/eval/*  /healthz ──► gateway ×2 workers :8000 ──► Groq / Gemini
                   │  everything else ─────────────► control plane :8001 (admin UI + admin API)
                   │                                    └─ /api/agent/* ──► refund agent :8002 ──► gateway
                   ▼
          private Docker network (nothing else is reachable from outside):
          postgres (pgvector, volume)   redis (AOF on disk, volume)   trace-worker   eval-worker
```

**Analogy.** The server is a restaurant. Caddy is the only front door, with a guard who checks IDs (HTTPS). The kitchen staff (gateway, control plane, agent, workers) and the store-room (Postgres, Redis) can't be reached from the street.

**One image, many containers.** All five app processes use the same `tomato:latest` image with a different start command, the way one cook can be put on different stations.

## Files

| File | What it does |
|---|---|
| `docker-compose.prod.yml` | All 8 services: restart on crash or reboot, log rotation, health checks, only Caddy has ports. `migrate` is a one-off job (`profiles: [tools]`). |
| `deploy/Caddyfile` | Routing by path, `flush_interval -1` so streamed chunks are never buffered, security headers. |
| `deploy/.env.production.example` | Template for the server's `.env`: DOMAIN, POSTGRES_PASSWORD, ADMIN_TOKEN, provider keys, hook limits. |
| `deploy/server-setup.sh` | One time on a fresh Ubuntu 24.04: Docker, ufw (22/80/443), 2 GB swap, automatic security updates, clone to `/opt/tomato`, daily backup cron. |
| `deploy/deploy.sh` | Every deploy: pull → build → DB up → migrate → (first time) seed + save agent key → start all → HTTPS health check. |
| `deploy/backup.sh` | Daily `pg_dump` at 02:30, gzip, keep 7 days. The restore command is in the file. |
| `backend/src/tomato/seed.py` | Demo data, safe to run again: team `demo` (test login, ₹20), team `refund-agent` (its key becomes AGENT_API_KEY), prompt `refund-decision` v1/v2 (v2 live), dataset `refund-cases`. |
| `.gitattributes` | `.sh`, Caddyfile and yml keep Linux line endings even when committed from Windows (a `\r` breaks bash). |

## Code changes

1. **Eval hooks fenced** (`gateway/eval_hooks.py`). They stay public for graders, but:
   - each IP may create at most 30 test teams per hour (Redis counter per IP per hour, 429 with Retry-After);
   - a team created without `budget_inr` gets ₹5, so the worst case is about ₹150 per IP per hour, from free-tier keys.
   - The real IP comes from Caddy's X-Forwarded-For, which uvicorn's `--proxy-headers` reads. This is safe because only Caddy can reach the gateway.
   - If Redis is down, the limit is skipped and the budget still caps spending.
2. **DB pool from env** (`shared/db.py`). 6 processes plus a second gateway worker each have their own pool. Production uses `5 + 10`, so 7 × 15 = 105 connections, below Postgres' `max_connections=200`.
3. **Redis** runs with `appendonly yes` (budgets and counters survive a restart) and `noeviction` (never silently drop a budget key).

## Server (AWS)

EC2 t3.medium (2 vCPU / 4 GB), Ubuntu 24.04, 30 GB gp3, Mumbai (ap-south-1), Elastic IP. Security group: 22 from my IP, 80/443 from anywhere. Paid from the free-plan credits (about $40–50 until 31 Jan), with a zero-spend budget alert.

Domain: `<ip-with-dashes>.sslip.io`. It's free, needs no DNS setup, and Let's Encrypt issues a real certificate for it.

## Commands

```bash
# on the server, once
curl -fsSL https://raw.githubusercontent.com/rakesh-508/AI-GATEWAY/main/deploy/server-setup.sh | bash
# log out/in, then
cd /opt/tomato && cp deploy/.env.production.example .env && nano .env
bash deploy/deploy.sh          # also every later update
```

## Tests

`tests/test_eval_hooks.py` (4):
- default budget given;
- explicit budget kept;
- the 3rd team from one IP gets 429 when the limit is 2;
- the seed run twice creates everything once (prompt v2 live, 4 cases).

Suite: **326 passed, 1 xfailed**.

**Local trial of the production stack (25 Dec).** Run with `DOMAIN=localhost` and a separate project name, through Caddy HTTPS:
- `/healthz` returns 200;
- the admin UI (and a deep link) return 200;
- providers are listed;
- an eval team is created;
- chat via groq works;
- a stream returns 93 SSE lines;
- with chaos `fail-provider=groq`, the request falls back to gemini (`X-Tomato-Fallback: true`);
- the admin API answers with the token and returns 401 without it;
- the refund agent answered via `get_order` through the UI proxy;
- 5 traces were written by the worker.

**Bug found by the trial.** The seed's `promote` failed with "no version 1" because the session cached the prompt with an empty version list. It now promotes in a fresh session, the way each API request gets its own.

## Live (25 Dec 2026)

`https://3-6-66-101.sslip.io`: EC2 c7i-flex.large, Ubuntu 26.04, 30 GB gp3, Elastic IP 3.6.66.101.

The same checks as the laptop trial pass over the public link:
- Let's Encrypt certificate, HTTP→HTTPS redirect;
- chat, streaming, chaos fallback;
- admin API (with and without the token);
- refund agent;
- traces.

Found during setup:
- **The backup cron step failed on a brand-new server.** There is no crontab yet, so `crontab -l` fails
  under `set -o pipefail`. Fixed in `server-setup.sh`.
- **`deploy/loadtest.yml`:** the G2 load test runs on the server next to the live site, separately (own DB,
  mock LLM). `LT_IMAGE=tomato:next` tests a new build before it goes live. Results are in
  `docs/steps/16-load-test.md`.

## Interview lines

- "One server and Compose on purpose. 40 teams of internal traffic fits on 2 vCPU. The images are the same ones you'd hand to ECS or Kubernetes later, with no code change: managed Postgres and Redis are a URL change."
- "Only Caddy is on the internet. HTTPS is automatic. Streaming has buffering off at the proxy, the usual place SSE breaks in production."
- "The test hooks have to stay open for graders, so they're fenced: 30 teams per IP per hour, and every test team has a ₹5 cap by default."
- "What breaks first at 10x: the single box (CPU on the gateway), then Postgres connections. The next steps are more gateway replicas behind a load balancer, PgBouncer, and managed Redis."

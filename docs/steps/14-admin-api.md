# Step 14: Control-plane admin API: teams, keys, budgets, policies, dashboard

The backend the admin UI (Step 15) will use. Same service as the prompt registry and evals
(`tomato.control_plane.app`, port 8001, `Authorization: Bearer <ADMIN_TOKEN>`).

## Endpoints
| Method | Path | What |
|---|---|---|
| GET | `/api/meta` | routing policies + model catalog (for dropdowns) |
| GET | `/api/teams` | every team + active key count + this month's spend vs budget |
| POST | `/api/teams` | create a team **and its first key** (plain key returned once) |
| GET | `/api/teams/{id}` | one team, its keys (prefix only), usage |
| PATCH | `/api/teams/{id}` | `budget_inr`, `token_budget`, `blocked_topics`, `routing_policy`, cache settings |
| POST | `/api/teams/{id}/keys` | another key (plain key returned once) |
| PATCH | `/api/keys/{id}` | `rpm_limit`, `name`, `is_active` (revoke / re-enable) |
| GET | `/api/dashboard?minutes=&team_id=` | summary (p50/p95, overhead, error rate, cache hit, ₹), timeseries, spend by team, by model |
| GET | `/api/traces?team_id=&session_id=` | latest traces; `session_id` = one agent conversation |
| GET | `/api/traces/{id}` | one full trace (`id` = the `X-Request-Id` response header) |

Files: `control_plane/team_admin.py` (rules), `teams_api.py`, `dashboard_api.py` (HTTP),
`traces/queries.py` (+ `timeseries`, `by_model`, `get_trace`, session filter).

## Key decisions
- **Changes apply on the next request.** The gateway reads the team and key from Postgres on every
  request (auth.py), so there's nothing to restart or invalidate. Trade-off: one indexed DB lookup per
  request. At 10x traffic we'd cache auth in Redis/memory for ~30 s and accept 30 s staleness on edits.
- **Keys are shown once.** Only the SHA-256 hash is stored; even admins can't see a key again.
  Lost = create a new one and revoke the old one.
- **Revoke, never delete.** `is_active=false`. Traces still reference the key id.
- **Policy is validated** against `POLICY_NAMES`, and a test checks that list equals the gateway's
  real policies, so a typo ("cheepest") can't silently break a team's `model: "auto"` traffic.
- **Usage comes from the same Redis counters the BudgetCheck enforces**, so the UI shows exactly what
  the gateway will act on.
- **Dashboard = one call** returning all panels. Charts get ~60 points whatever the window
  (`date_bin` buckets: 1 h → 1 min, 24 h → 24 min).
- `budget_inr` is `Numeric(12,4)`: ₹0.0001 precision. Smaller values round to 0.

## Tests (`tests/test_admin_api.py`, 17)
Admin token required · meta matches the gateway's policies · new team's key works and is never shown
again · 409 duplicate · blocked topic / budget / policy / RPM / revoke each change the gateway's very
next answer · validation · dashboard panels · traces by session and by id.

## Interview line
"The control plane writes config; the gateway reads it per request, so an admin's budget or key
revoke takes effect on the next call. Keys are stored as hashes and shown once."

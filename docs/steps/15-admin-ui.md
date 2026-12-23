# Step 15: React admin UI (G1) + dashboard (M7)

`frontend/`: React 19 + TypeScript + Vite, `react-router-dom` for pages, `recharts` for charts. Plain CSS
(light + dark mode). The control plane serves the built app, so **one URL** for UI and API.

```
browser ── /            → control plane serves frontend/dist/index.html (any deep link too)
        ── /api/...     → control plane API (admin token)  ── /api/agent/* forwarded → refund agent :8002
dev:  npm run dev (:5173) proxies /api → :8001
```

## Pages
| Page | What an admin can do |
|---|---|
| Login | paste the ADMIN_TOKEN (kept in sessionStorage: gone when the tab closes; any 401 logs out) |
| Dashboard | requests, p50/p95 latency, **p95 gateway overhead (target < 50 ms)**, error rate, cache hit, fallback rate, ₹ · latency + traffic charts · spend by team · by model · window 15 min → 7 days · team filter · refresh 10 s |
| Teams & keys | list with spend vs budget bar · create team (+ first key, shown once) · team page: budgets, routing policy, blocked topics, cache settings · keys: new, RPM edit, revoke / re-enable |
| Prompts | create · new immutable version (JSON) · promote / roll back with a reason · history · render preview |
| Evals | new dataset · start run (prompt × versions × models, shows call count) · live status · comparison table with winner · every answer → its trace · promote winner |
| Traces | filter by team / session · live · detail: routing, attempts (`model=outcome`), timing bar (gateway vs embedding vs provider), PII counts, redacted previews |
| Refund agent | chat with the reference agent, see each tool call and its result, mock orders, "this chat's traces" |

## Key decisions
- **Same origin** (UI served by the control plane): no CORS config, and the admin token is never sent to
  another site. The agent is reached *through* the control plane, so it needs no auth/CORS of its own.
- **SPA fallback**: any non-API path returns index.html (deep links survive refresh); unknown `/api/...`
  stays a JSON 404; paths are resolved and must stay inside `dist/` (no `../` file reads).
- **No state library**: one `useApi(path, refreshMs)` hook + one `useAction()` hook. Pages are small.
- **The UI computes nothing important**: all numbers come from Postgres (traces) and Redis (budget
  counters), so the UI shows exactly what the gateway enforces.
- Empty time buckets are filled with zeros on the client so the charts don't draw misleading lines.

## Tests
`tests/test_admin_ui.py` (6): UI + deep links, API routes still win, JSON 404 for unknown API,
no path traversal, no UI when not built, agent forwarding (admin only, error shape, agent down → 503).
Frontend: `npm run build` (TypeScript check) + `npm run lint`.

## Interview line
"The admin UI is a static React app served by the control plane, so it's one origin with the admin API.
It only reads what the backend computes, from traces and the budget counters, so what you see is what
the gateway enforces."

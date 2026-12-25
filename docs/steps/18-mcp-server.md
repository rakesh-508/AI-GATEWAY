# Step 18 (bonus): MCP server over the platform

## Goal
Let anyone with an MCP client ask the platform questions in plain English:
"Which team spent the most yesterday?", "Is anything failing right now?", "Which prompt version is live?"

## How
**MCP** (Model Context Protocol) is a standard way to give an LLM app tools. The client's model chooses
the tool, and our server only answers. Clients include Claude Desktop, Claude Code, IDEs and MCP Inspector.

**Analogy:** the dashboard is a printed report. The MCP server is a clerk you can phone, who looks up
exactly what you ask.

```
MCP client (its LLM picks a tool)
   │  "which team spent the most yesterday?" → spend_by_team(period="yesterday")
   ▼
POST /mcp  (control plane, Bearer ADMIN_TOKEN)  or  stdio: python -m tomato.mcp_server
   ▼
mcp_server/queries.py → Postgres (traces, teams, prompts, evals)
```

| Tool (all read-only) | Answers |
|---|---|
| `spend_by_team(period, top)` | which teams spent the most ₹, with tokens and requests |
| `latency_and_errors(period, team_name?)` | p50/p95, gateway overhead, error rate, cache hit rate, fallback rate; overall and per model |
| `recent_errors(limit, team_name?)` | latest 4xx/5xx with error codes |
| `cache_hit_rates(period)` | requests answered without an LLM, per team |
| `list_teams()`, `team_overview(team_name)` | settings, this month vs. budget, active keys |
| `prompts_overview(team_name)` | live version and last promotion |
| `latest_eval(team_name, prompt_name)` | newest eval run: accuracy, latency and ₹ per (version, model), winner |

## Decisions
- **Periods are calendar days in IST.** "Yesterday" runs from midnight to midnight India time, not "the
  last 24 hours". Every answer states its window.
- **Read-only, and marked so.** Every tool has `readOnlyHint`. An assistant can look but can never change
  a budget or a key. Admin token required: spend and error data is internal.
- **Transport.** It is mounted at `/mcp` on the control plane (the same domain, behind Caddy), as
  streamable HTTP. It is *stateless with plain JSON replies*: no SSE through the proxy, any worker can
  answer, and every request stands alone.
- **A small ASGI middleware instead of `app.mount`.** Starlette's `Mount("/mcp")` doesn't match `/mcp`
  itself, and the admin UI's catch-all route would take it.
- **Helpful errors.** Our own errors ("No team named X. Some teams: …", real teams first) go back word for
  word, so the assistant can correct itself. Unexpected errors stay generic.
- **The logic is plain functions** (`queries.py`), so the tests call them directly or through the real
  MCP protocol.

## Connect
- **Live (HTTP):** URL `https://3-6-66-101.sslip.io/mcp`, header `Authorization: Bearer <admin token>`.
  Example: MCP Inspector (`npx @modelcontextprotocol/inspector`), transport "Streamable HTTP".
- **Local (stdio, e.g. Claude Desktop):**
  `{"command": "uv", "args": ["run", "--directory", "<repo>/backend", "python", "-m", "tomato.mcp_server"]}`

## Tests
`tests/test_mcp_server.py` (8 tests):
- IST calendar windows;
- 401 without the token;
- initialize, then list the tools (all read-only);
- "who spent most yesterday" (today's spend is excluded);
- health, errors and team tools;
- an unknown team gives a clear tool error;
- prompts, and the latest eval.

Also checked with the official MCP client over stdio and HTTP. Suite: **339 passed, 1 xfailed**.

## Interview line
"The MCP server turns the trace store into something an assistant can question. It has eight read-only
tools, calendar periods in IST, and it is mounted on the control plane behind the admin token. Each tool
is a plain tested function; MCP is just the doorway."

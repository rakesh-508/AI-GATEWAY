"""MCP server over the platform (bonus): ask Tomato's data questions from any MCP client.

    "Which team spent the most yesterday?"  → the client's LLM calls spend_by_team(period="yesterday")
    "Is anything failing right now?"        → latency_and_errors(period="today") + recent_errors()
    "Which prompt version is live for demo?"→ prompts_overview(team_name="demo")

MCP (Model Context Protocol) is a standard way to give an LLM app (Claude Desktop, Claude Code, an IDE,
MCP Inspector …) tools. The client's model decides which tool to call; this server only answers.

Two ways to connect:
- Live, over HTTP: POST https://<domain>/mcp with "Authorization: Bearer <ADMIN_TOKEN>" (mounted on the
  control plane, see control_plane/mcp_mount.py).
- Locally, over stdio:   python -m tomato.mcp_server   (reads DATABASE_URL from .env).

Every tool is READ-ONLY (annotated readOnlyHint): an assistant can look, never change budgets or keys.
The logic lives in queries.py (plain functions, tested directly); this file only exposes them.
"""

from collections.abc import Callable
from typing import Any

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations
from sqlalchemy.ext.asyncio import async_sessionmaker

from tomato.mcp_server import queries as q
from tomato.mcp_server.queries import Period
from tomato.shared.errors import GatewayError

INSTRUCTIONS = """Tomato AI Platform: the internal LLM gateway used by Tomato's product teams.
Every LLM request is traced with team, model, tokens, cost in INR (₹), latency, cache hit and fallback.
Periods are calendar periods in India time (IST). Money is in INR.
Start with list_teams if you need exact team names. All tools are read-only."""

READ_ONLY = ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False)


def build_server(get_sessionmaker: Callable[[], async_sessionmaker]) -> MCPServer:
    """get_sessionmaker is called per tool call, so the server can be built before the DB pool exists."""
    mcp = MCPServer(name="tomato-platform", title="Tomato AI Platform", instructions=INSTRUCTIONS, version="1.0.0")

    async def run(fn, *args: Any) -> dict[str, Any]:
        try:
            async with get_sessionmaker()() as session:
                return await fn(session, *args)
        except (GatewayError, ValueError) as error:
            # Our own, expected errors ("No team named X. Some teams: …") go back to the assistant word for word,
            # so it can correct itself. Anything else stays a generic error (no internals leak).
            raise ToolError(str(error)) from error

    @mcp.tool(annotations=READ_ONLY)
    async def spend_by_team(period: Period = "yesterday", top: int = 5) -> dict[str, Any]:
        """Which teams spent the most money (₹) on LLM calls in a period, highest first, with tokens and
        request counts. Answers "which team spent the most yesterday?"."""
        return await run(q.spend_by_team, period, top)

    @mcp.tool(annotations=READ_ONLY)
    async def latency_and_errors(period: Period = "today", team_name: str | None = None) -> dict[str, Any]:
        """Platform health for a period: requests, p50/p95 latency, p95 gateway overhead, error rate,
        cache hit rate, fallback rate and spend, overall and per model. Optionally for one team."""
        return await run(q.latency_and_errors, period, team_name)

    @mcp.tool(annotations=READ_ONLY)
    async def recent_errors(limit: int = 10, team_name: str | None = None) -> dict[str, Any]:
        """The latest failed or refused requests (HTTP 4xx/5xx) with their error codes, newest first."""
        return await run(q.recent_errors, limit, team_name)

    @mcp.tool(annotations=READ_ONLY)
    async def cache_hit_rates(period: Period = "last_7_days") -> dict[str, Any]:
        """Semantic-cache hit rate per team: how many requests were answered without calling an LLM."""
        return await run(q.cache_hit_rates, period)

    @mcp.tool(annotations=READ_ONLY)
    async def list_teams() -> dict[str, Any]:
        """All teams with their routing policy, ₹/token budgets and blocked topics."""
        return await run(q.list_teams)

    @mcp.tool(annotations=READ_ONLY)
    async def team_overview(team_name: str) -> dict[str, Any]:
        """One team in detail: settings, this month's spend against its budget, active API keys."""
        return await run(q.team_overview, team_name)

    @mcp.tool(annotations=READ_ONLY)
    async def prompts_overview(team_name: str) -> dict[str, Any]:
        """A team's registry prompts: which version is live and the last promotion or rollback."""
        return await run(q.prompts_overview, team_name)

    @mcp.tool(annotations=READ_ONLY)
    async def latest_eval(team_name: str, prompt_name: str) -> dict[str, Any]:
        """The newest eval run for a prompt: accuracy, latency and ₹ per (version, model), and the winner."""
        return await run(q.latest_eval, team_name, prompt_name)

    @mcp.tool(annotations=READ_ONLY)
    async def ab_test_results(team_name: str) -> dict[str, Any]:
        """A team's A/B test (the running one, else the latest): control vs variant model on real traffic.
        Per arm: requests, p50/p95 latency, error rate, ₹ per request, 👍 rate; plus a verdict with p-values."""
        return await run(q.ab_test_results, team_name)

    @mcp.tool(annotations=READ_ONLY)
    async def shadow_results(team_name: str) -> dict[str, Any]:
        """A team's shadow test (running, else latest): a candidate model answered copies of real requests.
        How often it agreed with production, p50/p95 of both, ₹ of both, failures, the worst disagreements, a verdict."""
        return await run(q.shadow_results, team_name)

    return mcp

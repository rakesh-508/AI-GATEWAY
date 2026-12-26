"""Step 18 (bonus): the MCP server answers platform questions, read-only, admins only."""

import uuid
from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from tests.conftest import query_db
from tomato.control_plane.app import create_app as create_control_plane
from tomato.mcp_server.queries import IST, period_window

MCP_HEADERS = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}


@pytest.fixture
def admin(settings, client):  # `client` = the gateway: it makes the teams via the test hook
    with TestClient(create_control_plane(settings.model_copy(update={"admin_token": "test-admin"}))) as c:
        yield c


def rpc(c, method, params=None, token="test-admin"):
    headers = {**MCP_HEADERS, **({"Authorization": f"Bearer {token}"} if token else {})}
    return c.post("/mcp", headers=headers, json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}})


def new_team(client, name: str) -> str:
    client.post("/api/eval/team", json={})
    team_id = query_db("SELECT id FROM teams ORDER BY created_at DESC LIMIT 1")[0]["id"]
    query_db("UPDATE teams SET name = $1 WHERE id = $2", name, team_id)
    return team_id


def add_trace(team_id, team_name, cost: float, when: datetime, status: int = 200, model="groq/gpt-oss-20b"):
    query_db("""INSERT INTO traces (id, created_at, team_id, team_name, endpoint, model, status_code,
                                    total_tokens, cost_inr, latency_ms, error_code)
                VALUES ($1, $2, $3, $4, '/v1/chat/completions', $5, $6, 100, $7, 420.0, $8)""",
             uuid.uuid4(), when, team_id, team_name, model, status, cost, None if status < 400 else "provider_error")


def yesterday_noon() -> datetime:
    start, _ = period_window("yesterday")
    return start + timedelta(hours=12)


# ------------------------------------------------------------------------------------------ periods

def test_yesterday_is_the_calendar_day_in_india():
    now = datetime(2026, 12, 26, 1, 0, tzinfo=IST)  # 1 am IST on the 26th (still the 25th in UTC)
    start, end = period_window("yesterday", now)
    assert start.astimezone(IST) == datetime(2026, 12, 25, 0, 0, tzinfo=IST)
    assert end.astimezone(IST) == datetime(2026, 12, 26, 0, 0, tzinfo=IST)
    assert start.tzinfo == UTC


def test_unknown_period_is_a_clear_error():
    with pytest.raises(ValueError, match="Unknown period"):
        period_window("last_century")


# --------------------------------------------------------------------------------- over MCP (HTTP)

def test_mcp_needs_the_admin_token(admin):
    assert rpc(admin, "tools/list", token=None).status_code == 401
    assert rpc(admin, "tools/list", token="wrong").status_code == 401


def test_initialize_and_list_read_only_tools(admin):
    init = rpc(admin, "initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                     "clientInfo": {"name": "pytest", "version": "1"}})
    assert init.status_code == 200, init.text
    assert init.json()["result"]["serverInfo"]["name"] == "tomato-platform"

    tools = {t["name"]: t for t in rpc(admin, "tools/list").json()["result"]["tools"]}
    assert {"spend_by_team", "latency_and_errors", "recent_errors", "list_teams", "team_overview",
            "prompts_overview", "latest_eval", "cache_hit_rates", "ab_test_results", "shadow_results"} <= set(tools)
    assert all(t["annotations"]["readOnlyHint"] for t in tools.values())  # an assistant can look, never change


def test_which_team_spent_the_most_yesterday(admin, client):
    big, small = f"mcp-big-{uuid.uuid4().hex[:6]}", f"mcp-small-{uuid.uuid4().hex[:6]}"
    big_id, small_id = new_team(client, big), new_team(client, small)
    noon = yesterday_noon()
    add_trace(big_id, big, 40.0, noon)
    add_trace(big_id, big, 2.5, noon + timedelta(hours=1))
    add_trace(small_id, small, 1.0, noon)
    add_trace(small_id, small, 99.0, datetime.now(UTC))  # today: must NOT count for yesterday

    reply = rpc(admin, "tools/call", {"name": "spend_by_team", "arguments": {"period": "yesterday", "top": 50}})
    result = reply.json()["result"]
    assert not result.get("isError"), result
    data = result["structuredContent"]
    by_team = {t["team"]: t for t in data["teams"]}
    assert by_team[big]["spend_inr"] == 42.5 and by_team[big]["requests"] == 2
    assert by_team[small]["spend_inr"] == 1.0                      # the ₹99 from today is not in "yesterday"
    assert list(by_team).index(big) < list(by_team).index(small)  # highest first
    assert data["period"] == "yesterday" and data["currency"] == "INR"


def test_health_errors_and_team_tools(admin, client):
    name = f"mcp-health-{uuid.uuid4().hex[:6]}"
    team_id = new_team(client, name)
    now = datetime.now(UTC)
    for _ in range(3):
        add_trace(team_id, name, 0.5, now)
    add_trace(team_id, name, 0.0, now, status=502)

    def call(tool, **arguments):
        result = rpc(admin, "tools/call", {"name": tool, "arguments": arguments}).json()["result"]
        assert not result.get("isError"), result
        return result["structuredContent"]

    health = call("latency_and_errors", period="today", team_name=name)
    assert health["summary"]["requests"] == 4 and health["summary"]["error_rate"] == 0.25

    errors = call("recent_errors", team_name=name)["errors"]
    assert errors[0]["status_code"] == 502 and errors[0]["error_code"] == "provider_error"

    overview = call("team_overview", team_name=name)
    assert overview["team"] == name and overview["this_month"]["requests"] == 4 and overview["active_keys"] == 1
    assert name in {t["name"] for t in call("list_teams")["teams"]}


def test_unknown_team_is_a_tool_error_not_a_crash(admin):
    result = rpc(admin, "tools/call", {"name": "team_overview", "arguments": {"team_name": "no-such-team"}}).json()["result"]
    assert result["isError"] is True
    assert "No team named" in result["content"][0]["text"]


def test_prompts_and_latest_eval(admin, client):
    name = f"mcp-prompts-{uuid.uuid4().hex[:6]}"
    team_id = new_team(client, name)
    headers = {"Authorization": "Bearer test-admin"}
    prompt = admin.post("/api/prompts", headers=headers, json={"team_id": str(team_id), "name": "greet"}).json()
    admin.post(f"/api/prompts/{prompt['id']}/versions", headers=headers,
               json={"messages": [{"role": "user", "content": "Hi {{name}}"}]})
    admin.post(f"/api/prompts/{prompt['id']}/promote", headers=headers, json={"version": 1, "reason": "first"})

    result = rpc(admin, "tools/call", {"name": "prompts_overview", "arguments": {"team_name": name}}).json()["result"]
    prompts = result["structuredContent"]["prompts"]
    assert prompts == [{"name": "greet", "live_version": 1, "versions": 1,
                        "last_change": {**prompts[0]["last_change"], "from": None, "to": 1, "reason": "first"}}]

    latest = rpc(admin, "tools/call", {"name": "latest_eval", "arguments": {"team_name": name, "prompt_name": "greet"}})
    assert latest.json()["result"]["structuredContent"]["latest_run"] is None  # no eval yet: says so plainly


def test_ab_test_results(admin, client):
    name = f"mcp-ab-{uuid.uuid4().hex[:6]}"
    team_id = new_team(client, name)

    def call(**arguments):
        result = rpc(admin, "tools/call", {"name": "ab_test_results", "arguments": arguments}).json()["result"]
        assert not result.get("isError"), result
        return result["structuredContent"]

    assert call(team_name=name)["ab_test"] is None
    admin.post("/api/ab-tests", headers={"Authorization": "Bearer test-admin"},
               json={"team_id": str(team_id), "name": "cheaper", "control_model": "groq/gpt-oss-20b",
                     "variant_model": "gemini/flash-lite", "variant_percent": 30})
    test = call(team_name=name)["ab_test"]
    assert test["name"] == "cheaper" and test["status"] == "running" and test["variant_percent"] == 30
    assert test["verdict"]["decision"] == "collecting_data"


def test_shadow_results(admin, client):
    name = f"mcp-shadow-{uuid.uuid4().hex[:6]}"
    team_id = new_team(client, name)

    def call(**arguments):
        result = rpc(admin, "tools/call", {"name": "shadow_results", "arguments": arguments}).json()["result"]
        assert not result.get("isError"), result
        return result["structuredContent"]

    assert call(team_name=name)["shadow_test"] is None
    test_id = admin.post("/api/shadow-tests", headers={"Authorization": "Bearer test-admin"},
                         json={"team_id": str(team_id), "name": "try-it", "candidate_model": "gemini/flash-lite",
                               "sample_percent": 25}).json()["id"]
    query_db("""INSERT INTO shadow_results (id, shadow_test_id, team_id, request_id, primary_model, candidate_model,
                    status, exact_match, similarity, text_similarity, primary_preview, candidate_preview)
                VALUES ($1, $2, $3, $4, 'groq/gpt-oss-20b', 'gemini/flash-lite', 'ok', false, 0.3, 0.1, 'yes', 'no')""",
             uuid.uuid4(), uuid.UUID(test_id), team_id, uuid.uuid4())
    test = call(team_name=name)["shadow_test"]
    assert test["name"] == "try-it" and test["sample_percent"] == 25 and test["summary"]["answered"] == 1
    assert test["disagreements"][0]["candidate_preview"] == "no"  # nested rows are JSON-clean (dates, ids)
    assert test["verdict"]["decision"] == "collecting_data"

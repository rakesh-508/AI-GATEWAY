"""Step 14: control-plane admin API — teams, keys, budgets, policies, dashboard, traces.

Every test that changes config then calls the REAL gateway (in-process) to prove the change
takes effect on the very next request.
"""

import re
import uuid
from datetime import datetime

import pytest
from fastapi.testclient import TestClient

from tests.test_traces import run_worker, stream_traces
from tomato.control_plane.app import create_app as create_control_plane
from tomato.gateway.routing.latency import LatencyTracker
from tomato.gateway.routing.policies import POLICY_NAMES, build_policies


@pytest.fixture
def admin(settings, client):  # `client` = the gateway; both share the test DB and Redis
    with TestClient(create_control_plane(settings.model_copy(update={"admin_token": "test-admin"}))) as c:
        c.headers["Authorization"] = "Bearer test-admin"
        yield c


@pytest.fixture
def team(admin):
    created = admin.post("/api/teams", json={"name": f"food-{uuid.uuid4().hex[:8]}", "rpm_limit": 100})
    assert created.status_code == 201, created.text
    return created.json()


def chat(client, key, content="Hello there", **extra):
    return client.post("/v1/chat/completions", headers={"Authorization": f"Bearer {key}", **extra.pop("headers", {})},
                       json={"model": "groq/gpt-oss-20b", "messages": [{"role": "user", "content": content}], **extra})


# ---------------------------------------------------------------- auth + meta
@pytest.mark.parametrize("path", ["/api/teams", "/api/meta", "/api/dashboard", "/api/traces"])
def test_every_admin_endpoint_needs_the_admin_token(admin, api_key, path):
    assert admin.get(path, headers={"Authorization": f"Bearer {api_key}"}).status_code == 401


REVIEWER = {"Authorization": "Bearer look-only"}


@pytest.fixture
def reviewer(settings, client):
    with TestClient(create_control_plane(settings.model_copy(update={"admin_token": "test-admin", "reviewer_token": "look-only"}))) as c:
        c.headers.update(REVIEWER)
        yield c


@pytest.mark.parametrize("path", ["/api/meta", "/api/teams", "/api/dashboard", "/api/traces", "/api/prompts",
                                  "/api/evals/runs", "/api/ab-tests", "/api/shadow-tests"])
def test_the_reviewer_can_look_at_everything(reviewer, path):
    assert reviewer.get(path).status_code == 200


def test_the_reviewer_cannot_change_anything(reviewer):
    """Walks EVERY route of the control plane, so a write route added later is covered too."""
    allowed, refused = set(), 0
    for path, operations in reviewer.app.openapi()["paths"].items():
        for method in operations.keys() - {"get"}:
            url = re.sub(r"{\w+}", str(uuid.uuid4()), path)
            if url in ("/api/agent/chat", "/api/agent/reset"):
                allowed.add(url)
                continue
            response = reviewer.request(method, url, json={})
            assert (response.status_code, response.json()["error"]["code"]) == (403, "reviewer_read_only"), (method, path)
            refused += 1
    assert allowed == {"/api/agent/chat", "/api/agent/reset"} and refused >= 14


def test_the_reviewer_can_use_the_demo_agent(reviewer):
    # The agent service isn't running in tests: 503 means the request got past the login.
    assert reviewer.post("/api/agent/reset", json={}).status_code == 503


def test_roles(reviewer, admin):
    assert reviewer.get("/api/meta").json()["role"] == "reviewer"
    assert reviewer.get("/api/meta", headers={"Authorization": "Bearer test-admin"}).json()["role"] == "admin"
    assert reviewer.post("/mcp", headers={"Accept": "application/json, text/event-stream"}, json={
        "jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}}).status_code == 200


@pytest.mark.parametrize("header", ["Bearer look-only", "Bearer ", "Bearer", "Bearer caf\u00e9".encode()])
def test_without_a_reviewer_token_that_login_is_off(admin, header):
    assert admin.get("/api/meta", headers={"Authorization": header}).status_code == 401


def test_meta_offers_exactly_the_gateways_policies(admin):
    body = admin.get("/api/meta").json()
    assert body["routing_policies"] == list(POLICY_NAMES)
    assert set(POLICY_NAMES) == set(build_policies(LatencyTracker()))  # can't drift from the gateway
    assert {m["name"] for m in body["models"]} >= {"groq/gpt-oss-20b", "gemini/flash-lite"}


# ---------------------------------------------------------------- teams
def test_a_new_team_gets_a_working_key_shown_once(admin, client, team):
    plain = team["key"]["api_key"]
    assert plain.startswith("tmt_") and team["key"]["rpm_limit"] == 100
    assert chat(client, plain).status_code == 200

    detail = admin.get(f"/api/teams/{team['id']}").json()
    assert plain not in str(detail)                       # never shown again
    assert detail["keys"][0]["prefix"] == team["key"]["prefix"]
    listed = next(t for t in admin.get("/api/teams").json()["data"] if t["id"] == team["id"])
    assert listed["active_keys"] == 1 and listed["routing_policy"] == "cheapest"


def test_duplicate_team_name_is_409(admin, team):
    assert admin.post("/api/teams", json={"name": team["name"]}).status_code == 409


def test_unknown_team_is_404_and_bad_id_is_422(admin):
    assert admin.get("/api/teams/00000000-0000-0000-0000-000000000000").status_code == 404
    assert admin.get("/api/teams/not-a-uuid").status_code == 422


def test_blocked_topics_apply_on_the_next_request(admin, client, team):
    key = team["key"]["api_key"]
    assert chat(client, key, "Who won the cricket match?").status_code == 200

    updated = admin.patch(f"/api/teams/{team['id']}", json={"blocked_topics": [" Cricket ", "cricket", ""]}).json()

    assert updated["blocked_topics"] == ["cricket"]           # cleaned: trimmed, lowercased, de-duplicated
    response = chat(client, key, "Who won the cricket match?")
    assert response.status_code == 400 and response.json()["error"]["code"] == "blocked_topic"


def test_budget_applies_on_the_next_request_and_usage_is_shown(admin, client, team):
    key = team["key"]["api_key"]
    assert chat(client, key).status_code == 200
    usage = admin.get(f"/api/teams/{team['id']}").json()["usage"]
    assert usage["spent_inr"] > 0 and usage["budget_inr"] is None

    admin.patch(f"/api/teams/{team['id']}", json={"budget_inr": 0.0001})  # below the ~₹0.0003 already spent

    assert chat(client, key).json()["error"]["code"] == "budget_exceeded"
    assert admin.get(f"/api/teams/{team['id']}").json()["usage"]["budget_used"] > 1   # over 100%

    admin.patch(f"/api/teams/{team['id']}", json={"budget_inr": None})   # null = no limit again
    assert chat(client, key).status_code == 200


def test_routing_policy_must_be_a_real_one(admin, client, team, fake_providers):
    bad = admin.patch(f"/api/teams/{team['id']}", json={"routing_policy": "cheepest"})
    assert bad.status_code == 400 and bad.json()["error"]["code"] == "unknown_policy"

    admin.patch(f"/api/teams/{team['id']}", json={"routing_policy": "best_quality"})
    response = chat(client, team["key"]["api_key"], model="auto")
    assert response.headers["X-Tomato-Model"] == "gemini/flash"           # the highest-quality model


def test_only_known_fields_and_sane_values(admin, team):
    assert admin.patch(f"/api/teams/{team['id']}", json={"cache_threshold": 0.1}).status_code == 422
    assert admin.patch(f"/api/teams/{team['id']}", json={"budget_inr": -5}).status_code == 422
    assert admin.patch(f"/api/teams/{team['id']}", json={"name": "renamed"}).json()["name"] == team["name"]


# ---------------------------------------------------------------- keys
def test_revoke_and_re_enable_a_key(admin, client, team):
    second = admin.post(f"/api/teams/{team['id']}/keys", json={"name": "refund-bot", "rpm_limit": 10}).json()
    assert chat(client, second["api_key"]).status_code == 200

    admin.patch(f"/api/keys/{second['id']}", json={"is_active": False})
    assert chat(client, second["api_key"]).status_code == 401
    assert chat(client, team["key"]["api_key"]).status_code == 200      # the team's other key still works

    admin.patch(f"/api/keys/{second['id']}", json={"is_active": True})
    assert chat(client, second["api_key"]).status_code == 200


def test_rpm_limit_applies_on_the_next_request(admin, client, team):
    admin.patch(f"/api/keys/{team['key']['id']}", json={"rpm_limit": 1})
    key = team["key"]["api_key"]

    assert chat(client, key).status_code == 200
    assert chat(client, key).status_code == 429


def test_unknown_key_is_404(admin):
    assert admin.patch("/api/keys/00000000-0000-0000-0000-000000000000", json={"is_active": False}).status_code == 404


# ---------------------------------------------------------------- dashboard + traces
def test_dashboard_has_everything_the_page_needs(admin, client, team, test_database_url):
    key = team["key"]["api_key"]
    for i in range(3):
        chat(client, key, f"question {i}")
    chat(client, key, "fail", model="auto", headers={"X-Tomato-Chaos": "fail-provider=groq,gemini"})
    stream_traces(4)
    run_worker(test_database_url)

    body = admin.get("/api/dashboard", params={"minutes": 10, "team_id": team["id"]}).json()

    assert body["summary"]["requests"] == 4 and body["summary"]["error_rate"] == 0.25
    assert sum(b["requests"] for b in body["timeseries"]) == 4 and body["bucket_seconds"] == 60
    assert any(t["team_id"] == team["id"] and t["requests"] == 4 for t in body["spend_by_team"])
    assert body["by_model"][0]["model"] == "groq/gpt-oss-20b" and body["by_model"][0]["requests"] == 3


@pytest.mark.parametrize("minutes", [15, 60, 360, 1440, 10080])  # every time window the page offers
def test_chart_buckets_start_where_the_page_looks_for_them(admin, client, team, test_database_url, minutes):
    """The page fills empty buckets by stepping from the Unix epoch, so a bucket that starts anywhere
    else is never found and its chart is blank (this happened to the 7-day window)."""
    chat(client, team["key"]["api_key"])
    stream_traces(1)
    run_worker(test_database_url)

    body = admin.get("/api/dashboard", params={"minutes": minutes, "team_id": team["id"]}).json()

    assert [b["requests"] for b in body["timeseries"]] == [1]
    start = datetime.fromisoformat(body["timeseries"][0]["bucket"]).timestamp()
    assert start % body["bucket_seconds"] == 0


def test_traces_list_filter_and_detail(admin, client, team, test_database_url):
    key = team["key"]["api_key"]
    ok = chat(client, key, "first", headers={"X-Tomato-Session": "chat-7"})
    chat(client, key, "second")
    stream_traces(2)
    run_worker(test_database_url)

    by_session = admin.get("/api/traces", params={"session_id": "chat-7"}).json()["data"]
    assert [t["id"] for t in by_session] == [ok.headers["X-Request-Id"]]
    assert len(admin.get("/api/traces", params={"team_id": team["id"]}).json()["data"]) == 2

    detail = admin.get(f"/api/traces/{ok.headers['X-Request-Id']}").json()
    assert detail["session_id"] == "chat-7" and detail["status_code"] == 200 and "attempts" in detail
    assert admin.get("/api/traces/00000000-0000-0000-0000-000000000000").status_code == 404

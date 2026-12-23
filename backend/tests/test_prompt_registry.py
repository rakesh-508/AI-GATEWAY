"""Step 11: prompt registry — versions, promotion without a deploy, and using prompts through the gateway."""

import json

import pytest
from fastapi.testclient import TestClient

from tests.conftest import query_db
from tomato.control_plane.app import create_app as create_control_plane
from tomato.prompts.templates import TemplateError, render, validate_messages, variables_in
from tomato.shared.security import hash_api_key

V1 = [{"role": "system", "content": "You are Tomato support. Refund limit: ₹{{limit}}."},
      {"role": "user", "content": "Order {{order_id}}: {{complaint}}"}]
V2 = [{"role": "system", "content": "You are Tomato support v2. Be brief. Limit ₹{{limit}}."},
      {"role": "user", "content": "Order {{order_id}}: {{complaint}}"}]
VARS = {"limit": 500, "order_id": "1042", "complaint": "food arrived cold"}


# ---------------------------------------------------------------- templates
def test_variables_are_found_in_order_once():
    assert variables_in(V1) == ["limit", "order_id", "complaint"]


def test_render_fills_variables():
    assert render(V1, VARS) == [
        {"role": "system", "content": "You are Tomato support. Refund limit: ₹500."},
        {"role": "user", "content": "Order 1042: food arrived cold"}]


def test_render_reports_every_missing_variable():
    with pytest.raises(TemplateError, match="Missing prompt variables: order_id, complaint"):
        render(V1, {"limit": 1})


def test_values_are_inserted_once_never_rendered_again():
    out = render([{"role": "user", "content": "Say {{x}}"}], {"x": "{{secret}}"})
    assert out[0]["content"] == "Say {{secret}}"


def test_non_text_values_become_json():
    out = render([{"role": "user", "content": "Items: {{items}}"}], {"items": ["dosa", "idli"]})
    assert out[0]["content"] == 'Items: ["dosa", "idli"]'


@pytest.mark.parametrize("bad", [[], "hi", [{"role": "robot", "content": "x"}], [{"role": "user", "content": ""}]])
def test_bad_messages_are_rejected(bad):
    with pytest.raises(TemplateError):
        validate_messages(bad)


# ---------------------------------------------------------------- fixtures
@pytest.fixture
def admin(settings, client):  # `client` = the gateway; both share the test DB and Redis
    cp_settings = settings.model_copy(update={"admin_token": "test-admin"})
    with TestClient(create_control_plane(cp_settings)) as c:
        c.headers["Authorization"] = "Bearer test-admin"
        yield c


def team_of(key: str) -> str:
    return str(query_db("SELECT team_id FROM api_keys WHERE key_hash = $1", hash_api_key(key))[0]["team_id"])


@pytest.fixture
def prompt(admin, api_key):
    """A prompt with v1 and v2, v1 live, for the team that owns `api_key`."""
    created = admin.post("/api/prompts", json={"team_id": team_of(api_key), "name": "refund-decision"}).json()
    admin.post(f"/api/prompts/{created['id']}/versions", json={"messages": V1, "params": {"temperature": 0}, "notes": "v1"})
    admin.post(f"/api/prompts/{created['id']}/versions", json={"messages": V2, "notes": "v2: shorter"})
    admin.post(f"/api/prompts/{created['id']}/promote", json={"version": 1, "reason": "first release"})
    return created["id"]


def chat(client, key, prompt_ref, messages=None, **extra):
    body = {"model": "groq/gpt-oss-20b", "prompt": prompt_ref, **extra}
    if messages is not None:
        body["messages"] = messages
    return client.post("/v1/chat/completions", headers={"Authorization": f"Bearer {key}"}, json=body)


# ---------------------------------------------------------------- control plane: auth
def test_admin_api_needs_the_admin_token(admin, api_key):
    assert admin.get("/api/prompts", headers={"Authorization": "Bearer wrong"}).status_code == 401
    assert admin.get("/api/prompts", headers={"Authorization": f"Bearer {api_key}"}).status_code == 401  # team keys can't
    assert admin.get("/api/prompts", headers={"Authorization": ""}).status_code == 401


def test_admin_api_is_locked_without_a_token(settings, client):
    with TestClient(create_control_plane(settings)) as c:  # admin_token = ""
        response = c.get("/api/prompts", headers={"Authorization": "Bearer anything"})
    assert response.status_code == 503 and response.json()["error"]["code"] == "admin_disabled"


# ---------------------------------------------------------------- control plane: prompts and versions
def test_versions_are_numbered_and_immutable(admin, prompt):
    data = admin.get(f"/api/prompts/{prompt}").json()

    assert [v["version"] for v in data["versions"]] == [1, 2]
    assert data["versions"][0]["variables"] == ["limit", "order_id", "complaint"]
    assert data["versions"][0]["params"] == {"temperature": 0}
    assert data["live_version"] == 1


def test_duplicate_name_in_a_team_is_409(admin, api_key, prompt):
    response = admin.post("/api/prompts", json={"team_id": team_of(api_key), "name": "refund-decision"})
    assert response.status_code == 409


def test_unknown_team_is_404(admin):
    response = admin.post("/api/prompts", json={"team_id": "00000000-0000-0000-0000-000000000000", "name": "x"})
    assert response.status_code == 404


@pytest.mark.parametrize("body, code", [
    ({"messages": [{"role": "robot", "content": "x"}]}, 400),
    ({"messages": V1, "params": {"model": "gpt-9"}}, 400),   # only answer settings, not the model
])
def test_bad_versions_are_rejected(admin, prompt, body, code):
    assert admin.post(f"/api/prompts/{prompt}/versions", json=body).status_code == code


def test_promote_and_history(admin, prompt):
    admin.post(f"/api/prompts/{prompt}/promote", json={"version": 2, "reason": "v2 won the eval"})

    assert admin.get(f"/api/prompts/{prompt}").json()["live_version"] == 2
    history = admin.get(f"/api/prompts/{prompt}/history").json()["data"]
    assert [(h["from_version"], h["to_version"], h["reason"]) for h in history] == [
        (1, 2, "v2 won the eval"), (None, 1, "first release")]


def test_promoting_a_missing_version_is_404(admin, prompt):
    assert admin.post(f"/api/prompts/{prompt}/promote", json={"version": 9}).status_code == 404


def test_render_preview(admin, prompt):
    response = admin.post(f"/api/prompts/{prompt}/render", json={"version": 2, "variables": VARS}).json()
    assert response["messages"][0]["content"] == "You are Tomato support v2. Be brief. Limit ₹500."


# ---------------------------------------------------------------- gateway: using prompts
def test_gateway_uses_the_live_version(client, api_key, prompt, fake_providers):
    response = chat(client, api_key, {"id": "refund-decision", "variables": VARS})

    assert response.status_code == 200
    assert response.headers["X-Tomato-Prompt"] == "refund-decision@v1"
    sent = fake_providers["groq"].calls[0][0]
    assert sent["messages"] == render(V1, VARS)
    assert sent["temperature"] == 0          # the version's default setting
    assert "prompt" not in sent              # our field never reaches the provider


def test_promotion_takes_effect_on_the_next_request_without_a_restart(client, admin, api_key, prompt, fake_providers):
    chat(client, api_key, {"id": "refund-decision", "variables": VARS})
    admin.post(f"/api/prompts/{prompt}/promote", json={"version": 2})

    response = chat(client, api_key, {"id": "refund-decision", "variables": VARS})

    assert response.headers["X-Tomato-Prompt"] == "refund-decision@v2"
    assert fake_providers["groq"].calls[1][0]["messages"][0]["content"].startswith("You are Tomato support v2")


def test_rollback_is_promoting_an_older_version(client, admin, api_key, prompt):
    admin.post(f"/api/prompts/{prompt}/promote", json={"version": 2})
    admin.post(f"/api/prompts/{prompt}/promote", json={"version": 1, "reason": "v2 confused users"})

    assert chat(client, api_key, {"id": "refund-decision", "variables": VARS}).headers["X-Tomato-Prompt"] == "refund-decision@v1"


def test_an_app_can_pin_a_version(client, api_key, prompt):
    response = chat(client, api_key, {"id": "refund-decision", "version": "2", "variables": VARS})
    assert response.headers["X-Tomato-Prompt"] == "refund-decision@v2"


def test_request_messages_are_appended_and_request_settings_win(client, api_key, prompt, fake_providers):
    follow_up = [{"role": "user", "content": "Also, it was late."}]

    chat(client, api_key, {"id": "refund-decision", "variables": VARS}, messages=follow_up, temperature=0.7)

    sent = fake_providers["groq"].calls[0][0]
    assert sent["messages"] == render(V1, VARS) + follow_up
    assert sent["temperature"] == 0.7


def test_works_when_the_redis_pointer_is_missing(client, api_key, prompt):
    client.portal.call(client.app.state.redis.flushdb)  # e.g. Redis restarted and lost the pointer

    response = chat(client, api_key, {"id": "refund-decision", "variables": VARS})

    assert response.headers["X-Tomato-Prompt"] == "refund-decision@v1"  # read from the DB instead


@pytest.mark.parametrize("ref, status, code", [
    ({"id": "refund-decision", "variables": {"limit": 1}}, 400, "prompt_variables_missing"),
    ({"id": "no-such-prompt", "variables": {}}, 404, "prompt_not_found"),
    ({"id": "refund-decision", "version": "9", "variables": VARS}, 404, "version_not_found"),
    ({"id": "refund-decision", "version": "two", "variables": VARS}, 400, "invalid_prompt"),
    ({"variables": VARS}, 400, "invalid_prompt"),
])
def test_prompt_errors_are_clear(client, api_key, prompt, ref, status, code):
    response = chat(client, api_key, ref)
    assert response.status_code == status and response.json()["error"]["code"] == code


def test_another_team_cannot_use_your_prompt(client, prompt):
    other = client.post("/api/eval/team", json={}).json()["api_key"]
    assert chat(client, other, {"id": "refund-decision", "variables": VARS}).status_code == 404


def test_a_prompt_with_nothing_live_is_404(admin, client, api_key):
    created = admin.post("/api/prompts", json={"team_id": team_of(api_key), "name": "draft"}).json()
    admin.post(f"/api/prompts/{created['id']}/versions", json={"messages": V1})

    response = chat(client, api_key, {"id": "draft", "variables": VARS})

    assert response.status_code == 404 and response.json()["error"]["code"] == "prompt_not_live"


def test_pii_in_variables_is_redacted_before_the_provider(client, api_key, prompt, fake_providers):
    chat(client, api_key, {"id": "refund-decision", "variables": {**VARS, "complaint": "call me on 9876543210"}})
    assert "9876543210" not in json.dumps(fake_providers["groq"].calls[0][0])


def test_neither_messages_nor_prompt_is_422(client, api_key):
    response = client.post("/v1/chat/completions", headers={"Authorization": f"Bearer {api_key}"},
                           json={"model": "auto", "messages": []})
    assert response.status_code == 422


def test_trace_records_the_prompt_version(client, api_key, prompt):
    from tests.test_traces import stream_traces
    response = chat(client, api_key, {"id": "refund-decision", "variables": VARS})

    [trace] = [t for t in stream_traces(1) if t["id"] == response.headers["X-Request-Id"]]
    assert (trace["prompt_name"], trace["prompt_version"]) == ("refund-decision", 1)

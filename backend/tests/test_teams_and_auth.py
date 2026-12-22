from fastapi.testclient import TestClient

from tests.conftest import query_db
from tomato.gateway.app import create_app
from tomato.shared.config import Settings
from tomato.shared.db import to_async_url
from tomato.shared.security import hash_api_key

# --- POST /api/eval/team (test hook) ---


def test_eval_team_returns_only_an_api_key(client):
    response = client.post("/api/eval/team", json={})

    assert response.status_code == 200
    assert list(response.json()) == ["api_key"]
    assert response.json()["api_key"].startswith("tmt_")


def test_eval_team_works_with_no_body(client):
    response = client.post("/api/eval/team")

    assert response.status_code == 200


def test_eval_team_saves_rpm_budget_and_blocked_topics(client):
    key = client.post(
        "/api/eval/team",
        json={"rpm": 5, "budget_inr": 12.5, "blocked_topics": ["politics", "crypto"]},
    ).json()["api_key"]

    rows = query_db(
        """SELECT k.rpm_limit, t.budget_inr, t.blocked_topics
           FROM api_keys k JOIN teams t ON t.id = k.team_id WHERE k.key_hash = $1""",
        hash_api_key(key),
    )
    assert len(rows) == 1
    assert rows[0]["rpm_limit"] == 5
    assert float(rows[0]["budget_inr"]) == 12.5
    assert rows[0]["blocked_topics"] == '["politics", "crypto"]'


def test_plain_key_is_never_stored(client):
    key = client.post("/api/eval/team", json={}).json()["api_key"]

    rows = query_db("SELECT key_hash, key_prefix FROM api_keys WHERE key_hash = $1", hash_api_key(key))
    assert rows[0]["key_hash"] != key
    assert rows[0]["key_prefix"] == key[:10]  # only a short, harmless prefix is kept


def test_eval_team_rejects_invalid_values(client):
    assert client.post("/api/eval/team", json={"rpm": 0}).status_code == 422
    assert client.post("/api/eval/team", json={"budget_inr": -1}).status_code == 422


def test_eval_hooks_are_off_unless_enabled(test_database_url):
    settings = Settings(_env_file=None, database_url=test_database_url, enable_eval_hooks=False)
    with TestClient(create_app(settings)) as client:
        assert client.post("/api/eval/team", json={}).status_code == 404


# --- Authentication (Authorization: Bearer <key>) ---


def test_valid_key_is_accepted(client):
    key = client.post("/api/eval/team", json={}).json()["api_key"]

    response = client.get("/v1/models", headers={"Authorization": f"Bearer {key}"})

    assert response.status_code == 200
    assert response.json() == {"object": "list", "data": []}


def test_missing_key_gives_openai_style_401(client):
    response = client.get("/v1/models")

    assert response.status_code == 401
    assert response.json()["error"]["type"] == "authentication_error"
    assert response.json()["error"]["code"] == "missing_api_key"


def test_unknown_key_is_rejected(client):
    response = client.get("/v1/models", headers={"Authorization": "Bearer tmt_not-a-real-key"})

    assert response.status_code == 401
    assert response.json()["error"]["code"] == "invalid_api_key"


def test_malformed_header_is_rejected(client):
    response = client.get("/v1/models", headers={"Authorization": "Basic abc"})

    assert response.status_code == 401
    assert response.json()["error"]["code"] == "invalid_auth_header"


def test_deactivated_key_is_rejected(client):
    key = client.post("/api/eval/team", json={}).json()["api_key"]
    query_db("UPDATE api_keys SET is_active = false WHERE key_hash = $1", hash_api_key(key))

    response = client.get("/v1/models", headers={"Authorization": f"Bearer {key}"})

    assert response.status_code == 401


# --- Small helpers ---


def test_database_url_is_converted_for_asyncpg():
    assert to_async_url("postgres://u:p@h/db") == "postgresql+asyncpg://u:p@h/db"
    assert to_async_url("postgresql://u:p@h/db") == "postgresql+asyncpg://u:p@h/db"

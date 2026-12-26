"""Step 20 (G3): shadow traffic to a candidate model, and the comparison report."""

import uuid

import pytest
from fastapi.testclient import TestClient

from tests.conftest import query_db
from tests.fakes import FakeEmbedder
from tomato.control_plane.app import create_app as create_control_plane
from tomato.gateway.providers.base import ProviderError
from tomato.gateway.shadow import ShadowRunner, cosine, exact_match, text_similarity
from tomato.traces.shadow_report import MIN_ANSWERED, verdict

ADMIN = {"Authorization": "Bearer test-admin"}
PRIMARY, CANDIDATE = "groq/gpt-oss-20b", "gemini/flash-lite"  # "auto" → cheapest → groq/gpt-oss-20b in tests


@pytest.fixture
def admin(settings, client):
    with TestClient(create_control_plane(settings.model_copy(update={"admin_token": "test-admin"}))) as c:
        yield c


def team_of(key: str) -> str:
    from tomato.shared.security import hash_api_key
    return str(query_db("SELECT team_id FROM api_keys WHERE key_hash = $1", hash_api_key(key))[0]["team_id"])


def start(admin, team_id, **overrides):
    body = {"team_id": team_id, "name": "try-flash-lite", "candidate_model": CANDIDATE, "sample_percent": 100, **overrides}
    return admin.post("/api/shadow-tests", headers=ADMIN, json=body)


def chat(client, key, content="hi", model="auto", headers=None, **extra):
    return client.post("/v1/chat/completions", headers={"Authorization": f"Bearer {key}", **(headers or {})},
                       json={"model": model, "messages": [{"role": "user", "content": content}], **extra})


def results(client, team_id):
    client.portal.call(client.app.state.shadow.drain)  # wait for the background copies
    return query_db("SELECT * FROM shadow_results WHERE team_id = $1 ORDER BY created_at", uuid.UUID(team_id))


# ------------------------------------------------------------------------------------------ comparing

def test_comparing_answers():
    assert exact_match("  APPROVE\n", "approve")
    assert not exact_match("APPROVE", "REJECT")
    assert text_similarity("the order was refunded today", "the order was refunded today") == 1.0
    assert 0.5 < text_similarity("the order was refunded today", "your order was refunded yesterday") < 0.9
    assert text_similarity("yes", "the weather is lovely in Pune") == 0.0
    assert cosine([1.0, 0.0], [1.0, 0.0]) == 1.0 and cosine([1.0, 0.0], [0.0, 1.0]) == 0.0


async def test_meaning_uses_the_embedder_and_survives_its_failure():
    embedder = FakeEmbedder({"Refund approved.": 0, "Your refund is approved.": 11.5})
    runner = ShadowRunner(None, None, None, None, embedder)
    assert await runner._meaning("Refund approved.", "Your refund is approved.") == pytest.approx(0.98, abs=0.001)
    embedder.fail = True
    assert await runner._meaning("Refund approved.", "Your refund is approved.") is None  # wording only, no crash
    assert await ShadowRunner(None, None, None, None, None)._meaning("a", "b") is None


def summary(answered=50, copies=None, errors=0, agreement=0.95, cost=-60.0, p50=20.0):
    return {"answered": answered, "copies": copies or answered + errors, "errors": errors,
            "agreement_rate": agreement, "cost_change_pct": cost, "p50_change_pct": p50}


def test_verdicts():
    assert verdict(summary(answered=MIN_ANSWERED - 1))["decision"] == "collecting_data"
    good = verdict(summary())
    assert good["decision"] == "looks_good" and "60% cheaper, 20% slower" in good["summary"]
    assert verdict(summary(errors=10))["decision"] == "not_ready"            # fails 17% of copies
    assert verdict(summary(agreement=0.60))["decision"] == "not_ready"       # says something else too often
    assert verdict(summary(agreement=0.82))["decision"] == "needs_review"


# ----------------------------------------------------------------------------------- through the gateway

def test_a_copy_goes_to_the_candidate_and_the_user_only_sees_production(admin, client, api_key, fake_providers):
    team = team_of(api_key)
    assert start(admin, team).status_code == 201

    response = chat(client, api_key, content="My email is asha@example.com, where is order 1042?")
    assert response.status_code == 200
    assert response.json()["model"] == PRIMARY
    assert response.json()["choices"][0]["message"]["content"] == "hello from fake groq"  # production's answer
    assert response.headers["X-Tomato-Shadow"] == f"try-flash-lite:{CANDIDATE}"

    [row] = results(client, team)
    assert (row["primary_model"], row["candidate_model"], row["status"]) == (PRIMARY, CANDIDATE, "ok")
    assert str(row["request_id"]) == response.headers["X-Request-Id"]
    assert row["primary_preview"] == "hello from fake groq" and row["candidate_preview"] == "hello from fake gemini"
    assert row["exact_match"] is False and 0 < row["text_similarity"] < 1
    assert float(row["candidate_cost_inr"]) > 0

    shadow_payload, _ = fake_providers["gemini"].calls[-1]
    assert "asha@example.com" not in str(shadow_payload) and "[EMAIL_1]" in str(shadow_payload)  # redacted copy

    usage = admin.get(f"/api/teams/{team}", headers=ADMIN).json()["usage"]
    assert usage["spent_inr"] == pytest.approx(float(response.headers["X-Tomato-Cost-Inr"]))  # only production is billed


def test_what_is_not_copied(admin, client, api_key, fake_providers):
    team = team_of(api_key)
    start(admin, team)
    assert "X-Tomato-Shadow" not in chat(client, api_key, model=CANDIDATE).headers   # the candidate answered itself
    assert "X-Tomato-Shadow" not in chat(client, api_key, headers={"X-Tomato-Fallback": "off"}).headers  # eval traffic
    tools = [{"type": "function", "function": {"name": "f", "parameters": {"type": "object", "properties": {}}}}]
    assert "X-Tomato-Shadow" not in chat(client, api_key, tools=tools).headers
    with client.stream("POST", "/v1/chat/completions", headers={"Authorization": f"Bearer {api_key}"},
                       json={"model": "auto", "stream": True, "messages": [{"role": "user", "content": "hi"}]}) as s:
        assert s.status_code == 200 and "X-Tomato-Shadow" not in s.headers
        list(s.iter_lines())
    assert results(client, team) == []


def test_a_failing_candidate_never_hurts_production(admin, client, api_key, fake_providers):
    team = team_of(api_key)
    start(admin, team)
    fake_providers["gemini"].fail_with = ProviderError("gemini", "down", status_code=503, retryable=True, kind="server_error")
    before = len(fake_providers["gemini"].calls)
    for _ in range(3):
        assert chat(client, api_key).status_code == 200
    rows = results(client, team)
    assert [r["status"] for r in rows] == ["error"] * 3 and rows[0]["error_code"] == "server_error"
    assert len(fake_providers["gemini"].calls) - before == 3                       # one try each: no retries
    assert client.app.state.breakers.get("gemini").snapshot()["failures_in_a_row"] == 0  # breaker untouched


def test_open_breaker_or_busy_runner_skips_the_copy(admin, client, api_key):
    team = team_of(api_key)
    start(admin, team)
    breaker = client.app.state.breakers.get("gemini")
    for _ in range(10):
        breaker.record_failure()  # real traffic opened it
    assert "X-Tomato-Shadow" not in chat(client, api_key).headers
    breaker.record_success()

    shadow = client.app.state.shadow
    shadow._max_in_flight = 0  # pretend copies are already running
    assert "X-Tomato-Shadow" not in chat(client, api_key).headers
    assert shadow.stats["dropped_busy"] == 1 and shadow.stats["skipped_breaker"] == 1


def test_admin_api_and_stop(admin, client, api_key):
    team = team_of(api_key)
    assert start(admin, team, candidate_model="nope/x").status_code == 400
    assert start(admin, team, sample_percent=0).status_code == 422
    test_id = start(admin, team).json()["id"]
    second = start(admin, team, name="other")
    assert second.status_code == 409 and second.json()["error"]["code"] == "shadow_test_running"
    assert "X-Tomato-Shadow" in chat(client, api_key).headers
    assert admin.post(f"/api/shadow-tests/{test_id}/stop", headers=ADMIN).json()["status"] == "stopped"
    assert "X-Tomato-Shadow" not in chat(client, api_key).headers  # next request: no copies
    assert admin.get("/api/shadow-tests", headers={"Authorization": "Bearer wrong"}).status_code == 401


def test_comparison_report(admin, client, api_key):
    team = team_of(api_key)
    test_id = start(admin, team).json()["id"]

    def row(similarity, *, status="ok", exact=False, primary_ms=800.0, candidate_ms=400.0, text_sim=0.5):
        query_db("""INSERT INTO shadow_results (id, shadow_test_id, team_id, request_id, primary_model, candidate_model,
                        primary_latency_ms, candidate_latency_ms, primary_cost_inr, candidate_cost_inr, primary_tokens,
                        candidate_tokens, status, error_code, exact_match, similarity, text_similarity,
                        primary_preview, candidate_preview)
                    VALUES ($1, $2, $3, $4, $5, $6, $7, $8, 0.01, 0.004, 100, 80, $9, $10, $11, $12, $13, 'p', 'c')""",
                 uuid.uuid4(), uuid.UUID(test_id), uuid.UUID(team), uuid.uuid4(), PRIMARY, CANDIDATE,
                 primary_ms, candidate_ms, status, None if status == "ok" else "timeout",
                 exact if status == "ok" else None, similarity, text_sim if status == "ok" else None)

    for _ in range(18):
        row(0.97)                      # same meaning
    for _ in range(2):
        row(None, exact=True)          # identical
    row(0.40)                          # a real disagreement
    row(None, text_sim=0.2)            # no embedding, different words
    row(None, status="error")

    report = admin.get(f"/api/shadow-tests/{test_id}", headers=ADMIN).json()
    s = report["summary"]
    assert (s["copies"], s["answered"], s["errors"]) == (23, 22, 1)
    assert s["agreement_rate"] == round(20 / 22, 4) and s["exact_match_rate"] == round(2 / 22, 4)
    assert s["latency_ms"]["primary_p50"] == 800.0 and s["latency_ms"]["candidate_p50"] == 400.0
    assert s["cost_change_pct"] == -60.0 and s["p50_change_pct"] == -50.0
    assert report["errors"] == {"timeout": 1}
    assert len(report["disagreements"]) == 2 and report["disagreements"][0]["similarity"] is None
    assert report["by_primary_model"] == [{"model": PRIMARY, "copies": 23, "agreement_rate": round(20 / 22, 4)}]
    assert report["verdict"]["decision"] == "looks_good"
    assert "60% cheaper, 50% faster" in report["verdict"]["summary"]

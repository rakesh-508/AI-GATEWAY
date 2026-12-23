"""Budgets through the real gateway. Fake providers report 10 input + 5 output tokens per request.

groq/gpt-oss-20b costs (10 × $0.17 + 5 × $0.36) / 1M × ₹88 = ₹0.000308 per request.
"""

from decimal import Decimal

from tests.conftest import query_db
from tomato.shared.security import hash_api_key

COST_20B = Decimal("0.000308")


def ask(client, key, model="groq/gpt-oss-20b", stream=False, chaos=None):
    headers = {"Authorization": f"Bearer {key}"}
    if chaos:
        headers["X-Tomato-Chaos"] = chaos
    return client.post("/v1/chat/completions", headers=headers,
                       json={"model": model, "stream": stream, "messages": [{"role": "user", "content": "hi"}]})


def team_with(client, **body) -> str:
    return client.post("/api/eval/team", json=body).json()["api_key"]


def test_cost_header_matches_provider_tokens_and_price(client):
    key = team_with(client)

    response = ask(client, key)

    assert Decimal(response.headers["X-Tomato-Cost-Inr"]) == COST_20B


def test_requests_stop_once_the_budget_is_used(client, fake_providers):
    key = team_with(client, budget_inr=0.0005)  # room for 2 requests (₹0.000308 each)

    assert ask(client, key).status_code == 200   # spent 0.000308
    assert ask(client, key).status_code == 200   # spent 0.000616 (just over: in-flight request finishes)
    blocked = ask(client, key)

    assert blocked.status_code == 429
    assert blocked.json()["error"]["code"] == "budget_exceeded"
    assert blocked.json()["error"]["type"] == "insufficient_quota"
    assert "₹0.0005" in blocked.json()["error"]["message"]


def test_blocked_request_never_reaches_the_provider(client, fake_providers):
    key = team_with(client, budget_inr=0.0001)
    ask(client, key)
    calls = len(fake_providers["groq"].calls)

    assert ask(client, key).status_code == 429
    assert len(fake_providers["groq"].calls) == calls


def test_zero_budget_blocks_immediately(client):
    key = team_with(client, budget_inr=0)

    assert ask(client, key).status_code == 429


def test_no_budget_means_unlimited(client):
    key = team_with(client)

    for _ in range(5):
        assert ask(client, key).status_code == 200


def test_token_budget(client):
    key = team_with(client)
    query_db("UPDATE teams SET token_budget = 20 WHERE id = (SELECT team_id FROM api_keys WHERE key_hash = $1)",
             hash_api_key(key))

    assert ask(client, key).status_code == 200   # 15 tokens
    assert ask(client, key).status_code == 200   # 30 tokens
    assert ask(client, key).status_code == 429


def test_streams_are_charged_when_they_finish(client):
    key = team_with(client, budget_inr=0.0002)

    stream = ask(client, key, stream=True)
    assert stream.status_code == 200
    _ = stream.text  # read to the end

    assert ask(client, key).status_code == 429  # the stream's cost was recorded


def test_fallback_is_charged_at_the_fallback_models_price(client):
    key = team_with(client)

    response = ask(client, key, chaos="fail-provider=groq")  # answered by gemini/flash-lite

    # (10 × $0.30 + 5 × $2.50) / 1M × ₹88 = ₹0.001364
    assert response.headers["X-Tomato-Model"] == "gemini/flash-lite"
    assert Decimal(response.headers["X-Tomato-Cost-Inr"]) == Decimal("0.001364")


def test_budgets_are_per_team(client):
    a = team_with(client, budget_inr=0.0001)
    b = team_with(client, budget_inr=0.0001)

    ask(client, a)
    assert ask(client, a).status_code == 429
    assert ask(client, b).status_code == 200

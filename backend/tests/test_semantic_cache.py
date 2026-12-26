"""Step 10: semantic cache — hits, misses, isolation, and every rule that stops a WRONG answer."""

import time

import pytest
from fastapi.testclient import TestClient

from tests.conftest import query_db
from tests.fakes import FakeEmbedder
from tomato.gateway.app import create_app
from tomato.gateway.providers.registry import ProviderRegistry

REFUND = "What is your refund policy?"
ANGLES = {
    REFUND: 0,
    "Can you tell me your refund policy?": 11.5,   # similarity 0.98: same question, other words
    "What is your cancellation policy?": 23,       # similarity 0.92: a DIFFERENT question
    "Where is order 1042?": 0, "Where is order 1043?": 5,  # 0.996 by meaning, but other numbers
}


@pytest.fixture
def embedder():
    return FakeEmbedder(ANGLES)


@pytest.fixture
def cache_client(settings, fake_providers, embedder, client):  # `client` flushes the test Redis
    settings = settings.model_copy(update={"semantic_cache": True})
    app = create_app(settings, registry=ProviderRegistry(list(fake_providers.values())), embedder=embedder)
    with TestClient(app) as test_client:
        yield test_client


def new_key(c, **team):
    return c.post("/api/eval/team", json=team).json()["api_key"]


def ask(c, key, question, *, system=None, headers=None, **extra):
    messages = ([{"role": "system", "content": system}] if system else []) + [{"role": "user", "content": question}]
    response = c.post("/v1/chat/completions", headers={"Authorization": f"Bearer {key}", **(headers or {})},
                      json={"model": "groq/gpt-oss-20b", "messages": messages, **extra})
    c.portal.call(c.app.state.cache.drain)  # wait for the background store, so the next ask can hit
    return response


def team_id_of(key):
    from tomato.shared.security import hash_api_key
    return query_db("SELECT team_id FROM api_keys WHERE key_hash = $1", hash_api_key(key))[0]["team_id"]


# ---------------------------------------------------------------- hits
def test_same_question_twice_is_an_exact_hit(cache_client, fake_providers):
    key = new_key(cache_client)

    first = ask(cache_client, key, REFUND)
    second = ask(cache_client, key, REFUND)

    assert first.headers["X-Tomato-Cache"] == "miss"
    assert second.headers["X-Tomato-Cache"] == "hit"
    assert second.headers["X-Tomato-Cache-Similarity"] == "1.0000"
    assert second.headers["X-Tomato-Provider"] == "cache"
    assert second.json()["choices"][0]["message"]["content"] == first.json()["choices"][0]["message"]["content"]
    assert len(fake_providers["groq"].calls) == 1           # the LLM was called once
    assert float(second.headers["X-Tomato-Cost-Inr"]) == 0  # a hit costs nothing
    assert second.json()["usage"]["total_tokens"] == 0      # and used no provider tokens


def test_same_meaning_is_a_semantic_hit(cache_client, fake_providers):
    key = new_key(cache_client)
    ask(cache_client, key, REFUND)

    response = ask(cache_client, key, "Can you tell me your refund policy?")

    assert response.headers["X-Tomato-Cache"] == "hit"
    assert float(response.headers["X-Tomato-Cache-Similarity"]) == pytest.approx(0.98, abs=0.001)
    assert len(fake_providers["groq"].calls) == 1


def test_capitals_and_spaces_dont_matter_for_exact_hits(cache_client, embedder):
    key = new_key(cache_client)
    ask(cache_client, key, REFUND)
    calls = len(embedder.calls)

    response = ask(cache_client, key, "  what is your   REFUND policy?  ")

    assert response.headers["X-Tomato-Cache"] == "hit"
    assert len(embedder.calls) == calls  # found in Redis: no embedding needed


# ---------------------------------------------------------------- no wrong answers
def test_a_different_question_below_the_threshold_is_a_miss(cache_client, fake_providers):
    key = new_key(cache_client)
    ask(cache_client, key, REFUND)

    response = ask(cache_client, key, "What is your cancellation policy?")  # 0.92 < 0.95

    assert response.headers["X-Tomato-Cache"] == "miss"
    assert len(fake_providers["groq"].calls) == 2


def test_different_numbers_never_match(cache_client):
    key = new_key(cache_client)
    ask(cache_client, key, "Where is order 1042?")

    response = ask(cache_client, key, "Where is order 1043?")  # 0.996 by meaning

    assert response.headers["X-Tomato-Cache"] == "miss"


def test_teams_never_see_each_others_answers(cache_client):
    team_a, team_b = new_key(cache_client), new_key(cache_client)
    ask(cache_client, team_a, REFUND)

    assert ask(cache_client, team_b, REFUND).headers["X-Tomato-Cache"] == "miss"


def test_a_different_system_prompt_is_a_different_context(cache_client):
    key = new_key(cache_client)
    ask(cache_client, key, REFUND, system="You are Tomato support.")

    assert ask(cache_client, key, REFUND, system="You are a pirate.").headers["X-Tomato-Cache"] == "miss"


def test_different_settings_are_a_different_context(cache_client):
    key = new_key(cache_client)
    ask(cache_client, key, REFUND, max_tokens=50)

    assert ask(cache_client, key, REFUND, max_tokens=500).headers["X-Tomato-Cache"] == "miss"


def test_a_policy_change_is_a_different_context(cache_client):
    key = new_key(cache_client)
    ask(cache_client, key, REFUND)
    query_db("UPDATE teams SET routing_policy = 'best_quality' WHERE id = $1", team_id_of(key))

    assert ask(cache_client, key, REFUND).headers["X-Tomato-Cache"] == "miss"


@pytest.mark.parametrize("extra, reason", [
    ({"tools": [{"type": "function", "function": {"name": "lookup", "parameters": {"type": "object"}}}]}, "tools"),
    ({"temperature": 1.2}, "random"),
    ({"n": 2}, "random"),
])
def test_risky_requests_are_never_cached(cache_client, fake_providers, extra, reason):
    key = new_key(cache_client)
    ask(cache_client, key, REFUND, **extra)

    response = ask(cache_client, key, REFUND, **extra)

    assert response.headers["X-Tomato-Cache"] == f"skip:{reason}"
    assert len(fake_providers["groq"].calls) == 2


def test_personal_questions_are_never_cached(cache_client):
    # Two users' "[PHONE_1]" look the same after redaction, but they're different people.
    key = new_key(cache_client)
    ask(cache_client, key, "What's the status for 9876543210?")

    response = ask(cache_client, key, "What's the status for 8123456789?")

    assert response.headers["X-Tomato-Cache"] == "skip:personal"


def test_the_app_can_opt_out(cache_client):
    key = new_key(cache_client)
    ask(cache_client, key, REFUND)

    assert ask(cache_client, key, REFUND, headers={"X-Tomato-Cache": "off"}).headers["X-Tomato-Cache"] == "skip:off"


def test_cut_off_answers_are_not_stored(cache_client, fake_providers):
    key = new_key(cache_client)
    fake_providers["groq"].finish_reason = "length"  # stopped by max_tokens: incomplete
    ask(cache_client, key, REFUND)
    fake_providers["groq"].finish_reason = "stop"

    assert ask(cache_client, key, REFUND).headers["X-Tomato-Cache"] == "miss"


# ---------------------------------------------------------------- per-team settings
def test_ttl_expires_answers(cache_client):
    key = new_key(cache_client)
    query_db("UPDATE teams SET cache_ttl_s = 1 WHERE id = $1", team_id_of(key))
    ask(cache_client, key, REFUND)
    time.sleep(1.5)

    assert ask(cache_client, key, REFUND).headers["X-Tomato-Cache"] == "miss"


def test_threshold_is_configurable_per_team(cache_client):
    key = new_key(cache_client)
    query_db("UPDATE teams SET cache_threshold = 0.99 WHERE id = $1", team_id_of(key))
    ask(cache_client, key, REFUND)

    assert ask(cache_client, key, "Can you tell me your refund policy?").headers["X-Tomato-Cache"] == "miss"  # 0.98 < 0.99


def test_cache_can_be_turned_off_per_team(cache_client):
    key = new_key(cache_client)
    query_db("UPDATE teams SET cache_enabled = false WHERE id = $1", team_id_of(key))
    ask(cache_client, key, REFUND)

    assert ask(cache_client, key, REFUND).headers["X-Tomato-Cache"] == "skip:disabled"


# ---------------------------------------------------------------- failure and metrics
def test_embedder_down_means_no_cache_not_a_failed_request(cache_client, embedder):
    key = new_key(cache_client)
    embedder.fail = True

    response = ask(cache_client, key, REFUND)

    assert response.status_code == 200
    assert response.headers["X-Tomato-Cache"] == "miss"


def test_hit_rate_metric(cache_client):
    key = new_key(cache_client)
    ask(cache_client, key, REFUND)                                    # miss
    ask(cache_client, key, REFUND)                                    # hit
    ask(cache_client, key, "Can you tell me your refund policy?")     # hit
    ask(cache_client, key, "What is your cancellation policy?")       # miss
    ask(cache_client, key, REFUND, temperature=1.5)                   # skip (not counted in the rate)

    stats = cache_client.get("/v1/cache/stats", headers={"Authorization": f"Bearer {key}"}).json()

    assert stats == {"hits": 2, "misses": 2, "skips": 1, "hit_rate": 0.5}


def test_hits_are_marked_in_traces(cache_client):
    import json
    from tomato.shared.redis_client import create_redis
    from tests.conftest import TEST_REDIS_URL
    key = new_key(cache_client)
    ask(cache_client, key, REFUND)
    hit = ask(cache_client, key, REFUND)
    cache_client.portal.call(cache_client.app.state.traces.stop)  # flush the queue to Redis

    async def read():
        redis = create_redis(TEST_REDIS_URL)
        try:
            return [json.loads(f["data"]) for _, f in await redis.xrange("traces")]
        finally:
            await redis.aclose()
    traces = {t["id"]: t for t in cache_client.portal.call(read)}

    trace = traces[hit.headers["X-Request-Id"]]
    assert trace["cache_hit"] is True and trace["provider"] == "cache" and float(trace["cost_inr"]) == 0


def test_a_cached_json_answer_still_says_valid(cache_client, fake_providers):
    key = new_key(cache_client)
    fake_providers["groq"].replies = ['{"ok": true}']
    wants_json = {"response_format": {"type": "json_object"}}
    ask(cache_client, key, REFUND, **wants_json)

    hit = ask(cache_client, key, REFUND, **wants_json)

    assert hit.headers["X-Tomato-Cache"] == "hit" and hit.headers["X-Tomato-Schema"] == "valid"
    assert len(fake_providers["groq"].calls) == 1

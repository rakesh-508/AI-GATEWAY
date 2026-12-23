"""Step 12: eval runner — datasets, background runs through the gateway, comparison, promote the winner."""

import asyncio
import time

import pytest
from fastapi.testclient import TestClient

from tests.conftest import TEST_REDIS_URL, query_db
from tomato.control_plane.app import create_app as create_control_plane
from tomato.evals.runner import EvalRunner, parse_response, percentile, run_key_name
from tomato.evals.scoring import score, validate_scorer
from tomato.gateway.providers.base import ProviderError
from tomato.shared.db import create_engine, create_sessionmaker
from tomato.shared.redis_client import create_redis
from tomato.shared.security import hash_api_key

V1 = [{"role": "system", "content": "You are friendly Tomato support. Limit Rs {{limit}}."},
      {"role": "user", "content": "Order {{order_id}}: {{complaint}}"}]
V2 = [{"role": "system", "content": "You are a strict refund checker. Limit Rs {{limit}}. Reply APPROVE or REJECT."},
      {"role": "user", "content": "Order {{order_id}}: {{complaint}}"}]
CASES = [
    {"variables": {"limit": 500, "order_id": "1042", "complaint": "food arrived cold"}, "expected": "APPROVE"},
    {"variables": {"limit": 500, "order_id": "1043", "complaint": "missing item"}, "expected": "APPROVE"},
    {"variables": {"limit": 500, "order_id": "1044", "complaint": "I just changed my mind"}, "expected": "REJECT"},
]
MODELS = ["groq/gpt-oss-20b", "gemini/flash-lite"]


# ---------------------------------------------------------------- scoring
@pytest.mark.parametrize("scorer, output, expected, ok", [
    ({"type": "exact"}, "  approve ", "APPROVE", True),
    ({"type": "exact"}, "APPROVE now", "APPROVE", False),
    ({"type": "contains"}, "I would approve this", "APPROVE", True),
    ({"type": "starts_with"}, "APPROVE - cold food", "APPROVE", True),
    ({"type": "starts_with"}, "Sure, APPROVE", "APPROVE", False),
    ({"type": "json_field", "field": "decision"}, '{"decision": "approve"}', "APPROVE", True),
    ({"type": "json_field", "field": "refund.ok"}, '{"refund": {"ok": true}}', "true", True),
    ({"type": "json_field", "field": "decision"}, "not json", "APPROVE", False),
])
def test_scorers(scorer, output, expected, ok):
    assert score(output, expected, scorer) is ok


def test_bad_scorers_are_rejected():
    with pytest.raises(ValueError):
        validate_scorer({"type": "vibes"})
    with pytest.raises(ValueError):
        validate_scorer({"type": "json_field"})


def test_percentile_is_nearest_rank():
    values = list(range(1, 21))
    assert (percentile(values, 50), percentile(values, 95), percentile([], 50)) == (10, 19, None)


# ---------------------------------------------------------------- fixtures
@pytest.fixture
def admin(settings, client):
    with TestClient(create_control_plane(settings.model_copy(update={"admin_token": "t"}))) as c:
        c.headers["Authorization"] = "Bearer t"
        yield c


@pytest.fixture
def setup(admin, api_key, fake_providers):
    """A team with prompt v1 + v2 and a 3-case dataset. Fake models whose answer depends on the prompt:
    groq: APPROVE if the prompt is strict (v2), chatty otherwise (v1); gemini: always REJECT."""
    fake_providers["groq"].reply_fn = lambda payload, model: (
        "APPROVE - within limit" if "strict" in payload["messages"][0]["content"] else "Sure, happy to help!")
    fake_providers["gemini"].reply_fn = lambda payload, model: "REJECT - policy"
    team = str(query_db("SELECT team_id FROM api_keys WHERE key_hash = $1", hash_api_key(api_key))[0]["team_id"])
    prompt = admin.post("/api/prompts", json={"team_id": team, "name": "refund-decision"}).json()["id"]
    admin.post(f"/api/prompts/{prompt}/versions", json={"messages": V1})
    admin.post(f"/api/prompts/{prompt}/versions", json={"messages": V2})
    admin.post(f"/api/prompts/{prompt}/promote", json={"version": 1})
    dataset = admin.post("/api/evals/datasets", json={
        "team_id": team, "name": "refund-cases", "scorer": {"type": "starts_with"}, "cases": CASES}).json()["id"]
    return {"team": team, "prompt": prompt, "dataset": dataset}


class InProcessCaller:
    """The runner's gateway calls, sent to the in-process test gateway instead of over the network."""

    def __init__(self, client):
        self._client = client

    async def chat(self, api_key, body):
        t0 = time.perf_counter()
        r = await asyncio.to_thread(self._client.post, "/v1/chat/completions", json=body,
                                    headers={"Authorization": f"Bearer {api_key}", "X-Tomato-Cache": "off",
                                             "X-Tomato-Fallback": "off"})
        return parse_response(r.status_code, r.headers, r.json(), (time.perf_counter() - t0) * 1000)


async def _no_wait(seconds):
    pass


def run_worker_once(client, test_database_url):
    async def go():
        engine, redis = create_engine(test_database_url), create_redis(TEST_REDIS_URL)
        try:
            return await EvalRunner(create_sessionmaker(engine), redis, InProcessCaller(client), sleep=_no_wait).run_once()
        finally:
            await redis.aclose()
            await engine.dispose()
    return asyncio.run(go())


def start(admin, setup, versions=(1, 2), models=MODELS):
    return admin.post("/api/evals/runs", json={"prompt_id": setup["prompt"], "dataset_id": setup["dataset"],
                                               "versions": list(versions), "models": list(models)})


# ---------------------------------------------------------------- datasets
def test_dataset_is_created_with_cases(admin, setup):
    data = admin.get(f"/api/evals/datasets/{setup['dataset']}").json()
    assert data["scorer"] == {"type": "starts_with"} and len(data["cases"]) == 3


def test_cases_can_be_added(admin, setup):
    admin.post(f"/api/evals/datasets/{setup['dataset']}/cases", json={"cases": [CASES[0]]})
    assert len(admin.get(f"/api/evals/datasets/{setup['dataset']}").json()["cases"]) == 4


def test_bad_dataset_is_rejected(admin, setup):
    bad = admin.post("/api/evals/datasets", json={"team_id": setup["team"], "name": "x",
                                                  "scorer": {"type": "vibes"}, "cases": CASES})
    assert bad.status_code == 400 and bad.json()["error"]["code"] == "invalid_scorer"


# ---------------------------------------------------------------- a full run
def test_run_compares_versions_and_models_and_picks_a_winner(admin, client, setup, test_database_url):
    queued = start(admin, setup)
    assert queued.status_code == 202 and queued.json()["status"] == "queued"
    run_id = queued.json()["id"]

    assert str(run_worker_once(client, test_database_url)) == run_id

    run = admin.get(f"/api/evals/runs/{run_id}").json()
    assert run["status"] == "done"
    table = {(r["version"], r["model"]): r for r in run["summary"]["rows"]}
    assert table[(1, "groq/gpt-oss-20b")]["accuracy"] == 0            # chatty: never starts with APPROVE
    assert table[(2, "groq/gpt-oss-20b")]["accuracy"] == pytest.approx(0.6667)  # APPROVE ×3, 2 right
    assert table[(1, "gemini/flash-lite")]["accuracy"] == pytest.approx(0.3333)  # REJECT ×3, 1 right
    for row in run["summary"]["rows"]:
        assert row["cases"] == 3 and row["errors"] == 0
        assert row["p50_ms"] is not None and row["p95_ms"] >= row["p50_ms"]
        assert row["total_cost_inr"] > 0 and row["total_tokens"] == 45
    assert run["summary"]["winner"] == {"version": 2, "model": "groq/gpt-oss-20b"}

    results = admin.get(f"/api/evals/runs/{run_id}/results").json()["data"]
    assert len(results) == 12 and all(r["request_id"] for r in results)  # every answer has a trace


def test_the_temporary_key_is_revoked_after_the_run(admin, client, setup, test_database_url):
    run_id = start(admin, setup).json()["id"]
    key_id = query_db("SELECT api_key_id FROM eval_runs WHERE id = $1::uuid", run_id)[0]["api_key_id"]
    assert query_db("SELECT is_active FROM api_keys WHERE id = $1", key_id)[0]["is_active"] is True

    run_worker_once(client, test_database_url)

    assert query_db("SELECT is_active FROM api_keys WHERE id = $1", key_id)[0]["is_active"] is False
    assert client.portal.call(client.app.state.redis.get, run_key_name(run_id)) is None


def test_eval_calls_skip_the_cache_and_are_charged_to_the_team(admin, client, setup, test_database_url):
    start(admin, setup, versions=[2], models=["groq/gpt-oss-20b"])
    run_worker_once(client, test_database_url)

    budget = client.portal.call(client.app.state.redis.keys, f"budget:{setup['team']}:*")
    assert budget  # the eval spend was recorded in the team's monthly budget


def test_a_failing_model_is_retried_then_reported_never_replaced(admin, client, setup, fake_providers, test_database_url):
    # Found live: free-tier 429s made the gateway answer with ANOTHER model. Evals must test one model only.
    fake_providers["gemini"].fail_with = ProviderError("gemini", "busy", status_code=429, retryable=True, kind="rate_limited")
    run_id = start(admin, setup, versions=[1], models=["gemini/flash-lite"]).json()["id"]

    run_worker_once(client, test_database_url)

    row = admin.get(f"/api/evals/runs/{run_id}").json()["summary"]["rows"][0]
    assert row["errors"] == 3 and row["accuracy"] == 0
    assert not fake_providers["groq"].calls                      # never answered by another model
    # 3 cases × 4 tries = 12 gateway requests; after 3 failures gemini's circuit breaker opened (Step 6),
    # so later tries were refused inside the gateway instead of hammering a busy provider.
    assert len(fake_providers["gemini"].calls) == 3
    assert admin.get(f"/api/evals/runs/{run_id}/results").json()["data"][0]["error"].startswith("502")


async def test_busy_answers_are_retried_until_they_succeed():
    from tomato.evals.runner import CallResult

    class Flaky:
        def __init__(self):
            self.calls = 0

        async def chat(self, api_key, body):
            self.calls += 1
            return CallResult(status=429, error="busy") if self.calls < 3 else CallResult(status=200, output="APPROVE")

    waits = []

    async def record(seconds):
        waits.append(seconds)

    caller = Flaky()
    result = await EvalRunner(None, None, caller, sleep=record)._call_with_retry("k", {})

    assert result.output == "APPROVE" and caller.calls == 3
    assert 5 <= waits[0] < 6 and 10 <= waits[1] < 11   # 5 s, then 10 s (+ jitter)


def test_gateway_no_fallback_header(client, api_key, fake_providers):
    fake_providers["groq"].fail_with = ProviderError("groq", "busy", status_code=429, retryable=True, kind="rate_limited")
    headers = {"Authorization": f"Bearer {api_key}"}
    body = {"model": "groq/gpt-oss-20b", "messages": [{"role": "user", "content": "hi"}]}

    normal = client.post("/v1/chat/completions", headers=headers, json=body)
    strict = client.post("/v1/chat/completions", headers={**headers, "X-Tomato-Fallback": "off"}, json=body)

    assert normal.status_code == 200 and normal.headers["X-Tomato-Provider"] == "gemini"  # production: fall back
    assert strict.status_code == 502                                                      # eval: tell me instead


def test_nothing_queued_means_nothing_to_do(client, setup, test_database_url):
    assert run_worker_once(client, test_database_url) is None


# ---------------------------------------------------------------- promote the winner
def test_promote_the_winner_without_a_deploy(admin, client, api_key, setup, test_database_url):
    run_id = start(admin, setup).json()["id"]
    run_worker_once(client, test_database_url)

    promoted = admin.post(f"/api/evals/runs/{run_id}/promote", json={}).json()

    assert promoted["live_version"] == 2
    assert "v2 67% on groq/gpt-oss-20b vs v1 33%" in promoted["reason"]
    history = admin.get(f"/api/prompts/{setup['prompt']}/history").json()["data"]
    assert history[0]["reason"] == promoted["reason"]
    answer = client.post("/v1/chat/completions", headers={"Authorization": f"Bearer {api_key}"},
                         json={"model": "groq/gpt-oss-20b", "prompt": {"id": "refund-decision", "variables": CASES[0]["variables"]}})
    assert answer.headers["X-Tomato-Prompt"] == "refund-decision@v2"


def test_cannot_promote_an_unfinished_run(admin, setup):
    run_id = start(admin, setup).json()["id"]
    response = admin.post(f"/api/evals/runs/{run_id}/promote", json={})
    assert response.status_code == 400 and response.json()["error"]["code"] == "run_not_done"


# ---------------------------------------------------------------- bad runs
def test_bad_runs_are_rejected(admin, setup, api_key):
    assert start(admin, setup, versions=[7]).status_code == 404
    assert start(admin, setup, models=["openai/gpt-9"]).json()["error"]["code"] == "unknown_model"


def test_prompt_and_dataset_must_belong_to_the_same_team(admin, client, setup):
    other_key = client.post("/api/eval/team", json={}).json()["api_key"]
    other = str(query_db("SELECT team_id FROM api_keys WHERE key_hash = $1", hash_api_key(other_key))[0]["team_id"])
    dataset = admin.post("/api/evals/datasets", json={"team_id": other, "name": "theirs", "cases": CASES}).json()["id"]

    response = admin.post("/api/evals/runs", json={"prompt_id": setup["prompt"], "dataset_id": dataset,
                                                   "versions": [1], "models": MODELS})
    assert response.status_code == 400 and response.json()["error"]["code"] == "team_mismatch"


def test_a_crashed_worker_s_run_is_queued_again(admin, client, setup, test_database_url):
    run_id = start(admin, setup).json()["id"]
    query_db("UPDATE eval_runs SET status = 'running', started_at = now() - interval '1 hour' WHERE id = $1::uuid", run_id)

    async def requeue():
        engine, redis = create_engine(test_database_url), create_redis(TEST_REDIS_URL)
        try:
            await EvalRunner(create_sessionmaker(engine), redis, None).requeue_stale()
        finally:
            await redis.aclose()
            await engine.dispose()
    asyncio.run(requeue())

    assert admin.get(f"/api/evals/runs/{run_id}").json()["status"] == "queued"

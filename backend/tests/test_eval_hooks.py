"""The brief's test hooks stay public on the live site, so they are fenced: a per-IP hourly cap and a default
budget for teams created without one. Also: the demo-data seed is safe to run twice."""

import json
import os
import subprocess
import sys
from pathlib import Path

from fastapi.testclient import TestClient

from tests.conftest import TEST_REDIS_URL, _flush_test_redis, query_db
from tomato.gateway.app import create_app
from tomato.gateway.providers.registry import ProviderRegistry
from tomato.shared.security import hash_api_key

BACKEND_DIR = Path(__file__).resolve().parents[1]


def _budget_of(api_key: str):
    return query_db("SELECT t.budget_inr FROM teams t JOIN api_keys k ON k.team_id = t.id "
                    "WHERE k.key_hash = $1", hash_api_key(api_key))[0]["budget_inr"]


def test_team_without_budget_gets_the_default_cap(client, settings):
    key = client.post("/api/eval/team", json={}).json()["api_key"]
    assert float(_budget_of(key)) == settings.eval_team_default_budget_inr


def test_explicit_budget_is_kept(client):
    key = client.post("/api/eval/team", json={"budget_inr": 123}).json()["api_key"]
    assert float(_budget_of(key)) == 123


def test_too_many_teams_from_one_ip_get_429(settings, fake_providers):
    tight = settings.model_copy(update={"eval_team_max_per_ip_per_hour": 2})
    registry = ProviderRegistry(list(fake_providers.values()))
    _flush_test_redis()  # start this IP's counter at zero
    with TestClient(create_app(tight, registry=registry)) as c:
        assert c.post("/api/eval/team", json={}).status_code == 200
        assert c.post("/api/eval/team", json={}).status_code == 200
        third = c.post("/api/eval/team", json={})
    assert third.status_code == 429
    assert third.json()["error"]["code"] == "rate_limit_exceeded"
    assert 0 < int(third.headers["Retry-After"]) <= 3600


def test_seed_is_idempotent(test_database_url):
    env = {**os.environ, "DATABASE_URL": test_database_url, "REDIS_URL": TEST_REDIS_URL}
    run = lambda: subprocess.run([sys.executable, "-m", "tomato.seed"], cwd=BACKEND_DIR, env=env,
                                 capture_output=True, text=True, timeout=60)
    first, second = run(), run()
    assert first.returncode == 0, first.stderr
    assert second.returncode == 0, second.stderr
    out1, out2 = json.loads(first.stdout.strip().splitlines()[-1]), json.loads(second.stdout.strip().splitlines()[-1])
    # first run made everything (unless an earlier test run in this DB already did), second made nothing
    assert out2 == {"keys": {}}
    assert set(out1["keys"]) <= {"demo", "refund-agent"}
    assert len(query_db("SELECT 1 FROM teams WHERE name IN ('demo', 'refund-agent')")) == 2
    prompt = query_db("SELECT p.id, p.live_version FROM prompts p JOIN teams t ON t.id = p.team_id "
                      "WHERE t.name = 'demo' AND p.name = 'refund-decision'")
    assert prompt and prompt[0]["live_version"] == 2
    assert query_db("SELECT count(*) AS n FROM eval_cases c JOIN eval_datasets d ON d.id = c.dataset_id "
                    "JOIN teams t ON t.id = d.team_id "
                    "WHERE t.name = 'demo' AND d.name = 'refund-cases'")[0]["n"] == 4

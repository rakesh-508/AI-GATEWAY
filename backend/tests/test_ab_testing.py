"""Step 19 (bonus): A/B routing with online metrics."""

import uuid

import pytest
from fastapi.testclient import TestClient

from tests.conftest import query_db
from tests.test_traces import stream_traces
from tomato.control_plane.app import create_app as create_control_plane
from tomato.gateway.ab_testing import Experiment
from tomato.gateway.providers.base import ProviderError
from tomato.traces.ab_report import MIN_FEEDBACK, MIN_REQUESTS, two_proportion_p_value, verdict

ADMIN = {"Authorization": "Bearer test-admin"}


@pytest.fixture
def admin(settings, client):
    with TestClient(create_control_plane(settings.model_copy(update={"admin_token": "test-admin"}))) as c:
        yield c


def team_of(key: str) -> str:
    from tomato.shared.security import hash_api_key
    return str(query_db("SELECT team_id FROM api_keys WHERE key_hash = $1", hash_api_key(key))[0]["team_id"])


def chat(client, key, model="auto", session=None, user=None):
    headers = {"Authorization": f"Bearer {key}", **({"X-Tomato-Session": session} if session else {})}
    body = {"model": model, "messages": [{"role": "user", "content": "hi"}], **({"user": user} if user else {})}
    return client.post("/v1/chat/completions", headers=headers, json=body)


def start(admin, team_id, **overrides):
    body = {"team_id": team_id, "name": "cheaper-model", "control_model": "groq/gpt-oss-20b",
            "variant_model": "gemini/flash-lite", "variant_percent": 50, **overrides}
    return admin.post("/api/ab-tests", headers=ADMIN, json=body)


# ------------------------------------------------------------------------------------------ assignment

def test_assignment_is_sticky_per_user_and_follows_the_percentage():
    exp = Experiment(uuid.uuid4(), "x", "a", "b", 20)
    assert all(exp.arm_for("user-7") == exp.arm_for("user-7") for _ in range(20))  # same user, same arm
    share = sum(exp.arm_for(f"user-{i}") == "variant" for i in range(4000)) / 4000
    assert 0.17 < share < 0.23                                                      # ≈ 20%


def test_a_new_experiment_reshuffles_users():
    a, b = Experiment(uuid.uuid4(), "a", "x", "y", 50), Experiment(uuid.uuid4(), "b", "x", "y", 50)
    same = sum(a.arm_for(f"u{i}") == b.arm_for(f"u{i}") for i in range(2000)) / 2000
    assert 0.4 < same < 0.6  # independent, not the old split again


# ----------------------------------------------------------------------------------------- statistics

def test_p_value_separates_luck_from_a_real_difference():
    assert two_proportion_p_value(5, 100, 5, 100) == pytest.approx(1.0)
    assert two_proportion_p_value(1, 30, 3, 30) > 0.05          # 1 vs 3 errors in 30: could be luck
    assert two_proportion_p_value(5, 1000, 50, 1000) < 0.001     # 0.5% vs 5% in 1000: real
    assert two_proportion_p_value(0, 0, 1, 10) == 1.0            # nothing to compare


def arm(requests=100, errors=0, cost=0.01, p50=500.0, feedback=0, up=0):
    return {"requests": requests, "errors": errors, "error_rate": errors / requests, "cost_per_request_inr": cost,
            "p50_ms": p50, "feedback": feedback, "thumbs_up": up, "thumbs_up_rate": up / feedback if feedback else None}


def test_verdicts():
    assert verdict(arm(requests=MIN_REQUESTS - 1), arm())["decision"] == "collecting_data"
    assert verdict(arm(errors=0), arm(errors=12))["decision"] == "keep_control"             # variant breaks more
    assert verdict(arm(feedback=100, up=50), arm(feedback=100, up=80))["decision"] == "switch_to_variant"  # users prefer it
    assert verdict(arm(feedback=100, up=80), arm(feedback=100, up=50))["decision"] == "keep_control"
    same_but_cheaper = verdict(arm(cost=0.010, feedback=MIN_FEEDBACK, up=15), arm(cost=0.004, feedback=MIN_FEEDBACK, up=15))
    assert same_but_cheaper["decision"] == "switch_to_variant" and same_but_cheaper["cost_change_pct"] == -60.0
    unrated = verdict(arm(cost=0.010), arm(cost=0.004))
    assert unrated["decision"] == "no_clear_winner" and "too little feedback" in unrated["summary"]


# ----------------------------------------------------------------------------------- through the gateway

def test_auto_traffic_is_split_and_explicit_models_are_left_alone(admin, client, api_key):
    test = start(admin, team_of(api_key))
    assert test.status_code == 201, test.text

    seen = {}
    for i in range(40):
        r = chat(client, api_key, session=f"conv-{i}")
        assert r.status_code == 200
        name, arm_name = r.headers["X-Tomato-AB"].split(":")
        assert name == "cheaper-model"
        assert r.json()["model"] == {"control": "groq/gpt-oss-20b", "variant": "gemini/flash-lite"}[arm_name]
        seen[f"conv-{i}"] = arm_name
    assert set(seen.values()) == {"control", "variant"}  # both arms get traffic

    again = chat(client, api_key, session="conv-3")       # same conversation → same arm
    assert again.headers["X-Tomato-AB"].endswith(seen["conv-3"])
    by_user = [chat(client, api_key, user="user-42").headers["X-Tomato-AB"] for _ in range(3)]
    assert len(set(by_user)) == 1                         # OpenAI's `user` field is sticky too

    explicit = chat(client, api_key, model="groq/gpt-oss-120b")
    assert "X-Tomato-AB" not in explicit.headers and explicit.json()["model"] == "groq/gpt-oss-120b"


def test_the_trace_records_the_arm(admin, client, api_key):
    test_id = start(admin, team_of(api_key), variant_percent=99).json()["id"]
    response = chat(client, api_key, session="always-variant-unless-unlucky")
    [trace] = [t for t in stream_traces(1) if t["id"] == response.headers["X-Request-Id"]]
    assert trace["ab_test_id"] == test_id
    assert trace["ab_arm"] == response.headers["X-Tomato-AB"].split(":")[1]


def test_variant_failing_falls_back_and_is_counted_against_it(admin, client, api_key, fake_providers):
    start(admin, team_of(api_key), variant_percent=99)
    response = chat(client, api_key, session="s")
    assert response.headers["X-Tomato-AB"].endswith(":variant")
    fake_providers["gemini"].fail_with = ProviderError("gemini", "down", status_code=503, retryable=True, kind="server_error")
    failed_over = chat(client, api_key, session="s")
    assert failed_over.status_code == 200 and failed_over.headers["X-Tomato-Fallback"] == "true"
    assert failed_over.json()["model"].startswith("groq/")  # the policy's next model answered


def test_stopping_returns_traffic_to_normal_routing_at_once(admin, client, api_key):
    test_id = start(admin, team_of(api_key)).json()["id"]
    assert "X-Tomato-AB" in chat(client, api_key).headers
    stopped = admin.post(f"/api/ab-tests/{test_id}/stop", headers=ADMIN).json()
    assert stopped["status"] == "stopped" and stopped["stopped_at"]
    assert "X-Tomato-AB" not in chat(client, api_key).headers  # next request: no experiment


def test_admin_validation(admin, client, api_key):
    team = team_of(api_key)
    assert start(admin, team, control_model="nope/model").status_code == 400
    assert start(admin, team, variant_model="groq/gpt-oss-20b").status_code == 400   # same as control
    assert start(admin, team, variant_percent=100).status_code == 422
    assert start(admin, team).status_code == 201
    second = start(admin, team, name="another")
    assert second.status_code == 409 and second.json()["error"]["code"] == "ab_test_running"
    assert admin.post("/api/ab-tests", json={}).status_code == 401  # admins only


# ------------------------------------------------------------------------------- feedback + online metrics

def test_feedback_and_metrics_per_arm(admin, client, api_key):
    team = team_of(api_key)
    test_id = start(admin, team).json()["id"]
    other_key = client.post("/api/eval/team", json={}).json()["api_key"]

    def trace(arm_name, latency, cost, status=200):
        rid = uuid.uuid4()
        query_db("""INSERT INTO traces (id, created_at, team_id, team_name, endpoint, model, status_code, total_tokens,
                                        cost_inr, latency_ms, ab_test_id, ab_arm)
                    VALUES ($1, now(), $2, 't', '/v1/chat/completions', 'm', $3, 50, $4, $5, $6, $7)""",
                 rid, uuid.UUID(team), status, cost, latency, uuid.UUID(test_id), arm_name)
        return str(rid)

    control = [trace("control", 800.0, 0.010) for _ in range(MIN_REQUESTS)]
    variant = [trace("variant", 400.0, 0.004) for _ in range(MIN_REQUESTS)]
    for rid in control[:MIN_FEEDBACK]:
        assert client.post("/v1/feedback", headers={"Authorization": f"Bearer {api_key}"},
                           json={"request_id": rid, "score": 1}).status_code == 202
    for i, rid in enumerate(variant[:MIN_FEEDBACK]):
        client.post("/v1/feedback", headers={"Authorization": f"Bearer {api_key}"},
                    json={"request_id": rid, "score": 1 if i % 2 else -1})
    # another team's rating of OUR request must not count
    client.post("/v1/feedback", headers={"Authorization": f"Bearer {other_key}"}, json={"request_id": control[-1], "score": -1})
    # rating again replaces the first score
    client.post("/v1/feedback", headers={"Authorization": f"Bearer {api_key}"}, json={"request_id": variant[0], "score": -1})

    report = admin.get(f"/api/ab-tests/{test_id}", headers=ADMIN).json()
    c, v = report["arms"]["control"], report["arms"]["variant"]
    assert (c["requests"], v["requests"]) == (MIN_REQUESTS, MIN_REQUESTS)
    assert (c["p50_ms"], v["p50_ms"]) == (800.0, 400.0)
    assert c["cost_per_request_inr"] == 0.01 and v["cost_per_request_inr"] == 0.004
    assert (c["feedback"], c["thumbs_up_rate"]) == (MIN_FEEDBACK, 1.0)
    assert (v["feedback"], v["thumbs_up_rate"]) == (MIN_FEEDBACK, 0.5)
    assert report["verdict"]["decision"] == "keep_control"  # users like the control better (100% vs 50% 👍)
    assert "Users rate the control higher" in report["verdict"]["summary"]

    listed = admin.get(f"/api/ab-tests?team_id={team}", headers=ADMIN).json()["data"]
    assert [t["id"] for t in listed] == [test_id]


def test_feedback_validation(client, api_key):
    auth = {"Authorization": f"Bearer {api_key}"}
    assert client.post("/v1/feedback", headers=auth, json={"request_id": str(uuid.uuid4()), "score": 5}).status_code == 422
    assert client.post("/v1/feedback", headers=auth, json={"request_id": "not-a-uuid", "score": 1}).status_code == 422
    assert client.post("/v1/feedback", json={"request_id": str(uuid.uuid4()), "score": 1}).status_code == 401

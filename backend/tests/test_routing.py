from tests.conftest import query_db
from tomato.gateway.catalog import DEFAULT_MODELS, ModelCatalog
from tomato.gateway.providers.registry import ProviderRegistry
from tomato.gateway.routing.latency import LatencyTracker
from tomato.gateway.routing.policies import build_policies
from tomato.gateway.routing.router import Router
from tomato.shared.security import hash_api_key
from tests.fakes import FakeProvider

HELLO = {"messages": [{"role": "user", "content": "hi"}]}


def auth(key: str) -> dict:
    return {"Authorization": f"Bearer {key}"}


def set_team_policy(key: str, policy: str) -> None:
    query_db(
        "UPDATE teams SET routing_policy = $1 WHERE id = (SELECT team_id FROM api_keys WHERE key_hash = $2)",
        policy, hash_api_key(key),
    )


def ask(client, key, model):
    return client.post("/v1/chat/completions", headers=auth(key), json={"model": model, **HELLO})


# --- through the gateway ---

def test_auto_uses_the_teams_policy(client, api_key):
    assert ask(client, api_key, "auto").headers["X-Tomato-Model"] == "groq/gpt-oss-20b"  # default: cheapest

    set_team_policy(api_key, "best_quality")
    response = ask(client, api_key, "auto")

    assert response.headers["X-Tomato-Model"] == "gemini/flash"
    assert response.headers["X-Tomato-Policy"] == "best_quality"
    assert response.headers["X-Tomato-Routed"] == "true"


def test_unknown_model_name_routes_by_policy(client, api_key):
    """Brief: any model name the gateway doesn't know must route by the team's policy."""
    set_team_policy(api_key, "best_quality")

    response = ask(client, api_key, "gpt-4o")

    assert response.status_code == 200
    assert response.headers["X-Tomato-Model"] == "gemini/flash"


def test_auto_with_a_policy_overrides_the_team_for_one_request(client, api_key):
    response = ask(client, api_key, "auto:best_quality")

    assert response.headers["X-Tomato-Model"] == "gemini/flash"
    assert response.headers["X-Tomato-Policy"] == "best_quality"


def test_named_model_is_honoured(client, api_key):
    set_team_policy(api_key, "best_quality")

    response = ask(client, api_key, "groq/gpt-oss-120b")

    assert response.headers["X-Tomato-Model"] == "groq/gpt-oss-120b"
    assert response.headers["X-Tomato-Routed"] == "false"


def test_eval_providers_lists_configured_providers(client):
    response = client.get("/api/eval/providers")

    assert response.status_code == 200
    assert sorted(response.json()["providers"]) == ["gemini", "groq"]


# --- the router on its own ---

def make_router(providers=("groq", "gemini")):
    latency = LatencyTracker()
    registry = ProviderRegistry([FakeProvider(name) for name in providers])
    return Router(ModelCatalog(DEFAULT_MODELS), registry, build_policies(latency)), latency


def test_plan_lists_every_model_as_fallback_order():
    router, _ = make_router()

    plan = router.plan("auto", team_policy="cheapest")

    assert [m.name for m in plan.candidates] == ["groq/gpt-oss-20b", "groq/gpt-oss-120b", "gemini/flash-lite", "gemini/flash"]


def test_named_model_comes_first_then_others_by_policy():
    router, _ = make_router()

    plan = router.plan("gemini/flash", team_policy="cheapest")

    assert plan.candidates[0].name == "gemini/flash"
    assert [m.name for m in plan.candidates[1:]] == ["groq/gpt-oss-20b", "groq/gpt-oss-120b", "gemini/flash-lite"]


def test_models_of_unconfigured_providers_are_skipped():
    router, _ = make_router(providers=("groq",))

    plan = router.plan("auto:best_quality", team_policy="cheapest")

    assert {m.provider for m in plan.candidates} == {"groq"}


def test_unknown_policy_falls_back_to_cheapest():
    router, _ = make_router()

    assert router.plan("auto", team_policy="nonsense").policy == "cheapest"


def test_fastest_follows_measured_latency():
    router, latency = make_router()
    for _ in range(5):
        latency.record("groq/gpt-oss-20b", 3000)

    plan = router.plan("auto", team_policy="fastest")

    assert plan.candidates[0].name == "groq/gpt-oss-120b"

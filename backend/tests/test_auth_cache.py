"""Step 16: the gateway caches auth in memory, but a team/key change still applies on the next request."""

import asyncio

from tests.conftest import TEST_REDIS_URL, query_db
from tomato.gateway.auth import AuthContext
from tomato.gateway.auth_cache import AuthCache
from tomato.shared.auth_version import AUTH_VERSION_KEY, bump
from tomato.shared.redis_client import create_redis
from tomato.shared.security import hash_api_key


def chat(client, key):
    return client.post("/v1/chat/completions", headers={"Authorization": f"Bearer {key}"},
                       json={"model": "groq/gpt-oss-20b", "messages": [{"role": "user", "content": "hi"}]})


def auth_queries(client) -> dict:
    return client.app.state.auth_cache.stats()


def test_repeat_requests_skip_the_database(client, api_key):
    for _ in range(5):
        assert chat(client, api_key).status_code == 200
    stats = auth_queries(client)
    assert stats["misses"] == 1 and stats["hits"] >= 4   # 1 Postgres lookup, then memory


def test_a_revoked_key_fails_on_the_next_request(client, api_key):
    assert chat(client, api_key).status_code == 200      # now cached
    query_db("UPDATE api_keys SET is_active = false WHERE key_hash = $1", hash_api_key(api_key))  # + bump
    assert chat(client, api_key).status_code == 401


def test_without_a_bump_the_cache_would_be_stale(client, api_key):
    """Why the bump matters: a change made WITHOUT it is invisible until the TTL. (Only the control
    plane and the eval runner change keys, and both bump.)"""
    assert chat(client, api_key).status_code == 200

    async def revoke_silently():
        import asyncpg
        from tests.conftest import TEST_DB_URL
        conn = await asyncpg.connect(TEST_DB_URL)
        await conn.execute("UPDATE api_keys SET is_active = false WHERE key_hash = $1", hash_api_key(api_key))
        await conn.close()
    asyncio.run(revoke_silently())

    assert chat(client, api_key).status_code == 200      # stale on purpose: no bump
    asyncio.run(_bump())
    assert chat(client, api_key).status_code == 401


async def _bump():
    redis = create_redis(TEST_REDIS_URL)
    await bump(redis)
    await redis.aclose()


def test_wrong_keys_are_never_cached(client, api_key):
    for i in range(5):
        assert chat(client, f"tmt_wrong{i}").status_code == 401
    assert auth_queries(client)["entries"] == 0


def _auth() -> AuthContext:
    import uuid
    return AuthContext(team_id=uuid.uuid4(), team_name="t", api_key_id=uuid.uuid4(), rpm_limit=60,
                       budget_inr=None, token_budget=None, blocked_topics=(), routing_policy="cheapest")


def test_redis_down_means_no_cache_not_wrong_answers():
    cache = AuthCache(redis=None)  # .get on None raises AttributeError → treat as unknown version
    cache._redis = type("Down", (), {"get": staticmethod(lambda k: (_ for _ in ()).throw(__import__("redis").exceptions.ConnectionError()))})()

    async def run():
        version = await cache.version()
        cache.put("h", _auth(), version)
        return version, cache.get("h", version)
    assert asyncio.run(run()) == (None, None)


def test_ttl_and_size_limits():
    cache = AuthCache(redis=None, ttl_s=-1, max_entries=2)  # already expired (Windows clocks tick every ~15 ms)
    cache.put("a", _auth(), 1)
    assert cache.get("a", 1) is None                      # older than the TTL
    cache = AuthCache(redis=None, max_entries=2)
    for k in "abc":
        cache.put(k, _auth(), 1)
    assert cache.stats()["entries"] <= 2
    assert cache.get("c", 1) is not None and cache.get("c", 2) is None   # version changed → miss
    assert AUTH_VERSION_KEY == "auth:version"


# ---- G2 fix: the version is kept in memory via Redis pub/sub, so a key check needs no Redis round trip ----

async def _wait_for(condition, timeout_s: float = 2.0) -> bool:
    deadline = asyncio.get_running_loop().time() + timeout_s
    while asyncio.get_running_loop().time() < deadline:
        if condition():
            return True
        await asyncio.sleep(0.01)
    return condition()


async def test_watcher_keeps_the_version_in_memory_and_falls_back_when_stopped():
    redis, publisher = create_redis(TEST_REDIS_URL), create_redis(TEST_REDIS_URL)
    cache = AuthCache(redis)
    task = asyncio.create_task(cache.watch())
    try:
        assert await _wait_for(lambda: cache.watching)
        before = await cache.version()
        await bump(publisher)  # e.g. the control plane revoking a key
        assert await _wait_for(lambda: cache._live_version == before + 1)
        assert await cache.version() == before + 1  # from memory
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    assert not cache.watching                       # stopped → back to asking Redis per request
    await bump(publisher)
    assert await cache.version() == before + 2      # ...which still sees every change
    await redis.aclose()
    await publisher.aclose()


def test_with_the_watcher_on_a_revoked_key_still_fails_right_away(settings, fake_providers, api_key):
    import time

    from fastapi.testclient import TestClient

    from tomato.gateway.app import create_app
    from tomato.gateway.providers.registry import ProviderRegistry

    watching = settings.model_copy(update={"auth_version_watch": True})
    with TestClient(create_app(watching, registry=ProviderRegistry(list(fake_providers.values())))) as c:
        deadline = time.monotonic() + 2
        while not c.app.state.auth_cache.watching and time.monotonic() < deadline:
            time.sleep(0.01)
        assert c.app.state.auth_cache.watching
        assert chat(c, api_key).status_code == 200  # cached
        query_db("UPDATE api_keys SET is_active = false WHERE key_hash = $1", hash_api_key(api_key))  # + bump
        time.sleep(0.05)  # pub/sub delivery (~1 ms); in production a change and the next request are never this close
        assert chat(c, api_key).status_code == 401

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

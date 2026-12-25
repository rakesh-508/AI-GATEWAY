"""Shared test setup.

Tests use a separate database (tomato_test) that is recreated from scratch at the start of each
test run, using the real Alembic migrations. This way:
- tests never touch your development data, and
- every run also checks that the migrations work.
"""

import asyncio
import os
from pathlib import Path

import asyncpg
import pytest
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient

from tests.fakes import FakeProvider
from tomato.gateway.app import create_app
from tomato.gateway.providers.registry import ProviderRegistry
from tomato.shared.config import Settings
from tomato.shared.auth_version import bump as bump_auth_version
from tomato.shared.redis_client import create_redis

BACKEND_DIR = Path(__file__).resolve().parents[1]
ADMIN_DB_URL = os.getenv("TEST_ADMIN_DATABASE_URL", "postgresql://tomato:tomato@127.0.0.1:5433/tomato")
TEST_DB_NAME = "tomato_test"
TEST_DB_URL = ADMIN_DB_URL.rsplit("/", 1)[0] + "/" + TEST_DB_NAME
TEST_REDIS_URL = os.getenv("TEST_REDIS_URL", "redis://127.0.0.1:6379/15")  # db 15: separate from dev data (db 0)


async def _recreate_test_database() -> None:
    conn = await asyncpg.connect(ADMIN_DB_URL)
    try:
        await conn.execute(f"DROP DATABASE IF EXISTS {TEST_DB_NAME} WITH (FORCE)")
        await conn.execute(f"CREATE DATABASE {TEST_DB_NAME}")
    finally:
        await conn.close()


@pytest.fixture(scope="session")
def test_database_url() -> str:
    asyncio.run(_recreate_test_database())
    alembic_cfg = Config(str(BACKEND_DIR / "alembic.ini"))
    alembic_cfg.attributes["database_url"] = TEST_DB_URL
    command.upgrade(alembic_cfg, "head")
    return TEST_DB_URL


@pytest.fixture
def settings(test_database_url: str) -> Settings:
    # _env_file=None: ignore your real .env, so tests don't depend on your keys or settings.
    return Settings(
        _env_file=None, database_url=test_database_url, redis_url=TEST_REDIS_URL, enable_eval_hooks=True,
        retry_base_delay_s=0.0,  # don't really wait between retries in tests
        auth_version_watch=False,  # a GET per request: changes made by a test apply on its very next request
        semantic_cache=False,    # off by default, so repeated questions in other tests reach the provider;
                                 # test_semantic_cache.py turns it on
    )


@pytest.fixture
def fake_providers() -> dict[str, FakeProvider]:
    """Fake Groq and Gemini. Tests can change them, e.g. fake_providers["groq"].fail_with = ..."""
    return {"groq": FakeProvider("groq", reply="hello from fake groq"),
            "gemini": FakeProvider("gemini", reply="hello from fake gemini")}


def _flush_test_redis() -> None:
    async def _run():
        redis = create_redis(TEST_REDIS_URL)
        await redis.flushdb()
        await redis.aclose()
    asyncio.run(_run())


@pytest.fixture
def client(settings: Settings, fake_providers: dict[str, FakeProvider]):
    _flush_test_redis()  # every test starts with empty rate-limit and budget counters
    # "with" runs the app's startup and shutdown (opens and closes the DB connection pool).
    registry = ProviderRegistry(list(fake_providers.values()))
    with TestClient(create_app(settings, registry=registry)) as test_client:
        yield test_client


@pytest.fixture
def api_key(client) -> str:
    """A fresh team + key for one test."""
    return client.post("/api/eval/team", json={}).json()["api_key"]


def query_db(sql: str, *args):
    """Run one SQL query on the test database and return the rows (for checking what was saved)."""

    async def _run():
        conn = await asyncpg.connect(TEST_DB_URL)
        try:
            rows = await conn.fetch(sql, *args)
        finally:
            await conn.close()
        if sql.lstrip().upper().startswith(("UPDATE TEAMS", "UPDATE API_KEYS")):
            # Editing teams/keys behind the control plane's back: do what it does, tell gateways (auth cache).
            redis = create_redis(TEST_REDIS_URL)
            await bump_auth_version(redis)
            await redis.aclose()
        return rows

    return asyncio.run(_run())

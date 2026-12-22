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

from tomato.gateway.app import create_app
from tomato.shared.config import Settings

BACKEND_DIR = Path(__file__).resolve().parents[1]
ADMIN_DB_URL = os.getenv("TEST_ADMIN_DATABASE_URL", "postgresql://tomato:tomato@localhost:5433/tomato")
TEST_DB_NAME = "tomato_test"
TEST_DB_URL = ADMIN_DB_URL.rsplit("/", 1)[0] + "/" + TEST_DB_NAME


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
    return Settings(_env_file=None, database_url=test_database_url, enable_eval_hooks=True)


@pytest.fixture
def client(settings: Settings):
    # "with" runs the app's startup and shutdown (opens and closes the DB connection pool).
    with TestClient(create_app(settings)) as test_client:
        yield test_client


def query_db(sql: str, *args):
    """Run one SQL query on the test database and return the rows (for checking what was saved)."""

    async def _run():
        conn = await asyncpg.connect(TEST_DB_URL)
        try:
            return await conn.fetch(sql, *args)
        finally:
            await conn.close()

    return asyncio.run(_run())

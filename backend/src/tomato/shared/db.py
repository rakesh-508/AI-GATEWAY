"""Database connection setup (SQLAlchemy 2.0, async, asyncpg driver).

- The *engine* holds a pool of open connections to Postgres. Create one per process and reuse it.
  Opening a new connection for every request would add several milliseconds to the hot path.
- A *session* is one unit of work: the queries for one request, then commit or rollback.
"""

import os

from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase


class Base(DeclarativeBase):
    """Parent class of every database table class (see models.py)."""


def to_async_url(url: str) -> str:
    """Turn a plain Postgres URL into one that uses the asyncpg driver.

    Hosting platforms give URLs like postgres://... or postgresql://...;
    SQLAlchemy needs postgresql+asyncpg://... to use the async driver.
    """
    for prefix in ("postgresql+asyncpg://", "postgresql://", "postgres://"):
        if url.startswith(prefix):
            return "postgresql+asyncpg://" + url[len(prefix):]
    raise ValueError(f"Unsupported database URL: {url.split('://')[0]}://...")


def create_engine(database_url: str) -> AsyncEngine:
    # Pool sizes come from the environment so production can keep every process together under Postgres'
    # max_connections (6 services, the gateway with several workers, each worker its own pool).
    return create_async_engine(
        to_async_url(database_url),
        pool_size=int(os.getenv("DB_POOL_SIZE", "10")),       # connections kept open and ready
        max_overflow=int(os.getenv("DB_MAX_OVERFLOW", "20")),  # extra connections allowed during bursts
        pool_pre_ping=True,  # replace connections the server has dropped, instead of failing a request
    )


def create_sessionmaker(engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    # expire_on_commit=False: objects stay readable after commit (no surprise extra queries).
    return async_sessionmaker(engine, expire_on_commit=False)

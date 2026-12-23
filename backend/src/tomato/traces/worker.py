"""Trace worker: a SEPARATE process that moves traces from the Redis Stream into Postgres.

Run:  uv run python -m tomato.traces.worker

    Redis Stream "traces" ──XREADGROUP (up to 500)──► worker ──one INSERT──► Postgres "traces"
                          ◄────────── XACK ───────────┘    (only after the INSERT committed)

Why a separate process: writing to Postgres is slow work (ms per batch). Doing it in the gateway
would compete with live requests. If Postgres is down, traces simply wait in Redis.

Reliability (at-least-once):
  - Consumer GROUP: Redis remembers which messages each worker took but hasn't ACKed.
  - If a worker crashes after reading but before ACK, the messages stay "pending";
    the next worker takes them over (XAUTOCLAIM) after 60 s and writes them.
  - Writing twice is harmless: INSERT … ON CONFLICT (id) DO NOTHING. The id is the request id.
  - A message that can't be parsed is logged and ACKed (skipped) so it can't block the queue forever.
Scaling: run more workers with different names; the group splits the messages between them.
"""

import asyncio
import json
import logging
import os
import socket
import uuid
from datetime import datetime
from decimal import Decimal
from typing import Any

from redis.asyncio import Redis
from redis.exceptions import ResponseError
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from tomato.shared.models import Trace
from tomato.traces.publisher import STREAM

GROUP = "trace-writers"
log = logging.getLogger("tomato.traces.worker")

_UUIDS = ("id", "team_id", "api_key_id")


def to_row(trace: dict[str, Any]) -> dict[str, Any]:
    row = {k: v for k, v in trace.items() if k in Trace.__table__.columns}
    for key in _UUIDS:
        row[key] = uuid.UUID(row[key]) if row.get(key) else None
    row["created_at"] = datetime.fromisoformat(row["created_at"])
    row["cost_inr"] = Decimal(row.get("cost_inr") or "0")
    return row


class TraceWorker:
    def __init__(self, redis: Redis, sessionmaker: async_sessionmaker[AsyncSession], *,
                 consumer: str | None = None, stream: str = STREAM, batch_size: int = 500,
                 claim_idle_ms: int = 60_000):
        self._redis = redis
        self._sessions = sessionmaker
        self._stream = stream
        self._consumer = consumer or f"{socket.gethostname()}-{os.getpid()}"
        self._batch_size = batch_size
        self._claim_idle_ms = claim_idle_ms

    async def ensure_group(self) -> None:
        try:
            # id "0": a new group starts from the oldest message, so traces sent before the
            # first worker ever ran are not lost. MKSTREAM: create the stream if it doesn't exist yet.
            await self._redis.xgroup_create(self._stream, GROUP, id="0", mkstream=True)
        except ResponseError as error:
            if "BUSYGROUP" not in str(error):  # BUSYGROUP = it already exists: fine
                raise

    async def process_once(self, block_ms: int = 2000) -> int:
        """Write one batch. Returns how many traces were written."""
        # 1. Messages another worker took but never ACKed (it crashed), idle for 60 s+.
        _, claimed, *_ = await self._redis.xautoclaim(
            self._stream, GROUP, self._consumer, min_idle_time=self._claim_idle_ms, count=self._batch_size)
        messages = claimed
        # 2. New messages.
        if not messages:
            reply = await self._redis.xreadgroup(
                GROUP, self._consumer, {self._stream: ">"}, count=self._batch_size, block=block_ms)
            messages = reply[0][1] if reply else []
        if not messages:
            return 0

        rows, ids = [], []
        for message_id, fields in messages:
            ids.append(message_id)
            try:
                rows.append(to_row(json.loads(fields["data"])))
            except Exception as error:  # a broken message must not block the queue forever
                log.error("skipping bad trace %s: %s", message_id, error)
        if rows:
            async with self._sessions() as session:
                await session.execute(insert(Trace).values(rows).on_conflict_do_nothing(index_elements=["id"]))
                await session.commit()
        await self._redis.xack(self._stream, GROUP, *ids)  # only AFTER the rows are safely in Postgres
        return len(rows)

    async def run_forever(self) -> None:
        await self.ensure_group()
        log.info("trace worker %s reading stream '%s'", self._consumer, self._stream)
        while True:
            try:
                written = await self.process_once()
                if written:
                    log.info("wrote %d traces", written)
            except Exception as error:  # Postgres or Redis down: wait, then try again (nothing is lost)
                log.warning("trace worker error, retrying in 2 s: %s", error)
                await asyncio.sleep(2)


async def main() -> None:
    from tomato.shared.config import get_settings
    from tomato.shared.db import create_engine, create_sessionmaker
    from tomato.shared.redis_client import create_redis

    settings = get_settings()
    logging.basicConfig(level=settings.log_level.upper(), format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    # The worker blocks on XREADGROUP for 2 s, longer than the gateway's 1 s Redis timeout.
    redis = Redis.from_url(settings.redis_url, decode_responses=True, socket_timeout=10)
    engine = create_engine(settings.database_url)
    try:
        await TraceWorker(redis, create_sessionmaker(engine)).run_forever()
    finally:
        await redis.aclose()
        await engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())

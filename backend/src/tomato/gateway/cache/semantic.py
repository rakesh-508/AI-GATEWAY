"""SemanticCache: answer a repeated question without calling an LLM.

    lookup(question)
      1. EXACT   Redis GET  cache:exact:{team}:{sha(context + question)}      ~0.3 ms, no embedding
      2. MEANING embed the question (~150 ms) → pgvector, THIS team + THIS context only:
                 SELECT … ORDER BY embedding <=> :q LIMIT 1
                 hit if similarity ≥ team threshold AND the numbers match AND not expired
    store(answer)  after a miss, in the BACKGROUND (the user doesn't wait): Postgres row + Redis exact key

How it avoids serving a WRONG answer (walkthrough question):
    - isolation      every query filters by team_id: team A never sees team B's answers
    - same context   system prompt, history, model and settings must match exactly (context_hash)
    - high threshold 0.95 by default (paraphrases score ~0.98; different questions ≤ 0.92)
    - numbers guard  "order 1042" ≠ "order 1043", even though their meaning score is 0.947
    - skip rules     streams, tools, personal (PII) and random requests are never cached (policy.py)
    - only good answers: finish_reason "stop", non-empty, schema-valid; TTL expires old answers
If the embedder or DB is slow or down, the cache is skipped and the request goes to an LLM as usual.

Hit rate: Redis counters cache:stats:{team} → hits / misses / skips  (+ cache_hit in every trace).
"""

import asyncio
import json
import logging
import time
import uuid
from dataclasses import dataclass
from typing import Any

from redis.asyncio import Redis
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from tomato.gateway.cache.embeddings import Embedder
from tomato.gateway.cache.policy import CacheKey, numbers_in

log = logging.getLogger("tomato.cache")

_NEAREST = text("""
    SELECT id, question, numbers, model, response, 1 - (embedding <=> CAST(:q AS vector)) AS similarity
    FROM cache_entries
    WHERE team_id = :team AND context_hash = :ctx AND expires_at > now()
    ORDER BY embedding <=> CAST(:q AS vector)
    LIMIT 1
""")
_INSERT = text("""
    INSERT INTO cache_entries (id, team_id, context_hash, question, numbers, model, response, embedding, expires_at)
    VALUES (:id, :team, :ctx, :question, CAST(:numbers AS jsonb), :model, CAST(:response AS jsonb),
            CAST(:embedding AS vector), now() + make_interval(secs => :ttl_s))
""")
# expires_at uses the DATABASE clock, the same clock the lookup compares with (expires_at > now()).
# With the app server's clock, any skew between the two machines would make answers live too long or too short.
_COUNT_HIT = text("UPDATE cache_entries SET hits = hits + 1 WHERE id = :id")


@dataclass(frozen=True)
class CacheHit:
    model: str
    response: dict[str, Any]
    similarity: float
    kind: str  # "exact" or "semantic"


@dataclass
class Lookup:
    """The result of a lookup, plus what store() needs if it was a miss."""
    hit: CacheHit | None
    embedding: list[float] | None = None
    embed_ms: float = 0.0


def _vector_literal(vector: list[float]) -> str:
    return "[" + ",".join(f"{x:.7f}" for x in vector) + "]"


class SemanticCache:
    def __init__(self, redis: Redis, sessionmaker: async_sessionmaker[AsyncSession], embedder: Embedder | None):
        self._redis = redis
        self._sessions = sessionmaker
        self._embedder = embedder  # None (no Gemini key): exact matches only
        self._tasks: set[asyncio.Task] = set()

    # ---------------------------------------------------------------- read
    async def lookup(self, team_id: uuid.UUID, key: CacheKey, threshold: float) -> Lookup:
        try:
            exact = await self._redis.get(self._exact_key(team_id, key))
            if exact:
                entry = json.loads(exact)
                self._background(self._count_hit(entry["id"]))
                return Lookup(CacheHit(entry["model"], entry["response"], 1.0, "exact"))
        except Exception as error:
            log.warning("cache exact lookup failed, skipping: %s", error)

        if self._embedder is None:
            return Lookup(None)
        try:
            t0 = time.perf_counter()
            embedding = await self._embedder.embed(key.question)
            embed_ms = (time.perf_counter() - t0) * 1000
            async with self._sessions() as session:
                row = (await session.execute(_NEAREST, {
                    "q": _vector_literal(embedding), "team": team_id, "ctx": key.context_hash,
                })).mappings().first()
        except Exception as error:  # embedder or DB slow/down: no cache, never a failed request
            log.warning("cache semantic lookup failed, skipping: %s", error)
            return Lookup(None)

        if row and row["similarity"] >= threshold and list(row["numbers"]) == key.numbers:
            self._background(self._count_hit(str(row["id"])))
            return Lookup(CacheHit(row["model"], row["response"], float(row["similarity"]), "semantic"),
                          embed_ms=embed_ms)
        return Lookup(None, embedding=embedding, embed_ms=embed_ms)

    # ---------------------------------------------------------------- write
    def store_later(self, team_id: uuid.UUID, key: CacheKey, lookup: Lookup, model: str,
                    response: dict[str, Any], ttl_s: int) -> None:
        """Save a fresh answer without making the user wait for it."""
        self._background(self._store(team_id, key, lookup, model, response, ttl_s))

    async def _store(self, team_id, key: CacheKey, lookup: Lookup, model: str, response: dict, ttl_s: int) -> None:
        entry_id = str(uuid.uuid4())
        try:
            if lookup.embedding is not None:
                async with self._sessions() as session:
                    await session.execute(_INSERT, {
                        "id": entry_id, "team": team_id, "ctx": key.context_hash, "question": key.question,
                        "numbers": json.dumps(numbers_in(key.question)), "model": model,
                        "response": json.dumps(response), "embedding": _vector_literal(lookup.embedding),
                        "ttl_s": ttl_s,
                    })
                    await session.commit()
            await self._redis.set(self._exact_key(team_id, key),
                                  json.dumps({"id": entry_id, "model": model, "response": response}), ex=ttl_s)
        except Exception as error:
            log.warning("could not store cache entry: %s", error)

    # ---------------------------------------------------------------- hit rate
    async def count(self, team_id: uuid.UUID, outcome: str) -> None:
        """outcome: hits | misses | skips"""
        try:
            await self._redis.hincrby(f"cache:stats:{team_id}", outcome, 1)
        except Exception:
            pass

    async def stats(self, team_id: uuid.UUID) -> dict[str, Any]:
        raw = await self._redis.hgetall(f"cache:stats:{team_id}")
        hits, misses, skips = (int(raw.get(k, 0)) for k in ("hits", "misses", "skips"))
        looked_up = hits + misses
        return {"hits": hits, "misses": misses, "skips": skips,
                "hit_rate": round(hits / looked_up, 4) if looked_up else 0.0}

    # ---------------------------------------------------------------- helpers
    @staticmethod
    def _exact_key(team_id: uuid.UUID, key: CacheKey) -> str:
        return f"cache:exact:{team_id}:{key.exact_id}"

    async def _count_hit(self, entry_id: str) -> None:
        try:
            async with self._sessions() as session:
                await session.execute(_COUNT_HIT, {"id": entry_id})
                await session.commit()
        except Exception:
            pass

    def _background(self, coro) -> None:
        task = asyncio.create_task(coro)
        self._tasks.add(task)  # keep a reference, or Python may garbage-collect the running task
        task.add_done_callback(self._tasks.discard)

    async def drain(self) -> None:
        """Wait for background writes (shutdown, and tests)."""
        while self._tasks:
            await asyncio.gather(*list(self._tasks), return_exceptions=True)

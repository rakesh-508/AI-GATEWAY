"""TracePublisher: the gateway's side of the pipeline. It must NEVER slow down or break a request.

    request ends → publish(trace) → in-memory queue   (put_nowait: ~microseconds, never waits)
                                         │  background task, in batches
                                         ▼
                                   Redis Stream "traces" (XADD)

Why a memory queue in front of Redis, and not XADD inside the request?
  - XADD is a network call: usually ~0.3 ms, but if Redis is slow, the user would wait too.
  - If Redis is DOWN, the request must still succeed. Here the background task just fails,
    logs, and retries later; requests never see it.
Trade-off: if the queue is full (Redis down for a long time) or the process crashes, the newest
traces are DROPPED and counted (`dropped`). We choose losing a few traces over slowing every request.

Why Redis Streams as the queue: we already run Redis; a stream keeps messages until a worker
ACKs them, so a crashed worker loses nothing (unlike pub/sub). MAXLEN caps memory if no worker runs.
"""

import asyncio
import json
import logging
from typing import Any

from redis.asyncio import Redis

STREAM = "traces"
STREAM_MAXLEN = 100_000  # ~ the newest 100k traces wait in Redis if the worker is down
log = logging.getLogger("tomato.traces")


class TracePublisher:
    def __init__(self, redis: Redis, *, queue_size: int = 10_000, batch_size: int = 200, stream: str = STREAM):
        self._redis = redis
        self._queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=queue_size)
        self._batch_size = batch_size
        self._stream = stream
        self._task: asyncio.Task | None = None
        self.published = 0
        self.dropped = 0

    def publish(self, trace: dict[str, Any]) -> None:
        """Called on the hot path. Never waits, never raises."""
        try:
            self._queue.put_nowait(trace)
        except asyncio.QueueFull:
            self.dropped += 1

    async def start(self) -> None:
        self._task = asyncio.create_task(self._run(), name="trace-publisher")

    async def stop(self, timeout_s: float = 3.0) -> None:
        """On shutdown: send what's still queued (best effort), then stop."""
        if self._task is None:
            return
        try:
            await asyncio.wait_for(self._queue.join(), timeout_s)
        except TimeoutError:
            log.warning("trace publisher stopped with %d traces unsent", self._queue.qsize())
        self._task.cancel()
        try:
            await self._task
        except asyncio.CancelledError:
            pass

    async def _run(self) -> None:
        while True:
            batch = [await self._queue.get()]
            while len(batch) < self._batch_size and not self._queue.empty():
                batch.append(self._queue.get_nowait())
            try:
                await self._send(batch)
                self.published += len(batch)
            except Exception as error:  # Redis down/slow: drop this batch, keep serving requests
                self.dropped += len(batch)
                log.warning("could not publish %d traces: %s", len(batch), error)
                await asyncio.sleep(1)
            finally:
                for _ in batch:
                    self._queue.task_done()

    async def _send(self, batch: list[dict[str, Any]]) -> None:
        pipe = self._redis.pipeline(transaction=False)  # one round trip for the whole batch
        for trace in batch:
            pipe.xadd(self._stream, {"data": json.dumps(trace)}, maxlen=STREAM_MAXLEN, approximate=True)
        await pipe.execute()

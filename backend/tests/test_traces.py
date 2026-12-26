"""Step 9: the async trace pipeline, gateway → Redis Stream → worker → Postgres."""

import asyncio
import json
import logging
import time

import pytest
from redis.asyncio import Redis

from tests.conftest import TEST_REDIS_URL, query_db
from tomato.gateway.providers.base import ProviderError
from tomato.shared.db import create_engine, create_sessionmaker
from tomato.shared.redis_client import create_redis
from tomato.traces import queries
from tomato.traces.publisher import STREAM, TracePublisher
from tomato.traces.worker import GROUP, TraceWorker

PII_TEXT = "I'm Ravi, call 9876543210 or mail ravi@gmail.com, order 1042 came cold"


def _post(client, key, content=PII_TEXT, **extra):
    return client.post("/v1/chat/completions", headers={"Authorization": f"Bearer {key}", **extra.pop("headers", {})},
                       json={"model": extra.pop("model", "groq/gpt-oss-20b"),
                             "messages": [{"role": "user", "content": content}], **extra})


def _run(coro_fn):
    async def wrapper():
        redis = create_redis(TEST_REDIS_URL)
        try:
            return await coro_fn(redis)
        finally:
            await redis.aclose()
    return asyncio.run(wrapper())


def stream_traces(expect: int, timeout_s: float = 3.0) -> list[dict]:
    """Wait until the gateway's background task has put `expect` traces in the Redis Stream."""
    async def read(redis):
        return await redis.xrange(STREAM)
    deadline = time.monotonic() + timeout_s
    while True:
        entries = _run(read)
        if len(entries) >= expect or time.monotonic() > deadline:
            return [json.loads(fields["data"]) for _, fields in entries]
        time.sleep(0.05)


def run_worker(test_database_url, **kwargs) -> int:
    async def go(redis):
        engine = create_engine(test_database_url)
        try:
            worker = TraceWorker(redis, create_sessionmaker(engine), consumer="test-worker", **kwargs)
            await worker.ensure_group()
            return await worker.process_once(block_ms=100)
        finally:
            await engine.dispose()
    return _run(go)


# ---------------------------------------------------------------- gateway → Redis Stream
def test_every_request_sends_one_trace(client, api_key):
    response = _post(client, api_key)

    [trace] = stream_traces(1)
    assert trace["id"] == response.headers["X-Request-Id"]
    assert trace["status_code"] == 200
    assert trace["model"] == "groq/gpt-oss-20b" and trace["provider"] == "groq"
    assert (trace["prompt_tokens"], trace["completion_tokens"], trace["total_tokens"]) == (10, 5, 15)
    assert float(trace["cost_inr"]) == float(response.headers["X-Tomato-Cost-Inr"])
    assert trace["fallback"] is False and trace["cache_hit"] is False
    assert trace["latency_ms"] > 0 and trace["provider_ms"] == 12.0
    assert trace["overhead_ms"] is not None
    assert trace["output_preview"] == "hello from fake groq"


def test_traces_never_contain_raw_pii(client, api_key):
    _post(client, api_key)

    [trace] = stream_traces(1)
    raw = json.dumps(trace)
    assert "9876543210" not in raw and "ravi@gmail.com" not in raw
    assert trace["input_preview"] == "I'm Ravi, call [PHONE_1] or mail [EMAIL_1], order 1042 came cold"
    assert trace["pii_redacted"] == {"phone": 1, "email": 1}


def test_logs_never_contain_raw_pii(client, api_key, caplog):
    with caplog.at_level(logging.INFO):
        _post(client, api_key)
    stream_traces(1)

    assert "request=" in caplog.text
    assert "9876543210" not in caplog.text and "ravi@gmail.com" not in caplog.text


def test_failed_requests_are_traced_too_and_still_redacted(client):
    # Blocked topics run BEFORE the PII guardrail, so the trace must redact by itself.
    key = client.post("/api/eval/team", json={"blocked_topics": ["order"]}).json()["api_key"]

    response = _post(client, key)

    assert response.status_code == 400
    [trace] = stream_traces(1)
    assert trace["id"] == response.headers["X-Request-Id"]
    assert (trace["status_code"], trace["error_code"]) == (400, "blocked_topic")
    assert "9876543210" not in json.dumps(trace)


@pytest.mark.parametrize("stream", [False, True])
def test_waiting_for_a_provider_that_fails_is_not_blamed_on_the_gateway(client, api_key, fake_providers, stream):
    """Seen live: two 30 s Gemini timeouts, then a good answer, was shown as "gateway 60 s"."""
    fake = fake_providers["groq"]
    real_chat, real_stream = fake.chat, fake.stream
    timeout = ProviderError("groq", "Request timed out", status_code=None, retryable=True, kind="timeout")

    async def slow_chat(payload, model):
        if model == "openai/gpt-oss-20b":
            await asyncio.sleep(0.6)
            raise timeout
        return await real_chat(payload, model)

    async def slow_stream(payload, model):
        if model == "openai/gpt-oss-20b":
            await asyncio.sleep(0.6)
            raise timeout
        async for chunk in real_stream(payload, model):
            yield chunk

    fake.chat, fake.stream = slow_chat, slow_stream
    response = _post(client, api_key, stream=stream)

    assert response.status_code == 200
    [trace] = stream_traces(1)
    assert trace["attempts"][0] == "groq/gpt-oss-20b=timeout" and trace["fallback"] is True
    assert trace["latency_ms"] >= 550
    assert trace["overhead_ms"] < 400           # ours only: the 600 ms wait is not in it
    if not stream:
        assert trace["provider_ms"] >= 550      # it is the provider's time


def test_fallback_is_recorded(client, api_key):
    _post(client, api_key, model="auto", headers={"X-Tomato-Chaos": "fail-provider=groq"})

    [trace] = stream_traces(1)
    assert trace["fallback"] is True and trace["provider"] == "gemini"
    assert any(a.endswith("=chaos") for a in trace["attempts"])


def test_stream_trace_is_sent_when_the_stream_ends(client, api_key):
    with client.stream("POST", "/v1/chat/completions", headers={"Authorization": f"Bearer {api_key}"},
                       json={"model": "groq/gpt-oss-20b", "stream": True,
                             "messages": [{"role": "user", "content": "hi"}]}) as response:
        request_id = response.headers["X-Request-Id"]
        body = "".join(response.iter_text())
    assert body.endswith("data: [DONE]\n\n")

    [trace] = stream_traces(1)
    assert trace["id"] == request_id and trace["stream"] is True
    assert trace["total_tokens"] == 14  # from the usage chunk, even though the app didn't ask for it
    assert trace["output_preview"] == "hello from fake groq"
    assert trace["first_chunk_ms"] is not None


def test_request_succeeds_even_when_redis_for_traces_is_down(client, api_key):
    client.app.state.traces._redis = Redis.from_url("redis://localhost:1", socket_connect_timeout=0.2)

    response = _post(client, api_key)

    assert response.status_code == 200
    deadline = time.monotonic() + 3
    while client.app.state.traces.dropped == 0 and time.monotonic() < deadline:
        time.sleep(0.05)
    assert client.app.state.traces.dropped == 1  # lost one trace, but the user got the answer


async def test_publish_never_waits_when_the_queue_is_full():
    publisher = TracePublisher(Redis.from_url("redis://localhost:1"), queue_size=2)  # not started
    for _ in range(5):
        publisher.publish({"id": "x"})  # returns at once; never raises
    assert publisher.dropped == 3


# ---------------------------------------------------------------- worker: Redis Stream → Postgres
def test_worker_writes_traces_to_postgres(client, api_key, test_database_url):
    response = _post(client, api_key)
    stream_traces(1)

    assert run_worker(test_database_url) == 1

    [row] = query_db("SELECT * FROM traces WHERE id = $1", __import__("uuid").UUID(response.headers["X-Request-Id"]))
    assert row["status_code"] == 200 and row["model"] == "groq/gpt-oss-20b" and row["total_tokens"] == 15
    assert row["input_preview"] == "I'm Ravi, call [PHONE_1] or mail [EMAIL_1], order 1042 came cold"
    assert not query_db("SELECT 1 FROM traces WHERE input_preview LIKE '%9876543210%'")
    pending = _run(lambda r: r.xpending(STREAM, GROUP))
    assert pending["pending"] == 0  # ACKed after the insert


def test_a_trace_delivered_twice_is_stored_once(client, api_key, test_database_url):
    response = _post(client, api_key)
    [trace] = stream_traces(1)
    run_worker(test_database_url)

    _run(lambda r: r.xadd(STREAM, {"data": json.dumps(trace)}))  # same trace again (redelivery)
    run_worker(test_database_url)

    rows = query_db("SELECT 1 FROM traces WHERE id = $1", __import__("uuid").UUID(response.headers["X-Request-Id"]))
    assert len(rows) == 1


def test_traces_from_a_crashed_worker_are_taken_over(client, api_key, test_database_url):
    response = _post(client, api_key)
    stream_traces(1)

    async def crash(redis):  # worker A reads the message, then "crashes" before writing or ACKing
        await TraceWorker(redis, None, consumer="worker-a").ensure_group()
        await redis.xreadgroup(GROUP, "worker-a", {STREAM: ">"}, count=10)
    _run(crash)

    assert run_worker(test_database_url, claim_idle_ms=0) == 1  # worker B claims it
    assert query_db("SELECT 1 FROM traces WHERE id = $1", __import__("uuid").UUID(response.headers["X-Request-Id"]))


def test_a_broken_message_is_skipped_not_stuck(client, test_database_url):
    _run(lambda r: r.xadd(STREAM, {"data": "not json"}))

    assert run_worker(test_database_url) == 0
    assert _run(lambda r: r.xpending(STREAM, GROUP))["pending"] == 0


# ---------------------------------------------------------------- dashboard numbers
def test_dashboard_summary_and_spend_by_team(client, test_database_url):
    team = client.post("/api/eval/team", json={}).json()["api_key"]
    for _ in range(3):
        _post(client, team, content="hi")
    _post(client, team, content="hi", model="auto",
          headers={"X-Tomato-Chaos": "fail-provider=groq,gemini"})  # every provider fails → 502
    traces = stream_traces(4)
    run_worker(test_database_url)
    team_id = traces[0]["team_id"]

    async def read(_redis):
        engine = create_engine(test_database_url)
        try:
            async with create_sessionmaker(engine)() as session:
                return (await queries.summary(session, minutes=5, team_id=team_id),
                        await queries.spend_by_team(session, minutes=5),
                        await queries.recent(session, limit=10, team_id=team_id))
        finally:
            await engine.dispose()
    summary, by_team, recent = _run(read)

    assert summary["requests"] == 4
    assert summary["error_rate"] == 0.25
    assert summary["p50_ms"] > 0 and summary["p95_ms"] >= summary["p50_ms"]
    assert summary["spend_inr"] > 0
    mine = next(t for t in by_team if t["team_id"] == team_id)
    assert mine["requests"] == 4 and mine["tokens"] == 45
    assert len(recent) == 4 and recent[0]["created_at"] >= recent[-1]["created_at"]

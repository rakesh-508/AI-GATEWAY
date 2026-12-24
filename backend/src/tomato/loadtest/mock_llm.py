"""A fake OpenAI-compatible LLM for the load test (G2). It answers instantly-ish with FIXED timing.

    uv run uvicorn tomato.loadtest.mock_llm:app --port 9000 --log-level warning

Why a mock: we want to measure the GATEWAY's own cost. A real provider adds 300 ms – 20 s of random
latency (and free-tier 429s), which would drown a 5 ms difference. With a mock that always takes the
same time, "through the gateway" minus "direct to the mock" = exactly what the gateway adds.

Timing (env vars):  MOCK_TTFT_MS=300 (time to first token)  MOCK_CHUNKS=20  MOCK_CHUNK_GAP_MS=20
So a stream takes ~300 + 20×20 = 700 ms: about what a fast real model does.
"""

import asyncio
import json
import os
import time
import uuid

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, StreamingResponse

TTFT_MS = float(os.getenv("MOCK_TTFT_MS", "300"))
CHUNKS = int(os.getenv("MOCK_CHUNKS", "20"))
GAP_MS = float(os.getenv("MOCK_CHUNK_GAP_MS", "20"))
WORDS = "Your refund of Rs 450 for order 1042 has been approved and will reach you in 3 to 5 days . Thanks !".split()

app = FastAPI(title="Mock LLM (load test)")


def _chunk(cid: str, model: str, delta: dict, finish: str | None = None, usage: dict | None = None) -> str:
    body = {"id": cid, "object": "chat.completion.chunk", "created": int(time.time()), "model": model,
            "choices": [] if usage else [{"index": 0, "delta": delta, "finish_reason": finish}]}
    if usage:
        body["usage"] = usage
    return f"data: {json.dumps(body)}\n\n"


@app.post("/v1/chat/completions")
async def chat(request: Request):
    body = await request.json()
    model = body.get("model", "mock")
    cid = f"chatcmpl-{uuid.uuid4().hex[:12]}"
    usage = {"prompt_tokens": 40, "completion_tokens": CHUNKS, "total_tokens": 40 + CHUNKS}

    if not body.get("stream"):
        await asyncio.sleep((TTFT_MS + CHUNKS * GAP_MS) / 1000)
        text = " ".join(WORDS[i % len(WORDS)] for i in range(CHUNKS))
        return JSONResponse({"id": cid, "object": "chat.completion", "created": int(time.time()), "model": model,
                             "choices": [{"index": 0, "message": {"role": "assistant", "content": text},
                                          "finish_reason": "stop"}], "usage": usage})

    # Build every chunk BEFORE the first sleep: the mock should spend its CPU on nothing but waiting,
    # so it never steals time from the gateway being measured.
    first = _chunk(cid, model, {"role": "assistant", "content": ""})
    words = [_chunk(cid, model, {"content": WORDS[i % len(WORDS)] + " "}) for i in range(CHUNKS)]
    tail = _chunk(cid, model, {}, finish="stop") + _chunk(cid, model, {}, usage=usage) + "data: [DONE]\n\n"

    async def events():
        await asyncio.sleep(TTFT_MS / 1000)
        yield first
        for chunk in words:
            await asyncio.sleep(GAP_MS / 1000)
            yield chunk
        yield tail

    return StreamingResponse(events(), media_type="text/event-stream")

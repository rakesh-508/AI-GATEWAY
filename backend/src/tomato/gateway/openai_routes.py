"""The OpenAI-compatible API (/v1/...). Endpoints only do HTTP; ChatService does the work."""

import json
import logging
import uuid
from collections.abc import AsyncIterator, Callable

from typing import Annotated, Literal

from fastapi import APIRouter, Header, Request, Response
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field
from sqlalchemy.dialects.postgresql import insert as pg_insert

from tomato.gateway.chat_service import StreamHandle
from tomato.gateway.context import RequestContext, arrival_time
from tomato.gateway.deps import AuthDep, ChatServiceDep
from tomato.gateway.providers.base import ProviderError
from tomato.gateway.resilience.chaos import parse_failing_providers
from tomato.gateway.resilience.fallback import Attempt
from tomato.gateway.routing.router import RoutePlan
from tomato.gateway.schemas import ChatCompletionRequest
from tomato.shared.errors import GatewayError
from tomato.shared.models import TraceFeedback
from tomato.traces.model import build_trace

router = APIRouter(prefix="/v1", tags=["openai-compatible"])
log = logging.getLogger("tomato.gateway")


@router.post("/chat/completions", response_model=None)
async def chat_completions(
    body: ChatCompletionRequest,
    auth: AuthDep,
    chat: ChatServiceDep,
    request: Request,
    response: Response,
    x_tomato_chaos: Annotated[str | None, Header(description="Test hook, e.g. fail-provider=groq")] = None,
    x_tomato_cache: Annotated[str | None, Header(description="Send 'off' to skip the semantic cache")] = None,
    x_tomato_fallback: Annotated[str | None, Header(description="Send 'off' to use only the first model (evals)")] = None,
    x_tomato_session: Annotated[str | None, Header(description="Groups the calls of one agent conversation")] = None,
) -> dict | StreamingResponse:
    ctx = RequestContext(auth=auth, t0=arrival_time(request), failing=parse_failing_providers(x_tomato_chaos),
                         cache_opt_out=(x_tomato_cache or "").strip().lower() == "off",
                         no_fallback=(x_tomato_fallback or "").strip().lower() == "off",
                         session_id=(x_tomato_session or "").strip()[:64] or None)
    requested_model = body.model

    def finish(status: int, error_code: str | None = None, error_message: str | None = None) -> None:
        """The request is over: send ONE trace to the queue (never waits) and log one line (no content)."""
        trace = build_trace(ctx, endpoint="/v1/chat/completions", requested_model=requested_model,
                            stream=body.stream, messages=body.messages, status_code=status,
                            error_code=error_code, error_message=error_message)
        request.app.state.traces.publish(trace)
        log.info("request=%s team=%s model=%s status=%s latency_ms=%.0f cost_inr=%s fallback=%s",
                 ctx.request_id, auth.team_name, ctx.model, status, trace["latency_ms"], ctx.cost_inr, trace["fallback"])

    try:
        if body.stream:
            handle = await chat.open_stream(body, ctx)  # errors before the first chunk become normal HTTP errors
            return StreamingResponse(
                _sse(handle, client_wants_usage=body.wants_stream_usage(), on_end=finish),
                media_type="text/event-stream",
                headers={
                    "X-Request-Id": ctx.request_id,
                    **_debug_headers(handle.provider, handle.model.name, handle.plan, handle.attempts),
                    **_pii_header(ctx),
                    **_prompt_header(ctx),
                    **_ab_header(ctx),
                    "X-Tomato-First-Chunk-Ms": f"{handle.first_chunk_ms:.0f}",
                    "Server-Timing": ctx.server_timing(),
                    "Cache-Control": "no-cache",
                    "X-Accel-Buffering": "no",  # tell proxies (nginx etc.) not to hold chunks back
                },
            )

        outcome = await chat.complete(body, ctx)
    except GatewayError as error:  # 429, 400, 502…: still one trace, so the dashboard's error rate is real
        finish(error.status_code, error.code, error.message)
        error.headers = {**error.headers, "X-Request-Id": ctx.request_id}
        raise
    except Exception as error:
        finish(500, "internal_error", str(error))
        raise

    response.headers["X-Request-Id"] = ctx.request_id  # look the trace up by this id
    response.headers.update(_debug_headers(outcome.result.provider, outcome.model.name, outcome.plan, outcome.attempts))
    response.headers.update(_pii_header(ctx))
    response.headers.update(_prompt_header(ctx))
    response.headers.update(_ab_header(ctx))
    if ctx.shadowed and ctx.auth.shadow:  # G3: a copy went to the shadow candidate (the app still gets THIS answer)
        response.headers["X-Tomato-Shadow"] = f"{ctx.auth.shadow.name}:{ctx.auth.shadow.candidate_model}"
    response.headers["X-Tomato-Provider-Latency-Ms"] = f"{outcome.result.latency_ms:.0f}"
    response.headers["X-Tomato-Cost-Inr"] = f"{outcome.cost_inr:.6f}"  # what this request cost the team
    if outcome.schema:
        response.headers["X-Tomato-Schema"] = outcome.schema  # "valid" or "repaired"
    if ctx.cache_status:
        response.headers["X-Tomato-Cache"] = ctx.cache_status  # hit / miss / skip:<reason>
    if ctx.cache_similarity is not None:
        response.headers["X-Tomato-Cache-Similarity"] = f"{ctx.cache_similarity:.4f}"
    answer = dict(outcome.result.body)
    answer["model"] = outcome.model.name  # report OUR model name, not the provider's internal one
    finish(200)
    return answer


async def _sse(handle: StreamHandle, *, client_wants_usage: bool,
               on_end: Callable[..., None] | None = None) -> AsyncIterator[str]:
    """Turn chunks into Server-Sent Events:  "data: {json}\\n\\n" ... "data: [DONE]\\n\\n"."""
    error_code = error_message = None
    try:
        async for chunk in handle.chunks:
            # A usage-only chunk has an empty "choices" list. Many apps do chunk.choices[0] and would
            # crash on it, so we forward it only if the app asked for usage (as OpenAI does).
            if not chunk.get("choices") and not client_wants_usage:
                continue
            if not client_wants_usage:
                # Gemini adds a running usage total to every chunk. OpenAI only sends usage when asked.
                # (ChatService has already read it for budgets before we remove it here.)
                chunk.pop("usage", None)
            chunk["model"] = handle.model.name
            yield f"data: {json.dumps(chunk)}\n\n"
    except ProviderError as error:
        # The stream already started (200 was sent), so we can't change the status code.
        # The OpenAI way: send an error event inside the stream.
        error_code, error_message = "stream_interrupted", str(error)
        yield f"data: {json.dumps({'error': {'message': str(error), 'type': 'upstream_error'}})}\n\n"
    finally:
        # Runs when the stream ends, fails, or the app disconnects: the trace is sent in every case.
        await handle.chunks.aclose()  # make sure usage was charged before we read it
        if on_end:
            on_end(200, error_code, error_message)
    yield "data: [DONE]\n\n"


def _debug_headers(provider: str, model_name: str, plan: RoutePlan, attempts: list[Attempt]) -> dict[str, str]:
    """Which provider and model really answered, how the gateway chose it, and what it tried first."""
    return {
        "X-Tomato-Provider": provider,
        "X-Tomato-Model": model_name,
        "X-Tomato-Policy": plan.policy,
        "X-Tomato-Routed": "true" if plan.routed else "false",  # true = the gateway picked the model
        "X-Tomato-Fallback": "true" if len(attempts) > 1 else "false",
        # e.g. "groq/gpt-oss-20b=chaos; groq/gpt-oss-120b=chaos; gemini/flash-lite=ok"
        "X-Tomato-Attempts": "; ".join(str(a) for a in attempts),
    }


def _pii_header(ctx: RequestContext) -> dict[str, str]:
    """What the PII guardrail hid, e.g. "phone=2, email=1". Counts only, never the values."""
    if not ctx.pii_redacted:
        return {}
    return {"X-Tomato-Pii-Redacted": ", ".join(f"{k}={v}" for k, v in sorted(ctx.pii_redacted.items()))}


def _ab_header(ctx: RequestContext) -> dict[str, str]:
    """Step 19: which A/B experiment and arm chose the model, e.g. "cheaper-model:variant"."""
    if ctx.ab_arm and ctx.auth.ab_test:
        return {"X-Tomato-AB": f"{ctx.auth.ab_test.name}:{ctx.ab_arm}"}
    return {}


def _prompt_header(ctx: RequestContext) -> dict[str, str]:
    """Which registry prompt version answered, e.g. "refund-decision@v2"."""
    return {"X-Tomato-Prompt": f"{ctx.prompt_name}@v{ctx.prompt_version}"} if ctx.prompt_name else {}


class FeedbackRequest(BaseModel):
    request_id: uuid.UUID = Field(description="The X-Request-Id of the answer being rated")
    score: Literal[1, -1] = Field(description="1 = good answer (thumbs up), -1 = bad answer (thumbs down)")
    comment: str | None = Field(default=None, max_length=1000)


@router.post("/feedback", status_code=202)
async def feedback(body: FeedbackRequest, auth: AuthDep, request: Request) -> dict:
    """Step 19: an app's user rates one answer. This is the quality signal for A/B tests ("online metrics").

    Stored by request id with the CALLER's team: a team can rate only its own requests (the report joins
    on team too), and rating again replaces the earlier score. The trace row may not exist yet (traces
    are written asynchronously), which is why feedback has its own table.
    """
    stmt = pg_insert(TraceFeedback).values(request_id=body.request_id, team_id=auth.team_id, score=body.score,
                                           comment=body.comment)
    stmt = stmt.on_conflict_do_update(index_elements=["request_id"],
                                      set_={"score": stmt.excluded.score, "comment": stmt.excluded.comment,
                                            "team_id": stmt.excluded.team_id})
    async with request.app.state.sessionmaker() as session:
        await session.execute(stmt)
        await session.commit()
    return {"request_id": str(body.request_id), "score": body.score, "status": "recorded"}


@router.get("/cache/stats")
async def cache_stats(auth: AuthDep, request: Request) -> dict:
    """This team's semantic-cache hit rate: hits / (hits + misses). Skips (streams, tools…) don't count."""
    cache = getattr(request.app.state, "cache", None)
    if cache is None:
        return {"hits": 0, "misses": 0, "skips": 0, "hit_rate": 0.0}
    return await cache.stats(auth.team_id)


@router.get("/models")
async def list_models(auth: AuthDep, request: Request) -> dict:
    """OpenAI's model-list shape. Only models whose provider is configured are listed."""
    configured = set(request.app.state.registry.names())
    return {
        "object": "list",
        "data": [
            {"id": m.name, "object": "model", "owned_by": m.provider}
            for m in request.app.state.catalog.all()
            if m.provider in configured
        ],
    }

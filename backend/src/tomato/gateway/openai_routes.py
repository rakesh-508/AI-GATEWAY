"""The OpenAI-compatible API (/v1/...). Endpoints only do HTTP; ChatService does the work."""

import json
from collections.abc import AsyncIterator

from typing import Annotated

from fastapi import APIRouter, Header, Request, Response
from fastapi.responses import StreamingResponse

from tomato.gateway.chat_service import StreamHandle
from tomato.gateway.context import RequestContext
from tomato.gateway.deps import AuthDep, ChatServiceDep
from tomato.gateway.providers.base import ProviderError
from tomato.gateway.resilience.chaos import parse_failing_providers
from tomato.gateway.resilience.fallback import Attempt
from tomato.gateway.routing.router import RoutePlan
from tomato.gateway.schemas import ChatCompletionRequest

router = APIRouter(prefix="/v1", tags=["openai-compatible"])


@router.post("/chat/completions", response_model=None)
async def chat_completions(
    body: ChatCompletionRequest,
    auth: AuthDep,
    chat: ChatServiceDep,
    response: Response,
    x_tomato_chaos: Annotated[str | None, Header(description="Test hook, e.g. fail-provider=groq")] = None,
) -> dict | StreamingResponse:
    ctx = RequestContext(auth=auth, failing=parse_failing_providers(x_tomato_chaos))

    if body.stream:
        handle = await chat.open_stream(body, ctx)  # errors before the first chunk become normal HTTP errors
        return StreamingResponse(
            _sse(handle, client_wants_usage=body.wants_stream_usage()),
            media_type="text/event-stream",
            headers={
                **_debug_headers(handle.provider, handle.model.name, handle.plan, handle.attempts),
                **_pii_header(ctx),
                "X-Tomato-First-Chunk-Ms": f"{handle.first_chunk_ms:.0f}",
                "Cache-Control": "no-cache",
                "X-Accel-Buffering": "no",  # tell proxies (nginx etc.) not to hold chunks back
            },
        )

    outcome = await chat.complete(body, ctx)
    response.headers.update(_debug_headers(outcome.result.provider, outcome.model.name, outcome.plan, outcome.attempts))
    response.headers.update(_pii_header(ctx))
    response.headers["X-Tomato-Provider-Latency-Ms"] = f"{outcome.result.latency_ms:.0f}"
    response.headers["X-Tomato-Cost-Inr"] = f"{outcome.cost_inr:.6f}"  # what this request cost the team
    if outcome.schema:
        response.headers["X-Tomato-Schema"] = outcome.schema  # "valid" or "repaired"
    answer = dict(outcome.result.body)
    answer["model"] = outcome.model.name  # report OUR model name, not the provider's internal one
    return answer


async def _sse(handle: StreamHandle, *, client_wants_usage: bool) -> AsyncIterator[str]:
    """Turn chunks into Server-Sent Events:  "data: {json}\\n\\n" ... "data: [DONE]\\n\\n"."""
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
        yield f"data: {json.dumps({'error': {'message': str(error), 'type': 'upstream_error'}})}\n\n"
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

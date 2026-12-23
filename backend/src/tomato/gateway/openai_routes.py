"""The OpenAI-compatible API (/v1/...). Endpoints only do HTTP; ChatService does the work."""

import json
from collections.abc import AsyncIterator

from fastapi import APIRouter, Request, Response
from fastapi.responses import StreamingResponse

from tomato.gateway.chat_service import StreamHandle
from tomato.gateway.deps import AuthDep, ChatServiceDep
from tomato.gateway.providers.base import ProviderError
from tomato.gateway.routing.router import RoutePlan
from tomato.gateway.schemas import ChatCompletionRequest

router = APIRouter(prefix="/v1", tags=["openai-compatible"])


@router.post("/chat/completions", response_model=None)
async def chat_completions(
    body: ChatCompletionRequest, auth: AuthDep, chat: ChatServiceDep, response: Response
) -> dict | StreamingResponse:
    if body.stream:
        handle = await chat.open_stream(body, auth)  # errors before the first chunk become normal HTTP errors
        return StreamingResponse(
            _sse(handle, client_wants_usage=body.wants_stream_usage()),
            media_type="text/event-stream",
            headers={
                **_debug_headers(handle.provider, handle.model.name, handle.plan),
                "X-Tomato-First-Chunk-Ms": f"{handle.first_chunk_ms:.0f}",
                "Cache-Control": "no-cache",
                "X-Accel-Buffering": "no",  # tell proxies (nginx etc.) not to hold chunks back
            },
        )

    outcome = await chat.complete(body, auth)
    response.headers.update(_debug_headers(outcome.result.provider, outcome.model.name, outcome.plan))
    response.headers["X-Tomato-Provider-Latency-Ms"] = f"{outcome.result.latency_ms:.0f}"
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


def _debug_headers(provider: str, model_name: str, plan: RoutePlan) -> dict[str, str]:
    """Which provider and model really answered, and how the gateway chose it."""
    return {
        "X-Tomato-Provider": provider,
        "X-Tomato-Model": model_name,
        "X-Tomato-Policy": plan.policy,
        "X-Tomato-Routed": "true" if plan.routed else "false",  # true = the gateway picked the model
    }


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

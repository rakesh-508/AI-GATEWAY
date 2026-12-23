"""The OpenAI-compatible API (/v1/...). Endpoints only do HTTP; ChatService does the work."""

from fastapi import APIRouter, Request, Response

from tomato.gateway.deps import AuthDep, ChatServiceDep
from tomato.gateway.schemas import ChatCompletionRequest

router = APIRouter(prefix="/v1", tags=["openai-compatible"])


@router.post("/chat/completions")
async def chat_completions(
    body: ChatCompletionRequest, auth: AuthDep, chat: ChatServiceDep, response: Response
) -> dict:
    outcome = await chat.complete(body, auth)

    # Debug headers: which provider and model really answered, and how long the provider took.
    response.headers["X-Tomato-Provider"] = outcome.result.provider
    response.headers["X-Tomato-Model"] = outcome.model.name
    response.headers["X-Tomato-Provider-Latency-Ms"] = f"{outcome.result.latency_ms:.0f}"

    answer = dict(outcome.result.body)
    answer["model"] = outcome.model.name  # report OUR model name, not the provider's internal one
    return answer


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

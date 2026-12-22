"""The OpenAI-compatible API (/v1/...).

Step 2 adds only GET /v1/models, so we can check API keys end to end.
Step 3 adds POST /v1/chat/completions and fills the model list from the providers.
"""

from fastapi import APIRouter

from tomato.gateway.deps import AuthDep

router = APIRouter(prefix="/v1", tags=["openai-compatible"])


@router.get("/models")
async def list_models(auth: AuthDep) -> dict:
    # Same shape as OpenAI's response. The list is empty until providers exist (Step 3).
    return {"object": "list", "data": []}

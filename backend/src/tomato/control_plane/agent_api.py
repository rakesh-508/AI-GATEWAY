"""Admin UI → refund agent, forwarded by the control plane.

    POST /api/agent/chat     → agent POST /chat
    GET  /api/agent/orders   → agent GET /orders
    POST /api/agent/reset    → agent POST /reset

Why forward instead of letting the browser call :8002 directly: the browser then talks to ONE origin
(the control plane), which already checks the admin token. The agent service needs no auth or CORS of
its own and can stay private on the internal network.
"""

from typing import Any

import httpx
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from tomato.control_plane.deps import AdminDep

router = APIRouter(prefix="/api/agent", tags=["refund agent"], dependencies=[AdminDep])


async def _forward(request: Request, method: str, path: str, body: Any = None) -> JSONResponse:
    client: httpx.AsyncClient = request.app.state.agent_http
    try:
        response = await client.request(method, path, json=body)
    except httpx.HTTPError as error:
        return JSONResponse(status_code=503, content={"error": {
            "message": f"The refund agent service isn't reachable ({type(error).__name__}). Start it on port 8002.",
            "type": "server_error", "code": "agent_unavailable"}})
    try:
        content = response.json()
    except ValueError:
        content = {"error": {"message": response.text[:300], "type": "server_error", "code": "agent_error"}}
    if response.status_code >= 400 and "error" not in content:  # FastAPI {"detail": ...} → our error shape
        content = {"error": {"message": str(content.get("detail", content)), "type": "server_error", "code": "agent_error"}}
    return JSONResponse(status_code=response.status_code, content=content)


@router.post("/chat")
async def chat(request: Request) -> JSONResponse:
    return await _forward(request, "POST", "/chat", await request.json())


@router.get("/orders")
async def orders(request: Request) -> JSONResponse:
    return await _forward(request, "GET", "/orders")


@router.post("/reset")
async def reset(request: Request) -> JSONResponse:
    return await _forward(request, "POST", "/reset")

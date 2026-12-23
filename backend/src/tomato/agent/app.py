"""Refund agent service: the reference app. A SEPARATE service that is just a CLIENT of the gateway.

Run:  uv run uvicorn tomato.agent.app:app --port 8002 --reload
Needs AGENT_API_KEY in .env: a normal team key (tmt_…). The agent is one more app of one team.

    POST /chat     {"message": "Order 1042 came cold", "history": [...], "session_id": "..."}
                   → {"reply", "steps": [tool calls + results], "request_ids", "models", "history", "session_id"}
    GET  /orders   the mock orders (for the demo)
    POST /reset    fresh mock data (refunds cleared)

Stateless: the client sends the conversation history back each turn, so any instance can answer.
"""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import asdict
from typing import Any

from fastapi import FastAPI, HTTPException
from openai import OpenAI
from pydantic import BaseModel, Field

from tomato.agent.agent import RefundAgent
from tomato.agent.tools import OrderStore
from tomato.shared.config import Settings, get_settings
from tomato.shared.db import create_engine, create_sessionmaker


class ChatIn(BaseModel):
    message: str = Field(min_length=1, examples=["Hi, my order 1042 arrived cold. Can I get a refund?"])
    history: list[dict[str, Any]] = Field(default_factory=list)
    session_id: str | None = None


def create_app(settings: Settings | None = None, *, llm: OpenAI | None = None) -> FastAPI:
    settings = settings or get_settings()

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        engine = create_engine(settings.database_url)
        app.state.store = OrderStore(create_sessionmaker(engine))
        await app.state.store.ensure_seeded()
        client = llm or (OpenAI(base_url=settings.gateway_url.rstrip("/") + "/v1", api_key=settings.agent_api_key,
                                timeout=120, max_retries=0)  # the gateway already retries and falls back
                         if settings.agent_api_key else None)
        app.state.agent = RefundAgent(client, app.state.store, model=settings.agent_model) if client else None
        yield
        await engine.dispose()

    app = FastAPI(title="Tomato Refund Agent (reference app)", version="0.1.0", lifespan=lifespan)

    @app.get("/healthz")
    async def healthz() -> dict:
        return {"status": "ok", "service": "refund-agent", "configured": app.state.agent is not None}

    @app.post("/chat")
    async def chat(body: ChatIn) -> dict:
        if app.state.agent is None:
            raise HTTPException(503, "Set AGENT_API_KEY (a team key for the gateway) to use the agent.")
        result = await app.state.agent.run(body.message, body.history, body.session_id)
        return asdict(result)

    @app.get("/orders")
    async def orders() -> dict:
        return {"data": await app.state.store.list_orders()}

    @app.post("/reset")
    async def reset() -> dict:
        await app.state.store.reset()
        return {"status": "reset"}

    return app


app = create_app()

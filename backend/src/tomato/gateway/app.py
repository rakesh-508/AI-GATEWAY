"""Gateway entry point.

Run locally:  uv run uvicorn tomato.gateway.app:app --reload --port 8000

create_app() is an "application factory": it builds and returns a new app.
Tests call it with their own Settings, and each step registers its routers here.
"""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from tomato.gateway import eval_hooks, openai_routes
from tomato.shared.config import Settings, get_settings
from tomato.shared.db import create_engine, create_sessionmaker
from tomato.shared.errors import GatewayError


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or get_settings()

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        # Startup: open the connection pool once for the whole process.
        engine = create_engine(settings.database_url)
        app.state.sessionmaker = create_sessionmaker(engine)
        yield
        # Shutdown: close all connections cleanly.
        await engine.dispose()

    app = FastAPI(title="Tomato AI Gateway", version="0.1.0", lifespan=lifespan)
    app.state.settings = settings

    @app.exception_handler(GatewayError)
    async def handle_gateway_error(request: Request, exc: GatewayError) -> JSONResponse:
        return JSONResponse(status_code=exc.status_code, content=exc.to_body())

    @app.get("/healthz", tags=["ops"])
    async def healthz() -> dict:
        """Liveness check: answers if the process is running. Used by Docker and the host."""
        return {"status": "ok", "service": "gateway", "environment": settings.environment}

    app.include_router(openai_routes.router)
    if settings.enable_eval_hooks:
        app.include_router(eval_hooks.router)

    return app


app = create_app()

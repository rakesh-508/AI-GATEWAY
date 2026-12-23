"""Control plane: the admin API (and, in Step 14, the admin UI's backend). A SEPARATE service.

Run locally:  uv run uvicorn tomato.control_plane.app:app --port 8001 --reload

Why separate from the gateway: the gateway is the hot path for 40 teams' traffic; admin work
(editing prompts, running reports) must never slow it down or share its failure modes. They share
only the database and Redis: the control plane WRITES config, the gateway READS it.
"""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from tomato.control_plane import dashboard_api, evals_api, prompts_api, teams_api
from tomato.shared.config import Settings, get_settings
from tomato.shared.db import create_engine, create_sessionmaker
from tomato.shared.errors import GatewayError
from tomato.shared.redis_client import create_redis


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or get_settings()

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        engine = create_engine(settings.database_url)
        app.state.sessionmaker = create_sessionmaker(engine)
        app.state.redis = create_redis(settings.redis_url)
        yield
        await app.state.redis.aclose()
        await engine.dispose()

    app = FastAPI(title="Tomato Control Plane", version="0.1.0", lifespan=lifespan)
    app.state.settings = settings

    @app.exception_handler(GatewayError)
    async def handle_error(request: Request, exc: GatewayError) -> JSONResponse:
        return JSONResponse(status_code=exc.status_code, content=exc.to_body(), headers=exc.headers)

    @app.get("/healthz", tags=["ops"])
    async def healthz() -> dict:
        return {"status": "ok", "service": "control-plane", "admin_api": bool(settings.admin_token)}

    app.include_router(teams_api.router)
    app.include_router(dashboard_api.router)
    app.include_router(prompts_api.router)
    app.include_router(evals_api.router)
    return app


app = create_app()

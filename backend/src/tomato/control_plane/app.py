"""Control plane: the admin API (and, in Step 14, the admin UI's backend). A SEPARATE service.

Run locally:  uv run uvicorn tomato.control_plane.app:app --port 8001 --reload

Why separate from the gateway: the gateway is the hot path for 40 teams' traffic; admin work
(editing prompts, running reports) must never slow it down or share its failure modes. They share
only the database and Redis: the control plane WRITES config, the gateway READS it.
"""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from tomato.control_plane.mcp_mount import McpMount, build_mcp_app
from tomato.control_plane import ab_tests_api, agent_api, dashboard_api, evals_api, prompts_api, shadow_tests_api, teams_api
from tomato.shared.config import Settings, get_settings
from tomato.shared.db import create_engine, create_sessionmaker
from tomato.shared.errors import GatewayError, NotFoundError
from tomato.shared.redis_client import create_redis


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or get_settings()

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        engine = create_engine(settings.database_url)
        app.state.sessionmaker = create_sessionmaker(engine)
        app.state.redis = create_redis(settings.redis_url)
        # An agent chat makes several LLM calls, so allow a long wait.
        app.state.agent_http = httpx.AsyncClient(base_url=settings.agent_url, timeout=180)
        async with mcp.session_manager.run():  # the MCP server at /mcp (bonus), see mcp_mount.py
            yield
        await app.state.agent_http.aclose()
        await app.state.redis.aclose()
        await engine.dispose()

    app = FastAPI(title="Tomato Control Plane", version="0.1.0", lifespan=lifespan)
    app.state.settings = settings
    mcp, mcp_asgi = build_mcp_app(app)
    app.add_middleware(McpMount, mcp_app=mcp_asgi, settings=settings)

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
    app.include_router(agent_api.router)
    app.include_router(ab_tests_api.router)
    app.include_router(shadow_tests_api.router)
    mount_admin_ui(app, Path(settings.admin_ui_dir) if settings.admin_ui_dir else DEFAULT_UI_DIR)
    return app


DEFAULT_UI_DIR = Path(__file__).resolve().parents[4] / "frontend" / "dist"  # built by `npm run build`


def mount_admin_ui(app: FastAPI, ui: Path) -> None:
    """Serve the React admin UI from the same origin as the API: one URL, no CORS, token never cross-site.

    Any path that isn't an API route or a real file gets index.html, so the React router can handle
    deep links like /teams/123 after a page refresh. Skipped if the UI hasn't been built.
    """
    if not (ui / "index.html").is_file():
        return
    root = ui.resolve()
    if (root / "assets").is_dir():
        app.mount("/assets", StaticFiles(directory=root / "assets"), name="assets")

    @app.get("/{path:path}", include_in_schema=False)
    async def admin_ui(path: str) -> FileResponse:
        if path.startswith("api/"):
            raise NotFoundError(f"No API route /{path}.")
        file = (root / path).resolve()
        if path and file.is_file() and root in file.parents:  # never serve files outside the UI folder
            return FileResponse(file)
        return FileResponse(root / "index.html")


app = create_app()

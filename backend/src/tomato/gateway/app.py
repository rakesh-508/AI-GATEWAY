"""Gateway entry point.

Run locally:  uv run uvicorn tomato.gateway.app:app --reload --port 8000

create_app() is an "application factory": it builds and returns a new app.
Tests can call it to get a fresh app, and later steps register their routers here.
"""

from fastapi import FastAPI

from tomato.shared.config import get_settings


def create_app() -> FastAPI:
    settings = get_settings()
    app = FastAPI(title="Tomato AI Gateway", version="0.1.0")

    @app.get("/healthz", tags=["ops"])
    async def healthz() -> dict:
        """Liveness check: answers if the process is running. Used by Docker and the host."""
        return {"status": "ok", "service": "gateway", "environment": settings.environment}

    return app


app = create_app()

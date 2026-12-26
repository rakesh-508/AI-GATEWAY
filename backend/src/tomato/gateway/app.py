"""Gateway entry point.

Run locally:  uv run uvicorn tomato.gateway.app:app --reload --port 8000

create_app() is an "application factory": it builds and returns a new app.
Tests call it with their own Settings, and each step registers its routers here.
"""

import asyncio
import contextlib
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from tomato.gateway import eval_hooks, openai_routes
from tomato.gateway.auth import CachedAuthenticator
from tomato.gateway.auth_cache import AuthCache
from tomato.gateway.context import ArrivalTimeMiddleware
from tomato.gateway.cache.embeddings import Embedder, GeminiEmbedder
from tomato.gateway.cache.semantic import SemanticCache
from tomato.gateway.prompts import PromptResolver
from tomato.gateway.catalog import DEFAULT_MODELS, ModelCatalog
from tomato.gateway.guardrails.checks import BlockedTopicCheck, PiiRedactionCheck
from tomato.gateway.limits.budget import UsageMeter
from tomato.gateway.limits.checks import LimitsCheck
from tomato.gateway.limits.rate_limiter import RateLimiter
from tomato.gateway.providers.registry import ProviderRegistry, build_registry
from tomato.gateway.resilience.circuit_breaker import BreakerRegistry
from tomato.gateway.resilience.fallback import FallbackRunner
from tomato.gateway.shadow import ShadowRunner
from tomato.gateway.resilience.retry import RetryingProvider, RetryPolicy
from tomato.gateway.routing.latency import LatencyTracker
from tomato.gateway.routing.policies import build_policies
from tomato.gateway.routing.router import Router
from tomato.shared.config import Settings, get_settings
from tomato.shared.db import create_engine, create_sessionmaker
from tomato.shared.errors import GatewayError
from tomato.shared.redis_client import create_redis
from tomato.traces.publisher import TracePublisher


def create_app(settings: Settings | None = None, *, registry: ProviderRegistry | None = None,
               embedder: Embedder | None = None) -> FastAPI:
    """registry / embedder: tests pass fakes, so they never call the real APIs."""
    settings = settings or get_settings()
    _setup_logging(settings.log_level)

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        # Startup, once per process: open the DB pool, create the provider adapters, load the menu.
        engine = create_engine(settings.database_url)
        app.state.sessionmaker = create_sessionmaker(engine)
        # Each adapter is wrapped in a RetryingProvider (Decorator): retries without changing the adapter.
        retry = RetryPolicy(max_attempts=settings.retry_max_attempts, base_delay_s=settings.retry_base_delay_s)
        raw = registry or build_registry(settings)
        app.state.registry = ProviderRegistry([RetryingProvider(p, retry) for p in raw.all()])
        app.state.breakers = BreakerRegistry(
            failure_threshold=settings.breaker_failure_threshold, cooldown_s=settings.breaker_cooldown_s
        )
        app.state.catalog = ModelCatalog(DEFAULT_MODELS)
        app.state.latency = LatencyTracker()
        app.state.router = Router(app.state.catalog, app.state.registry, build_policies(app.state.latency))
        app.state.fallback = FallbackRunner(app.state.registry, app.state.breakers, app.state.latency)
        # Pre-call checks, in order (Chain of Responsibility).
        app.state.redis = create_redis(settings.redis_url)
        app.state.meter = UsageMeter(app.state.redis)
        app.state.auth_cache = AuthCache(app.state.redis)
        app.state.authenticator = CachedAuthenticator(app.state.sessionmaker, app.state.auth_cache)
        # Keeps the auth version in memory (Redis pub/sub), so checking a key needs no Redis round trip.
        watcher = asyncio.create_task(app.state.auth_cache.watch()) if settings.auth_version_watch else None
        app.state.checks = [
            LimitsCheck(app.state.redis, RateLimiter(app.state.redis), app.state.meter),  # one Redis round trip
            BlockedTopicCheck(),  # before PII: topics must see the real words
            PiiRedactionCheck(),  # last: everything after this (providers, traces) sees only redacted text
        ]
        # Semantic cache (Step 10). Without a Gemini key there are no embeddings: exact matches only.
        if embedder is None and registry is None and settings.gemini_api_key:
            app.state.embedder = GeminiEmbedder(settings.gemini_api_key)
        else:
            app.state.embedder = embedder
        app.state.cache = (SemanticCache(app.state.redis, app.state.sessionmaker, app.state.embedder)
                           if settings.semantic_cache else None)
        # Shadow traffic (G3): copies of sampled requests to a candidate model, after the real answer.
        app.state.shadow = ShadowRunner(app.state.registry, app.state.catalog, app.state.breakers, app.state.sessionmaker,
                                        app.state.embedder, max_in_flight=settings.shadow_max_in_flight)
        # Prompt registry (Step 11): the gateway only READS prompts; the control plane writes them.
        app.state.prompts = PromptResolver(app.state.redis, app.state.sessionmaker)
        # Traces leave through an in-memory queue + background task: never on the request's time (Step 9).
        app.state.traces = TracePublisher(app.state.redis)
        await app.state.traces.start()
        yield
        # Shutdown: send the last queued traces, then close DB, Redis and provider connections cleanly.
        await app.state.traces.stop()
        if watcher:
            watcher.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await watcher
        if app.state.cache:
            await app.state.cache.drain()
        await app.state.shadow.drain()
        if hasattr(app.state.embedder, "aclose"):
            await app.state.embedder.aclose()
        await app.state.redis.aclose()
        await app.state.registry.aclose()
        await engine.dispose()

    app = FastAPI(title="Tomato AI Gateway", version="0.1.0", lifespan=lifespan)
    app.add_middleware(ArrivalTimeMiddleware)  # latency/overhead are measured from the request's arrival
    app.state.settings = settings

    @app.exception_handler(GatewayError)
    async def handle_gateway_error(request: Request, exc: GatewayError) -> JSONResponse:
        return JSONResponse(status_code=exc.status_code, content=exc.to_body(), headers=exc.headers)

    @app.get("/healthz", tags=["ops"])
    async def healthz(request: Request) -> dict:
        """Liveness check: answers if the process is running. Used by Docker and the host.
        Also shows each provider's circuit breaker state (no secrets), handy for demos and debugging."""
        breakers = getattr(request.app.state, "breakers", None)
        traces = getattr(request.app.state, "traces", None)
        return {
            "status": "ok",
            "service": "gateway",
            "environment": settings.environment,
            "breakers": breakers.snapshot() if breakers else {},
            "traces": {"published": traces.published, "dropped": traces.dropped} if traces else {},
        }

    app.include_router(openai_routes.router)
    if settings.enable_eval_hooks:
        app.include_router(eval_hooks.router)

    return app


def _setup_logging(level: str) -> None:
    """Print our own log lines (one per request: id, team, model, status, latency, ₹; never prompt text)."""
    logger = logging.getLogger("tomato")
    logger.setLevel(level.upper())
    if not logger.handlers:
        handler = logging.StreamHandler()
        handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
        logger.addHandler(handler)


app = create_app()

"""Dependency wiring: builds the objects each endpoint needs.

This file is the one place that decides "TeamService uses the SQL repositories".
Endpoints just declare what they need (Depends(...)), and FastAPI builds it per request.
This is dependency injection, and it is how we apply the D in SOLID across the app.
"""

from collections.abc import AsyncIterator
from typing import Annotated

from fastapi import Depends, Request
from fastapi.security import APIKeyHeader
from sqlalchemy.ext.asyncio import AsyncSession

from tomato.gateway.auth import AuthContext
from tomato.gateway.chat_service import ChatService
from tomato.shared.repositories import SqlApiKeyRepository, SqlTeamRepository
from tomato.shared.teams import TeamService


async def get_session(request: Request) -> AsyncIterator[AsyncSession]:
    """One database session per request. Rolled back automatically if the request fails."""
    async with request.app.state.sessionmaker() as session:
        yield session


SessionDep = Annotated[AsyncSession, Depends(get_session)]


def get_team_service(session: SessionDep) -> TeamService:
    return TeamService(SqlTeamRepository(session), SqlApiKeyRepository(session))


# Declares the Authorization header as a *security scheme*. This matters for the /docs page:
# OpenAPI ignores a plain header parameter named "Authorization", so typing a key there sent nothing.
# As a security scheme, /docs shows an "Authorize" button and sends the header properly.
# auto_error=False: we produce our own OpenAI-style 401 errors in the Authenticator.
bearer_header = APIKeyHeader(
    name="Authorization",
    auto_error=False,
    description="Your gateway key, as: Bearer tmt_...",
)


async def require_auth(
    request: Request,
    authorization: Annotated[str | None, Depends(bearer_header)] = None,
) -> AuthContext:
    """Add this to an endpoint to make it require a valid API key.

    Load-test findings (Step 16): (1) a yield-dependency DB session is held until the response ENDS,
    for a stream the whole answer, so 50 streams queued for 30 pooled connections (~1.3 s); (2) one
    Postgres query per request churned the pool. Now: in-memory cache checked against a Redis version
    counter, and on a miss a connection is borrowed only for the lookup.
    """
    return await request.app.state.authenticator.authenticate(authorization)


AuthDep = Annotated[AuthContext, Depends(require_auth)]


def get_chat_service(request: Request) -> ChatService:
    """The router and fallback runner were created once at startup (app.py). Every request reuses them."""
    state = request.app.state
    return ChatService(router=state.router, fallback=state.fallback, checks=state.checks, meter=state.meter,
                       cache=getattr(state, "cache", None), prompts=getattr(state, "prompts", None),
                       shadow=getattr(state, "shadow", None))


ChatServiceDep = Annotated[ChatService, Depends(get_chat_service)]

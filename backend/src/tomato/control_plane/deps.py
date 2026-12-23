"""Control-plane dependencies: admin auth and a DB session per request."""

import secrets
from collections.abc import AsyncIterator
from typing import Annotated

from fastapi import Depends, Request
from fastapi.security import APIKeyHeader
from sqlalchemy.ext.asyncio import AsyncSession

from tomato.shared.errors import AuthenticationError, GatewayError

admin_header = APIKeyHeader(name="Authorization", auto_error=False, description="Bearer <ADMIN_TOKEN>")


class AdminDisabledError(GatewayError):
    status_code = 503
    error_type = "server_error"
    code = "admin_disabled"


async def require_admin(request: Request, authorization: Annotated[str | None, Depends(admin_header)] = None) -> None:
    """Admins only. Team API keys (tmt_…) can NOT use this API: a team must not edit other teams' prompts."""
    expected = request.app.state.settings.admin_token
    if not expected:
        raise AdminDisabledError("The admin API is locked: set ADMIN_TOKEN to use it.")
    scheme, _, token = (authorization or "").partition(" ")
    # compare_digest: takes the same time for any wrong token, so it can't be guessed letter by letter
    if scheme.lower() != "bearer" or not secrets.compare_digest(token.strip(), expected):
        raise AuthenticationError("Invalid admin token.", code="invalid_admin_token")


async def get_session(request: Request) -> AsyncIterator[AsyncSession]:
    async with request.app.state.sessionmaker() as session:
        yield session


AdminDep = Depends(require_admin)
SessionDep = Annotated[AsyncSession, Depends(get_session)]

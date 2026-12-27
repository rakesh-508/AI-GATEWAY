"""Control-plane dependencies: admin auth and a DB session per request."""

import secrets
from collections.abc import AsyncIterator
from typing import Annotated, Literal

from fastapi import Depends, Request
from fastapi.security import APIKeyHeader
from sqlalchemy.ext.asyncio import AsyncSession

from tomato.shared.config import Settings
from tomato.shared.errors import AuthenticationError, GatewayError

admin_header = APIKeyHeader(name="Authorization", auto_error=False, description="Bearer <ADMIN_TOKEN>")

Role = Literal["admin", "reviewer"]
# The reviewer login may be public (it's in the README), so it is a short ALLOW list: look at everything, and use
# the demo refund agent. Anything not listed here, also routes added later, is refused.
REVIEWER_POSTS = {"/api/agent/chat", "/api/agent/reset"}


class AdminDisabledError(GatewayError):
    status_code = 503
    error_type = "server_error"
    code = "admin_disabled"


class ReviewerReadOnlyError(GatewayError):
    status_code = 403
    error_type = "permission_error"
    code = "reviewer_read_only"


def token_role(settings: Settings, authorization: str | None) -> Role | None:
    """Whose token is this? None = nobody's. An empty setting never matches, so an unset login is switched off."""
    scheme, _, token = (authorization or "").partition(" ")
    if scheme.lower() != "bearer":
        return None
    given = token.strip().encode()
    # compare_digest: takes the same time for any wrong token, so it can't be guessed letter by letter
    if settings.admin_token and secrets.compare_digest(given, settings.admin_token.encode()):
        return "admin"
    if settings.reviewer_token and secrets.compare_digest(given, settings.reviewer_token.encode()):
        return "reviewer"
    return None


async def require_admin(request: Request, authorization: Annotated[str | None, Depends(admin_header)] = None) -> Role:
    """Admins may do everything, reviewers may look. Team API keys (tmt_…) can NOT use this API: a team must not
    edit other teams' prompts."""
    settings = request.app.state.settings
    if not settings.admin_token:
        raise AdminDisabledError("The admin API is locked: set ADMIN_TOKEN to use it.")
    role = token_role(settings, authorization)
    if role is None:
        raise AuthenticationError("Invalid admin token.", code="invalid_admin_token")
    if role == "reviewer" and request.method != "GET" and request.url.path not in REVIEWER_POSTS:
        raise ReviewerReadOnlyError("This is the reviewer login: you can look at everything, but only an admin can change it.")
    return role


async def get_session(request: Request) -> AsyncIterator[AsyncSession]:
    async with request.app.state.sessionmaker() as session:
        yield session


AdminDep = Depends(require_admin)
RoleDep = Annotated[Role, Depends(require_admin)]
SessionDep = Annotated[AsyncSession, Depends(get_session)]

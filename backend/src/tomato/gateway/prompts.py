"""Using a registry prompt in a chat request (Step 11).

The app sends OpenAI's own shape for stored prompts:
    {"model": "auto",
     "prompt": {"id": "refund-decision", "version": "2", "variables": {"order_id": "1042"}},
     "messages": [...optional extra messages, appended after the prompt...]}
"version" left out → the LIVE version.

Hot path cost:
  1. which version is live?   Redis GET prompt:live:{team}:{name}   (~0.3 ms; promote updates it)
                              missing/down → read the DB, then refill Redis
  2. that version's text      in-process memory. Versions never change (immutable), so once read
                              they're cached FOREVER, safely. Only the small pointer is looked up.
"""

import uuid
from typing import Any

from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from tomato.prompts.service import PromptService, ResolvedPrompt, live_pointer_key
from tomato.prompts.templates import TemplateError, render
from tomato.shared.errors import InvalidRequestError

POINTER_TTL_S = 300  # a refilled pointer expires, so a missed Redis update heals itself within 5 minutes


class PromptResolver:
    def __init__(self, redis: Redis, sessionmaker: async_sessionmaker[AsyncSession]):
        self._redis = redis
        self._sessions = sessionmaker
        self._versions: dict[tuple[str, str, int], ResolvedPrompt] = {}  # immutable → never stale

    async def resolve(self, team_id: uuid.UUID, name: str, version: int | None) -> ResolvedPrompt:
        if version is None:
            version = await self._live_version(team_id, name)
        cached = self._versions.get((str(team_id), name, version)) if version is not None else None
        if cached:
            return cached
        async with self._sessions() as session:
            resolved = await PromptService(session).resolve(team_id, name, version)
        self._versions[(str(team_id), name, resolved.version)] = resolved
        if version is None:  # the pointer wasn't in Redis: refill it
            await self._set_pointer(team_id, name, resolved.version)
        return resolved

    async def _live_version(self, team_id: uuid.UUID, name: str) -> int | None:
        try:
            value = await self._redis.get(live_pointer_key(team_id, name))
            return int(value) if value else None
        except Exception:
            return None  # Redis down: the DB knows the live version

    async def _set_pointer(self, team_id: uuid.UUID, name: str, version: int) -> None:
        try:
            await self._redis.set(live_pointer_key(team_id, name), version, ex=POINTER_TTL_S, nx=True)
        except Exception:
            pass


def parse_prompt_ref(raw: Any) -> tuple[str, int | None, dict[str, Any]]:
    """{"id": "refund-decision", "version": "2", "variables": {...}} → (name, version or None, variables)"""
    if not isinstance(raw, dict) or not isinstance(raw.get("id"), str) or not raw["id"].strip():
        raise InvalidRequestError('"prompt" must look like {"id": "<name>", "variables": {...}}.', code="invalid_prompt")
    version = raw.get("version")
    if version in (None, "", "live"):
        number = None
    else:
        try:
            number = int(version)
        except (TypeError, ValueError):
            raise InvalidRequestError('"prompt.version" must be a number or "live".', code="invalid_prompt")
    variables = raw.get("variables") or {}
    if not isinstance(variables, dict):
        raise InvalidRequestError('"prompt.variables" must be an object.', code="invalid_prompt")
    return raw["id"].strip(), number, variables


def apply_prompt(resolved: ResolvedPrompt, variables: dict[str, Any], request) -> None:
    """Put the rendered prompt in front of the request's own messages; fill in the version's default
    settings (temperature, max_tokens, response_format…) unless the request set them itself."""
    try:
        rendered = render(resolved.messages, variables)
    except TemplateError as error:
        raise InvalidRequestError(str(error), code="prompt_variables_missing")
    request.messages = rendered + list(request.messages)
    for key, value in resolved.params.items():
        if getattr(request, key, None) is None:
            setattr(request, key, value)

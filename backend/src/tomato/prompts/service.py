"""PromptService: create prompts, add versions, promote. Used by the control plane and the eval runner.

Promotion = move the prompt's live_version pointer + record it in prompt_promotions + update the
Redis pointer the gateway reads. The next gateway request uses the new version. No deploy.
Rollback is the same thing: promote an older version.
"""

import uuid
from dataclasses import dataclass
from typing import Any

from redis.asyncio import Redis
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from tomato.prompts.templates import TemplateError, validate_messages, variables_in
from tomato.shared.errors import ConflictError, InvalidRequestError, NotFoundError
from tomato.shared.models import Prompt, PromptPromotion, PromptVersion, Team

ALLOWED_PARAMS = {"temperature", "top_p", "max_tokens", "response_format", "stop", "seed"}


def live_pointer_key(team_id: uuid.UUID | str, name: str) -> str:
    return f"prompt:live:{team_id}:{name}"


@dataclass(frozen=True)
class ResolvedPrompt:
    name: str
    version: int
    messages: list[dict[str, str]]
    params: dict[str, Any]


class PromptService:
    def __init__(self, session: AsyncSession, redis: Redis | None = None):
        self._session = session
        self._redis = redis

    async def create(self, team_id: uuid.UUID, name: str, description: str | None = None) -> Prompt:
        if await self._session.get(Team, team_id) is None:
            raise NotFoundError("Team not found.", code="team_not_found")
        prompt = Prompt(team_id=team_id, name=name, description=description)
        self._session.add(prompt)
        try:
            await self._session.flush()
        except IntegrityError:
            await self._session.rollback()
            raise ConflictError(f"This team already has a prompt named '{name}'.")
        return prompt

    async def add_version(self, prompt_id: uuid.UUID, messages: Any, params: dict | None = None,
                          notes: str | None = None) -> PromptVersion:
        prompt = await self.get(prompt_id)
        try:
            clean = validate_messages(messages)
        except TemplateError as error:
            raise InvalidRequestError(str(error), code="invalid_prompt")
        unknown = set(params or {}) - ALLOWED_PARAMS
        if unknown:
            raise InvalidRequestError(f"Unsupported params: {sorted(unknown)}. Allowed: {sorted(ALLOWED_PARAMS)}.",
                                      code="invalid_prompt")
        latest = await self._session.scalar(
            select(func.max(PromptVersion.version)).where(PromptVersion.prompt_id == prompt.id))
        version = PromptVersion(prompt_id=prompt.id, version=(latest or 0) + 1, messages=clean,
                                variables=variables_in(clean), params=params or {}, notes=notes)
        self._session.add(version)
        await self._session.flush()
        return version

    async def promote(self, prompt_id: uuid.UUID, version: int, reason: str | None = None) -> Prompt:
        prompt = await self.get(prompt_id)
        if not any(v.version == version for v in prompt.versions):
            raise NotFoundError(f"Prompt '{prompt.name}' has no version {version}.", code="version_not_found")
        self._session.add(PromptPromotion(prompt_id=prompt.id, from_version=prompt.live_version,
                                          to_version=version, reason=reason))
        prompt.live_version = version
        await self._session.flush()
        await self._session.commit()  # commit BEFORE moving the Redis pointer: the gateway may read the DB next
        if self._redis is not None:
            try:
                await self._redis.set(live_pointer_key(prompt.team_id, prompt.name), version)
            except Exception:
                await self._redis_forget(prompt)  # can't set it: make sure the gateway falls back to the DB
        return prompt

    async def get(self, prompt_id: uuid.UUID) -> Prompt:
        prompt = await self._session.scalar(
            select(Prompt).where(Prompt.id == prompt_id).options(selectinload(Prompt.versions)))
        if prompt is None:
            raise NotFoundError("Prompt not found.", code="prompt_not_found")
        return prompt

    async def list_prompts(self, team_id: uuid.UUID | None = None) -> list[Prompt]:
        query = select(Prompt).options(selectinload(Prompt.versions)).order_by(Prompt.name)
        if team_id:
            query = query.where(Prompt.team_id == team_id)
        return list(await self._session.scalars(query))

    async def history(self, prompt_id: uuid.UUID) -> list[PromptPromotion]:
        return list(await self._session.scalars(
            select(PromptPromotion).where(PromptPromotion.prompt_id == prompt_id)
            .order_by(PromptPromotion.created_at.desc())))

    async def resolve(self, team_id: uuid.UUID, name: str, version: int | None = None) -> ResolvedPrompt:
        """The version to use: the one asked for, or the LIVE one."""
        prompt = await self._session.scalar(select(Prompt).where(Prompt.team_id == team_id, Prompt.name == name))
        if prompt is None:
            raise NotFoundError(f"Your team has no prompt named '{name}'.", code="prompt_not_found")
        number = version if version is not None else prompt.live_version
        if number is None:
            raise NotFoundError(f"Prompt '{name}' has no live version yet. Promote one first.", code="prompt_not_live")
        row = await self._session.scalar(select(PromptVersion).where(
            PromptVersion.prompt_id == prompt.id, PromptVersion.version == number))
        if row is None:
            raise NotFoundError(f"Prompt '{name}' has no version {number}.", code="version_not_found")
        return ResolvedPrompt(name=name, version=row.version, messages=row.messages, params=row.params)

    async def _redis_forget(self, prompt: Prompt) -> None:
        try:
            await self._redis.delete(live_pointer_key(prompt.team_id, prompt.name))
        except Exception:
            pass

"""Prompt registry API (admin).

    POST /api/prompts                      create a prompt for a team
    GET  /api/prompts?team_id=…            list
    GET  /api/prompts/{id}                 one prompt with all versions and which is live
    POST /api/prompts/{id}/versions        add a version (immutable; numbers go 1, 2, 3…)
    POST /api/prompts/{id}/promote         make a version LIVE (also rollback) — takes effect on the next request
    GET  /api/prompts/{id}/history         every promotion, newest first
    POST /api/prompts/{id}/render          preview: the messages a version produces for given variables
"""

import uuid
from typing import Any

from fastapi import APIRouter, Request
from pydantic import BaseModel, Field

from tomato.control_plane.deps import AdminDep, SessionDep
from tomato.prompts.service import PromptService
from tomato.prompts.templates import TemplateError, render
from tomato.shared.errors import InvalidRequestError, NotFoundError
from tomato.shared.models import Prompt, PromptVersion

router = APIRouter(prefix="/api/prompts", tags=["prompt registry"], dependencies=[AdminDep])


class CreatePrompt(BaseModel):
    team_id: uuid.UUID
    name: str = Field(pattern=r"^[a-z0-9][a-z0-9_-]{0,99}$", examples=["refund-decision"])
    description: str | None = None


class NewVersion(BaseModel):
    messages: list[dict[str, Any]] = Field(examples=[[
        {"role": "system", "content": "You are Tomato support. Refund limit: ₹{{limit}}."},
        {"role": "user", "content": "Order {{order_id}}: {{complaint}}"}]])
    params: dict[str, Any] = Field(default_factory=dict, examples=[{"temperature": 0}])
    notes: str | None = Field(default=None, examples=["v1: first draft"])


class Promote(BaseModel):
    version: int = Field(gt=0)
    reason: str | None = Field(default=None, examples=["v2 won the eval: 92% vs 81% accuracy"])


class RenderPreview(BaseModel):
    version: int | None = None  # None = the live version
    variables: dict[str, Any] = Field(default_factory=dict)


def version_out(v: PromptVersion) -> dict[str, Any]:
    return {"version": v.version, "messages": v.messages, "variables": v.variables, "params": v.params,
            "notes": v.notes, "created_at": v.created_at}


def prompt_out(p: Prompt) -> dict[str, Any]:
    return {"id": str(p.id), "team_id": str(p.team_id), "name": p.name, "description": p.description,
            "live_version": p.live_version, "created_at": p.created_at,
            "versions": [version_out(v) for v in p.versions]}


def _service(session, request: Request) -> PromptService:
    return PromptService(session, request.app.state.redis)


@router.post("", status_code=201)
async def create_prompt(body: CreatePrompt, session: SessionDep, request: Request) -> dict:
    service = _service(session, request)
    prompt = await service.create(body.team_id, body.name, body.description)
    await session.commit()
    return prompt_out(await service.get(prompt.id))


@router.get("")
async def list_prompts(session: SessionDep, request: Request, team_id: uuid.UUID | None = None) -> dict:
    prompts = await _service(session, request).list_prompts(team_id)
    return {"data": [prompt_out(p) for p in prompts]}


@router.get("/{prompt_id}")
async def get_prompt(prompt_id: uuid.UUID, session: SessionDep, request: Request) -> dict:
    return prompt_out(await _service(session, request).get(prompt_id))


@router.post("/{prompt_id}/versions", status_code=201)
async def add_version(prompt_id: uuid.UUID, body: NewVersion, session: SessionDep, request: Request) -> dict:
    version = await _service(session, request).add_version(prompt_id, body.messages, body.params, body.notes)
    await session.commit()
    return version_out(version)


@router.post("/{prompt_id}/promote")
async def promote(prompt_id: uuid.UUID, body: Promote, session: SessionDep, request: Request) -> dict:
    service = _service(session, request)
    await service.promote(prompt_id, body.version, body.reason)
    return prompt_out(await service.get(prompt_id))


@router.get("/{prompt_id}/history")
async def history(prompt_id: uuid.UUID, session: SessionDep, request: Request) -> dict:
    service = _service(session, request)
    await service.get(prompt_id)  # 404 if missing
    return {"data": [{"from_version": h.from_version, "to_version": h.to_version, "reason": h.reason,
                      "at": h.created_at} for h in await service.history(prompt_id)]}


@router.post("/{prompt_id}/render")
async def render_preview(prompt_id: uuid.UUID, body: RenderPreview, session: SessionDep, request: Request) -> dict:
    prompt = await _service(session, request).get(prompt_id)
    number = body.version or prompt.live_version
    version = next((v for v in prompt.versions if v.version == number), None)
    if version is None:
        raise NotFoundError("No such version (or nothing is live yet).", code="version_not_found")
    try:
        return {"version": version.version, "messages": render(version.messages, body.variables), "params": version.params}
    except TemplateError as error:
        raise InvalidRequestError(str(error), code="prompt_variables_missing")

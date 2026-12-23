"""Eval API (admin).

    POST /api/evals/datasets               create a dataset with cases (+ scorer)
    GET  /api/evals/datasets?team_id=…     list
    GET  /api/evals/datasets/{id}          one dataset with its cases
    POST /api/evals/datasets/{id}/cases    add cases
    POST /api/evals/runs                   start a run → 202, status "queued"; the eval worker picks it up
    GET  /api/evals/runs?prompt_id=…       list runs
    GET  /api/evals/runs/{id}              status + comparison table + winner
    GET  /api/evals/runs/{id}/results      every answer: case, version, model, output, pass, latency, ₹
    POST /api/evals/runs/{id}/promote      make the winner (or a chosen version) LIVE — no deploy
"""

import uuid
from typing import Any

from fastapi import APIRouter, Request
from pydantic import BaseModel, Field

from tomato.control_plane.deps import AdminDep, SessionDep
from tomato.evals.service import EvalService
from tomato.shared.models import EvalDataset, EvalRun

router = APIRouter(prefix="/api/evals", tags=["evals"], dependencies=[AdminDep])


class Case(BaseModel):
    variables: dict[str, Any]
    expected: str


class CreateDataset(BaseModel):
    team_id: uuid.UUID
    name: str = Field(pattern=r"^[a-z0-9][a-z0-9_-]{0,99}$", examples=["refund-cases"])
    description: str | None = None
    scorer: dict[str, Any] = Field(default_factory=lambda: {"type": "contains"}, examples=[{"type": "starts_with"}])
    cases: list[Case] = Field(min_length=1)


class AddCases(BaseModel):
    cases: list[Case] = Field(min_length=1)


class StartRun(BaseModel):
    prompt_id: uuid.UUID
    dataset_id: uuid.UUID
    versions: list[int] = Field(min_length=1, examples=[[1, 2]])
    models: list[str] = Field(min_length=1, examples=[["groq/gpt-oss-20b", "gemini/flash-lite"]])


class PromoteWinner(BaseModel):
    version: int | None = None  # None = the recommended winner


def dataset_out(d: EvalDataset) -> dict[str, Any]:
    return {"id": str(d.id), "team_id": str(d.team_id), "name": d.name, "description": d.description,
            "scorer": d.scorer, "created_at": d.created_at,
            "cases": [{"id": str(c.id), "variables": c.variables, "expected": c.expected} for c in d.cases]}


def run_out(r: EvalRun) -> dict[str, Any]:
    return {"id": str(r.id), "team_id": str(r.team_id), "prompt_id": str(r.prompt_id),
            "dataset_id": str(r.dataset_id), "versions": r.versions, "models": r.models, "status": r.status,
            "summary": r.summary, "error": r.error, "created_at": r.created_at,
            "started_at": r.started_at, "finished_at": r.finished_at}


def _service(session, request: Request) -> EvalService:
    return EvalService(session, request.app.state.redis)


@router.post("/datasets", status_code=201)
async def create_dataset(body: CreateDataset, session: SessionDep, request: Request) -> dict:
    dataset = await _service(session, request).create_dataset(
        body.team_id, body.name, [c.model_dump() for c in body.cases], body.scorer, body.description)
    await session.commit()
    return dataset_out(dataset)


@router.get("/datasets")
async def list_datasets(session: SessionDep, request: Request, team_id: uuid.UUID | None = None) -> dict:
    return {"data": [dataset_out(d) for d in await _service(session, request).list_datasets(team_id)]}


@router.get("/datasets/{dataset_id}")
async def get_dataset(dataset_id: uuid.UUID, session: SessionDep, request: Request) -> dict:
    return dataset_out(await _service(session, request).get_dataset(dataset_id))


@router.post("/datasets/{dataset_id}/cases", status_code=201)
async def add_cases(dataset_id: uuid.UUID, body: AddCases, session: SessionDep, request: Request) -> dict:
    service = _service(session, request)
    await service.get_dataset(dataset_id)
    await service.add_cases(dataset_id, [c.model_dump() for c in body.cases])
    await session.commit()
    return dataset_out(await service.get_dataset(dataset_id))


@router.post("/runs", status_code=202)
async def start_run(body: StartRun, session: SessionDep, request: Request) -> dict:
    run = await _service(session, request).start_run(body.prompt_id, body.dataset_id, body.versions, body.models)
    return run_out(run)


@router.get("/runs")
async def list_runs(session: SessionDep, request: Request, prompt_id: uuid.UUID | None = None) -> dict:
    return {"data": [run_out(r) for r in await _service(session, request).list_runs(prompt_id)]}


@router.get("/runs/{run_id}")
async def get_run(run_id: uuid.UUID, session: SessionDep, request: Request) -> dict:
    return run_out(await _service(session, request).get_run(run_id))


@router.get("/runs/{run_id}/results")
async def results(run_id: uuid.UUID, session: SessionDep, request: Request) -> dict:
    rows = await _service(session, request).results(run_id)
    return {"data": [{"case": c.position, "variables": c.variables, "expected": c.expected,
                      "version": r.version, "model": r.model, "output": r.output, "passed": r.passed,
                      "latency_ms": r.latency_ms, "cost_inr": float(r.cost_inr), "tokens": r.total_tokens,
                      "error": r.error, "request_id": r.request_id} for r, c in rows]}


@router.post("/runs/{run_id}/promote")
async def promote(run_id: uuid.UUID, body: PromoteWinner, session: SessionDep, request: Request) -> dict:
    return await _service(session, request).promote_winner(run_id, body.version)

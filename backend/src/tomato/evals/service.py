"""EvalService: datasets, starting runs, reading results, promoting the winner.

Starting a run creates a TEMPORARY API key for the team (rpm 600) so the worker can call the gateway
as that team. The key's plaintext is kept ONLY in Redis (6 h expiry), never in Postgres, and the
worker revokes the key when the run ends. So evals use the normal front door: auth, budget, traces.
"""

import uuid
from typing import Any

from redis.asyncio import Redis
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from tomato.evals.runner import run_key_name
from tomato.evals.scoring import validate_scorer
from tomato.gateway.catalog import DEFAULT_MODELS
from tomato.prompts.service import PromptService
from tomato.shared.errors import ConflictError, InvalidRequestError, NotFoundError
from tomato.shared.models import ApiKey, EvalCase, EvalDataset, EvalResult, EvalRun, Team
from tomato.shared.security import display_prefix, generate_api_key, hash_api_key

RUN_KEY_TTL_S = 6 * 3600
MAX_CALLS_PER_RUN = 2000  # versions × models × cases: a guard against an accidental huge bill


class EvalService:
    def __init__(self, session: AsyncSession, redis: Redis):
        self._session = session
        self._redis = redis

    # ---------------------------------------------------------------- datasets
    async def create_dataset(self, team_id: uuid.UUID, name: str, cases: list[dict[str, Any]],
                             scorer: dict | None = None, description: str | None = None) -> EvalDataset:
        if await self._session.get(Team, team_id) is None:
            raise NotFoundError("Team not found.", code="team_not_found")
        try:
            scorer = validate_scorer(scorer or {})
        except ValueError as error:
            raise InvalidRequestError(str(error), code="invalid_scorer")
        dataset = EvalDataset(team_id=team_id, name=name, description=description, scorer=scorer)
        self._session.add(dataset)
        try:
            await self._session.flush()
        except IntegrityError:
            await self._session.rollback()
            raise ConflictError(f"This team already has a dataset named '{name}'.")
        await self.add_cases(dataset.id, cases, start=0)
        return await self.get_dataset(dataset.id)

    async def add_cases(self, dataset_id: uuid.UUID, cases: list[dict[str, Any]], start: int | None = None) -> None:
        if start is None:
            start = len((await self.get_dataset(dataset_id)).cases)
        for i, case in enumerate(cases):
            if not isinstance(case.get("variables"), dict) or not str(case.get("expected", "")).strip():
                raise InvalidRequestError(f"Case {i}: needs 'variables' (object) and 'expected' (text).",
                                          code="invalid_case")
            self._session.add(EvalCase(dataset_id=dataset_id, position=start + i,
                                       variables=case["variables"], expected=str(case["expected"])))
        await self._session.flush()

    async def get_dataset(self, dataset_id: uuid.UUID) -> EvalDataset:
        dataset = await self._session.scalar(select(EvalDataset).where(EvalDataset.id == dataset_id)
                                             .options(selectinload(EvalDataset.cases)).execution_options(populate_existing=True))
        if dataset is None:
            raise NotFoundError("Dataset not found.", code="dataset_not_found")
        return dataset

    async def list_datasets(self, team_id: uuid.UUID | None) -> list[EvalDataset]:
        query = select(EvalDataset).options(selectinload(EvalDataset.cases)).order_by(EvalDataset.name)
        if team_id:
            query = query.where(EvalDataset.team_id == team_id)
        return list(await self._session.scalars(query))

    # ---------------------------------------------------------------- runs
    async def start_run(self, prompt_id: uuid.UUID, dataset_id: uuid.UUID, versions: list[int],
                        models: list[str]) -> EvalRun:
        prompt = await PromptService(self._session).get(prompt_id)
        dataset = await self.get_dataset(dataset_id)
        if prompt.team_id != dataset.team_id:
            raise InvalidRequestError("The prompt and the dataset belong to different teams.", code="team_mismatch")
        missing = sorted(set(versions) - {v.version for v in prompt.versions})
        if missing:
            raise NotFoundError(f"Prompt '{prompt.name}' has no version(s) {missing}.", code="version_not_found")
        known = {m.name for m in DEFAULT_MODELS}
        unknown = [m for m in models if m not in known]
        if unknown:
            raise InvalidRequestError(f"Unknown model(s) {unknown}. Known: {sorted(known)}.", code="unknown_model")
        if not dataset.cases:
            raise InvalidRequestError("The dataset has no cases.", code="empty_dataset")
        calls = len(versions) * len(models) * len(dataset.cases)
        if calls > MAX_CALLS_PER_RUN:
            raise InvalidRequestError(f"This run would make {calls} calls (limit {MAX_CALLS_PER_RUN}).", code="run_too_big")

        plaintext = generate_api_key()
        key = ApiKey(team_id=prompt.team_id, name="eval-run", key_prefix=display_prefix(plaintext),
                     key_hash=hash_api_key(plaintext), rpm_limit=600)
        self._session.add(key)
        await self._session.flush()
        run = EvalRun(team_id=prompt.team_id, prompt_id=prompt.id, dataset_id=dataset.id,
                      versions=sorted(set(versions)), models=list(dict.fromkeys(models)),
                      status="queued", api_key_id=key.id)
        self._session.add(run)
        await self._session.flush()
        await self._session.commit()
        await self._redis.set(run_key_name(run.id), plaintext, ex=RUN_KEY_TTL_S)
        return run

    async def get_run(self, run_id: uuid.UUID) -> EvalRun:
        run = await self._session.get(EvalRun, run_id, populate_existing=True)
        if run is None:
            raise NotFoundError("Eval run not found.", code="run_not_found")
        return run

    async def list_runs(self, prompt_id: uuid.UUID | None) -> list[EvalRun]:
        query = select(EvalRun).order_by(EvalRun.created_at.desc())
        if prompt_id:
            query = query.where(EvalRun.prompt_id == prompt_id)
        return list(await self._session.scalars(query))

    async def results(self, run_id: uuid.UUID) -> list[tuple[EvalResult, EvalCase]]:
        await self.get_run(run_id)
        rows = await self._session.execute(
            select(EvalResult, EvalCase).join(EvalCase, EvalCase.id == EvalResult.case_id)
            .where(EvalResult.run_id == run_id)
            .order_by(EvalResult.version, EvalResult.model, EvalCase.position))
        return [(result, case) for result, case in rows.all()]

    async def promote_winner(self, run_id: uuid.UUID, version: int | None = None) -> dict[str, Any]:
        """Make the winning version (or a chosen one) LIVE, with the eval numbers as the reason."""
        run = await self.get_run(run_id)
        if run.status != "done" or not run.summary:
            raise InvalidRequestError("The run hasn't finished yet.", code="run_not_done")
        chosen = version if version is not None else run.summary["winner"]["version"]
        if chosen not in run.versions:
            raise InvalidRequestError(f"Version {chosen} was not part of this run.", code="version_not_in_run")
        best = max((r for r in run.summary["rows"] if r["version"] == chosen), key=lambda r: r["accuracy"])
        others = [r for r in run.summary["rows"] if r["version"] != chosen]
        rival = max(others, key=lambda r: r["accuracy"]) if others else None
        reason = (f"eval run {str(run.id)[:8]}: v{chosen} {best['accuracy']:.0%} on {best['model']}"
                  + (f" vs v{rival['version']} {rival['accuracy']:.0%}" if rival else ""))
        prompt = await PromptService(self._session, self._redis).promote(run.prompt_id, chosen, reason)
        return {"prompt_id": str(prompt.id), "live_version": prompt.live_version, "reason": reason}

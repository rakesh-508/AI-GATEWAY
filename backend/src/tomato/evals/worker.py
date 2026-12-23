"""Eval worker: a separate background process that runs queued eval jobs.

Run:  uv run python -m tomato.evals.worker        (the gateway must be running: evals call it)

It polls Postgres every 2 s for a queued run. Several workers can run at once: FOR UPDATE SKIP LOCKED
gives each run to exactly one of them. Postgres is the job queue here: runs are rare and long, and the
run row already exists, so a separate queue would add a moving part for no gain.
"""

import asyncio
import logging

from tomato.evals.runner import EvalRunner, HttpGatewayCaller


async def main() -> None:
    from tomato.shared.config import get_settings
    from tomato.shared.db import create_engine, create_sessionmaker
    from tomato.shared.redis_client import create_redis

    settings = get_settings()
    logging.basicConfig(level=settings.log_level.upper(), format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    log = logging.getLogger("tomato.evals")
    engine = create_engine(settings.database_url)
    redis = create_redis(settings.redis_url)
    caller = HttpGatewayCaller(settings.gateway_url)
    runner = EvalRunner(create_sessionmaker(engine), redis, caller, concurrency=settings.eval_concurrency)
    log.info("eval worker started; gateway = %s", settings.gateway_url)
    try:
        await runner.requeue_stale()
        while True:
            try:
                run_id = await runner.run_once()
                if run_id:
                    log.info("finished eval run %s", run_id)
                    continue
            except Exception as error:
                log.warning("eval worker error, retrying: %s", error)
            await asyncio.sleep(2)
    finally:
        await caller.aclose()
        await redis.aclose()
        await engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())

"""Run: python -m tomato.workers.main [traces] [evals] [shadow]   (default: all three)"""

import asyncio
import logging
import signal
import sys

from ..common.pii import setup_logging
from ..common.seed import seed
from ..common.store import bootstrap, connect_pg, connect_redis
from . import evals, shadow, traces

log = logging.getLogger("tomato.worker")
JOBS = {"traces": traces.consume, "evals": evals.consume, "shadow": shadow.consume}


async def forever(name, fn, *args):
    """A worker loop never dies for good: log, wait, start again."""
    while True:
        try:
            await fn(*args)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            log.error("%s crashed (%s: %s), restarting", name, type(e).__name__, e)
            await asyncio.sleep(3)


async def run(names: list[str]):
    pg, redis = await connect_pg(1, 8), connect_redis()
    await bootstrap(pg)
    await seed(pg)
    tasks = [asyncio.create_task(forever(n, JOBS[n], pg, redis)) for n in names]
    if "traces" in names:
        tasks.append(asyncio.create_task(forever("janitor", traces.janitor, pg)))
    log.info("workers running: %s", ", ".join(names))
    try:
        await asyncio.gather(*tasks)
    finally:
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await redis.aclose()
        await pg.close()


async def main():
    setup_logging()
    task = asyncio.create_task(run(sys.argv[1:] or list(JOBS)))
    for s in (signal.SIGTERM, signal.SIGINT):
        asyncio.get_running_loop().add_signal_handler(s, task.cancel)
    try:
        await task
    except asyncio.CancelledError:
        pass


if __name__ == "__main__":
    asyncio.run(main())

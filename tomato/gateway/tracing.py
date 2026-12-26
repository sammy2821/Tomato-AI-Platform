"""Hot-path side of the trace pipeline: put_nowait into a bounded in-process queue, nothing else.

A background task ships batches to a Redis Stream; the trace worker writes them to Postgres. If Redis is
slow or down the queue fills and traces are DROPPED and counted: a request never waits for telemetry.
"""

import asyncio
import logging

import orjson

from ..common.store import SHADOW_STREAM, TRACE_STREAM

log = logging.getLogger("tomato.tracing")
STREAM_MAXLEN = 100_000


class Tracer:
    def __init__(self, redis, maxsize=20_000):
        self.redis = redis
        self.q: asyncio.Queue = asyncio.Queue(maxsize)
        self.dropped = 0

    def emit(self, record: dict, stream: str = TRACE_STREAM):
        try:
            self.q.put_nowait((stream, orjson.dumps(record, default=str)))
        except asyncio.QueueFull:
            self.dropped += 1

    def shadow(self, job: dict):
        self.emit(job, SHADOW_STREAM)

    async def run(self):
        while True:
            batch = [await self.q.get()]
            while len(batch) < 200 and not self.q.empty():
                batch.append(self.q.get_nowait())
            await self._ship(batch)

    async def _ship(self, batch, attempts=5):
        for i in range(attempts):
            try:
                async with self.redis.pipeline(transaction=False) as p:
                    for stream, data in batch:
                        p.xadd(stream, {"d": data}, maxlen=STREAM_MAXLEN if stream == TRACE_STREAM else 5000, approximate=True)
                    await p.execute()
                return
            except Exception as e:
                log.warning("trace ship failed (%s), attempt %d", type(e).__name__, i + 1)
                await asyncio.sleep(min(2**i * 0.2, 3))
        self.dropped += len(batch)

    async def flush(self):
        batch = []
        while not self.q.empty():
            batch.append(self.q.get_nowait())
        if batch:
            await self._ship(batch, attempts=1)

"""Shadow worker: replays sampled (already redacted) requests against a candidate model and stores both answers.

Runs entirely off the hot path. Shadow spend is recorded here and is not charged to the team's budget.
"""

import asyncio
import logging
import os
import time
import uuid

import orjson
from redis.exceptions import ResponseError

from ..common.config import settings
from ..common.embeddings import embed
from ..common.pii import redact
from ..common.store import SHADOW_STREAM
from ..gateway import providers
from ..gateway.errors import ProviderError
from ..gateway.pipeline import Ctx
from ..gateway.state import State

log = logging.getLogger("tomato.shadow")
GROUP = "shadow-runners"


async def run_one(pg, state: State, client, job: dict):
    cat = await state.catalog()
    model = cat["models"].get(job["shadow_model"])
    if not model:
        return
    row = dict(output=None, ms=None, inr=None, sim=None, error=None)
    t = time.perf_counter()
    try:
        provider = cat["providers"][model["provider"]]
        r = await providers.complete(
            client, provider, providers.build_payload(job["body"], model, provider["dialect"], False, False), settings.request_timeout
        )
        row["ms"] = (time.perf_counter() - t) * 1000
        row["output"] = redact(r["choices"][0]["message"]["content"] or "")
        meter = Ctx({"team": {"id": None}, "key_id": None}, {})
        meter.add_usage(model, r["usage"], 0, row["output"])
        row["inr"] = meter.cost_inr
        if row["output"] and job["primary_output"]:
            row["sim"] = float(await embed(row["output"][:2000]) @ await embed(job["primary_output"][:2000]))
    except ProviderError as e:
        row["error"] = f"{e.kind}: {redact(e.message)}"[:300]
    await pg.execute(
        "INSERT INTO shadow_results (id, route, primary_model, shadow_model, primary_output, shadow_output, primary_ms, shadow_ms, "
        "primary_inr, shadow_inr, similarity, error) VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12) ON CONFLICT DO NOTHING",
        uuid.UUID(job["id"]), job["route"], job["primary_model"], model["id"], redact(job["primary_output"])[:4000], (row["output"] or "")[:4000],
        job["primary_ms"], row["ms"], job["primary_inr"], row["inr"], row["sim"], row["error"],
    )  # fmt: skip


async def consume(pg, redis):
    try:
        await redis.xgroup_create(SHADOW_STREAM, GROUP, id="0", mkstream=True)
    except ResponseError as e:
        if "BUSYGROUP" not in str(e):
            raise
    state, client = State(pg, redis), providers.make_client()
    while True:
        resp = await redis.xreadgroup(GROUP, f"w{os.getpid()}", {SHADOW_STREAM: ">"}, count=4, block=5000)
        entries = resp[0][1] if resp else []
        # Best effort by design: acknowledge first, a lost shadow sample costs nothing.
        if entries:
            await redis.xack(SHADOW_STREAM, GROUP, *[i for i, _ in entries])
            res = await asyncio.gather(*(run_one(pg, state, client, orjson.loads(f[b"d"])) for _, f in entries), return_exceptions=True)
            for e in res:
                if isinstance(e, Exception):
                    log.warning("shadow job failed: %s", type(e).__name__)

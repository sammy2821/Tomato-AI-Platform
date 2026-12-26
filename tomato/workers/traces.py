"""Trace worker: Redis Stream -> Postgres. At-least-once delivery, idempotent insert, daily usage rollup."""

import asyncio
import logging
import os
import socket
import uuid
from collections import defaultdict
from datetime import datetime

import orjson
from redis.exceptions import ResponseError

from ..common.config import IST, settings
from ..common.store import TRACE_STREAM

log = logging.getLogger("tomato.traces")
GROUP = "trace-writers"
COLS = (
    "id ts team_id team key_id kind session_id route policy requested_model provider model status error_code stream prompt_tokens "
    "completion_tokens total_tokens usage_estimated cost_inr saved_inr latency_ms ttft_ms overhead_ms cache cache_similarity fallback "
    "attempts chaos pii schema_repaired prompt_name prompt_version ab_variant request response"
).split()
UUIDS = {"id", "team_id", "key_id"}


def _row(t: dict) -> tuple:
    out = []
    for c in COLS:
        v = t.get(c)
        if c in UUIDS and v:
            v = uuid.UUID(v)
        elif c == "ts":
            v = datetime.fromisoformat(v)
        elif isinstance(v, str):
            v = v.replace("\x00", "")  # Postgres text cannot hold NUL
        out.append(v)
    return tuple(out)


def _strip_nul(v):
    if isinstance(v, str):
        return v.replace("\x00", "")
    if isinstance(v, list):
        return [_strip_nul(x) for x in v]
    if isinstance(v, dict):
        return {_strip_nul(k): _strip_nul(x) for k, x in v.items()}
    return v


INSERT = (
    f"INSERT INTO traces ({','.join(COLS)}) VALUES ({','.join(f'${i + 1}' for i in range(len(COLS)))}) "
    "ON CONFLICT (id) DO NOTHING RETURNING 1"
)


async def write_batch(pg, records: list[dict]):
    async with pg.acquire() as c, c.transaction():
        usage = defaultdict(lambda: [0, 0, 0.0])
        for t in records:
            if t.get("type") == "feedback":
                await c.execute(
                    "UPDATE traces SET feedback=$1 WHERE id=$2 AND team_id=$3", t["score"], uuid.UUID(t["trace_id"]), uuid.UUID(t["team_id"])
                )
                continue
            t["request"] = _strip_nul(t.get("request"))
            t["attempts"] = _strip_nul(t.get("attempts") or [])
            t["pii"] = t.get("pii") or {}
            # Roll up only rows that are new, so a redelivered batch cannot double-count spend.
            if await c.fetchval(INSERT, *_row(t)) and t.get("model") and t["cache"] != "hit":
                day = datetime.fromisoformat(t["ts"]).astimezone(IST).date()
                u = usage[(day, uuid.UUID(t["team_id"]), t["team"], t["provider"], t["model"])]
                u[0] += 1
                u[1] += t["total_tokens"]
                u[2] += t["cost_inr"]
        for k, u in sorted(usage.items(), key=lambda kv: tuple(map(str, kv[0]))):
            await c.execute(
                "INSERT INTO usage_daily (day, team_id, team, provider, model, requests, tokens, cost_inr) VALUES ($1,$2,$3,$4,$5,$6,$7,$8) "
                "ON CONFLICT (day, team_id, provider, model) DO UPDATE SET requests = usage_daily.requests + EXCLUDED.requests, "
                "tokens = usage_daily.tokens + EXCLUDED.tokens, cost_inr = usage_daily.cost_inr + EXCLUDED.cost_inr",
                *k, *u,
            )  # fmt: skip


async def consume(pg, redis):
    me = f"{socket.gethostname()}-{os.getpid()}"
    try:
        await redis.xgroup_create(TRACE_STREAM, GROUP, id="0", mkstream=True)
    except ResponseError as e:
        if "BUSYGROUP" not in str(e):
            raise
    next_claim = 0.0
    loop = asyncio.get_running_loop()
    while True:
        entries = []
        if loop.time() > next_claim:  # adopt messages a crashed worker never acknowledged
            entries = (await redis.xautoclaim(TRACE_STREAM, GROUP, me, min_idle_time=60_000, count=100))[1]
            next_claim = loop.time() + 30
        if not entries:
            resp = await redis.xreadgroup(GROUP, me, {TRACE_STREAM: ">"}, count=200, block=2000)
            entries = resp[0][1] if resp else []
        if not entries:
            continue
        records = [orjson.loads(f[b"d"]) for _, f in entries if f]
        try:
            await write_batch(pg, records)
        except (OSError, TimeoutError):
            raise  # Postgres unreachable: leave unacknowledged and retry
        except Exception:
            log.exception("batch failed, isolating the bad record")
            for r in records:
                try:
                    await write_batch(pg, [r])
                except Exception as e:
                    log.error("dropping unwritable trace %s: %s", r.get("id"), type(e).__name__)
        ids = [i for i, _ in entries]
        await redis.xack(TRACE_STREAM, GROUP, *ids)
        await redis.xdel(TRACE_STREAM, *ids)


async def janitor(pg):
    while True:
        await pg.execute("DELETE FROM traces WHERE ts < now() - make_interval(days => $1)", settings.trace_retention_days)
        await pg.execute("DELETE FROM shadow_results WHERE ts < now() - make_interval(days => $1)", settings.trace_retention_days)
        await pg.execute("DELETE FROM semantic_cache WHERE expires_at < now()")
        await asyncio.sleep(3600)

"""Eval runner: every (prompt version x model x dataset item), sent through the gateway like any other client.

Requests pin the model (no fallback) and skip the cache, so a cell measures exactly what it claims to.
"""

import asyncio
import json
import logging
import statistics
import time
import uuid

import httpx

from ..common.config import internal_key, settings
from ..common.store import EVAL_WAKE

log = logging.getLogger("tomato.evals")
STALE = "interval '2 minutes'"


def score_exact(expected: str, output: str) -> float:
    norm = lambda s: s.strip().strip(".!\"'`*").strip().lower()  # noqa: E731
    return float(norm(output) == norm(expected))


async def score(scorer: str, expected: str, output: str, ask) -> float:
    if scorer == "contains":
        return float(expected.lower() in output.lower())
    if scorer.startswith("json_field:"):
        try:
            return score_exact(str(expected), str(json.loads(output).get(scorer.split(":", 1)[1])))
        except (ValueError, AttributeError):
            return 0.0
    if scorer == "llm_judge":
        reply = await ask(
            "Grade the answer against the reference. Reply with one word, PASS if it has the same meaning and no contradictions, otherwise FAIL.\n"
            f"<reference>{expected}</reference>\n<answer>{output}</answer>"
        )
        return float("PASS" in reply.upper())
    return score_exact(expected, output)


def p95(xs):
    xs = sorted(xs)
    return xs[min(len(xs) - 1, int(0.95 * len(xs)))] if xs else None


class Runner:
    def __init__(self, pg):
        self.pg = pg
        self.http = httpx.AsyncClient(
            base_url=settings.gateway_url, timeout=90, headers={"Authorization": f"Bearer {internal_key('evals')}", "X-Tomato-Cache": "off"}
        )

    async def chat(self, body: dict, headers: dict | None = None) -> httpx.Response:
        """Free-tier providers rate limit often. A 429 is not a quality signal, so wait and try again."""
        for i in range(6):
            r = await self.http.post("/v1/chat/completions", json=body, headers=headers or {})
            if r.status_code not in (429, 503) or r.json()["error"]["code"] == "budget_exceeded" or i == 5:
                return r
            await asyncio.sleep(min(float(r.headers.get("retry-after", 5)), 45) + i)
        raise AssertionError

    async def ask(self, text: str) -> str:
        r = await self.chat({"model": "best-quality", "messages": [{"role": "user", "content": text}], "max_tokens": 400})
        r.raise_for_status()
        return r.json()["choices"][0]["message"]["content"]

    async def claim(self):
        return await self.pg.fetchrow(
            f"UPDATE eval_runs SET status='running', heartbeat=now() WHERE id = (SELECT id FROM eval_runs WHERE status='queued' "
            f"OR (status='running' AND heartbeat < now() - {STALE}) ORDER BY created_at FOR UPDATE SKIP LOCKED LIMIT 1) RETURNING *"
        )

    async def execute(self, run):
        ds = await self.pg.fetchrow("SELECT * FROM datasets WHERE name=$1", run["dataset"])
        if not ds:
            raise ValueError(f"dataset '{run['dataset']}' no longer exists")
        cells = [(v, m, i) for i in range(len(ds["items"])) for v in run["versions"] for m in run["models"]]
        await self.pg.execute("UPDATE eval_runs SET total=$2 WHERE id=$1", run["id"], len(cells))
        have = {(r["version"], r["model"], r["item"]) for r in await self.pg.fetch("SELECT version, model, item FROM eval_results WHERE run_id=$1", run["id"])}
        sem = asyncio.Semaphore(3)

        async def cell(v, m, i):
            async with sem:
                await self.cell(run, ds, v, m, i)
                await self.pg.execute("UPDATE eval_runs SET done=(SELECT count(*) FROM eval_results WHERE run_id=$1), heartbeat=now() WHERE id=$1", run["id"])

        async def beat():
            while True:
                await asyncio.sleep(20)
                await self.pg.execute("UPDATE eval_runs SET heartbeat=now() WHERE id=$1", run["id"])

        hb = asyncio.create_task(beat())
        try:
            await asyncio.gather(*(cell(*c) for c in cells if c not in have))  # resumes a run whose worker died
        finally:
            hb.cancel()
        await self.pg.execute(
            "UPDATE eval_runs SET status='done', done=total, finished_at=now(), summary=$2 WHERE id=$1", run["id"], await self.summarise(run["id"])
        )

    async def cell(self, run, ds, version, model, i):
        item = ds["items"][i]
        out = dict(output=None, score=None, ms=None, inr=None, tokens=None, trace=None, error=None)
        body = {"model": model, "prompt": {"name": run["prompt"], "version": version, "variables": item.get("variables") or {}}, "temperature": 0}
        t = time.perf_counter()
        try:
            r = await self.chat(body, {"X-Tomato-No-Fallback": "true", "X-Tomato-Session": f"eval-{run['id']}"})
            if r.status_code != 200:
                raise RuntimeError(r.json()["error"]["message"])
            d = r.json()
            out["output"] = d["choices"][0]["message"]["content"] or ""
            # Provider time only: our own waits on rate limits are not the model's latency.
            out["ms"] = r.elapsed.total_seconds() * 1000 or (time.perf_counter() - t) * 1000
            out["tokens"], out["trace"] = d["usage"]["total_tokens"], uuid.UUID(r.headers["x-tomato-trace-id"])
            m = await self.pg.fetchrow("SELECT input_usd, output_usd FROM models WHERE id=$1", model)
            u = d["usage"]
            billed = max(u["completion_tokens"], u["total_tokens"] - u["prompt_tokens"])
            out["inr"] = (m["input_usd"] * u["prompt_tokens"] + m["output_usd"] * billed) / 1e6 * settings.usd_inr
            out["score"] = await score(ds["scorer"], str(item["expected"]), out["output"], self.ask)
        except Exception as e:
            out["error"] = (str(e) or type(e).__name__)[:300]
        await self.pg.execute(
            "INSERT INTO eval_results (run_id, version, model, item, expected, output, score, latency_ms, cost_inr, tokens, trace_id, error) "
            "VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12) ON CONFLICT DO NOTHING",
            run["id"], version, model, i, str(item["expected"]), out["output"], out["score"], out["ms"], out["inr"], out["tokens"], out["trace"], out["error"],
        )  # fmt: skip

    async def summarise(self, run_id) -> dict:
        groups: dict[tuple, list] = {}
        for r in await self.pg.fetch("SELECT * FROM eval_results WHERE run_id=$1", run_id):
            groups.setdefault((r["version"], r["model"]), []).append(r)
        cells = []
        for (v, m), rows in sorted(groups.items()):
            ok = [r for r in rows if r["error"] is None]
            lat = [r["latency_ms"] for r in ok]
            cells.append({
                "version": v, "model": m, "n": len(ok), "errors": len(rows) - len(ok),
                "accuracy": statistics.fmean(r["score"] for r in ok) if ok else None,
                "latency_p50_ms": statistics.median(lat) if lat else None, "latency_p95_ms": p95(lat),
                "cost_inr_per_1k": statistics.fmean(r["cost_inr"] for r in ok) * 1000 if ok else None,
            })  # fmt: skip
        by_version = {}
        for c in cells:
            if c["accuracy"] is not None:
                by_version.setdefault(c["version"], []).append(c["accuracy"])
        means = {v: statistics.fmean(a) for v, a in by_version.items()}
        return {"cells": cells, "version_accuracy": {str(k): v for k, v in means.items()}, "best_version": max(means, key=means.get) if means else None}


async def consume(pg, redis):
    """Woken through Redis. Postgres is polled only every 30 minutes, to pick up runs whose worker died."""
    runner = Runner(pg)
    while True:
        run = await runner.claim()
        if not run:
            idle_until = time.monotonic() + 1800
            while time.monotonic() < idle_until and not await redis.blpop([EVAL_WAKE], timeout=5):
                pass
            continue
        log.info("eval run %s started", run["id"])
        try:
            await runner.execute(run)
        except (OSError, TimeoutError):
            raise  # infrastructure trouble: the run is reclaimed after its heartbeat goes stale
        except Exception as e:
            log.exception("eval run failed")
            await pg.execute("UPDATE eval_runs SET status='failed', error=$2, finished_at=now() WHERE id=$1", run["id"], str(e)[:500])

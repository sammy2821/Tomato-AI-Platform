"""Read-only reporting queries shared by the dashboard and the MCP server."""

import time
from datetime import date, datetime, timedelta

from ..common.config import IST


def _rows(rs):
    return [dict(r) for r in rs]


def today() -> date:
    return datetime.now(IST).date()


async def spend_by_team(pg, start: date, end: date) -> list[dict]:
    """Inclusive IST days, from the durable ledger."""
    return _rows(await pg.fetch(
        "SELECT team, sum(requests)::bigint requests, sum(tokens)::bigint tokens, sum(cost_inr) cost_inr FROM usage_daily "
        "WHERE day BETWEEN $1 AND $2 GROUP BY team ORDER BY cost_inr DESC", start, end,
    ))  # fmt: skip


async def daily_spend(pg, days: int) -> list[dict]:
    return _rows(await pg.fetch(
        "SELECT day, team, sum(cost_inr) cost_inr, sum(tokens)::bigint tokens FROM usage_daily WHERE day > $1 GROUP BY day, team ORDER BY day",
        today() - timedelta(days=days),
    ))  # fmt: skip


_AGG = """count(*)::int requests,
  percentile_cont(0.5) WITHIN GROUP (ORDER BY latency_ms) FILTER (WHERE status = 200) p50_ms,
  percentile_cont(0.95) WITHIN GROUP (ORDER BY latency_ms) FILTER (WHERE status = 200) p95_ms,
  avg((status >= 500)::int)::float error_rate,
  avg((status = 429)::int)::float limited_rate"""


async def overview(pg, hours: int, team: str | None = None) -> dict:
    where = "ts > now() - make_interval(hours => $1) AND kind = 'chat' AND ($2::text IS NULL OR team = $2)"
    cost_where = "ts > now() - make_interval(hours => $1) AND ($2::text IS NULL OR team = $2)"  # includes guardrail calls
    step = 300 if hours <= 6 else 3600 if hours <= 72 else 21600
    totals = dict(await pg.fetchrow(
        f"SELECT {_AGG}, avg(fallback::int)::float fallback_rate, "
        "percentile_cont(0.95) WITHIN GROUP (ORDER BY overhead_ms) overhead_p95_ms, "
        "count(*) FILTER (WHERE cache='hit')::int cache_hits, count(*) FILTER (WHERE cache IN ('hit','miss'))::int cache_lookups, "
        "coalesce(sum(saved_inr),0) saved_inr, count(*) FILTER (WHERE pii <> '{}'::jsonb)::int redacted "
        f"FROM traces WHERE {where}", hours, team,
    ))  # fmt: skip
    totals |= dict(await pg.fetchrow(
        f"SELECT coalesce(sum(cost_inr),0) cost_inr, coalesce(sum(total_tokens),0)::bigint tokens FROM traces WHERE {cost_where}", hours, team
    ))  # fmt: skip
    totals["cache_hit_rate"] = totals["cache_hits"] / totals["cache_lookups"] if totals["cache_lookups"] else None
    series = await pg.fetch(
        f"SELECT to_timestamp(floor(extract(epoch FROM ts) / $3) * $3) AS t, {_AGG}, sum(cost_inr) cost_inr FROM traces WHERE {where} GROUP BY 1 ORDER BY 1",
        hours, team, step,
    )  # fmt: skip
    by_team = await pg.fetch(
        f"SELECT team, {_AGG}, count(*) FILTER (WHERE cache='hit')::int cache_hits, count(*) FILTER (WHERE cache IN ('hit','miss'))::int cache_lookups "
        f"FROM traces WHERE {where} GROUP BY team", hours, team,
    )  # fmt: skip
    spend = {r["team"]: r for r in await pg.fetch(
        f"SELECT team, sum(cost_inr) cost_inr, sum(total_tokens)::bigint tokens FROM traces WHERE {cost_where} GROUP BY team", hours, team)}  # fmt: skip
    teams = [{**dict(r), "cost_inr": spend[r["team"]]["cost_inr"], "tokens": spend[r["team"]]["tokens"]} for r in by_team]
    by_model = await pg.fetch(
        f"SELECT model, provider, {_AGG}, percentile_cont(0.5) WITHIN GROUP (ORDER BY ttft_ms) ttft_p50_ms, sum(cost_inr) cost_inr "
        f"FROM traces WHERE {where} AND model IS NOT NULL GROUP BY model, provider ORDER BY requests DESC", hours, team,
    )  # fmt: skip
    return {
        "hours": hours, "step_s": step, "totals": totals, "series": _rows(series),
        "teams": sorted(teams, key=lambda t: -t["cost_inr"]), "models": _rows(by_model),
    }  # fmt: skip


async def breakers(redis) -> list[dict]:
    out, now = [], time.time() * 1000
    async for key in redis.scan_iter("cb:live:*", count=500):
        h = {k.decode(): v.decode() for k, v in (await redis.hgetall(key)).items()}
        state = h.get("state", "closed")
        until = float(h.get("open_until", 0))
        if state == "open" and until < now:
            state = "half_open"  # the next request will probe
        out.append({
            "model": key.decode()[8:], "state": state, "trips": int(h.get("trips", 0)),
            "reopens_in_s": max(0, round((until - now) / 1000)) if state == "open" else 0,
            "recent_failures": sum(int(v) for k, v in h.items() if k.startswith("f:")),
        })  # fmt: skip
    return sorted(out, key=lambda b: b["model"])


async def ab_report(pg, hours: int) -> list[dict]:
    return _rows(await pg.fetch(
        f"SELECT route, ab_variant variant, {_AGG}, avg(cost_inr) * 1000 cost_inr_per_1k, avg(completion_tokens)::float avg_output_tokens, "
        "count(feedback)::int ratings, avg((feedback = 1)::int) FILTER (WHERE feedback IS NOT NULL)::float positive_rate "
        "FROM traces WHERE ab_variant IS NOT NULL AND cache <> 'hit' AND ts > now() - make_interval(hours => $1) GROUP BY 1,2 ORDER BY 1,2", hours,
    ))  # fmt: skip


async def shadow_report(pg, hours: int) -> dict:
    groups = await pg.fetch(
        "SELECT route, primary_model, shadow_model, count(*)::int samples, count(error)::int errors, "
        "percentile_cont(0.5) WITHIN GROUP (ORDER BY primary_ms) primary_p50_ms, percentile_cont(0.5) WITHIN GROUP (ORDER BY shadow_ms) shadow_p50_ms, "
        "avg(primary_inr) FILTER (WHERE error IS NULL) * 1000 primary_inr_per_1k, avg(shadow_inr) * 1000 shadow_inr_per_1k, avg(similarity) similarity, "
        "avg((similarity >= 0.8)::int)::float agreement "
        "FROM shadow_results WHERE ts > now() - make_interval(hours => $1) GROUP BY 1,2,3 ORDER BY samples DESC", hours,
    )  # fmt: skip
    # Lowest similarity first: the disagreements are what a human should read.
    worst = await pg.fetch(
        "SELECT * FROM shadow_results WHERE ts > now() - make_interval(hours => $1) ORDER BY similarity ASC NULLS FIRST LIMIT 20", hours
    )
    return {"groups": _rows(groups), "samples": _rows(worst)}

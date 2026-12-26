"""Per-key request rate and per-team budgets.

Admission is one atomic Lua call. Budget rule: admit while spent + in-flight reservations < budget, then
settle with the provider's own token counts. Reserving the estimate of running requests is what stops 50
parallel calls from all squeezing through the last rupee; at most one request can overshoot.
"""

import logging
import time
from dataclasses import dataclass
from datetime import datetime, timedelta

from redis.exceptions import RedisError

from ..common.config import IST
from ..common.store import ADMIT_LUA, SETTLE_LUA
from .errors import ApiError

log = logging.getLogger("tomato.limits")
MICRO = 1_000_000


def period_start(period: str) -> datetime:
    now = datetime.now(IST).replace(hour=0, minute=0, second=0, microsecond=0)
    return now if period == "daily" else now.replace(day=1)


def period_end(period: str) -> datetime:
    s = period_start(period)
    return s + timedelta(days=1) if period == "daily" else (s + timedelta(days=32)).replace(day=1)


def spend_key(team_id, period: str) -> str:
    return f"spend:{team_id}:{period}:{period_start(period):%Y%m%d}"


@dataclass
class Reservation:
    spend_key: str
    resv_key: str
    member: str
    ttl_s: int


class Limits:
    def __init__(self, redis, pg):
        self.redis, self.pg = redis, pg
        self._admit = redis.register_script(ADMIT_LUA)
        self._settle = redis.register_script(SETTLE_LUA)

    async def hydrate(self, team_id, period: str, key: str):
        """Counters missing (new period, or Redis lost its data): rebuild from the durable ledger."""
        row = await self.pg.fetchrow(
            "SELECT coalesce(sum(cost_inr),0) c, coalesce(sum(tokens),0) t FROM usage_daily WHERE team_id=$1 AND day >= $2",
            team_id, period_start(period).date(),
        )  # fmt: skip
        async with self.redis.pipeline(transaction=True) as p:
            p.hsetnx(key, "cost", row["c"] * MICRO)
            p.hsetnx(key, "tokens", int(row["t"]))
            p.expire(key, self._ttl(period))
            await p.execute()

    @staticmethod
    def _ttl(period: str) -> int:
        return int((period_end(period) - datetime.now(IST)).total_seconds()) + 3600

    async def admit(self, team, key_id, rpm: int, request_id: str, est_inr: float, est_tokens: int) -> Reservation | None:
        skey, rkey = spend_key(team["id"], team["budget_period"]), f"resv:{team['id']}"
        est_micro = max(int(est_inr * MICRO), 0)
        args = [
            int(time.time() * 1000), request_id, rpm,
            -1 if team["budget_inr"] is None else team["budget_inr"] * MICRO,
            -1 if team["budget_tokens"] is None else team["budget_tokens"],
            est_micro, est_tokens, 180_000,
        ]  # fmt: skip
        try:
            for _ in range(2):
                code, a, b = (x.decode() for x in await self._admit(keys=[f"rpm:{key_id}", skey, rkey], args=args))
                if code != "hydrate":
                    break
                await self.hydrate(team["id"], team["budget_period"], skey)
        except (RedisError, OSError) as e:
            # Availability over strictness: a Redis outage must not take customer support down with it.
            log.error("limits unavailable, admitting: %s", type(e).__name__)
            return None

        if code == "rpm":
            wait = max(1, int(float(a) / 1000 + 0.999))
            raise ApiError(
                429, f"Rate limit reached: {rpm} requests per minute for this API key. Retry in {wait}s.",
                "rate_limit_exceeded", "rate_limit_error",
                {"Retry-After": str(wait), "x-ratelimit-limit-requests": str(rpm), "x-ratelimit-remaining-requests": "0"},
            )  # fmt: skip
        if code in ("cost", "tokens"):
            resets = period_end(team["budget_period"])
            spent, held = float(a), float(b)
            if code == "cost":
                what = f"₹{team['budget_inr']:g} {team['budget_period']} budget (₹{spent / MICRO:.4f} spent, ₹{held / MICRO:.4f} reserved by running requests)"
            else:
                what = f"{team['budget_tokens']} token {team['budget_period']} budget ({int(spent)} used, {int(held)} reserved by running requests)"
            only_held = held > 0 and spent < (team["budget_inr"] * MICRO if code == "cost" else team["budget_tokens"])
            wait = 2 if only_held else int((resets - datetime.now(IST)).total_seconds())
            raise ApiError(
                429, f"Budget exceeded: team '{team['name']}' has used its {what}. Resets {resets:%d %b %Y %H:%M} IST.",
                "budget_exceeded", "insufficient_quota", {"Retry-After": str(wait)},
            )  # fmt: skip
        return Reservation(skey, rkey, f"{request_id}|{est_micro}|{est_tokens}", self._ttl(team["budget_period"]))

    async def settle(self, r: Reservation | None, cost_inr: float, tokens: int):
        if r is None:
            return
        try:
            await self._settle(keys=[r.spend_key, r.resv_key], args=[r.member, f"{cost_inr * MICRO:.3f}", tokens, r.ttl_s])
        except (RedisError, OSError) as e:
            log.error("could not settle usage (ledger in Postgres still records it): %s", type(e).__name__)

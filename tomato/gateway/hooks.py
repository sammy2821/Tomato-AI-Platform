"""Test hooks for the evaluation suite. Mounted only when EVAL_HOOKS_ENABLED=true."""

import secrets

from fastapi import APIRouter, Request

from ..common.config import hash_key, settings
from .errors import ApiError

router = APIRouter(prefix="/api/eval")


def new_key() -> str:
    return "tk_" + secrets.token_urlsafe(30)


@router.get("/providers")
async def providers(request: Request):
    cat = await request.app.state.gw.state.catalog()
    used = {m["provider"] for m in cat["models"].values()}
    return {"providers": sorted(p for p in cat["providers"] if p in used)}


@router.post("/team")
async def create_team(request: Request):
    raw = await request.body()
    try:
        b = (await request.json()) if raw.strip() else {}
    except ValueError:
        raise ApiError(400, "Body must be JSON.", "invalid_request") from None
    if not isinstance(b, dict):
        raise ApiError(400, "Body must be a JSON object.", "invalid_request")

    def num(name, kind):
        v = b.get(name)
        if v is None:
            return None
        if isinstance(v, bool) or not isinstance(v, int | float) or v < 0 or v > 1e9:
            raise ApiError(400, f"'{name}' must be a non-negative number.", "invalid_request", param=name)
        return kind(v)

    rpm, budget = num("rpm", int), num("budget_inr", float)
    topics = b.get("blocked_topics") or []
    topics = [topics] if isinstance(topics, str) else topics
    if not isinstance(topics, list) or not all(isinstance(t, str) for t in topics) or len(topics) > 50:
        raise ApiError(400, "'blocked_topics' must be an array of strings.", "invalid_request", param="blocked_topics")

    gw = request.app.state.gw
    n = await gw.redis.incr("hook:teams")
    if n == 1:
        await gw.redis.expire("hook:teams", 3600)
    if n > settings.eval_hook_max_teams_per_hour:
        raise ApiError(429, "Too many eval teams created this hour.", "rate_limit_exceeded", "rate_limit_error", {"Retry-After": "600"})

    key = new_key()
    name = "eval-" + secrets.token_hex(4)
    async with gw.pg.acquire() as c, c.transaction():
        tid = await c.fetchval(
            "INSERT INTO teams (name, source, rpm, budget_inr, blocked_topics) VALUES ($1,'eval-hook',$2,$3,$4) RETURNING id",
            name, 600 if rpm is None else rpm, 25.0 if budget is None else budget, [t.strip()[:200] for t in topics if t.strip()],
        )  # fmt: skip
        await c.execute("INSERT INTO api_keys (team_id, prefix, key_hash) VALUES ($1,$2,$3)", tid, key[:10], hash_key(key))
    return {"api_key": key, "team": name}

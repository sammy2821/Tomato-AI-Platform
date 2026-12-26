"""MCP server over the platform (Streamable HTTP at /mcp). Read-only tools, bearer-token protected.

Try: "which team spent the most yesterday?"  Run: uvicorn tomato.mcp_server:app
"""

import contextlib
import hmac
from datetime import date, timedelta
from typing import Any

from mcp.server.mcpserver import MCPServer
from mcp.server.transport_security import TransportSecuritySettings
from starlette.responses import JSONResponse

from .common.config import settings
from .common.pii import setup_logging
from .common.store import connect_pg, connect_redis
from .control import stats

mcp = MCPServer(
    "tomato-ai-platform",
    instructions="Usage, spend, reliability and eval data for Tomato's internal AI platform. Amounts are INR; days are Indian Standard Time.",
)
db: dict = {}


def _day(s: str) -> date:
    s = s.strip().lower()
    if s in ("today", "yesterday"):
        return stats.today() - timedelta(days=s == "yesterday")
    return date.fromisoformat(s)


def _round(rows: list[dict]) -> list[dict]:
    return [{k: round(v, 4) if isinstance(v, float) else v for k, v in r.items()} for r in rows]


@mcp.tool()
async def spend_by_team(start: str = "yesterday", end: str = "") -> dict[str, Any]:
    """Spend, tokens and requests per team, highest spend first. Days are 'today', 'yesterday' or YYYY-MM-DD; `end` defaults to `start`."""
    a = _day(start)
    b = _day(end) if end else a
    rows = _round(await stats.spend_by_team(db["pg"], a, b))
    return {"from": str(a), "to": str(b), "top_team": rows[0]["team"] if rows else None, "total_inr": round(sum(r["cost_inr"] for r in rows), 4), "teams": rows}


@mcp.tool()
async def platform_health(hours: int = 24, team: str = "") -> dict[str, Any]:
    """Latency p50/p95, error rate, fallback rate, cache hit rate and spend for the last N hours, overall and per model. Optionally for one team."""
    o = await stats.overview(db["pg"], max(1, min(hours, 1080)), team or None)
    return {"hours": o["hours"], "totals": _round([o["totals"]])[0], "models": _round(o["models"])}


@mcp.tool()
async def circuit_breakers() -> list[dict[str, Any]]:
    """Models whose circuit breaker has recent activity, with state closed, open or half_open."""
    return await stats.breakers(db["redis"])


@mcp.tool()
async def team_budgets() -> list[dict[str, Any]]:
    """Every team's budget, period, rate limit and blocked topics."""
    rows = await db["pg"].fetch(
        "SELECT name, rpm, budget_inr, budget_tokens, budget_period, default_route, blocked_topics, disabled FROM teams WHERE source <> 'eval-hook' ORDER BY name"
    )
    return [dict(r) for r in rows]


@mcp.tool()
async def recent_failures(limit: int = 20) -> list[dict[str, Any]]:
    """Latest failed or rejected requests with their error code. Contents are not included."""
    rows = await db["pg"].fetch(
        "SELECT id::text, ts::text, team, model, status, error_code FROM traces WHERE status >= 400 ORDER BY ts DESC LIMIT $1", max(1, min(limit, 100))
    )
    return [dict(r) for r in rows]


@mcp.tool()
async def live_prompts() -> list[dict[str, Any]]:
    """Which version of each prompt is in production, how many versions exist, and who promoted it last."""
    rows = await db["pg"].fetch(
        "SELECT p.name, p.production_version, (SELECT count(*)::int FROM prompt_versions v WHERE v.prompt = p.name) versions, "
        "a.actor last_promoted_by, a.ts::text last_promoted_at FROM prompts p LEFT JOIN LATERAL "
        "(SELECT actor, ts FROM audit_log WHERE action='prompt.promote' AND target = p.name ORDER BY id DESC LIMIT 1) a ON true ORDER BY p.name"
    )
    return [dict(r) for r in rows]


@mcp.tool()
async def eval_results(prompt: str = "", limit: int = 5) -> list[dict[str, Any]]:
    """Latest finished eval runs: accuracy, latency and cost for each prompt version and model."""
    rows = await db["pg"].fetch(
        "SELECT id::text, prompt, dataset, finished_at::text, summary FROM eval_runs WHERE status='done' AND ($1 = '' OR prompt = $1) ORDER BY created_at DESC LIMIT $2",
        prompt, max(1, min(limit, 20)),
    )  # fmt: skip
    return [dict(r) for r in rows]


# Host checks guard unauthenticated localhost servers against DNS rebinding; here every call needs the bearer token.
_http = mcp.streamable_http_app(
    stateless_http=True, json_response=True, transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False)
)


class App:
    """Bearer auth in front of the MCP transport, plus startup and shutdown of our connections."""

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http" and scope["path"] != "/healthz":
            got = dict(scope["headers"]).get(b"authorization", b"").decode("latin-1").encode()
            if not settings.mcp_token or not hmac.compare_digest(got, f"Bearer {settings.mcp_token}".encode()):
                return await JSONResponse({"error": "Send 'Authorization: Bearer <MCP_TOKEN>'."}, 401)(scope, receive, send)
        if scope["type"] == "http" and scope["path"] == "/healthz":
            return await JSONResponse({"status": "ok"})(scope, receive, send)
        await _http(scope, receive, send)

    @contextlib.asynccontextmanager
    async def lifespan(self):
        setup_logging()
        db["pg"], db["redis"] = await connect_pg(1, 3), connect_redis()
        async with _http.router.lifespan_context(_http):
            yield
        await db["redis"].aclose()
        await db["pg"].close()


class Standalone(App):
    async def __call__(self, scope, receive, send):
        if scope["type"] != "lifespan":
            return await super().__call__(scope, receive, send)
        await receive()
        async with self.lifespan():
            await send({"type": "lifespan.startup.complete"})
            await receive()
        await send({"type": "lifespan.shutdown.complete"})


app = Standalone()

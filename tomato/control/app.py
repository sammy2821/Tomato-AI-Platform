"""Control plane API and admin UI. Never on the request path: if it is down, the gateway keeps serving."""

import base64
import contextlib
import hashlib
import hmac
import json
import re
import secrets
import time
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID

import httpx
from fastapi import APIRouter, Depends, FastAPI, HTTPException, Request, Response
from fastapi.responses import FileResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from ..common.config import hash_key, internal_key, settings
from ..common.pii import setup_logging
from ..common.seed import seed
from ..common.store import EVAL_WAKE, bootstrap, connect_pg, connect_redis, invalidate
from ..gateway.limits import spend_key
from . import stats

STATIC = Path(__file__).with_name("static")
COOKIE, SESSION_S = "tomato_session", 12 * 3600
VAR = re.compile(r"\{\{\s*([\w.\-]+)\s*\}\}")


@contextlib.asynccontextmanager
async def lifespan(app: FastAPI):
    setup_logging()
    pg, redis = await connect_pg(1, 8), connect_redis()
    await bootstrap(pg)
    await seed(pg)
    app.state.db = SimpleNamespace(pg=pg, redis=redis)
    yield
    await redis.aclose()
    await pg.close()


app = FastAPI(title="Tomato AI Control Plane", lifespan=lifespan, docs_url="/admin/docs", openapi_url="/admin/openapi.json")


# ---------- sessions ----------


def _sign(payload: str) -> str:
    return hmac.new(settings.master_secret.encode(), b"session:" + payload.encode(), hashlib.sha256).hexdigest()


def make_session(user: str, role: str) -> str:
    p = base64.urlsafe_b64encode(json.dumps({"u": user, "r": role, "e": int(time.time()) + SESSION_S}).encode()).decode()
    return f"{p}.{_sign(p)}"


def current_user(request: Request) -> dict:
    p, _, sig = request.cookies.get(COOKIE, "").partition(".")
    if p and hmac.compare_digest(sig, _sign(p)):
        s = json.loads(base64.urlsafe_b64decode(p))
        if s["e"] > time.time():
            return s
    raise HTTPException(401, "Sign in first.")


def admin(user: dict = Depends(current_user)) -> dict:
    if user["r"] != "admin":
        raise HTTPException(403, "The viewer role is read-only.")
    return user


public = APIRouter(prefix="/admin/api")
api = APIRouter(prefix="/admin/api", dependencies=[Depends(current_user)])


class Login(BaseModel):
    user: str = Field(max_length=100)
    password: str = Field(max_length=200)


@public.post("/login")
async def login(b: Login, request: Request, response: Response):
    db = request.app.state.db
    k = f"login:{int(time.time() // 60)}"
    if await db.redis.incr(k) > 60:
        raise HTTPException(429, "Too many sign-in attempts. Try again in a minute.")
    await db.redis.expire(k, 120)
    eq = lambda x, y: hmac.compare_digest(x.encode(), y.encode())  # noqa: E731
    role = None
    if eq(b.user, settings.admin_user) and eq(b.password, settings.admin_password):
        role = "admin"
    elif eq(b.user, settings.viewer_user) and eq(b.password, settings.viewer_password):
        role = "viewer"
    if not role:
        raise HTTPException(401, "Wrong user name or password.")
    secure = request.headers.get("x-forwarded-proto", request.url.scheme) == "https"
    response.set_cookie(COOKIE, make_session(b.user, role), max_age=SESSION_S, httponly=True, samesite="strict", secure=secure, path="/admin")
    return {"user": b.user, "role": role}


@public.post("/logout")
async def logout(response: Response):
    response.delete_cookie(COOKIE, path="/admin")
    return {}


@api.get("/me")
async def me(user: dict = Depends(current_user)):
    return {"user": user["u"], "role": user["r"]}


async def changed(request: Request, user: dict, action: str, target: str, detail: dict | None = None):
    """Every control-plane write: audit it, then make it live on all gateways."""
    db = request.app.state.db
    await db.pg.execute("INSERT INTO audit_log (actor, action, target, detail) VALUES ($1,$2,$3,$4)", user["u"], action, target, detail or {})
    await invalidate(db.redis)


# ---------- observability ----------


@api.get("/overview")
async def overview(request: Request, hours: int = 24, team: str | None = None):
    db = request.app.state.db
    return {**await stats.overview(db.pg, max(1, min(hours, 1080)), team or None), "breakers": await stats.breakers(db.redis)}


@api.get("/traces")
async def traces(request: Request, team: str = "", session: str = "", status: str = "", model: str = "", flag: str = "", before: str = "", limit: int = 50):
    conds, args = ["true"], []

    def add(sql, v):
        args.append(v)
        conds.append(sql.format(f"${len(args)}"))

    if team:
        add("team = {}", team)
    if session:
        add("session_id = {}", session)
    if model:
        add("model = {}", model)
    if before:
        add("ts < {}::text::timestamptz", before)
    conds += {"ok": ["status = 200"], "error": ["status >= 500"], "rejected": ["status BETWEEN 400 AND 499"]}.get(status, [])
    conds += {"fallback": ["fallback"], "cache": ["cache = 'hit'"], "pii": ["pii <> '{}'::jsonb"], "repaired": ["schema_repaired"], "chaos": ["chaos IS NOT NULL"]}.get(flag, [])
    args.append(max(1, min(limit, 200)))
    rows = await request.app.state.db.pg.fetch(
        "SELECT id, ts, team, kind, session_id, route, policy, model, provider, status, error_code, stream, total_tokens, cost_inr, latency_ms, "
        f"cache, fallback, chaos, pii, schema_repaired, prompt_name, prompt_version, ab_variant FROM traces WHERE {' AND '.join(conds)} "
        f"ORDER BY ts DESC LIMIT ${len(args)}", *args,
    )  # fmt: skip
    return [dict(r) for r in rows]


@api.get("/traces/{trace_id}")
async def trace(request: Request, trace_id: UUID):
    r = await request.app.state.db.pg.fetchrow("SELECT * FROM traces WHERE id=$1", trace_id)
    if not r:
        raise HTTPException(404, "Trace not found. Traces appear a second or two after the request.")
    return dict(r)


@api.get("/ab")
async def ab(request: Request, hours: int = 168):
    return await stats.ab_report(request.app.state.db.pg, max(1, min(hours, 1080)))


@api.get("/shadow")
async def shadow(request: Request, hours: int = 168):
    return await stats.shadow_report(request.app.state.db.pg, max(1, min(hours, 1080)))


@api.get("/audit")
async def audit(request: Request):
    return [dict(r) for r in await request.app.state.db.pg.fetch("SELECT * FROM audit_log ORDER BY id DESC LIMIT 200")]


# ---------- teams and keys ----------


class TeamIn(BaseModel):
    name: str | None = Field(None, min_length=1, max_length=80, pattern=r"^[\w .\-]+$")
    rpm: int | None = Field(None, ge=0, le=100_000)
    budget_inr: float | None = Field(None, ge=0, le=1e9)
    budget_tokens: int | None = Field(None, ge=0, le=10**15)
    budget_period: str | None = Field(None, pattern="^(daily|monthly)$")
    default_route: str | None = Field(None, max_length=80)
    cache_enabled: bool | None = None
    cache_threshold: float | None = Field(None, ge=0.5, le=1)
    cache_ttl_s: int | None = Field(None, ge=1, le=30 * 86400)
    blocked_topics: list[str] | None = Field(None, max_length=50)
    disabled: bool | None = None


NULLABLE = {"budget_inr", "budget_tokens"}


def _cols(b: BaseModel, nullable=frozenset()) -> dict:
    return {k: v for k, v in b.model_dump(exclude_unset=True).items() if v is not None or k in nullable}


@api.get("/teams")
async def teams(request: Request):
    db = request.app.state.db
    out = []
    keys = {}
    for k in await db.pg.fetch("SELECT id, team_id, name, prefix, rpm, created_at FROM api_keys WHERE revoked_at IS NULL ORDER BY created_at"):
        keys.setdefault(k["team_id"], []).append(dict(k))
    rows = await db.pg.fetch("SELECT * FROM teams ORDER BY (source = 'eval-hook'), name LIMIT 300")
    async with db.redis.pipeline(transaction=False) as p:
        for t in rows:
            p.hmget(spend_key(t["id"], t["budget_period"]), "cost", "tokens")
        live = await p.execute()
    for t, (cost, tokens) in zip(rows, live, strict=True):
        out.append({**dict(t), "keys": keys.get(t["id"], []), "spent_inr": float(cost or 0) / 1e6, "spent_tokens": int(float(tokens or 0))})
    return out


async def _new_key(c, team_id, name="default", rpm=None) -> str:
    key = "tk_" + secrets.token_urlsafe(30)
    await c.execute("INSERT INTO api_keys (team_id, name, prefix, key_hash, rpm) VALUES ($1,$2,$3,$4,$5)", team_id, name, key[:10], hash_key(key), rpm)
    return key


@api.post("/teams", status_code=201)
async def create_team(b: TeamIn, request: Request, user=Depends(admin)):
    if not b.name:
        raise HTTPException(422, "A team needs a name.")
    cols = _cols(b)
    async with request.app.state.db.pg.acquire() as c, c.transaction():
        ph = ",".join(f"${i + 1}" for i in range(len(cols)))
        tid = await c.fetchval(f"INSERT INTO teams ({','.join(cols)}) VALUES ({ph}) ON CONFLICT DO NOTHING RETURNING id", *cols.values())
        if not tid:
            raise HTTPException(409, f"A team named '{b.name}' already exists.")
        key = await _new_key(c, tid)
    await changed(request, user, "team.create", b.name, cols)
    return {"id": tid, "api_key": key}


@api.patch("/teams/{team_id}")
async def update_team(team_id: UUID, b: TeamIn, request: Request, user=Depends(admin)):
    cols = _cols(b, NULLABLE)
    cols.pop("name", None)  # names are the reporting key, so they stay fixed
    if not cols:
        raise HTTPException(422, "Nothing to change.")
    sets = ",".join(f"{k}=${i + 2}" for i, k in enumerate(cols))
    name = await request.app.state.db.pg.fetchval(f"UPDATE teams SET {sets} WHERE id=$1 RETURNING name", team_id, *cols.values())
    if not name:
        raise HTTPException(404, "Team not found.")
    await changed(request, user, "team.update", name, cols)
    return {"ok": True}


class KeyIn(BaseModel):
    name: str = Field("default", min_length=1, max_length=80)
    rpm: int | None = Field(None, ge=0, le=100_000)


@api.post("/teams/{team_id}/keys", status_code=201)
async def create_key(team_id: UUID, b: KeyIn, request: Request, user=Depends(admin)):
    async with request.app.state.db.pg.acquire() as c:
        name = await c.fetchval("SELECT name FROM teams WHERE id=$1", team_id)
        if not name:
            raise HTTPException(404, "Team not found.")
        key = await _new_key(c, team_id, b.name, b.rpm)
    await changed(request, user, "key.create", name, {"name": b.name, "prefix": key[:10]})
    return {"api_key": key}


@api.delete("/keys/{key_id}")
async def revoke_key(key_id: UUID, request: Request, user=Depends(admin)):
    row = await request.app.state.db.pg.fetchrow(
        "UPDATE api_keys k SET revoked_at=now() FROM teams t WHERE k.id=$1 AND t.id=k.team_id AND revoked_at IS NULL RETURNING k.prefix, t.name", key_id
    )
    if not row:
        raise HTTPException(404, "Key not found.")
    await changed(request, user, "key.revoke", row["name"], {"prefix": row["prefix"]})
    return {"ok": True}


@api.post("/teams/{team_id}/cache/flush")
async def flush_cache(team_id: UUID, request: Request, user=Depends(admin)):
    n = await request.app.state.db.pg.fetchval("WITH d AS (DELETE FROM semantic_cache WHERE team_id=$1 RETURNING 1) SELECT count(*) FROM d", team_id)
    await changed(request, user, "cache.flush", str(team_id), {"entries": n})
    return {"deleted": n}


# ---------- catalog and routing ----------


@api.get("/routing")
async def routing(request: Request):
    import os

    pg = request.app.state.db.pg
    provs = [dict(r) for r in await pg.fetch("SELECT * FROM providers ORDER BY name")]
    for p in provs:
        p["configured"] = bool(os.getenv(p["api_key_env"]))
    return {
        "providers": provs,
        "models": [dict(r) for r in await pg.fetch("SELECT * FROM models ORDER BY id")],
        "routes": [dict(r) for r in await pg.fetch("SELECT r.*, t.name team FROM routes r LEFT JOIN teams t ON t.id=r.team_id ORDER BY t.name NULLS FIRST, r.name")],
        "breakers": await stats.breakers(request.app.state.db.redis),
    }  # fmt: skip


class ModelIn(BaseModel):
    """Providers (base URL + key variable) are deliberately NOT editable here: pointing a provider's URL
    elsewhere would send its API key there. Add providers in common/seed.py."""

    provider: str | None = None
    upstream_id: str | None = Field(None, max_length=200)
    input_usd: float | None = Field(None, ge=0, le=10_000)
    output_usd: float | None = Field(None, ge=0, le=10_000)
    quality: float | None = Field(None, ge=0, le=1)
    latency_prior_ms: float | None = Field(None, ge=1, le=120_000)
    tools: bool | None = None
    json_schema: bool | None = None
    vision: bool | None = None
    reasoning: bool | None = None
    default_params: dict | None = None
    enabled: bool | None = None


@api.put("/models/{model_id:path}")
async def put_model(model_id: str, b: ModelIn, request: Request, user=Depends(admin)):
    pg = request.app.state.db.pg
    cols = _cols(b)
    if await pg.fetchval("SELECT 1 FROM models WHERE id=$1", model_id):
        cols.pop("provider", None)
        if cols:
            await pg.execute(f"UPDATE models SET {','.join(f'{k}=${i + 2}' for i, k in enumerate(cols))} WHERE id=$1", model_id, *cols.values())
    else:
        provider = model_id.split("/")[0]
        if not re.fullmatch(r"[\w\-]+/[\w.\-]+", model_id) or not await pg.fetchval("SELECT 1 FROM providers WHERE name=$1", provider):
            raise HTTPException(422, "Model id must be <known provider>/<name>.")
        if not {"upstream_id", "input_usd", "output_usd"} <= cols.keys():
            raise HTTPException(422, "A new model needs upstream_id, input_usd and output_usd.")
        cols |= {"id": model_id, "provider": provider}
        await pg.execute(f"INSERT INTO models ({','.join(cols)}) VALUES ({','.join(f'${i + 1}' for i in range(len(cols)))})", *cols.values())
    await changed(request, user, "model.put", model_id, cols)
    return {"ok": True}


class Variant(BaseModel):
    name: str = Field(min_length=1, max_length=40)
    model: str
    weight: float = Field(gt=0, le=1000)


class Ab(BaseModel):
    variants: list[Variant] = Field(min_length=2, max_length=6)


class Shadow(BaseModel):
    model: str
    sample_rate: float = Field(gt=0, le=1)


class RouteIn(BaseModel):
    team_id: UUID | None = None
    name: str = Field(min_length=1, max_length=80, pattern=r"^[\w.\-]+$")
    policy: str = Field(pattern="^(cheapest|fastest|quality)$")
    candidates: list[str] = []
    ab: Ab | None = None
    shadow: Shadow | None = None


@api.put("/routes")
async def put_route(b: RouteIn, request: Request, user=Depends(admin)):
    pg = request.app.state.db.pg
    used = set(b.candidates) | ({v.model for v in b.ab.variants} if b.ab else set()) | ({b.shadow.model} if b.shadow else set())
    known = {r["id"] for r in await pg.fetch("SELECT id FROM models")}
    if used - known:
        raise HTTPException(422, f"Unknown models: {', '.join(sorted(used - known))}")
    ab, sh = b.ab.model_dump() if b.ab else None, b.shadow.model_dump() if b.shadow else None
    async with pg.acquire() as c, c.transaction():
        await c.execute("DELETE FROM routes WHERE team_id IS NOT DISTINCT FROM $1 AND name=$2", b.team_id, b.name)
        await c.execute(
            "INSERT INTO routes (team_id, name, policy, candidates, ab, shadow) VALUES ($1,$2,$3,$4,$5,$6)", b.team_id, b.name, b.policy, b.candidates, ab, sh
        )
    await changed(request, user, "route.put", b.name, b.model_dump(mode="json"))
    return {"ok": True}


@api.delete("/routes/{route_id}")
async def delete_route(route_id: UUID, request: Request, user=Depends(admin)):
    name = await request.app.state.db.pg.fetchval("DELETE FROM routes WHERE id=$1 AND NOT (team_id IS NULL AND name='auto') RETURNING name", route_id)
    if not name:
        raise HTTPException(404, "Route not found, or it is the global 'auto' route, which must exist.")
    await changed(request, user, "route.delete", name)
    return {"ok": True}


# ---------- prompts ----------


class PromptMessage(BaseModel):
    role: str = Field(pattern="^(system|user|assistant)$")
    content: str = Field(min_length=1, max_length=50_000)


class VersionIn(BaseModel):
    messages: list[PromptMessage] = Field(min_length=1, max_length=20)
    notes: str = Field("", max_length=500)


class PromptIn(VersionIn):
    name: str = Field(min_length=1, max_length=80, pattern=r"^[\w.\-]+$")
    description: str = Field("", max_length=500)


@api.get("/prompts")
async def prompts(request: Request):
    pg = request.app.state.db.pg
    versions = {}
    for v in await pg.fetch("SELECT * FROM prompt_versions ORDER BY version DESC"):
        versions.setdefault(v["prompt"], []).append(dict(v))
    return [{**dict(p), "versions": versions.get(p["name"], [])} for p in await pg.fetch("SELECT * FROM prompts ORDER BY name")]


async def _add_version(c, prompt: str, b: VersionIn, actor: str) -> int:
    msgs = [m.model_dump() for m in b.messages]
    variables = sorted({v for m in msgs for v in VAR.findall(m["content"])})
    await c.execute("SELECT 1 FROM prompts WHERE name=$1 FOR UPDATE", prompt)
    return await c.fetchval(
        "INSERT INTO prompt_versions (prompt, version, messages, variables, notes, created_by) "
        "SELECT $1, coalesce(max(version),0)+1, $2::jsonb, $3::text[], $4, $5 FROM prompt_versions WHERE prompt=$1 RETURNING version",
        prompt, msgs, variables, b.notes, actor,
    )  # fmt: skip


@api.post("/prompts", status_code=201)
async def create_prompt(b: PromptIn, request: Request, user=Depends(admin)):
    async with request.app.state.db.pg.acquire() as c, c.transaction():
        if not await c.fetchval("INSERT INTO prompts (name, description) VALUES ($1,$2) ON CONFLICT DO NOTHING RETURNING 1", b.name, b.description):
            raise HTTPException(409, f"Prompt '{b.name}' already exists. Add a version instead.")
        v = await _add_version(c, b.name, b, user["u"])
        await c.execute("UPDATE prompts SET production_version=$2 WHERE name=$1", b.name, v)
    await changed(request, user, "prompt.create", b.name)
    return {"version": v}


@api.post("/prompts/{name}/versions", status_code=201)
async def add_version(name: str, b: VersionIn, request: Request, user=Depends(admin)):
    async with request.app.state.db.pg.acquire() as c, c.transaction():
        if not await c.fetchval("SELECT 1 FROM prompts WHERE name=$1", name):
            raise HTTPException(404, "Prompt not found.")
        v = await _add_version(c, name, b, user["u"])
    await changed(request, user, "prompt.version", name, {"version": v})
    return {"version": v}


class Promote(BaseModel):
    version: int


@api.post("/prompts/{name}/promote")
async def promote(name: str, b: Promote, request: Request, user=Depends(admin)):
    """Moves the production pointer. Gateways pick it up through pub/sub: no deploy, and rollback is the same call."""
    pg = request.app.state.db.pg
    old = await pg.fetchval("SELECT production_version FROM prompts WHERE name=$1", name)
    ok = await pg.fetchval(
        "UPDATE prompts SET production_version=$2 WHERE name=$1 AND EXISTS (SELECT 1 FROM prompt_versions WHERE prompt=$1 AND version=$2) RETURNING 1",
        name, b.version,
    )  # fmt: skip
    if not ok:
        raise HTTPException(404, "No such prompt version.")
    await changed(request, user, "prompt.promote", name, {"from": old, "to": b.version})
    return {"production_version": b.version}


# ---------- evals ----------


class Item(BaseModel):
    variables: dict = {}
    expected: str = Field(max_length=5000)


class DatasetIn(BaseModel):
    name: str = Field(min_length=1, max_length=80, pattern=r"^[\w.\-]+$")
    description: str = Field("", max_length=500)
    scorer: str = Field("exact", pattern=r"^(exact|contains|llm_judge|json_field:[\w\-]+)$")
    items: list[Item] = Field(min_length=1, max_length=500)


@api.get("/datasets")
async def datasets(request: Request):
    return [dict(r) for r in await request.app.state.db.pg.fetch("SELECT * FROM datasets ORDER BY name")]


@api.put("/datasets")
async def put_dataset(b: DatasetIn, request: Request, user=Depends(admin)):
    await request.app.state.db.pg.execute(
        "INSERT INTO datasets (name, description, scorer, items) VALUES ($1,$2,$3,$4) ON CONFLICT (name) DO UPDATE "
        "SET description=EXCLUDED.description, scorer=EXCLUDED.scorer, items=EXCLUDED.items",
        b.name, b.description, b.scorer, [i.model_dump() for i in b.items],
    )  # fmt: skip
    await changed(request, user, "dataset.put", b.name, {"items": len(b.items)})
    return {"ok": True}


class RunIn(BaseModel):
    prompt: str
    versions: list[int] = Field(min_length=1, max_length=6)
    models: list[str] = Field(min_length=1, max_length=6)
    dataset: str


@api.get("/evals")
async def evals(request: Request):
    return [dict(r) for r in await request.app.state.db.pg.fetch("SELECT * FROM eval_runs ORDER BY created_at DESC LIMIT 50")]


@api.post("/evals", status_code=201)
async def start_eval(b: RunIn, request: Request, user=Depends(admin)):
    pg = request.app.state.db.pg
    versions, models = sorted(set(b.versions)), sorted(set(b.models))
    n = await pg.fetchval("SELECT count(*) FROM prompt_versions WHERE prompt=$1 AND version = ANY($2::int[])", b.prompt, versions)
    m = await pg.fetchval("SELECT count(*) FROM models WHERE enabled AND id = ANY($1::text[])", models)
    if n != len(versions) or m != len(models) or not await pg.fetchval("SELECT 1 FROM datasets WHERE name=$1", b.dataset):
        raise HTTPException(422, "Unknown prompt version, model or dataset.")
    rid = await pg.fetchval(
        "INSERT INTO eval_runs (prompt, versions, models, dataset, created_by) VALUES ($1,$2,$3,$4,$5) RETURNING id", b.prompt, versions, models, b.dataset, user["u"]
    )
    await request.app.state.db.redis.rpush(EVAL_WAKE, str(rid))
    await changed(request, user, "eval.start", b.prompt, {"run": str(rid), "versions": versions, "models": models})
    return {"id": rid}


@api.get("/evals/{run_id}")
async def eval_run(run_id: UUID, request: Request):
    pg = request.app.state.db.pg
    r = await pg.fetchrow("SELECT * FROM eval_runs WHERE id=$1", run_id)
    if not r:
        raise HTTPException(404, "Run not found.")
    return {**dict(r), "results": [dict(x) for x in await pg.fetch("SELECT * FROM eval_results WHERE run_id=$1 ORDER BY item, version, model", run_id)]}


# ---------- playground ----------


class Play(BaseModel):
    model: str = Field("auto", max_length=200)
    message: str = Field(min_length=1, max_length=4000)
    chaos: str = Field("", max_length=100, pattern=r"^[\w,\-]*$")
    json_mode: bool = False
    cache: bool = True


@api.post("/playground")
async def playground(b: Play):
    h = {"Authorization": f"Bearer {internal_key('playground')}"}
    if b.chaos:
        h["X-Tomato-Chaos"] = f"fail-provider={b.chaos}"
    if not b.cache:
        h["X-Tomato-Cache"] = "off"
    body = {"model": b.model, "messages": [{"role": "user", "content": b.message}], "max_tokens": 1000}
    if b.json_mode:
        body["response_format"] = {"type": "json_object"}
    try:
        async with httpx.AsyncClient(timeout=90) as c:
            r = await c.post(settings.gateway_url + "/v1/chat/completions", json=body, headers=h)
    except httpx.HTTPError as e:
        raise HTTPException(502, f"Gateway unreachable: {type(e).__name__}") from None
    return {"status": r.status_code, "headers": {k: v for k, v in r.headers.items() if k.startswith("x-tomato") or k == "retry-after"}, "body": r.json()}


app.include_router(public)
app.include_router(api)


@app.get("/healthz")
async def healthz():
    return {"status": "ok"}


@app.get("/")
async def home():
    return FileResponse(STATIC / "home.html")


@app.get("/admin")
async def admin_redirect():
    return RedirectResponse("/admin/")


@app.middleware("http")
async def security_headers(request: Request, call_next):
    r = await call_next(request)
    r.headers["X-Content-Type-Options"] = "nosniff"
    r.headers["X-Frame-Options"] = "DENY"
    if not request.url.path.startswith("/admin/docs"):
        r.headers["Content-Security-Policy"] = "default-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:"
    if request.url.path.startswith("/admin/api"):
        r.headers["Cache-Control"] = "no-store"
    else:
        r.headers["Cache-Control"] = "no-cache"
    return r


app.mount("/admin", StaticFiles(directory=STATIC, html=True))

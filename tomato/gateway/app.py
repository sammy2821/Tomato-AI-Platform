"""Data plane. Run: uvicorn tomato.gateway.app:app"""

import asyncio
import contextlib
import logging
from types import SimpleNamespace

import orjson
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, PlainTextResponse, Response, StreamingResponse

from ..common.config import settings
from ..common.embeddings import embed
from ..common.pii import setup_logging
from ..common.seed import seed
from ..common.store import bootstrap, connect_pg, connect_redis
from . import hooks, providers
from .breaker import Breaker
from .errors import ApiError
from .limits import Limits
from .pipeline import Ctx, Pipeline
from .router import LatencyBook
from .state import State
from .tracing import Tracer

log = logging.getLogger("tomato.gateway")


async def _every(seconds, fn):
    while True:
        try:
            await fn()
        except Exception as e:
            log.warning("%s failed: %s", fn.__qualname__, type(e).__name__)
        await asyncio.sleep(seconds)


@contextlib.asynccontextmanager
async def lifespan(app: FastAPI):
    setup_logging()
    pg, redis = await connect_pg(2, 20), connect_redis()
    await bootstrap(pg)
    await seed(pg)
    state, tracer, latency, client = State(pg, redis), Tracer(redis), LatencyBook(redis), providers.make_client()
    pipe = Pipeline(pg, redis, state, Limits(redis, pg), Breaker(redis), tracer, latency, client)
    app.state.gw = SimpleNamespace(pg=pg, redis=redis, state=state, tracer=tracer, pipe=pipe)
    await embed("warm up")
    tasks = [asyncio.create_task(c) for c in (state.listen(), tracer.run(), _every(5, latency.sync))]
    cat = await state.catalog()
    log.info("gateway ready: providers=%s models=%d eval_hooks=%s", list(cat["providers"]), len(cat["models"]), settings.eval_hooks)
    yield
    await pipe.drain()
    for t in tasks:
        t.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)
    await tracer.flush()
    await client.aclose()
    await redis.aclose()
    await pg.close()


app = FastAPI(title="Tomato AI Gateway", lifespan=lifespan)
if settings.eval_hooks:
    app.include_router(hooks.router)


@app.exception_handler(ApiError)
async def api_error(_: Request, e: ApiError):
    return JSONResponse(e.body(), e.status, e.headers)


@app.exception_handler(Exception)
async def internal_error(_: Request, e: Exception):
    return JSONResponse(ApiError(500, "Internal gateway error.", "internal_error", "server_error").body(), 500)


async def authenticate(request: Request) -> dict:
    scheme, _, token = request.headers.get("authorization", "").partition(" ")
    auth = await request.app.state.gw.state.key(token.strip()) if scheme.lower() == "bearer" and token.strip() else None
    if not auth:
        raise ApiError(401, "Invalid or missing API key. Send it as 'Authorization: Bearer <key>'.", "invalid_api_key", "authentication_error")
    if auth["team"]["disabled"]:
        raise ApiError(403, "This team is disabled.", "team_disabled", "permission_error")
    return auth


async def read_json(request: Request):
    chunks, size = [], 0
    async for c in request.stream():
        size += len(c)
        if size > settings.max_body_bytes:
            raise ApiError(413, "Request body too large.", "request_too_large")
        chunks.append(c)
    try:
        return orjson.loads(b"".join(chunks))
    except ValueError:
        raise ApiError(400, "Request body is not valid JSON.", "invalid_json") from None


@app.post("/v1/chat/completions")
async def chat_completions(request: Request):
    auth = await authenticate(request)
    ctx = Ctx(auth, request.headers)
    headers, out = await request.app.state.gw.pipe.handle(ctx, await read_json(request))
    if isinstance(out, dict):
        return Response(orjson.dumps(out), media_type="application/json", headers=headers)
    return StreamingResponse(out, media_type="text/event-stream", headers={**headers, "Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


@app.get("/v1/models")
async def list_models(request: Request):
    auth = await authenticate(request)
    cat = await request.app.state.gw.state.catalog()
    routes = [r["name"] for (tid, _), r in cat["routes"].items() if tid in (None, auth["team"]["id"])]
    data = [{"id": r, "object": "model", "created": 0, "owned_by": "tomato-route"} for r in sorted(set(routes))]
    data += [{"id": m["id"], "object": "model", "created": 0, "owned_by": m["provider"]} for m in cat["models"].values()]
    return {"object": "list", "data": data}


@app.post("/v1/feedback", status_code=202)
async def feedback(request: Request):
    """Online quality signal for A/B routing: {"trace_id", "score": 1 | -1}"""
    auth = await authenticate(request)
    b = await read_json(request)
    if not isinstance(b, dict) or not isinstance(b.get("trace_id"), str) or b.get("score") not in (1, -1):
        raise ApiError(400, "Send {trace_id, score} with score 1 or -1.", "invalid_request")
    request.app.state.gw.tracer.emit({"type": "feedback", "trace_id": b["trace_id"], "score": b["score"], "team_id": str(auth["team"]["id"])})
    return {"accepted": True}


@app.get("/healthz")
async def healthz():
    return {"status": "ok"}


@app.get("/readyz")
async def readyz(request: Request):
    gw = request.app.state.gw
    checks = {}
    for name, probe in (("postgres", lambda: gw.pg.fetchval("SELECT 1")), ("redis", gw.redis.ping)):
        try:
            await asyncio.wait_for(probe(), 2)
            checks[name] = "ok"
        except Exception as e:
            checks[name] = type(e).__name__
    ok = all(v == "ok" for v in checks.values())
    return JSONResponse({"status": "ok" if ok else "degraded", "checks": checks}, 200 if ok else 503)


@app.get("/metrics")
async def metrics(request: Request):
    t = request.app.state.gw.tracer
    return PlainTextResponse(f"tomato_trace_queue_depth {t.q.qsize()}\ntomato_traces_dropped_total {t.dropped}\n")

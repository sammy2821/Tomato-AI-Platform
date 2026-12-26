"""Reference app: refund agent. Its only LLM access is the OpenAI SDK pointed at the Tomato gateway."""

import contextlib
import json
import uuid
from pathlib import Path
from types import SimpleNamespace

import openai
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import RedirectResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from ..common.config import internal_key, settings
from ..common.pii import setup_logging
from ..common.store import connect_pg
from . import tools

MAX_STEPS, MAX_TURNS = 8, 20


@contextlib.asynccontextmanager
async def lifespan(app: FastAPI):
    setup_logging()
    pg = await connect_pg(1, 4)
    await tools.setup(pg)
    llm = openai.AsyncOpenAI(base_url=settings.gateway_url + "/v1", api_key=internal_key("refund-agent"), max_retries=1, timeout=90)
    app.state.agent = SimpleNamespace(pg=pg, llm=llm)
    yield
    await llm.close()
    await pg.close()


app = FastAPI(title="Tomato Refund Agent", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)


class Start(BaseModel):
    customer_id: str


class Say(BaseModel):
    session_id: uuid.UUID
    message: str = Field(min_length=1, max_length=1000)
    chaos: str = Field("", max_length=60, pattern=r"^[\w,\-]*$")


@app.get("/agent/api/customers")
async def customers(request: Request):
    return [dict(r) for r in await request.app.state.agent.pg.fetch("SELECT * FROM refund_app.customers ORDER BY id")]


@app.post("/agent/api/sessions")
async def start(b: Start, request: Request):
    pg = request.app.state.agent.pg
    if not await pg.fetchval("SELECT 1 FROM refund_app.customers WHERE id=$1", b.customer_id):
        raise HTTPException(404, "Unknown customer.")
    s = {"id": uuid.uuid4(), "customer_id": b.customer_id}
    await pg.execute("INSERT INTO refund_app.sessions (id, customer_id) VALUES ($1,$2)", s["id"], s["customer_id"])
    return {"session_id": s["id"], "orders": await tools.orders_for(pg, s)}


@app.post("/agent/api/chat")
async def chat(b: Say, request: Request):
    a = request.app.state.agent
    s = await a.pg.fetchrow(
        "UPDATE refund_app.sessions s SET turns = turns + 1 FROM refund_app.customers c WHERE s.id=$1 AND c.id = s.customer_id AND turns < $2 "
        "RETURNING s.id, s.customer_id, s.messages, c.name", b.session_id, MAX_TURNS,
    )  # fmt: skip
    if not s:
        raise HTTPException(409, "This conversation has ended. Start a new one.")
    messages = [*s["messages"], {"role": "user", "content": b.message}]
    headers = {"X-Tomato-Session": f"refund-{s['id']}"}
    if b.chaos:
        headers["X-Tomato-Chaos"] = f"fail-provider={b.chaos}"
    steps, reply = [], None
    for _ in range(MAX_STEPS):
        try:
            raw = await a.llm.chat.completions.with_raw_response.create(
                model="refund-agent", messages=messages, tools=tools.TOOLS, temperature=0.2, extra_headers=headers,
                extra_body={"prompt": {"name": "refund-agent", "variables": {"customer_name": s["name"]}}},
            )  # fmt: skip
        except openai.APIStatusError as e:
            code = (e.body or {}).get("code") if isinstance(e.body, dict) else None
            steps.append({"type": "llm", "error": code or str(e.status_code), "trace_id": e.response.headers.get("x-tomato-trace-id")})
            reply = "Sorry, I can't discuss that here." if code == "blocked_topic" else "Sorry, I'm having trouble right now. Please try again in a minute."
            break
        except openai.APIError:
            steps.append({"type": "llm", "error": "gateway unreachable"})
            reply = "Sorry, I'm having trouble right now. Please try again in a minute."
            break
        msg = raw.parse().choices[0].message
        h = raw.headers
        steps.append({
            "type": "llm", "model": h.get("x-tomato-model"), "trace_id": h.get("x-tomato-trace-id"), "fallback": h.get("x-tomato-fallback") == "true",
            "redacted": h.get("x-tomato-redacted"),
        })  # fmt: skip
        messages.append(msg.model_dump(exclude_none=True))
        if not msg.tool_calls:
            reply = msg.content or ""
            break
        for t in msg.tool_calls:
            result = await tools.call(a.pg, s, t.function.name, t.function.arguments)
            steps.append({"type": "tool", "name": t.function.name, "arguments": t.function.arguments, "result": result})
            messages.append({"role": "tool", "tool_call_id": t.id, "content": json.dumps(result, ensure_ascii=False)})
    if reply is None:
        reply = "This is taking longer than it should, so I'm stopping here. Please try rephrasing."
    if messages[-1]["role"] != "assistant" or messages[-1].get("tool_calls"):
        messages.append({"role": "assistant", "content": reply})
    await a.pg.execute("UPDATE refund_app.sessions SET messages=$2 WHERE id=$1", s["id"], messages)
    return {"reply": reply, "steps": steps, "orders": await tools.orders_for(a.pg, s), "session": f"refund-{s['id']}"}


@app.get("/agent/api/providers")
async def provider_names(request: Request):
    """For the 'simulate an outage' control."""
    rows = await request.app.state.agent.pg.fetch("SELECT name FROM providers WHERE enabled AND name NOT LIKE 'mock%' ORDER BY name")
    return [r["name"] for r in rows]


@app.get("/healthz")
async def healthz():
    return {"status": "ok"}


@app.get("/agent")
async def redirect():
    return RedirectResponse("/agent/")


app.mount("/agent", StaticFiles(directory=Path(__file__).with_name("static"), html=True))

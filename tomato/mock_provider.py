"""Fake OpenAI-compatible provider for tests and load runs. Never enabled on a real deployment.

Two providers live at /mock-a/v1 and /mock-b/v1. POST /control changes behaviour, e.g.
{"mock-a": {"status": 503}} or {"mock-a": {"die_after": 3}}. GET /seen returns the bodies received.
"""

import asyncio
import json
import os
import re

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, StreamingResponse

app = FastAPI()
control: dict[str, dict] = {}
seen: list[dict] = []
TTFT = float(os.getenv("MOCK_TTFT_MS", "0")) / 1000
REPLY_WORDS = int(os.getenv("MOCK_REPLY_WORDS", "0"))
GAP = float(os.getenv("MOCK_GAP_MS", "0")) / 1000


@app.post("/control")
async def set_control(request: Request):
    control.clear()
    control.update(await request.json())
    seen.clear()
    return control


@app.get("/seen")
async def get_seen():
    return seen


def _text(m) -> str:
    c = m.get("content") or ""
    return c if isinstance(c, str) else " ".join(p.get("text", "") for p in c)


def usage_for(body, out: str) -> dict:
    p = sum(len(_text(m).split()) for m in body["messages"]) + 3
    c = len(out.split())
    return {"prompt_tokens": p, "completion_tokens": c, "total_tokens": p + c}


def reply(body) -> tuple[str | None, list | None]:
    if REPLY_WORDS:
        return "word " * (REPLY_WORDS - 1) + "end", None
    last = _text(body["messages"][-1])
    if body.get("tools") and body["messages"][-1]["role"] == "user":
        fn = body["tools"][0]["function"]["name"]
        return None, [{"id": "call_1", "type": "function", "function": {"name": fn, "arguments": '{"order_id": "TOM-1001"}'}}]
    if "topic policy" in _text(body["messages"][0]):
        return ("1" if "JUDGE_ME" in last else "0"), None
    if body.get("response_format"):
        if "ALWAYSBAD" in json.dumps(body):
            return "not json", None
        if "BADFIRST" in last:
            return '{"wrong": true}', None
        return '```json\n{"name": "ok", "age": 5}\n```', None
    m = re.search(r"say (.+)", last)
    return (m[1] if m else f"mock answer to: {last[:200]}"), None


@app.post("/{provider}/v1/chat/completions")
async def chat(provider: str, request: Request):
    body = await request.json()
    if len(seen) < 1000:
        seen.append({"provider": provider, **body})
    c = control.get(provider, {})
    if c.get("sleep"):
        await asyncio.sleep(c["sleep"])
    if c.get("status"):
        return JSONResponse({"error": {"message": "mock failure"}}, c["status"], c.get("headers"))
    text, calls = reply(body)
    usage = usage_for(body, text or "tool call")
    await asyncio.sleep(TTFT)
    if not body.get("stream"):
        msg = {"role": "assistant", "content": text, **({"tool_calls": calls} if calls else {})}
        return {"choices": [{"index": 0, "message": msg, "finish_reason": "tool_calls" if calls else "stop"}], "usage": usage}

    async def gen():
        def ev(delta, finish=None, **kw):
            return "data: " + json.dumps({"choices": [{"index": 0, "delta": delta, "finish_reason": finish}], **kw}) + "\n\n"

        yield ev({"role": "assistant", "content": ""})
        if calls:
            for k in range(2):  # parallel calls, both sent as index 0 like some real providers do
                yield ev({"tool_calls": [{**calls[0], "id": f"call_{k}", "index": 0}]})
        for i, w in enumerate((text or "").split(" ") if text else []):
            if c.get("die_after") == i:
                return
            yield ev({"content": w if i == 0 else " " + w})
            if GAP:
                await asyncio.sleep(GAP)
        yield ev({}, "stop")
        yield "data: " + json.dumps({"choices": [], "usage": usage}) + "\n\n"
        yield "data: [DONE]\n\n"

    return StreamingResponse(gen(), media_type="text/event-stream")

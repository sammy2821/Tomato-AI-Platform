"""Upstream adapters. Every provider speaks the OpenAI wire format; this file absorbs where they differ."""

import asyncio
import copy
import json
import time
import uuid

import httpx
import orjson

from ..common.config import settings
from .errors import ProviderError

# Fields each dialect accepts. Unknown fields make Gemini and Mistral answer 400, so we filter.
_COMMON = {
    "messages", "temperature", "top_p", "max_tokens", "max_completion_tokens", "stop", "tools", "tool_choice", "response_format",
    "reasoning_effort",
}  # fmt: skip
_FIELDS = {
    "groq": _COMMON | {"seed", "user", "parallel_tool_calls"},
    "gemini": _COMMON,
    "mistral": _COMMON - {"max_completion_tokens", "reasoning_effort"} | {"presence_penalty", "frequency_penalty", "parallel_tool_calls"},
    "openai": _COMMON
    | {"seed", "user", "parallel_tool_calls", "presence_penalty", "frequency_penalty", "logit_bias", "logprobs", "top_logprobs"},
}
_MESSAGE_FIELDS = {"role", "content", "name", "tool_calls", "tool_call_id"}


def make_client() -> httpx.AsyncClient:
    return httpx.AsyncClient(
        limits=httpx.Limits(max_connections=500, max_keepalive_connections=100, keepalive_expiry=60),
        timeout=httpx.Timeout(settings.request_timeout, connect=settings.connect_timeout, pool=5),
    )


def schema_instruction(rf: dict) -> str:
    if rf.get("type") == "json_schema":
        schema = (rf.get("json_schema") or {}).get("schema") or {}
        return "Reply with a single JSON value that validates against this JSON Schema. No prose, no code fences.\n" + json.dumps(schema)
    return "Reply with a single valid JSON object. No prose, no code fences."


def build_payload(body: dict, model: dict, dialect: str, stream: bool, native_schema: bool) -> dict:
    allowed = _FIELDS.get(dialect, _FIELDS["openai"])
    p = {k: copy.copy(v) for k, v in body.items() if k in allowed and v is not None}
    for k, v in (model["default_params"] or {}).items():
        p.setdefault(k, v)
    if not model["reasoning"]:
        p.pop("reasoning_effort", None)
    if dialect == "mistral" and "max_completion_tokens" in body:
        p.setdefault("max_tokens", body["max_completion_tokens"])

    msgs = []
    for m in p["messages"]:
        c = {k: v for k, v in m.items() if k in _MESSAGE_FIELDS}
        if c.get("role") == "developer":
            c["role"] = "system"
        if dialect == "groq" and c.get("role") != "tool":
            c.pop("name", None)
        if c.get("tool_calls"):
            c["tool_calls"] = [_tool_call_for(dialect, t) for t in c["tool_calls"]]
        msgs.append(c)
    p["messages"] = msgs

    rf = p.get("response_format") or {}
    if rf.get("type") in ("json_schema", "json_object"):
        native = rf["type"] == "json_schema" and native_schema and model["json_schema"] and not p.get("tools")
        if not native:
            # Portable path: instruct + JSON mode. The gateway validates the result either way.
            p["messages"] = [{"role": "system", "content": schema_instruction(rf)}, *msgs]
            if p.get("tools"):
                p.pop("response_format")  # JSON mode and tools cannot be combined on Groq
            else:
                p["response_format"] = {"type": "json_object"}
    p["model"] = model["upstream_id"]
    if stream:
        p["stream"] = True
        p["stream_options"] = {"include_usage": True}
    return p


def _tool_call_for(dialect: str, t: dict) -> dict:
    out = {"id": t.get("id"), "type": "function", "function": t.get("function")}
    if dialect == "gemini":
        # Gemini 3+ requires its thought signature back on tool calls. When the call was made by another
        # provider (fallback mid-conversation) there is none; Google documents this value for that case.
        out["extra_content"] = t.get("extra_content") or {"google": {"thought_signature": "skip_thought_signature_validator"}}
    return out


def _retry_after(headers) -> float | None:
    try:
        return max(0.0, float(headers.get("retry-after", "")))
    except ValueError:
        return None


def _http_error(status: int, headers, content: bytes) -> ProviderError:
    try:
        d = orjson.loads(content)
        d = d[0] if isinstance(d, list) else d  # Gemini wraps errors in a list
        err = d.get("error", d)
        msg = err.get("message") if isinstance(err, dict) else str(err)
    except (ValueError, AttributeError, IndexError):
        msg = None
    msg = str(msg or f"HTTP {status}")[:300]
    if status == 429:
        return ProviderError("rate_limit", msg, 429, _retry_after(headers))
    if status in (408, 409) or status >= 500:
        return ProviderError("outage", msg, status, _retry_after(headers))
    if status in (401, 402, 403, 404):
        return ProviderError("config", msg, status)
    return ProviderError("rejected", msg, status)


def clean_usage(u: dict | None) -> dict | None:
    if not u or not isinstance(u.get("prompt_tokens"), int):
        return None
    out = {
        "prompt_tokens": u["prompt_tokens"],
        "completion_tokens": u.get("completion_tokens") or 0,
        "total_tokens": u.get("total_tokens") or u["prompt_tokens"] + (u.get("completion_tokens") or 0),
    }
    for k in ("prompt_tokens_details", "completion_tokens_details"):
        if u.get(k):
            out[k] = u[k]
    return out


def _fix_tool_calls(calls: list[dict], delta: bool) -> list[dict]:
    for i, t in enumerate(calls):
        if delta:
            t.setdefault("index", i)
        if not t.get("id") and (not delta or (t.get("function") or {}).get("name")):
            t["id"] = "call_" + uuid.uuid4().hex[:24]
        if t.get("id"):
            t["type"] = "function"
    return calls


def _headers(provider: dict) -> dict:
    return {"Authorization": f"Bearer {provider['api_key']}", "Content-Type": "application/json"}


async def complete(client: httpx.AsyncClient, provider: dict, payload: dict, timeout: float) -> dict:
    try:
        async with asyncio.timeout(timeout):
            r = await client.post(
                provider["base_url"] + "/chat/completions", content=orjson.dumps(payload), headers=_headers(provider), timeout=timeout
            )
    except (httpx.TimeoutException, TimeoutError):
        raise ProviderError("outage", f"timed out after {timeout:.0f}s", 504) from None
    except httpx.HTTPError as e:
        raise ProviderError("outage", f"connection failed: {type(e).__name__}", 502) from None
    if r.status_code != 200:
        raise _http_error(r.status_code, r.headers, r.content)
    try:
        d = orjson.loads(r.content)
        choice = d["choices"][0]
        msg = choice["message"]
    except (ValueError, KeyError, IndexError, TypeError):
        raise ProviderError("outage", "malformed response", 502) from None
    out = {"role": "assistant", "content": msg.get("content")}
    if msg.get("refusal"):
        out["refusal"] = msg["refusal"]
    if msg.get("tool_calls"):
        out["tool_calls"] = _fix_tool_calls(msg["tool_calls"], delta=False)
    if out["content"] is None and not out.get("tool_calls"):
        out["content"] = ""
    finish = choice.get("finish_reason") or "stop"
    if out.get("tool_calls") and finish == "stop":
        finish = "tool_calls"
    return {
        "choices": [{"index": 0, "message": out, "logprobs": choice.get("logprobs"), "finish_reason": finish}],
        "usage": clean_usage(d.get("usage")),
    }


class Stream:
    """An open upstream stream whose first meaningful event has already arrived.

    Waiting for that event before committing is what makes fallback possible for streams: until then the
    client has received nothing, so another provider can still take over invisibly.
    """

    def __init__(self, response: httpx.Response, first: dict | None, lines, first_at: float):
        self._r, self._first, self._lines = response, first, lines
        self.first_at = first_at
        self.usage: dict | None = None

    async def __aiter__(self):
        """Yields cleaned {"delta", "finish_reason"} dicts. Raises ProviderError if the upstream dies midway."""
        if self._first:
            yield self._first
        while True:
            ev = await _next_event(self._lines, settings.first_token_timeout * 2)
            if ev is None:
                return
            self.usage = clean_usage(ev.get("usage")) or self.usage
            d = _delta(ev)
            if d:
                yield d

    async def close(self):
        await self._r.aclose()


async def _next_event(lines, timeout: float) -> dict | None:
    try:
        async with asyncio.timeout(timeout):
            async for line in lines:
                if not line.startswith("data:"):
                    continue
                data = line[5:].strip()
                if data == "[DONE]":
                    return None
                try:
                    ev = orjson.loads(data)
                except ValueError:
                    raise ProviderError("outage", "malformed stream event", 502) from None
                if isinstance(ev, dict) and ev.get("error"):
                    raise _http_error(int(ev["error"].get("code") or 502) if str(ev["error"].get("code")).isdigit() else 502, {}, orjson.dumps(ev))
                return ev
            return None
    except TimeoutError:
        raise ProviderError("outage", f"no data for {timeout:.0f}s", 504) from None
    except httpx.HTTPError as e:
        raise ProviderError("outage", f"stream broken: {type(e).__name__}", 502) from None


def _delta(ev: dict) -> dict | None:
    if not ev.get("choices"):
        return None
    c = ev["choices"][0]
    src = c.get("delta") or {}
    d = {k: src[k] for k in ("role", "content", "refusal") if src.get(k) is not None}
    if src.get("tool_calls"):
        d["tool_calls"] = _fix_tool_calls(src["tool_calls"], delta=True)
    if not d and not c.get("finish_reason"):
        return None  # reasoning-only or keep-alive chunk
    return {"delta": d, "finish_reason": c.get("finish_reason")}


async def open_stream(client: httpx.AsyncClient, provider: dict, payload: dict, timeout: float) -> Stream:
    req = client.build_request(
        "POST", provider["base_url"] + "/chat/completions", content=orjson.dumps(payload), headers=_headers(provider),
        timeout=httpx.Timeout(None, connect=settings.connect_timeout, pool=5),
    )  # fmt: skip
    r = None
    try:
        async with asyncio.timeout(timeout):
            r = await client.send(req, stream=True)
            if r.status_code != 200:
                raise _http_error(r.status_code, r.headers, await r.aread())
            lines = r.aiter_lines()
            usage = None
            while True:
                ev = await _next_event(lines, timeout)
                if ev is None:
                    raise ProviderError("outage", "empty stream", 502)
                usage = clean_usage(ev.get("usage")) or usage
                d = _delta(ev)
                if d and (d["delta"].get("content") or d["delta"].get("tool_calls") or d["delta"].get("refusal") or d["finish_reason"]):
                    s = Stream(r, d, lines, time.perf_counter())
                    s.usage = usage
                    return s
    except BaseException as e:
        if r is not None:
            await asyncio.shield(r.aclose())
        if isinstance(e, TimeoutError | httpx.TimeoutException):
            raise ProviderError("outage", f"no first token within {timeout:.0f}s", 504) from None
        if isinstance(e, httpx.HTTPError):
            raise ProviderError("outage", f"connection failed: {type(e).__name__}", 502) from None
        raise

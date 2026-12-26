import asyncio
import json

import openai
import pytest
from conftest import GW


async def team(gw, **kw):
    r = await gw.post("/api/eval/team", json=kw)
    assert r.status_code == 200, r.text
    return {"Authorization": "Bearer " + r.json()["api_key"]}


async def chat(gw, auth, text="hello there", headers=None, **kw):
    body = {"model": "auto", "messages": [{"role": "user", "content": text}], **kw}
    return await gw.post("/v1/chat/completions", json=body, headers={**auth, **(headers or {})})


async def trace(db, r_or_id, **_):
    tid = r_or_id if isinstance(r_or_id, str) else r_or_id.headers["x-tomato-trace-id"]
    for _ in range(80):
        t = await db.fetchrow("SELECT * FROM traces WHERE id=$1::uuid", tid)
        if t:
            return t
        await asyncio.sleep(0.1)
    raise AssertionError("trace never arrived")


TOOL = [{"type": "function", "function": {"name": "lookup", "parameters": {"type": "object", "properties": {}}}}]
SCHEMA = {"type": "json_schema", "json_schema": {"name": "p", "schema": {
    "type": "object", "properties": {"name": {"type": "string"}, "age": {"type": "integer"}}, "required": ["name", "age"]}}}  # fmt: skip


# ---------- M1 ----------


async def test_openai_sdk_completion_stream_and_tools(gw, mock):
    key = (await team(gw))["Authorization"].split()[1]
    import httpx

    async with openai.AsyncOpenAI(api_key=key, base_url=GW + "/v1", http_client=httpx.AsyncClient(trust_env=False)) as c:
        r = await c.chat.completions.create(model="auto", messages=[{"role": "user", "content": "say hello world"}])
        assert r.choices[0].message.content == "hello world" and r.object == "chat.completion"
        assert (r.usage.prompt_tokens, r.usage.completion_tokens) == (6, 2)

        s = await c.chat.completions.create(
            model="auto", messages=[{"role": "user", "content": "say one two three"}], stream=True, stream_options={"include_usage": True}
        )
        chunks = [x async for x in s]
        assert "".join(x.choices[0].delta.content or "" for x in chunks if x.choices) == "one two three"
        assert chunks[0].choices[0].delta.role == "assistant" and chunks[-1].usage.completion_tokens == 3
        assert [x.choices[0].finish_reason for x in chunks if x.choices][-1] == "stop"

        r = await c.chat.completions.create(model="auto", messages=[{"role": "user", "content": "x"}], tools=TOOL)
        assert r.choices[0].finish_reason == "tool_calls" and r.choices[0].message.tool_calls[0].function.name == "lookup"

        s = await c.chat.completions.create(model="auto", messages=[{"role": "user", "content": "x"}], tools=TOOL, stream=True)
        chunks = [x async for x in s]
        idx = [t.index for x in chunks if x.choices for t in x.choices[0].delta.tool_calls or []]
        assert idx == [0, 1]  # provider sent 0, 0
        assert chunks[-1].choices[0].finish_reason == "tool_calls"

        assert "auto" in [m.id async for m in await c.models.list()]


async def test_usage_chunk_only_when_asked(gw, mock):
    r = await chat(gw, await team(gw), stream=True)
    assert r.headers["content-type"].startswith("text/event-stream") and r.text.endswith("data: [DONE]\n\n") and '"usage"' not in r.text


async def test_auth_and_validation_errors(gw, mock):
    r = await gw.post("/v1/chat/completions", json={}, headers={"Authorization": "Bearer nope"})
    assert r.status_code == 401 and r.json()["error"]["code"] == "invalid_api_key"
    a = await team(gw)
    for bad in ({}, {"messages": []}, {"messages": "x"}, {"messages": [{"role": "alien", "content": "x"}]}, {"messages": [{"role": "user"}]},
                {"messages": [{"role": "user", "content": "x"}], "max_tokens": 0}, {"messages": [{"role": "user", "content": "x"}], "temperature": 9},
                {"messages": [{"role": "user", "content": "x"}], "n": 3}, {"messages": [{"role": "user", "content": "x"}], "tools": [1]}, []):  # fmt: skip
        r = await gw.post("/v1/chat/completions", json=bad, headers=a)
        assert r.status_code == 400 and r.json()["error"]["type"] == "invalid_request_error", bad
    r = await gw.post("/v1/chat/completions", content=b"{nope", headers=a)
    assert r.status_code == 400


# ---------- M2 ----------


@pytest.mark.parametrize("model,expect", [("cheapest", "mock-a/small"), ("best-quality", "mock-a/large"), ("auto", "mock-a/large"),
                                          ("gpt-unknown", "mock-a/large"), ("mock-b/medium", "mock-b/medium"), ("medium", "mock-b/medium")])  # fmt: skip
async def test_policies(gw, mock, rds, model, expect):
    r = await chat(gw, await team(gw), model=model)
    assert r.json()["model"] == expect


async def test_fastest_uses_observed_latency(gw, mock, rds):
    a = await team(gw)
    await mock.post("/control", json={"mock-a": {"sleep": 0.4}})
    for m in ("mock-a/large", "mock-a/small", "mock-b/medium"):
        for i in range(3):
            assert (await chat(gw, a, f"warm {m} {i}", model=m, headers={"X-Tomato-Cache": "off"})).status_code == 200
    assert (await chat(gw, a, model="fastest")).json()["model"] == "mock-b/medium"


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("fail", ["mock-a", "mock-b", "MOCK-A"])
async def test_chaos_header(gw, mock, rds, stream, fail, db):
    a = await team(gw)
    for i in range(6):  # stays up while the chaos breaker opens
        r = await chat(gw, a, f"question {i}", stream=stream, headers={"X-Tomato-Chaos": f"fail-provider={fail}"})
        assert r.status_code == 200 and r.headers["x-tomato-provider"] != fail.lower()
    assert all(x["provider"] != fail.lower() for x in (await mock.get("/seen")).json())
    if fail == "mock-a":
        t = await trace(db, r)
        assert t["fallback"] and t["attempts"][0]["outcome"] == "circuit_open"
        assert (await chat(gw, a, "no chaos")).headers["x-tomato-provider"] == "mock-a"  # live traffic unaffected


async def test_all_providers_down_is_a_clean_503(gw, mock):
    r = await chat(gw, await team(gw), headers={"X-Tomato-Chaos": "fail-provider=mock-a,mock-b"})
    assert r.status_code == 503 and r.json()["error"]["code"] == "all_providers_failed"


@pytest.mark.parametrize("ctl", [{"status": 500}, {"status": 429}, {"status": 429, "headers": {"Retry-After": "30"}}, {"status": 401}, {"status": 400}, {"sleep": 5}])
@pytest.mark.parametrize("stream", [False, True])
async def test_real_failures_fall_back(gw, mock, rds, ctl, stream):
    await mock.post("/control", json={"mock-a": ctl})
    r = await chat(gw, await team(gw), stream=stream)
    assert r.status_code == 200 and r.headers["x-tomato-provider"] == "mock-b" and r.headers["x-tomato-fallback"] == "true"


async def test_breaker_opens_then_half_opens_then_closes(gw, mock, rds, db):
    a = await team(gw)
    h = {"X-Tomato-Cache": "off", "X-Tomato-No-Fallback": "true"}
    await mock.post("/control", json={"mock-a": {"status": 503}})
    for _ in range(3):
        await chat(gw, a, model="mock-a/large", headers=h)
    assert rds.hget("cb:live:mock-a/large", "state") == b"open"
    n = len((await mock.get("/seen")).json())
    r = await chat(gw, a, model="mock-a/large", headers={"X-Tomato-Cache": "off"})  # skipped, not called
    assert r.headers["x-tomato-provider"] == "mock-b" and (await trace(db, r))["attempts"][0]["outcome"] == "circuit_open"
    seen = (await mock.get("/seen")).json()[n:]
    assert all(x["model"] != "large" for x in seen)
    await mock.post("/control", json={})
    await asyncio.sleep(2.2)
    for _ in range(2):
        assert (await chat(gw, a, model="mock-a/large", headers=h)).status_code == 200
        await asyncio.sleep(0.1)
    assert not rds.exists("cb:live:mock-a/large")


async def test_stream_dying_midway_is_reported(gw, mock, rds, db):
    await mock.post("/control", json={"mock-a": {"die_after": 2}})
    r = await chat(gw, await team(gw), "say a b c d e", stream=True)
    assert "stream_interrupted" in r.text and "[DONE]" not in r.text
    t = await trace(db, r)
    assert t["status"] == 502 and t["usage_estimated"]


# ---------- M3 ----------


async def test_rpm_limit(gw, mock):
    a = await team(gw, rpm=3)
    rs = [await chat(gw, a, f"q {i}") for i in range(5)]
    assert [r.status_code for r in rs] == [200, 200, 200, 429, 429]
    assert rs[3].json()["error"]["code"] == "rate_limit_exceeded" and 0 < int(rs[3].headers["retry-after"]) <= 60


async def test_rpm_limit_holds_under_concurrency(gw, mock):
    a = await team(gw, rpm=10)
    rs = await asyncio.gather(*(chat(gw, a, f"q {i}") for i in range(40)))
    assert sum(r.status_code == 200 for r in rs) == 10


async def test_budget_enforced_and_accounting_exact(gw, mock, db):
    a = await team(gw, budget_inr=0.002)
    rs = [await chat(gw, a, f"say word{i}") for i in range(4)]
    assert rs[0].status_code == 200 and rs[-1].status_code == 429
    e = rs[-1].json()["error"]
    assert e["code"] == "budget_exceeded" and e["type"] == "insufficient_quota" and "₹0.002" in e["message"]
    ok = [r for r in rs if r.status_code == 200]
    for r in ok:
        t, u = await trace(db, r), r.json()["usage"]
        assert (t["prompt_tokens"], t["completion_tokens"]) == (u["prompt_tokens"], u["completion_tokens"])
        assert t["cost_inr"] == pytest.approx((u["prompt_tokens"] * 1.0 + u["completion_tokens"] * 4.0) / 1e6 * 92.3)
    ledger = await db.fetchrow("SELECT sum(tokens) t, sum(cost_inr) c FROM usage_daily WHERE team_id=$1", t["team_id"])
    assert ledger["t"] == sum(r.json()["usage"]["total_tokens"] for r in ok)


async def test_parallel_requests_cannot_overrun_the_budget(gw, mock):
    await mock.post("/control", json={p: {"sleep": 0.8} for p in ("mock-a", "mock-b")})  # keep them all in flight together
    a = await team(gw, budget_inr=0.01)
    rs = await asyncio.gather(*(chat(gw, a, f"q {i}") for i in range(30)))
    assert sum(r.status_code == 200 for r in rs) == 1


async def test_zero_budget_blocks_and_counters_survive_redis_loss(gw, mock, rds, db):
    assert (await chat(gw, await team(gw, budget_inr=0))).status_code == 429
    a = await team(gw, budget_inr=0.0005)
    r = await chat(gw, a)
    tid = (await trace(db, r))["team_id"]
    for k in rds.scan_iter(f"spend:{tid}*"):
        rds.delete(k)
    assert (await chat(gw, a, "again")).json()["error"]["code"] == "budget_exceeded"


# ---------- M4 ----------


async def test_cache_hit_isolation_and_traps(gw, mock, db):
    a, b = await team(gw), await team(gw)
    r1 = await chat(gw, a, "What is the capital of France?")
    await asyncio.sleep(0.2)
    r2 = await chat(gw, a, "Tell me the capital of France")
    assert (r1.headers["x-tomato-cache"], r2.headers["x-tomato-cache"]) == ("miss", "hit")
    assert r2.json()["choices"] == r1.json()["choices"]
    t = await trace(db, r2)
    assert t["cost_inr"] == 0 and t["total_tokens"] == 0 and t["saved_inr"] > 0
    assert (await chat(gw, b, "What is the capital of France?")).headers["x-tomato-cache"] == "miss"
    assert (await chat(gw, a, "What is the capital of Germany?")).headers["x-tomato-cache"] == "miss"
    assert (await chat(gw, a, "What is the capital of France?", temperature=0.1)).headers["x-tomato-cache"] == "miss"
    r = await chat(gw, a, "What is the capital of France?", stream=True)
    assert r.headers["x-tomato-cache"] == "hit" and r.text.endswith("[DONE]\n\n")


async def test_cache_respects_context_ttl_and_opt_out(gw, mock, db):
    a = await team(gw)
    msgs = lambda s: [{"role": "system", "content": s}, {"role": "user", "content": "What is the refund window?"}]  # noqa: E731
    r = await chat(gw, a, messages=msgs("Policy: 7 days"))
    await asyncio.sleep(0.2)
    assert (await chat(gw, a, messages=msgs("Policy: 30 days"))).headers["x-tomato-cache"] == "miss"
    assert (await chat(gw, a, messages=msgs("Policy: 7 days"), headers={"X-Tomato-Cache": "off"})).headers["x-tomato-cache"] == "bypass"
    assert (await chat(gw, a, messages=msgs("Policy: 7 days"))).headers["x-tomato-cache"] == "hit"
    await db.execute("UPDATE semantic_cache SET expires_at = now() WHERE team_id=$1", (await trace(db, r))["team_id"])
    assert (await chat(gw, a, messages=msgs("Policy: 7 days"))).headers["x-tomato-cache"] == "miss"


# ---------- M5 ----------


async def test_pii_never_reaches_provider_or_traces(gw, mock, db):
    a = await team(gw)
    secret = "I am at 98765 43210, ravi@example.com, aadhaar 2345 6789 0123, PAN ABCDE1234F, नौ आठ सात छह पांच चार तीन दो एक शून्य"
    r = await chat(gw, a, "say " + secret)
    sent = json.dumps((await mock.get("/seen")).json(), ensure_ascii=False)
    t = await trace(db, r)
    for leak in ("43210", "ravi@", "0123", "ABCDE", "सात"):
        assert leak not in sent and leak not in json.dumps(t["request"], ensure_ascii=False) and leak not in t["response"]
    assert t["pii"] == {"phone": 2, "email": 1, "aadhaar": 1, "pan": 1}


async def test_blocked_topics(gw, mock):
    a = await team(gw, blocked_topics=["politics", "cricket betting"])
    for q in ("Who should I vote for in the election?", "give me tips for betting on cricket", "JUDGE_ME: something the judge flags"):
        r = await chat(gw, a, q)
        assert r.status_code == 400 and r.json()["error"]["code"] == "blocked_topic", q
    assert (await chat(gw, a, "How do I bake a chocolate cake?")).status_code == 200


async def test_schema_ok_repair_and_failure(gw, mock, db):
    a = await team(gw)
    r = await chat(gw, a, "a person", response_format=SCHEMA)
    assert json.loads(r.json()["choices"][0]["message"]["content"]) == {"name": "ok", "age": 5}  # fences stripped
    r = await chat(gw, a, "BADFIRST", response_format=SCHEMA)
    assert json.loads(r.json()["choices"][0]["message"]["content"])["age"] == 5
    t = await trace(db, r)
    assert t["schema_repaired"] and len(t["attempts"]) == 2 and t["total_tokens"] == r.json()["usage"]["total_tokens"]
    r = await chat(gw, a, "ALWAYSBAD", response_format=SCHEMA)
    assert r.status_code == 422 and r.json()["error"]["code"] == "schema_validation_failed"
    r = await chat(gw, a, "BADFIRST", response_format=SCHEMA, stream=True)
    text = "".join(json.loads(x[6:])["choices"][0]["delta"].get("content", "") for x in r.text.split("\n\n") if x.startswith("data: {"))
    assert json.loads(text)["age"] == 5
    assert (await chat(gw, a, response_format={"type": "json_schema"})).status_code == 400


# ---------- M6 prompts through the gateway ----------


async def test_registry_prompt(gw, mock, db):
    a = await team(gw)
    p = {"name": "refund-triage", "variables": {"ticket": "cold {{order_value}} food", "order_value": 100}}
    r = await gw.post("/v1/chat/completions", json={"model": "auto", "prompt": p}, headers=a)
    assert r.status_code == 200
    sent = (await mock.get("/seen")).json()[-1]["messages"]
    assert sent[-1]["content"] == "Ticket: cold {{order_value}} food\nOrder value: ₹100"
    assert (await trace(db, r))["prompt_version"] == 1
    r = await gw.post("/v1/chat/completions", json={"prompt": {"name": "refund-triage"}}, headers=a)
    assert r.status_code == 400 and r.json()["error"]["code"] == "missing_prompt_variables"
    r = await gw.post("/v1/chat/completions", json={"prompt": {"name": "nope"}}, headers=a)
    assert r.status_code == 404

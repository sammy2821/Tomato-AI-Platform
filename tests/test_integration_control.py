import asyncio

import httpx
import pytest
from conftest import CTL, ENV, PORT, spawn, wait_up
from test_integration_gateway import chat, team, trace


@pytest.fixture
async def admin():
    async with httpx.AsyncClient(base_url=CTL + "/admin/api", timeout=30, trust_env=False) as c:
        r = await c.post("/login", json={"user": "admin", "password": "tomato-admin"})
        assert r.json()["role"] == "admin"
        yield c


async def until(fn, tries=150):
    for _ in range(tries):
        v = await fn()
        if v:
            return v
        await asyncio.sleep(0.1)
    raise AssertionError("condition never became true")


async def test_auth_roles(admin):
    async with httpx.AsyncClient(base_url=CTL + "/admin/api", trust_env=False) as c:
        assert (await c.get("/teams")).status_code == 401
        assert (await c.post("/login", json={"user": "admin", "password": "no"})).status_code == 401
        c.cookies.set("tomato_session", "eyJ1IjoiYWRtaW4ifQ==.forged", path="/admin")
        assert (await c.get("/teams")).status_code == 401
        c.cookies.clear()
        await c.post("/login", json={"user": "viewer", "password": "tomato-viewer"})
        assert (await c.get("/teams")).status_code == 200
        assert (await c.post("/teams", json={"name": "x"})).status_code == 403


async def test_team_lifecycle_is_live_immediately(admin, gw, mock):
    r = (await admin.post("/teams", json={"name": "lifecycle", "rpm": 100, "budget_inr": 10})).json()
    a = {"Authorization": "Bearer " + r["api_key"]}
    assert (await chat(gw, a)).status_code == 200
    await admin.patch(f"/teams/{r['id']}", json={"blocked_topics": ["astrology"]})
    await asyncio.sleep(0.1)
    assert (await chat(gw, a, "tell me about astrology")).json()["error"]["code"] == "blocked_topic"
    await admin.patch(f"/teams/{r['id']}", json={"budget_inr": 0})
    await asyncio.sleep(0.1)
    assert (await chat(gw, a, "x")).status_code == 429
    await admin.patch(f"/teams/{r['id']}", json={"budget_inr": None})
    t = next(t for t in (await admin.get("/teams")).json() if t["id"] == r["id"])
    assert t["budget_inr"] is None and "key_hash" not in str(t)
    await admin.delete(f"/keys/{t['keys'][0]['id']}")
    await asyncio.sleep(0.1)
    assert (await chat(gw, a, "x")).status_code == 401


async def test_promote_without_deploy_and_rollback(admin, gw, mock):
    a = await team(gw)
    ask = lambda: gw.post("/v1/chat/completions", headers={**a, "X-Tomato-Cache": "off"}, json={"prompt": {"name": "greet", "variables": {"n": "Asha"}}})  # noqa: E731
    await admin.post("/prompts", json={"name": "greet", "messages": [{"role": "user", "content": "say hi {{n}}"}]})
    assert (await ask()).json()["choices"][0]["message"]["content"] == "hi Asha"
    r = await admin.post("/prompts/greet/versions", json={"messages": [{"role": "user", "content": "say namaste {{n}}"}]})
    assert r.json() == {"version": 2}
    assert (await ask()).json()["choices"][0]["message"]["content"] == "hi Asha"  # not live until promoted
    for v, word in ((2, "namaste"), (1, "hi")):
        await admin.post("/prompts/greet/promote", json={"version": v})
        await asyncio.sleep(0.1)
        assert (await ask()).json()["choices"][0]["message"]["content"] == f"{word} Asha"
    assert (await admin.post("/prompts/greet/promote", json={"version": 9})).status_code == 404


async def test_eval_run_compares_versions_and_models(admin, mock):
    msgs = lambda s: [{"role": "user", "content": s}]  # noqa: E731
    await admin.post("/prompts", json={"name": "echo", "messages": msgs("say wrong {{w}}")})
    await admin.post("/prompts/echo/versions", json={"messages": msgs("say {{w}}")})
    await admin.put("/datasets", json={"name": "words", "items": [{"variables": {"w": w}, "expected": w} for w in ("a", "b", "c")]})
    rid = (await admin.post("/evals", json={"prompt": "echo", "versions": [1, 2], "models": ["mock-a/large", "mock-b/medium"], "dataset": "words"})).json()["id"]

    async def done():
        r = (await admin.get(f"/evals/{rid}")).json()
        return r if r["status"] in ("done", "failed") else None

    r = await until(done)
    assert r["status"] == "done" and len(r["results"]) == 12
    acc = {(c["version"], c["model"]): c["accuracy"] for c in r["summary"]["cells"]}
    assert acc == {(1, "mock-a/large"): 0, (1, "mock-b/medium"): 0, (2, "mock-a/large"): 1, (2, "mock-b/medium"): 1}
    assert r["summary"]["best_version"] == 2 and all(c["latency_p50_ms"] and c["cost_inr_per_1k"] for c in r["summary"]["cells"])


async def test_ab_is_sticky_and_reports_feedback(admin, gw, mock, db, rds):
    ab = {"variants": [{"name": "A", "model": "mock-a/large", "weight": 50}, {"name": "B", "model": "mock-b/medium", "weight": 50}]}
    assert (await admin.put("/routes", json={"name": "abtest", "policy": "quality", "ab": ab})).status_code == 200
    await asyncio.sleep(0.1)
    a = await team(gw)
    seen = {}
    for u in range(12):
        rs = [await chat(gw, a, f"q{i}", model="abtest", user=f"u{u}", headers={"X-Tomato-Cache": "off"}) for i in range(2)]
        assert rs[0].headers["x-tomato-variant"] == rs[1].headers["x-tomato-variant"]
        seen[rs[0].headers["x-tomato-variant"]] = rs[0]
    assert set(seen) == {"A", "B"}
    await gw.post("/v1/feedback", json={"trace_id": seen["B"].headers["x-tomato-trace-id"], "score": 1}, headers=a)
    await until(lambda: db.fetchval("SELECT feedback FROM traces WHERE id=$1::uuid", seen["B"].headers["x-tomato-trace-id"]))
    rep = {r["variant"]: r for r in (await admin.get("/ab")).json() if r["route"] == "abtest"}
    assert rep["B"]["positive_rate"] == 1 and rep["A"]["requests"] + rep["B"]["requests"] >= 20


async def test_shadow_traffic(admin, gw, mock, db):
    await admin.put("/routes", json={"name": "shadowed", "policy": "quality", "shadow": {"model": "mock-b/medium", "sample_rate": 1}})
    await asyncio.sleep(0.1)
    r = await chat(gw, await team(gw), "say same thing 9876543210", model="shadowed")
    assert r.headers["x-tomato-provider"] == "mock-a"
    row = await until(lambda: db.fetchrow("SELECT * FROM shadow_results WHERE id=$1::uuid", r.headers["x-tomato-trace-id"]))
    assert row["shadow_model"] == "mock-b/medium" and row["similarity"] > 0.99 and "9876543210" not in str(dict(row))
    assert (await admin.get("/shadow")).json()["groups"][0]["samples"] >= 1


async def test_dashboard_numbers(admin, gw, mock, db):
    a = await team(gw)
    r = await chat(gw, a, "dash")
    t = await trace(db, r)
    d = (await admin.get("/overview", params={"hours": 1, "team": t["team"]})).json()
    assert d["totals"]["requests"] == 1 and d["totals"]["cost_inr"] == pytest.approx(t["cost_inr"]) and d["totals"]["p95_ms"] > 0
    assert d["teams"][0]["team"] == t["team"] and d["series"]
    assert (await admin.get("/traces", params={"team": t["team"], "status": "ok"})).json()[0]["id"] == str(t["id"])


async def test_mcp_top_spender(gw, mock, db):
    from mcp import Client
    from mcp.client.streamable_http import streamable_http_client

    p = spawn("uvicorn", "tomato.mcp_server:app", "--port", str(PORT + 3), "--log-level", "warning")
    try:
        wait_up(f"http://127.0.0.1:{PORT + 3}/healthz")
        url = f"http://127.0.0.1:{PORT + 3}/mcp"
        assert (await gw.post(url, json={})).status_code == 401
        await db.execute(
            "INSERT INTO usage_daily VALUES ((now() AT TIME ZONE 'Asia/Kolkata')::date - 1, gen_random_uuid(), 'big-spender', 'p', 'm', 1, 10, 999)"
        )
        async with httpx.AsyncClient(headers={"Authorization": "Bearer " + ENV["MCP_TOKEN"]}, trust_env=False) as h:
            async with Client(streamable_http_client(url, http_client=h)) as c:
                assert "spend_by_team" in [t.name for t in (await c.list_tools()).tools]
                r = await c.call_tool("spend_by_team", {"start": "yesterday"})
                assert r.structured_content["top_team"] == "big-spender"
                assert not (await c.call_tool("platform_health", {})).is_error
    finally:
        p.terminate()
        p.wait(10)


async def test_refund_agent_through_gateway(gw, mock, db):
    p = spawn("uvicorn", "tomato.agent.app:app", "--port", str(PORT + 4), "--log-level", "warning")
    try:
        wait_up(f"http://127.0.0.1:{PORT + 4}/healthz")
        async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{PORT + 4}/agent/api", timeout=30, trust_env=False) as c:
            s = (await c.post("/sessions", json={"customer_id": "C1"})).json()["session_id"]
            r = (await c.post("/chat", json={"session_id": s, "message": "where is it", "chaos": "mock-a"})).json()
        kinds = [x["type"] for x in r["steps"]]
        assert kinds == ["llm", "tool", "llm"] and r["steps"][0]["model"] == "mock-b/medium"
        t = await trace(db, r["steps"][0]["trace_id"])
        assert t["team"] == "refund-agent" and t["session_id"] == r["session"] and t["prompt_name"] == "refund-agent"
    finally:
        p.terminate()
        p.wait(10)

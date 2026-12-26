"""Boots the real gateway, control plane and workers as processes against Postgres, Redis and a mock provider."""

import asyncio
import os
import subprocess
import sys
import time

import asyncpg
import httpx
import pytest
import redis

# TEST_SLOT=1,2,... gives a run its own ports, database and Redis DB, so test files can run side by side.
SLOT = int(os.getenv("TEST_SLOT", "0"))
PORT = 9100 + SLOT * 10
DB = os.getenv("TEST_DATABASE_URL", "postgresql://tomato:tomato@localhost:5432/tomato_test") + (str(SLOT) if SLOT else "")
RD = os.getenv("TEST_REDIS_URL", f"redis://localhost:6379/{5 + SLOT}")
MOCK, GW, CTL = (f"http://127.0.0.1:{PORT + i}" for i in range(3))
ENV = {
    **os.environ, "DATABASE_URL": DB, "REDIS_URL": RD, "EVAL_HOOKS_ENABLED": "true", "MOCK_PROVIDER_URL": MOCK, "MOCK_API_KEY": "x",
    "GATEWAY_URL": GW, "MASTER_SECRET": "test", "BREAKER_COOLDOWN_S": "1", "PROVIDER_FIRST_TOKEN_TIMEOUT_S": "1",
    "PROVIDER_REQUEST_TIMEOUT_S": "2", "NO_PROXY": "127.0.0.1,localhost", "MCP_TOKEN": "test-mcp", "EVAL_HOOK_MAX_TEAMS_PER_HOUR": "100000",
    "GROQ_API_KEY": "", "GEMINI_API_KEY": "", "MISTRAL_API_KEY": "",
}  # fmt: skip


def spawn(*args):
    return subprocess.Popen([sys.executable, "-m", *args], env=ENV)


def wait_up(url):
    for _ in range(150):
        try:
            if httpx.get(url, trust_env=False).status_code < 500:
                return
        except httpx.HTTPError:
            pass
        time.sleep(0.1)
    raise RuntimeError(f"{url} did not start")


@pytest.fixture(scope="session", autouse=True)
def platform(request):
    if all("integration" not in str(i.fspath) for i in request.session.items):
        yield
        return

    async def reset():
        c = await asyncpg.connect(DB.rsplit("/", 1)[0] + "/postgres")
        name = DB.rsplit("/", 1)[1]
        if not await c.fetchval("SELECT 1 FROM pg_database WHERE datname=$1", name):
            await c.execute(f'CREATE DATABASE "{name}"')
        await c.close()
        c = await asyncpg.connect(DB)
        await c.execute("DROP SCHEMA public CASCADE; CREATE SCHEMA public")
        await c.close()

    asyncio.run(reset())
    redis.from_url(RD).flushdb()
    uv = lambda app, port: spawn("uvicorn", app, "--port", str(port), "--log-level", "warning")  # noqa: E731
    procs = [uv("tomato.mock_provider:app", PORT), uv("tomato.gateway.app:app", PORT + 1)]
    wait_up(GW + "/readyz")
    procs += [uv("tomato.control.app:app", PORT + 2), spawn("tomato.workers.main")]
    wait_up(CTL + "/healthz")
    yield
    for p in procs:
        p.terminate()
    for p in procs:
        p.wait(15)


@pytest.fixture
async def gw():
    async with httpx.AsyncClient(base_url=GW, timeout=30, trust_env=False) as c:
        yield c


@pytest.fixture
async def mock():
    async with httpx.AsyncClient(base_url=MOCK, timeout=30, trust_env=False) as c:
        await c.post("/control", json={})
        yield c
        await c.post("/control", json={})


@pytest.fixture
async def db():
    from tomato.common.store import _init_conn

    c = await asyncpg.connect(DB)
    await _init_conn(c)
    yield c
    await c.close()


@pytest.fixture
def rds():
    r = redis.from_url(RD)
    for k in r.scan_iter("cb:*"):
        r.delete(k)
    return r

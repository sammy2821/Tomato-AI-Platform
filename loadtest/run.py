"""Load test: N concurrent streams through the gateway against a mock provider with a fixed, known latency.

Boots its own mock provider and gateway, then measures
  overhead    = gateway-reported time not spent waiting on the provider (header x-tomato-overhead-ms)
  added TTFT  = median client-observed first token via the gateway minus the median calling the mock directly

Usage: python loadtest/run.py [--concurrency 50] [--requests 1500] [--workers 2]
"""

import argparse
import asyncio
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parents[1]
MOCK, GW = "http://127.0.0.1:9200", "http://127.0.0.1:9201"
TTFT_MS, GAP_MS, WORDS = 200, 15, 40


DISHES, ISSUES = ["biryani", "pizza", "dosa", "noodles", "thali", "burger", "momos"], ["cold", "late", "missing", "wrong", "spilled"]


def question(i):
    """About 20 words, every one different, so each request takes the full cache-miss path."""
    return f"My {DISHES[i % 7]} for order TOM-{10_000 + i} arrived {ISSUES[i % 5]} last night, what are my options for getting some money back?"


def pct(xs, p):
    xs = sorted(xs)
    return round(xs[min(len(xs) - 1, int(p * len(xs)))], 1)


async def stream(c, url, headers, i):
    body = {
        "model": "auto" if url == GW else "large", "stream": True, "stream_options": {"include_usage": True},
        "messages": [{"role": "system", "content": "You help Tomato customers."}, {"role": "user", "content": question(i)}],
    }  # fmt: skip
    path = "/v1/chat/completions" if url == GW else "/mock-a/v1/chat/completions"
    t, first, done = time.perf_counter(), None, False
    async with c.stream("POST", url + path, json=body, headers=headers) as r:
        async for line in r.aiter_lines():
            if first is None and '"content":"' in line.replace(": ", ":") and '"content":""' not in line.replace(": ", ":"):
                first = (time.perf_counter() - t) * 1000
            done = done or line == "data: [DONE]"
        return r.status_code == 200 and done, first, float(r.headers.get("x-tomato-overhead-ms", 0)), (time.perf_counter() - t) * 1000


async def drive(url, headers, n, concurrency):
    out, it = [], iter(range(n))
    async with httpx.AsyncClient(timeout=60, trust_env=False, limits=httpx.Limits(max_connections=concurrency)) as c:

        async def worker():
            for i in it:
                out.append(await stream(c, url, headers, i))

        t = time.perf_counter()
        await asyncio.gather(*(worker() for _ in range(concurrency)))
        return out, time.perf_counter() - t


async def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--concurrency", type=int, default=50)
    ap.add_argument("--requests", type=int, default=1500)
    ap.add_argument("--workers", type=int, default=2)
    a = ap.parse_args()
    env = {
        "DATABASE_URL": "postgresql://tomato:tomato@localhost:5432/tomato_load", "REDIS_URL": "redis://localhost:6379/9", **os.environ,
        "MOCK_PROVIDER_URL": MOCK, "MOCK_API_KEY": "x", "MOCK_TTFT_MS": str(TTFT_MS), "MOCK_GAP_MS": str(GAP_MS), "MOCK_REPLY_WORDS": str(WORDS), "EVAL_HOOKS_ENABLED": "true",
        "GROQ_API_KEY": "", "GEMINI_API_KEY": "", "MISTRAL_API_KEY": "",
    }  # fmt: skip
    uv = lambda app, port, w: subprocess.Popen([sys.executable, "-m", "uvicorn", app, "--port", str(port), "--workers", str(w), "--log-level", "warning"], env=env, cwd=ROOT)  # noqa: E731, E501
    procs = [uv("tomato.mock_provider:app", 9200, 4), uv("tomato.gateway.app:app", 9201, a.workers), subprocess.Popen([sys.executable, "-m", "tomato.workers.main", "traces"], env=env, cwd=ROOT)]
    try:
        async with httpx.AsyncClient(trust_env=False) as c:
            for url in (MOCK + "/seen", GW + "/readyz"):
                for _ in range(200):
                    try:
                        if (await c.get(url)).status_code == 200:
                            break
                    except httpx.HTTPError:
                        pass
                    await asyncio.sleep(0.1)
            key = (await c.post(GW + "/api/eval/team", json={"rpm": 1_000_000, "budget_inr": 1_000_000})).json()["api_key"]
        h = {"Authorization": f"Bearer {key}"}
        await drive(GW, h, 100, a.concurrency)  # warm up connections and model
        direct, _ = await drive(MOCK, {}, min(500, a.requests), a.concurrency)
        via, secs = await drive(GW, h, a.requests, a.concurrency)
        ok = [r for r in via if r[0]]
        d50 = pct([r[1] for r in direct], 0.5)
        print(json.dumps({
            "concurrency": a.concurrency, "gateway_processes": a.workers, "streams": len(via), "failed": len(via) - len(ok), "streams_per_s": round(len(via) / secs, 1),
            "gateway_overhead_ms": {k: pct([r[2] for r in ok], p) for k, p in (("p50", 0.5), ("p95", 0.95), ("p99", 0.99))},
            "ttft_direct_ms": {"p50": d50, "p95": pct([r[1] for r in direct], 0.95)},
            "ttft_via_gateway_ms": {"p50": pct([r[1] for r in ok], 0.5), "p95": pct([r[1] for r in ok], 0.95)},
            "added_ttft_p50_ms": round(pct([r[1] for r in ok], 0.5) - d50, 1),
        }, indent=2))  # fmt: skip
    finally:
        for p in procs:
            p.terminate()
        for p in procs:
            p.wait(15)


asyncio.run(main())

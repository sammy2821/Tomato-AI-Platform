# Tomato AI Platform

One OpenAI-compatible gateway that every Tomato team uses to reach LLMs: routing with fallback, budgets, semantic cache,
guardrails, prompt versions with evals, and a trace for every request. Python 3.13, FastAPI, Postgres with pgvector, Redis.

## What we built, in 3 lines

1. An OpenAI-compatible LLM gateway in Python with policy routing, circuit breakers, cross-provider fallback, ₹/token budgets, a semantic cache and PII/topic/schema guardrails (Hindi included).
2. A control plane with an admin UI, versioned prompts, evals, A/B and shadow tests, and a trace for every request through an async pipeline.
3. A refund agent that reaches LLMs only through the gateway, plus an MCP server. 50 concurrent streams, p95 overhead under 30 ms.

## Where to find each submission item

| The form asks for | Where it is |
|---|---|
| Live link | Not deployed yet |
| Setup steps | [Run it](#run-it) |
| `.env.example` | [.env.example](.env.example) |
| Test logins | [Test logins](#test-logins) |
| Feature status | [Feature status](#feature-status) |
| Load-test numbers | [Load test](#load-test) |
| AI usage log | [AI usage log](#ai-usage-log) |
| Diagram, data model, trade-offs | [ARCHITECTURE.md](ARCHITECTURE.md) |
| Where the hot path ends | [ARCHITECTURE.md](ARCHITECTURE.md#where-the-hot-path-ends) |
| How the breaker opens and closes | [ARCHITECTURE.md](ARCHITECTURE.md#how-the-breaker-opens-and-closes) |
| How the cache avoids wrong answers | [ARCHITECTURE.md](ARCHITECTURE.md#how-it-avoids-wrong-answers) |
| What breaks first at 10x traffic | [ARCHITECTURE.md](ARCHITECTURE.md#what-breaks-first-at-10x-traffic) |

## Test logins

Pages: `/` overview, `/admin/` console, `/agent/` refund agent, `/v1` gateway, `/mcp` MCP server

| Test login | User | Password | Can do |
|---|---|---|---|
| Admin | `admin` | `tomato-admin` | everything |
| Viewer | `viewer` | `tomato-viewer` | read only |

These are public demo logins. Change them with `ADMIN_PASSWORD` and `VIEWER_PASSWORD`. Provider keys and URLs cannot be seen or
changed from the console.

## Try it

```bash
BASE=http://localhost:8080

# 1. Make a team and get its key (every field is optional)
curl -s $BASE/api/eval/team -H 'Content-Type: application/json' \
  -d '{"rpm": 30, "budget_inr": 5, "blocked_topics": ["politics"]}'

# 2. Stream a reply. "auto" is routed by the team's policy
curl -N $BASE/v1/chat/completions -H "Authorization: Bearer $KEY" -H 'Content-Type: application/json' \
  -d '{"model": "auto", "stream": true, "messages": [{"role": "user", "content": "Say hi in Hindi"}]}'

# 3. Break a provider for this one request and watch the fallback in the headers
curl -si $BASE/v1/chat/completions -H "Authorization: Bearer $KEY" -H 'X-Tomato-Chaos: fail-provider=groq' \
  -H 'Content-Type: application/json' -d '{"model": "auto", "messages": [{"role": "user", "content": "hello"}]}' | grep -i x-tomato
```

Any OpenAI SDK works with `base_url="$BASE/v1"`.

## Run it

You need Docker and API keys for at least two of Groq, Gemini and Mistral.

```bash
cp .env.example .env     # set MASTER_SECRET and the provider keys
docker compose up --build
```

Open http://localhost:8080. Compose runs each service in its own container behind Caddy.

**Single container** (what `render.yaml` uses): the image's default command serves everything on one port, with the workers in a
separate process. It used 192 MB in a container limited to 512 MB. It needs `DATABASE_URL` (Postgres with pgvector) and `REDIS_URL`.

To deploy on Render: create a Neon Postgres database, then in Render choose New, Blueprint, pick this repo, and paste `DATABASE_URL` and the
provider keys. Free Render services sleep after 15 idle minutes, so point an uptime monitor at `/healthz` every 10 minutes. That
page does not touch Postgres, so Neon can still suspend.

**Without Docker:** Python 3.13, Postgres with pgvector, and Redis on their default ports.

```bash
python -m venv .venv && . .venv/bin/activate && pip install -r requirements-dev.txt
python scripts/fetch_model.py
set -a && . ./.env && set +a
uvicorn tomato.all_in_one:app --port 8000
```

`.env.example` lists every setting. The schema and demo data are created at first start.

## API

| Endpoint | Notes |
|---|---|
| `POST /v1/chat/completions` | OpenAI format, `stream`, `tools`, `response_format`. `model` is a route (`auto`, `cheapest`, `fastest`, `best-quality`), a model id, or anything else, which uses the team's default route |
| `GET /v1/models`, `POST /v1/feedback` | List routes and models; rate an answer for A/B metrics with `{"trace_id": "<x-tomato-trace-id>", "score": 1}` (or `-1`) |
| `POST /api/eval/team`, `GET /api/eval/providers` | Test hooks, on only when `EVAL_HOOKS_ENABLED=true` |
| `/mcp` | MCP over streamable HTTP, `Authorization: Bearer $MCP_TOKEN`, seven read-only tools |

Two additions to the OpenAI format: `"prompt": {"name", "version"?, "variables"?}` renders a registry prompt, and
`X-Tomato-Cache: off` skips the cache. Responses carry `x-tomato-trace-id`, `-provider`, `-model`, `-fallback`, `-cache`, `-redacted`
and `-overhead-ms`.

Errors use OpenAI's shape. The main codes are `rate_limit_exceeded` and `budget_exceeded` (429 with `Retry-After`), `blocked_topic` (400),
`schema_validation_failed`, `upstream_rate_limited` (429) and `all_providers_failed` (503).

## Feature status

| | Feature | Status | Where |
|---|---|---|---|
| M1 | OpenAI-compatible gateway, streaming, tools | Done | `tomato/gateway/app.py`, `pipeline.py` |
| M2 | Policies, retries, backoff, fallback, circuit breaker | Done | `router.py`, `breaker.py`, `pipeline.py` |
| M3 | Token and ₹ budgets, per-key rate limits | Done | `limits.py` |
| M4 | Semantic cache with threshold, TTL, team isolation | Done | `cache.py` |
| M5 | PII redaction, blocked topics, JSON schema with one repair | Done | `common/pii.py`, `guardrails.py` |
| M6 | Prompt registry, evals, promote and roll back without a deploy | Done | `control/app.py`, `workers/evals.py` |
| M7 | Trace per request, dashboard | Done | `tracing.py`, `workers/traces.py`, `control/stats.py` |
| M8 | Refund agent that calls LLMs only through the gateway | Done | `tomato/agent/` |
| G1 | Admin UI | Done | `control/static/` |
| G2 | Load test | Done, numbers below | `loadtest/run.py` |
| G3 | Shadow traffic with comparison report | Done | `workers/shadow.py` |
| Bonus | MCP server, A/B routing with online metrics, Hindi PII | Done | `mcp_server.py`, `router.py`, `common/pii.py` |

Known limits:

- Text only for PII: images are passed on without being scanned.
- PII detection covers phone, email, Aadhaar and PAN, not names or addresses.
- Paraphrase cache hits work for Latin-script text; Hindi script matches exactly only.
- If a provider dies after the first token, the stream ends with a `stream_interrupted` error. Replaying from another model would repeat text.
- A team can overshoot its budget by at most one request.

## Load test

50 concurrent streams, 1,500 in total, each 20 words long and each a different question so nothing comes from the cache. The mock
provider takes 200 ms to first token. One 4-CPU machine ran the gateway (2 processes), trace worker, mock provider, Postgres, Redis and
the load generator together.

| | Run 1 | Run 2 | Run 3 | Target |
|---|---|---|---|---|
| Failed streams | 0 | 0 | 0 | |
| Gateway overhead p50 | 8.4 ms | 5.2 ms | 8.0 ms | |
| **Gateway overhead p95** | **29.8 ms** | **19.2 ms** | **28.1 ms** | **< 50 ms** |
| Gateway overhead p99 | 59 ms | 108 ms | 88 ms | |
| Streams per second | 61.8 | 62.5 | 62.1 | |

Overhead is the time from receiving a request to the first token leaving, minus time spent waiting on providers. The gateway measures
it. As an outside check, median time to first token seen by the client was 10 to 17 ms higher through the gateway than calling the mock directly.
A gateway far from its Postgres or Redis adds that network time on top.

Reproduce with `python loadtest/run.py --requests 1500 --workers 2`. Profiling took p95 down from 716 ms. What helped: a
word index in front of the embedding step so most cache misses skip it, an int8 embedding model, cache writes done one at a time, and fewer
database round trips.

## Eval result

`refund-triage` on the 8 seeded tickets, 32 real calls, no errors:

| Version | Model | Accuracy | Latency p50 | Cost per 1,000 calls |
|---|---|---|---|---|
| v1 | gemini-3.5-flash-lite | 75% | 508 ms | ₹1.45 |
| v1 | gpt-oss-20b (Groq) | 63% | 255 ms | ₹2.79 |
| v2 | gemini-3.5-flash-lite | 100% | 569 ms | ₹3.94 |
| v2 | gpt-oss-20b (Groq) | 100% | 338 ms | ₹3.89 |

Eight tickets is enough to show the workflow, not to choose a model. v2 spells out the rules that the dataset checks.

## Tests

```bash
scripts/test.sh
```

153 tests: PII, cache guard, guardrail and refund-policy units, plus integration tests that start the real services against Postgres,
Redis and a mock provider. They need local databases `tomato_test`, `tomato_test1` and `tomato_test2` with pgvector. CI runs the same suites.

## AI usage log

This project was built with Claude Code (Anthropic), working from the contest brief.

| Area | AI's part |
|---|---|
| Architecture, all Python, SQL, Lua and front-end code | Written by Claude Code |
| Tests, load test, deployment files, documentation | Written by Claude Code |
| Debugging and performance work | Done by Claude Code, from profiles and test runs |
| Brief, repository, provider accounts and keys | Project owner |

At run time LLMs answer chats, act as the refund agent, and judge borderline blocked-topic messages. Refund decisions are made by code
in `tomato/agent/tools.py`, never by the model.

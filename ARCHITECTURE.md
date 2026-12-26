# Architecture

```mermaid
flowchart LR
  apps[Team apps] --> GW
  agent[Refund agent] --> GW
  subgraph hot[Hot path]
    GW[Gateway]
  end
  GW --> P1[Groq]
  GW --> P2[Gemini]
  GW --> P3[Mistral]
  GW <--> R[(Redis<br/>limits, breakers, streams)]
  GW <--> PG[(Postgres + pgvector<br/>config, cache, traces)]
  R -- trace stream --> TW[Trace worker] --> PG
  R -- shadow stream --> SW[Shadow worker] --> PG
  EW[Eval runner] --> GW
  EW --> PG
  CP[Control plane + admin UI] --> PG
  CP -- invalidate --> R
  MCP[MCP server] --> PG
```

| Service | Module | If it is down |
|---|---|---|
| Gateway | `tomato.gateway.app` | LLM calls stop. Stateless, so run several |
| Control plane | `tomato.control.app` | No config changes; gateway keeps serving |
| Trace, eval and shadow workers | `tomato.workers.main` | Traces wait in Redis; evals pause |
| Refund agent | `tomato.agent.app` | Only the agent stops |
| MCP server | `tomato.mcp_server` | Only MCP stops |

The same modules run as separate containers (`docker-compose.yml`) or behind one port (`tomato/all_in_one.py`) with workers in their own process.

## A request, step by step

1. **Authenticate** the key by hash, from an in-memory copy of config.
2. **Render** the registry prompt, if one is named.
3. **Redact PII** in messages and tool arguments. Everything later sees only redacted text.
4. **Admit**: one Redis Lua call checks requests per minute and reserves budget.
5. **Check blocked topics.**
6. **Look in the cache.**
7. **Route**: turn the policy, A/B split or pinned model into an ordered list of models.
8. **Call providers** in order until one answers, then validate the schema if one was given.
9. **Reply**, and hand the trace to an in-memory queue.

### Where the hot path ends

At step 9. The trace goes to a bounded in-memory queue with a non-blocking put, and a background task batches it into a Redis stream.
The worker, a different process, writes Postgres. Cache writes, breaker successes and shadow copies also happen outside the reply. If the
queue is full, the trace is dropped and counted rather than slowing a user. Budget settlement does not depend on traces: it goes straight to Redis.

## Routing and resilience

Policies order the models: **cheapest** by estimated cost of this request, **fastest** by a moving average of observed time to first token,
**best quality** by a score the admin sets, ideally from evals. Models that lack a needed ability (tools, vision) are skipped.

| Failure | What happens |
|---|---|
| 5xx or connection error | One retry with jittered backoff, then the next model, preferring another provider |
| Timeout | Next model at once |
| 429 | Wait if the provider asks for a second or less, otherwise open the breaker for `Retry-After` and move on |
| Bad key or retired model | Breaker opens for 60 s, next model |
| Provider rejects the request (4xx) | Next model; does not count against the breaker |

For streams, fallback is possible until the first meaningful token arrives.

### How the breaker opens and closes

There is one breaker per model, stored in Redis so all gateway processes agree.

- **Closed to open:** at least 3 failures in 30 seconds and at least half of the calls failing. A 429 or a config error opens it at once.
- **Open to half-open:** after 15 seconds, doubling with each repeated trip up to 2 minutes.
- **Half-open to closed:** one request at a time is let through as a probe. Two successes close it; any failure opens it again.

If every model is open, the gateway still tries up to two of them, because a possible answer beats a certain error. Failures from
`X-Tomato-Chaos` use a separate breaker per team and failed provider, so a test can watch one open without affecting other traffic.

## Budgets and rate limits

A request is admitted while `spent + reserved by running requests < budget`, checked and reserved atomically. The reservation is then
replaced by the token counts the provider reported, priced per model. Without reservations, 50 parallel calls could all pass the check on
the last rupee. The final request may overshoot, because its true cost is unknown until it ends.

Postgres (`usage_daily`) is the durable record. If Redis loses its counters they are rebuilt from it. If a stream is cut before the
provider reports usage, the count is estimated and marked as such.

## Semantic cache

### How it avoids wrong answers

Embeddings alone are not safe. In our test pairs, "travel from Delhi to Mumbai" and "travel from Mumbai to Delhi" score 0.99, while
"What is machine learning?" and "Explain machine learning" score 0.86. No threshold separates them, so a hit needs all of these:

1. **Same scope:** team, route, system prompt, earlier turns and parameters must match exactly.
2. **Same meaning-carrying words:** numbers, names, negations and content words must match after removing filler and joining synonyms, and order counts where it changes the meaning.
3. **Similarity at or above the team's threshold** (0.88 by default).

Requests with tools, time-sensitive words ("today", "latest") or chaos headers skip the cache. Hindi script is matched exactly only, because the
embedding model is English. Entries expire by TTL, and a prompt change alters the scope, so old answers stop matching.

The cost is a lower hit rate: a loose paraphrase becomes a miss. A miss costs a few paise; a wrong answer costs trust.

Rule 2 is also the index. Each entry stores a hash of its sorted content words, so a lookup reads only entries that could pass and
computes an embedding only when there is one.

## Guardrails

- **PII:** pattern matching with checks (Verhoeff for Aadhaar, format for PAN), Hindi digits and spoken Hindi numbers included. Values become
  `[PHONE]`, `[PHONE_2]` and so on. The originals are not stored, so they cannot leak from logs, and cannot be restored in replies either.
- **Blocked topics:** keywords first, then embedding similarity. Clear cases end there; only the uncertain middle asks a small LLM, and that verdict is cached.
- **JSON schema:** output is validated here whatever the provider promises. On failure the model gets one repair try with the errors. Streams with a schema are held until valid.

## Prompts, evals and experiments

Versions are immutable. Promotion moves one pointer, `prompts.production_version`, and Redis tells every gateway to reload, so there is no deploy and
rollback is the same action. Evals run as background jobs through the gateway itself, so they use the real routing, cost and trace code. Runs
have heartbeats; if a worker dies another picks the run up.

A/B routing assigns by session or user hash so one person stays on one variant, and reports latency, cost, errors and feedback for each. Shadow traffic copies a sample
to a second model after the reply is sent and compares similarity, speed and cost.

## Data model

| Table | Holds |
|---|---|
| `teams`, `api_keys` | Limits, budget, default route, cache settings, blocked topics; keys stored only as hashes |
| `providers`, `models` | Endpoint and the *name* of the key's environment variable; prices, quality, abilities |
| `routes` | Policy, candidate models, A/B split, shadow target; for all teams or one |
| `prompts`, `prompt_versions` | Immutable versions and the production pointer |
| `datasets`, `eval_runs`, `eval_results` | Test items, run progress, one row per answer |
| `semantic_cache` | Team, scope, question, word hash, 384-number embedding, response, expiry |
| `traces` | One row per request with attempts, tokens, cost, timings, redaction counts, redacted text. Kept 45 days |
| `usage_daily` | Spend by day, team and model. Updated in the same transaction as traces |
| `shadow_results`, `audit_log` | Comparisons; who changed what |

The refund agent keeps its orders and refunds in a separate schema, `refund_app`.

Redis holds only data that can be rebuilt or is short-lived: rate windows, spend counters, breaker state, latency averages and the streams.

## Trade-offs

| Choice | Why | Cost |
|---|---|---|
| Limits and breakers fail open if Redis is down | An outage in our plumbing should not stop every team | Budgets are not enforced meanwhile |
| Postgres for traces | One database to run and back up | Outgrown first as volume rises |
| Python gateway | Required for the backend; waiting on LLMs dominates | CPU per process is the limit, so scale by process |
| Embeddings on local CPU | No extra provider, no text leaving, no per-call cost | English-centred, uses gateway CPU |
| One-way redaction | Nothing to leak | A reply cannot repeat the customer's phone number |
| Providers not editable in the console | A leaked admin login cannot redirect API keys | Adding a provider needs a deploy |

## What breaks first at 10x traffic

1. **Provider quotas.** Free tiers allow very few requests; Groq reported 100 a day per model. Fallback spreads load but cannot create capacity. Fix: paid tiers, more
   providers, several keys per provider.
2. **Gateway CPU.** Streaming is CPU work in Python: parsing and re-sending each chunk. On our 4-CPU machine two processes handled 50 streams with room to spare.
   Fix: more replicas. They share nothing except Redis and Postgres.
3. **The traces table.** Percentiles are computed from raw rows, so the dashboard slows long before writes do. Fix: partition by day and keep hourly
   summaries, then move traces to ClickHouse.
4. **Redis.** It handles a handful of small operations per request, so it goes last. Fix: split the trace stream from limits, then shard by team.

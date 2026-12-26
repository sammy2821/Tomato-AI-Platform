CREATE EXTENSION IF NOT EXISTS vector;

-- ---------- control plane ----------
CREATE TABLE IF NOT EXISTS teams (
  id               uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  name             text UNIQUE NOT NULL,
  source           text NOT NULL DEFAULT 'admin',      -- admin | eval-hook | system
  rpm              int  NOT NULL DEFAULT 60,           -- default per-key requests per minute
  budget_inr       double precision,                   -- NULL = unlimited
  budget_tokens    bigint,
  budget_period    text NOT NULL DEFAULT 'monthly' CHECK (budget_period IN ('daily','monthly')),
  default_route    text NOT NULL DEFAULT 'auto',
  cache_enabled    boolean NOT NULL DEFAULT true,
  cache_threshold  double precision NOT NULL DEFAULT 0.88,
  cache_ttl_s      int NOT NULL DEFAULT 3600,
  blocked_topics   text[] NOT NULL DEFAULT '{}',
  disabled         boolean NOT NULL DEFAULT false,
  created_at       timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS api_keys (
  id          uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  team_id     uuid NOT NULL REFERENCES teams(id) ON DELETE CASCADE,
  name        text NOT NULL DEFAULT 'default',
  prefix      text NOT NULL,                           -- shown in the UI; the key itself is never stored
  key_hash    text UNIQUE NOT NULL,
  rpm         int,                                     -- overrides teams.rpm
  revoked_at  timestamptz,
  created_at  timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS providers (
  name         text PRIMARY KEY,
  base_url     text NOT NULL,
  api_key_env  text NOT NULL,                          -- NAME of the env var, never the secret
  dialect      text NOT NULL DEFAULT 'openai',         -- openai | groq | gemini | mistral
  enabled      boolean NOT NULL DEFAULT true
);

CREATE TABLE IF NOT EXISTS models (
  id               text PRIMARY KEY,                   -- provider/short-name
  provider         text NOT NULL REFERENCES providers(name) ON DELETE CASCADE,
  upstream_id      text NOT NULL,
  input_usd        double precision NOT NULL,          -- per 1M tokens
  output_usd       double precision NOT NULL,
  quality          double precision NOT NULL DEFAULT 0.5,
  latency_prior_ms double precision NOT NULL DEFAULT 1000,
  tools            boolean NOT NULL DEFAULT true,
  json_schema      boolean NOT NULL DEFAULT false,
  vision           boolean NOT NULL DEFAULT false,
  reasoning        boolean NOT NULL DEFAULT false,
  default_params   jsonb NOT NULL DEFAULT '{}',
  enabled          boolean NOT NULL DEFAULT true
);

CREATE TABLE IF NOT EXISTS routes (
  id          uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  team_id     uuid REFERENCES teams(id) ON DELETE CASCADE,   -- NULL = available to every team
  name        text NOT NULL,
  policy      text NOT NULL CHECK (policy IN ('cheapest','fastest','quality')),
  candidates  text[] NOT NULL DEFAULT '{}',                  -- empty = every enabled model
  ab          jsonb,                                         -- {"variants":[{"name","model","weight"}]}
  shadow      jsonb                                          -- {"model","sample_rate"}
);
CREATE UNIQUE INDEX IF NOT EXISTS routes_scope_name
  ON routes (coalesce(team_id, '00000000-0000-0000-0000-000000000000'::uuid), name);

CREATE TABLE IF NOT EXISTS prompts (
  name                text PRIMARY KEY,
  description         text NOT NULL DEFAULT '',
  production_version  int,
  created_at          timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS prompt_versions (
  prompt      text NOT NULL REFERENCES prompts(name) ON DELETE CASCADE,
  version     int  NOT NULL,
  messages    jsonb NOT NULL,                          -- immutable once written
  variables   text[] NOT NULL DEFAULT '{}',
  notes       text NOT NULL DEFAULT '',
  created_by  text NOT NULL DEFAULT '',
  created_at  timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (prompt, version)
);

CREATE TABLE IF NOT EXISTS audit_log (
  id      bigserial PRIMARY KEY,
  ts      timestamptz NOT NULL DEFAULT now(),
  actor   text NOT NULL,
  action  text NOT NULL,
  target  text NOT NULL,
  detail  jsonb NOT NULL DEFAULT '{}'
);

-- ---------- evals ----------
CREATE TABLE IF NOT EXISTS datasets (
  name         text PRIMARY KEY,
  description  text NOT NULL DEFAULT '',
  scorer       text NOT NULL DEFAULT 'exact',          -- exact | contains | json_field:<name> | llm_judge
  items        jsonb NOT NULL,                         -- [{"variables":{}, "expected":""}]
  created_at   timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS eval_runs (
  id           uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  prompt       text NOT NULL,
  versions     int[] NOT NULL,
  models       text[] NOT NULL,
  dataset      text NOT NULL,
  status       text NOT NULL DEFAULT 'queued',         -- queued | running | done | failed
  done         int NOT NULL DEFAULT 0,
  total        int NOT NULL DEFAULT 0,
  summary      jsonb,
  error        text,
  created_by   text NOT NULL DEFAULT '',
  created_at   timestamptz NOT NULL DEFAULT now(),
  heartbeat    timestamptz,
  finished_at  timestamptz
);
CREATE TABLE IF NOT EXISTS eval_results (
  run_id      uuid NOT NULL REFERENCES eval_runs(id) ON DELETE CASCADE,
  version     int NOT NULL,
  model       text NOT NULL,
  item        int NOT NULL,
  expected    text,
  output      text,
  score       double precision,
  latency_ms  double precision,
  cost_inr    double precision,
  tokens      int,
  trace_id    uuid,
  error       text,
  PRIMARY KEY (run_id, version, model, item)
);

-- ---------- semantic cache ----------
-- No ANN index on purpose: `words` narrows a lookup to a handful of rows, which are then compared exactly.
CREATE TABLE IF NOT EXISTS semantic_cache (
  id          bigserial PRIMARY KEY,
  team_id     uuid NOT NULL REFERENCES teams(id) ON DELETE CASCADE,
  scope       text NOT NULL,                           -- hash of everything except the last user message
  query       text NOT NULL,                           -- already redacted
  query_hash  text NOT NULL,
  words       text,                                    -- hash of the sorted content words; NULL = exact match only
  embedding   vector(384),
  response    jsonb NOT NULL,
  hits        int NOT NULL DEFAULT 0,
  created_at  timestamptz NOT NULL DEFAULT now(),
  expires_at  timestamptz NOT NULL,
  UNIQUE (team_id, scope, query_hash)
);
CREATE INDEX IF NOT EXISTS semantic_cache_words ON semantic_cache (team_id, scope, words);
CREATE INDEX IF NOT EXISTS semantic_cache_expiry ON semantic_cache (expires_at);

-- ---------- trace store ----------
CREATE TABLE IF NOT EXISTS traces (
  id                 uuid PRIMARY KEY,
  ts                 timestamptz NOT NULL,
  team_id            uuid,
  team               text NOT NULL,
  key_id             uuid,
  kind               text NOT NULL DEFAULT 'chat',     -- chat | guardrail
  session_id         text,
  route              text,
  policy             text,
  requested_model    text,
  provider           text,
  model              text,
  status             int NOT NULL,
  error_code         text,
  stream             boolean NOT NULL DEFAULT false,
  prompt_tokens      int NOT NULL DEFAULT 0,
  completion_tokens  int NOT NULL DEFAULT 0,
  total_tokens       int NOT NULL DEFAULT 0,
  usage_estimated    boolean NOT NULL DEFAULT false,
  cost_inr           double precision NOT NULL DEFAULT 0,
  saved_inr          double precision NOT NULL DEFAULT 0,
  latency_ms         double precision NOT NULL DEFAULT 0,
  ttft_ms            double precision,
  overhead_ms        double precision,
  cache              text NOT NULL DEFAULT 'bypass',   -- hit | miss | bypass
  cache_similarity   double precision,
  fallback           boolean NOT NULL DEFAULT false,
  attempts           jsonb NOT NULL DEFAULT '[]',
  chaos              text,
  pii                jsonb NOT NULL DEFAULT '{}',
  schema_repaired    boolean NOT NULL DEFAULT false,
  prompt_name        text,
  prompt_version     int,
  ab_variant         text,
  feedback           smallint,
  request            jsonb,
  response           text
);
CREATE INDEX IF NOT EXISTS traces_ts ON traces (ts DESC);
CREATE INDEX IF NOT EXISTS traces_team_ts ON traces (team, ts DESC);
CREATE INDEX IF NOT EXISTS traces_session ON traces (session_id) WHERE session_id IS NOT NULL;

-- Rolled up in the same transaction as the trace insert; outlives trace retention and rebuilds
-- the Redis budget counters if Redis is lost.
CREATE TABLE IF NOT EXISTS usage_daily (
  day         date NOT NULL,                           -- IST day
  team_id     uuid NOT NULL,
  team        text NOT NULL,
  provider    text NOT NULL,
  model       text NOT NULL,
  requests    bigint NOT NULL DEFAULT 0,
  tokens      bigint NOT NULL DEFAULT 0,
  cost_inr    double precision NOT NULL DEFAULT 0,
  PRIMARY KEY (day, team_id, provider, model)
);

CREATE TABLE IF NOT EXISTS shadow_results (
  id               uuid PRIMARY KEY,
  ts               timestamptz NOT NULL DEFAULT now(),
  route            text NOT NULL,
  primary_model    text NOT NULL,
  shadow_model     text NOT NULL,
  primary_output   text,
  shadow_output    text,
  primary_ms       double precision,
  shadow_ms        double precision,
  primary_inr      double precision,
  shadow_inr       double precision,
  similarity       double precision,
  error            text
);
CREATE INDEX IF NOT EXISTS shadow_ts ON shadow_results (ts DESC);

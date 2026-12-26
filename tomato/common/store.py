"""Postgres and Redis connections, schema bootstrap, and the Redis Lua scripts."""

import asyncio
import json
import logging
from pathlib import Path

import asyncpg
import redis.asyncio as aioredis

from .config import settings

log = logging.getLogger("tomato.store")

TRACE_STREAM = "tomato:traces"
SHADOW_STREAM = "tomato:shadow"
INVALIDATE_CHANNEL = "tomato:invalidate"
EVAL_WAKE = "tomato:evals:wake"  # list; a push tells the runner there is a new run


async def _init_conn(conn):
    for t in ("json", "jsonb"):
        await conn.set_type_codec(t, encoder=json.dumps, decoder=json.loads, schema="pg_catalog")


async def _no_reset(_conn):
    """We never change session state, so skip asyncpg's RESET round trip on every release."""


async def connect_pg(min_size=1, max_size=10) -> asyncpg.Pool:
    """Retries so services can start in any order. Statement cache is off for pooled Postgres (Neon, PgBouncer)."""
    for attempt in range(30):
        try:
            return await asyncpg.create_pool(
                settings.database_url,
                min_size=min_size if settings.pg_keep_warm else 0,
                max_inactive_connection_lifetime=300 if settings.pg_keep_warm else 60,
                max_size=max_size,
                init=_init_conn,
                reset=_no_reset,
                command_timeout=20,
                statement_cache_size=0 if "pooler" in settings.database_url else 100,
            )
        except (OSError, asyncpg.PostgresError) as e:
            if attempt == 29:
                raise
            log.warning("postgres not ready (%s), retrying", type(e).__name__)
            await asyncio.sleep(1)
    raise RuntimeError("unreachable")


def connect_redis() -> aioredis.Redis:
    return aioredis.from_url(
        settings.redis_url,
        socket_connect_timeout=2,
        socket_timeout=10,
        max_connections=200,
        health_check_interval=30,
    )


async def bootstrap(pg: asyncpg.Pool):
    sql = Path(__file__).with_name("schema.sql").read_text()
    async with pg.acquire() as c, c.transaction():
        await c.execute("SELECT pg_advisory_xact_lock(827364)")  # services boot concurrently
        await c.execute(sql)


async def invalidate(redis: aioredis.Redis, what: str = "all"):
    """Tell every gateway process to drop its in-memory config now rather than at TTL expiry."""
    await redis.publish(INVALIDATE_CHANNEL, what)


# Rate limit + budget admission in one round trip, atomically.
# KEYS: rpm zset, spend hash, reservation zset
# ARGV: now_ms, request_id, rpm, budget_micro_inr(-1), budget_tokens(-1), est_micro_inr, est_tokens, resv_ttl_ms, key_ttl_s
# -> {code, a, b}: ok | rpm(retry_ms) | hydrate | cost(spent) | tokens(spent)
ADMIT_LUA = """
local now = tonumber(ARGV[1])
local rpm = tonumber(ARGV[3])
redis.call('ZREMRANGEBYSCORE', KEYS[1], '-inf', now - 60000)
local n = redis.call('ZCARD', KEYS[1])
if n >= rpm then
  local oldest = redis.call('ZRANGE', KEYS[1], 0, 0, 'WITHSCORES')
  local wait = 60000
  if oldest[2] then wait = tonumber(oldest[2]) + 60000 - now end
  return {'rpm', tostring(wait), '0'}
end
if redis.call('EXISTS', KEYS[2]) == 0 then return {'hydrate', '0', '0'} end
local cost = tonumber(redis.call('HGET', KEYS[2], 'cost') or '0')
local tokens = tonumber(redis.call('HGET', KEYS[2], 'tokens') or '0')
local maxcost, maxtok = tonumber(ARGV[4]), tonumber(ARGV[5])
if maxcost >= 0 or maxtok >= 0 then
  -- Reservations of crashed requests expire by score, so they can never leak budget.
  redis.call('ZREMRANGEBYSCORE', KEYS[3], '-inf', now)
  local rc, rt = 0, 0
  for _, m in ipairs(redis.call('ZRANGE', KEYS[3], 0, -1)) do
    local c, t = string.match(m, '^[^|]*|([%d%.]+)|(%d+)$')
    rc = rc + tonumber(c); rt = rt + tonumber(t)
  end
  if maxcost >= 0 and cost + rc >= maxcost then return {'cost', tostring(cost), tostring(rc)} end
  if maxtok >= 0 and tokens + rt >= maxtok then return {'tokens', tostring(tokens), tostring(rt)} end
  redis.call('ZADD', KEYS[3], now + tonumber(ARGV[8]), ARGV[2] .. '|' .. ARGV[6] .. '|' .. ARGV[7])
  redis.call('PEXPIRE', KEYS[3], ARGV[8])
end
redis.call('ZADD', KEYS[1], now, ARGV[2])
redis.call('PEXPIRE', KEYS[1], 61000)
return {'ok', tostring(rpm - n - 1), '0'}
"""

# KEYS: spend hash, reservation zset. ARGV: reservation member, actual micro_inr, actual tokens, ttl_s
SETTLE_LUA = """
redis.call('ZREM', KEYS[2], ARGV[1])
redis.call('HINCRBYFLOAT', KEYS[1], 'cost', ARGV[2])
redis.call('HINCRBY', KEYS[1], 'tokens', ARGV[3])
redis.call('EXPIRE', KEYS[1], ARGV[4])
return 1
"""

# Circuit breaker. One hash per deployment: state, open_until, trips, probe_until, probe_ok, and
# per-10s-bucket counters f:<bucket> / t:<bucket>.
# acquire -> 'closed' | 'open' | 'probe'
BREAKER_ACQUIRE_LUA = """
local now = tonumber(ARGV[1])
local s = redis.call('HMGET', KEYS[1], 'state', 'open_until', 'probe_until')
if not s[1] or s[1] == 'closed' then return 'closed' end
if now < tonumber(s[2] or '0') then return 'open' end
if s[3] and now < tonumber(s[3]) then return 'open' end  -- someone else is probing
redis.call('HSET', KEYS[1], 'state', 'half_open', 'probe_until', now + tonumber(ARGV[2]))
return 'probe'
"""

# ARGV: now_ms, ok(1/0), force_open_ms(0 = use the window), window_ms, min_failures, ratio, cooldown_ms
# -> resulting state
BREAKER_RECORD_LUA = """
local now, ok, force = tonumber(ARGV[1]), ARGV[2] == '1', tonumber(ARGV[3])
local state = redis.call('HGET', KEYS[1], 'state') or 'closed'
redis.call('PEXPIRE', KEYS[1], 900000)
local function open(ms)
  local trips = redis.call('HINCRBY', KEYS[1], 'trips', 1)
  if ms == 0 then ms = math.min(tonumber(ARGV[7]) * 2 ^ (trips - 1), 120000) end
  redis.call('HSET', KEYS[1], 'state', 'open', 'open_until', now + ms, 'probe_ok', 0)
  redis.call('HDEL', KEYS[1], 'probe_until')
  return 'open'
end
if ok then
  if state == 'closed' then
    local b = math.floor(now / 10000)
    redis.call('HINCRBY', KEYS[1], 't:' .. b, 1)
    redis.call('HDEL', KEYS[1], 't:' .. (b - 7), 'f:' .. (b - 7))
    return 'closed'
  end
  redis.call('HDEL', KEYS[1], 'probe_until')
  if redis.call('HINCRBY', KEYS[1], 'probe_ok', 1) >= 2 then
    redis.call('DEL', KEYS[1])
    return 'closed'
  end
  redis.call('HSET', KEYS[1], 'state', 'half_open', 'open_until', now)
  return 'half_open'
end
if force > 0 then return open(force) end
if state == 'half_open' then return open(0) end
if state == 'open' then return 'open' end
local b = math.floor(now / 10000)
redis.call('HINCRBY', KEYS[1], 't:' .. b, 1)
redis.call('HINCRBY', KEYS[1], 'f:' .. b, 1)
local f, t = 0, 0
for i = 0, math.ceil(tonumber(ARGV[4]) / 10000) - 1 do
  t = t + tonumber(redis.call('HGET', KEYS[1], 't:' .. (b - i)) or '0')
  f = f + tonumber(redis.call('HGET', KEYS[1], 'f:' .. (b - i)) or '0')
end
if f >= tonumber(ARGV[5]) and f / t >= tonumber(ARGV[6]) then return open(0) end
return 'closed'
"""

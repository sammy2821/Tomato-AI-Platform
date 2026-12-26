"""In-memory view of the control plane, so the hot path does not query Postgres for config.

Dropped on a pub/sub message (an admin change is live in milliseconds) and after TTL_S as a safety net.
"""

import asyncio
import logging
import os
import time

from ..common.config import hash_key, settings
from ..common.store import INVALIDATE_CHANNEL

log = logging.getLogger("tomato.state")
TTL_S = 30


class State:
    def __init__(self, pg, redis):
        self.pg, self.redis = pg, redis
        self._keys: dict[str, tuple[float, dict]] = {}
        self._prompts: dict[tuple, tuple[float, dict]] = {}
        self._catalog: tuple[float, dict] | None = None
        self._lock = asyncio.Lock()

    def clear(self):
        self._keys.clear()
        self._prompts.clear()
        self._catalog = None

    async def listen(self):
        while True:
            try:
                async with self.redis.pubsub() as ps:
                    await ps.subscribe(INVALIDATE_CHANNEL)
                    self.clear()  # anything missed while disconnected
                    while True:
                        if await ps.get_message(ignore_subscribe_messages=True, timeout=5):
                            self.clear()
            except asyncio.CancelledError:
                raise
            except Exception as e:
                log.warning("invalidation listener reconnecting: %s", type(e).__name__)
                await asyncio.sleep(1)

    async def key(self, token: str) -> dict | None:
        """-> {"key_id", "rpm", "team": {...}} or None. Misses always hit Postgres, so a new key works at once."""
        h = hash_key(token)
        hit = self._keys.get(h)
        if hit and hit[0] > time.monotonic():
            return hit[1]
        row = await self.pg.fetchrow(
            "SELECT k.id AS key_id, coalesce(k.rpm, t.rpm) AS key_rpm, t.* FROM api_keys k JOIN teams t ON t.id = k.team_id "
            "WHERE k.key_hash = $1 AND k.revoked_at IS NULL",
            h,
        )
        if not row:
            return None
        team = dict(row)
        value = {"key_id": team.pop("key_id"), "rpm": team.pop("key_rpm"), "team": team}
        if len(self._keys) > 10_000:
            self._keys.clear()
        self._keys[h] = (time.monotonic() + TTL_S, value)
        return value

    async def catalog(self) -> dict:
        """-> {"providers": {name: row}, "models": {id: row}, "aliases": {name: id}, "routes": {(team_id|None, name): row}}"""
        if self._catalog and self._catalog[0] > time.monotonic():
            return self._catalog[1]
        async with self._lock:
            if self._catalog and self._catalog[0] > time.monotonic():
                return self._catalog[1]
            providers = {}
            for r in await self.pg.fetch("SELECT * FROM providers WHERE enabled ORDER BY name"):
                key = os.getenv(r["api_key_env"], "")
                if key:  # a provider without a key is simply not part of the platform
                    providers[r["name"]] = {**r, "api_key": key}
            if settings.mock_provider_url:
                for n in ("mock-a", "mock-b"):
                    if n in providers:
                        providers[n]["base_url"] = f"{settings.mock_provider_url}/{n}/v1"
            models, aliases = {}, {}
            for r in await self.pg.fetch("SELECT * FROM models WHERE enabled ORDER BY id"):
                if r["provider"] in providers:
                    models[r["id"]] = dict(r)
                    for a in (r["id"], r["upstream_id"], r["id"].split("/", 1)[-1]):
                        aliases.setdefault(a.lower(), r["id"])
            routes = {(r["team_id"], r["name"].lower()): dict(r) for r in await self.pg.fetch("SELECT * FROM routes")}
            cat = {"providers": providers, "models": models, "aliases": aliases, "routes": routes}
            self._catalog = (time.monotonic() + TTL_S, cat)
            return cat

    async def prompt(self, name: str, version: int | None) -> dict | None:
        k = (name, version)
        hit = self._prompts.get(k)
        if hit and hit[0] > time.monotonic():
            return hit[1]
        row = await self.pg.fetchrow(
            "SELECT v.* FROM prompts p JOIN prompt_versions v ON v.prompt = p.name AND v.version = coalesce($2, p.production_version) WHERE p.name = $1",
            name, version,
        )  # fmt: skip
        if row:
            self._prompts[k] = (time.monotonic() + TTL_S, dict(row))
        return dict(row) if row else None

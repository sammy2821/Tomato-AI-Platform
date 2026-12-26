"""Circuit breaker per deployment (provider + model), shared by all gateway processes through Redis.

closed    -> open       when >= BREAKER_MIN_FAILURES in the window AND failure ratio >= BREAKER_FAILURE_RATIO,
                        or at once on a 429 (for Retry-After) or a config error (bad key, retired model)
open      -> half_open  after the cooldown: 15s, doubling per consecutive trip, max 120s
half_open -> closed     after 2 successful probes; one probe at a time, others keep skipping
half_open -> open       on any failed probe

Chaos-header failures are recorded under a separate scope (team + failed providers), so a test can watch a breaker open
without taking the provider away from real traffic.
"""

import logging
import time

from redis.exceptions import RedisError

from ..common.config import settings
from ..common.store import BREAKER_ACQUIRE_LUA, BREAKER_RECORD_LUA

log = logging.getLogger("tomato.breaker")
PROBE_LEASE_MS = 30_000


class Breaker:
    def __init__(self, redis):
        self._acquire = redis.register_script(BREAKER_ACQUIRE_LUA)
        self._record = redis.register_script(BREAKER_RECORD_LUA)

    @staticmethod
    def key(scope: str, model_id: str) -> str:
        return f"cb:{scope}:{model_id}"

    async def acquire(self, scope: str, model_id: str) -> str:
        """closed | probe -> go ahead; open -> skip. Fails open if Redis is down."""
        try:
            r = await self._acquire(keys=[self.key(scope, model_id)], args=[int(time.time() * 1000), PROBE_LEASE_MS])
            return r.decode()
        except (RedisError, OSError) as e:
            log.warning("breaker acquire failed: %s", type(e).__name__)
            return "closed"

    async def record(self, scope: str, model_id: str, ok: bool, force_open_s: float = 0) -> str:
        try:
            r = await self._record(
                keys=[self.key(scope, model_id)],
                args=[
                    int(time.time() * 1000), int(ok), int(force_open_s * 1000), settings.breaker_window_s * 1000,
                    settings.breaker_min_failures, settings.breaker_failure_ratio, settings.breaker_cooldown_s * 1000,
                ],
            )  # fmt: skip
            return r.decode()
        except (RedisError, OSError) as e:
            log.warning("breaker record failed: %s", type(e).__name__)
            return "unknown"

"""Resolve the requested model to a route, and a route to an ordered list of deployments to try."""

import hashlib
import logging
import random
import time
from dataclasses import dataclass, field

from .errors import ApiError

log = logging.getLogger("tomato.router")
LATENCY_KEY = "latency"  # redis hash: model id -> "ewma_ms|unix_ts"
STALE_S = 600


@dataclass
class Plan:
    route: str
    policy: str
    models: list[dict]  # in the order to try
    ab_variant: str | None = None
    shadow: dict | None = None
    pinned: bool = False
    notes: list[str] = field(default_factory=list)


class LatencyBook:
    """EWMA of observed time-to-first-token per model, shared through Redis, read from local memory."""

    def __init__(self, redis):
        self.redis = redis
        self.data: dict[str, tuple[float, float]] = {}
        self._pending: dict[str, float] = {}

    def observe(self, model_id: str, ms: float):
        old = self.get(model_id)
        self.data[model_id] = (ms if old is None else 0.7 * old + 0.3 * ms, time.time())
        self._pending[model_id] = self.data[model_id][0]

    def get(self, model_id: str) -> float | None:
        v = self.data.get(model_id)
        return v[0] if v and time.time() - v[1] < STALE_S else None  # stale -> prior, so slow models get re-explored

    async def sync(self):
        pending, self._pending = self._pending, {}
        if pending:
            await self.redis.hset(LATENCY_KEY, mapping={k: f"{v}|{time.time()}" for k, v in pending.items()})
        for k, v in (await self.redis.hgetall(LATENCY_KEY)).items():
            ms, ts = v.decode().split("|")
            k = k.decode()
            if float(ts) > self.data.get(k, (0, 0))[1]:
                self.data[k] = (float(ms), float(ts))


def estimate_tokens(body: dict) -> tuple[int, int]:
    """(prompt, completion) guess for routing and reservations only. Billing uses provider counts."""
    chars = sum(len(str(m.get("content") or "")) + len(str(m.get("tool_calls") or "")) for m in body["messages"])
    chars += len(str(body.get("tools") or "")) + len(str(body.get("response_format") or ""))
    limit = body.get("max_completion_tokens") or body.get("max_tokens") or 500
    return chars // 4 + 20, min(limit, 500)


def cost_usd(model: dict, prompt: int, completion: int) -> float:
    return (model["input_usd"] * prompt + model["output_usd"] * completion) / 1e6


def order(models: list[dict], policy: str, body: dict, latency: LatencyBook) -> list[dict]:
    pt, ct = estimate_tokens(body)
    if policy == "cheapest":
        key = lambda m: (cost_usd(m, pt, ct), -m["quality"])  # noqa: E731
    elif policy == "fastest":
        key = lambda m: (latency.get(m["id"]) or m["latency_prior_ms"], cost_usd(m, pt, ct))  # noqa: E731
    else:
        key = lambda m: (-m["quality"], cost_usd(m, pt, ct))  # noqa: E731
    # A small max_tokens is eaten by hidden reasoning and yields empty answers, so reasoning models go last.
    limit = body.get("max_completion_tokens") or body.get("max_tokens")
    tight = limit is not None and limit < 200
    return sorted(models, key=lambda m: (tight and m["reasoning"], *key(m)))


def _needs_vision(body: dict) -> bool:
    return any(
        isinstance(m.get("content"), list) and any(isinstance(p, dict) and p.get("type") == "image_url" for p in m["content"])
        for m in body["messages"]
    )


def make_plan(cat: dict, team: dict, body: dict, latency: LatencyBook, sticky: str, no_fallback: bool) -> Plan:
    requested = str(body.get("model") or "auto")
    name = requested.lower()
    routes = cat["routes"]
    route = routes.get((team["id"], name)) or routes.get((None, name))
    pinned = None
    if route is None:
        pinned = cat["aliases"].get(name)
        # Unknown names ("auto", "gpt-4o", typos) use the team's default route.
        d = (team["default_route"] or "auto").lower()
        route = routes.get((team["id"], d)) or routes.get((None, d)) or {"name": "auto", "policy": "cheapest", "candidates": [], "ab": None, "shadow": None}

    usable = [
        m for m in cat["models"].values()
        if (m["tools"] or not body.get("tools")) and (m["vision"] or not _needs_vision(body))
    ]  # fmt: skip
    listed = [m for m in usable if not route["candidates"] or m["id"] in route["candidates"]]
    ranked = order(listed, route["policy"], body, latency)
    # Models outside the route's list are a last resort: serving from an unlisted model beats an outage.
    ranked += order([m for m in usable if m not in listed], route["policy"], body, latency)

    plan = Plan(route["name"], route["policy"], ranked, shadow=route.get("shadow"))
    first = None
    if pinned:
        first = cat["models"][pinned]
        plan.route, plan.pinned, plan.shadow = "pinned", True, None
    elif route.get("ab") and route["ab"].get("variants"):
        variants = [v for v in route["ab"]["variants"] if v.get("model") in cat["models"]]
        if variants:
            # Sticky: the same user or session always lands in the same arm.
            bucket = int(hashlib.sha256(f"{route['name']}:{sticky}".encode()).hexdigest()[:12], 16) / 16**12
            total, acc = sum(v["weight"] for v in variants), 0.0
            for v in variants:
                acc += v["weight"] / total
                if bucket < acc or v is variants[-1]:
                    plan.ab_variant, first = v["name"], cat["models"][v["model"]]
                    break
    if first:
        plan.models = [first] + [m for m in ranked if m["id"] != first["id"]]
    if no_fallback:
        plan.models = plan.models[:1]
    if not plan.models:
        raise ApiError(503, "No configured provider can serve this request.", "no_provider_available", "server_error")
    return plan


def backoff(attempt: int) -> float:
    return min(0.15 * 2**attempt, 1.0) * random.uniform(0.5, 1.0)

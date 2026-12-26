"""All configuration comes from environment variables. See .env.example."""

import hashlib
import hmac
import os
import re
from dataclasses import dataclass
from datetime import timedelta, timezone

IST = timezone(timedelta(hours=5, minutes=30))  # budgets and reports use Indian days


def _bool(name: str, default: bool) -> bool:
    return os.getenv(name, str(default)).strip().lower() in ("1", "true", "yes", "on")


@dataclass(frozen=True)
class Settings:
    # asyncpg does not know libpq's channel_binding option, which Neon puts in its URLs.
    database_url: str = re.sub(r"[?&]channel_binding=\w+", "", os.getenv("DATABASE_URL", "postgresql://tomato:tomato@localhost:5432/tomato"))
    # false lets every idle connection close, so a serverless Postgres can suspend between requests.
    pg_keep_warm: bool = _bool("PG_KEEP_WARM", True)
    redis_url: str = os.getenv("REDIS_URL", "redis://localhost:6379/0")
    # Derives internal service keys and signs admin sessions.
    master_secret: str = os.getenv("MASTER_SECRET", "dev-only-change-me")
    gateway_url: str = os.getenv("GATEWAY_URL", "http://localhost:8000").rstrip("/")

    admin_user: str = os.getenv("ADMIN_USER", "admin")
    admin_password: str = os.getenv("ADMIN_PASSWORD", "tomato-admin")
    viewer_user: str = os.getenv("VIEWER_USER", "viewer")
    viewer_password: str = os.getenv("VIEWER_PASSWORD", "tomato-viewer")
    mcp_token: str = os.getenv("MCP_TOKEN", "")

    eval_hooks: bool = _bool("EVAL_HOOKS_ENABLED", False)
    eval_hook_max_teams_per_hour: int = int(os.getenv("EVAL_HOOK_MAX_TEAMS_PER_HOUR", "300"))
    mock_provider_url: str = os.getenv("MOCK_PROVIDER_URL", "")  # load tests and CI only

    usd_inr: float = float(os.getenv("USD_INR", "92.3"))
    embed_model_dir: str = os.getenv("EMBED_MODEL_DIR", "models/minilm")

    connect_timeout: float = float(os.getenv("PROVIDER_CONNECT_TIMEOUT_S", "3"))
    first_token_timeout: float = float(os.getenv("PROVIDER_FIRST_TOKEN_TIMEOUT_S", "12"))
    request_timeout: float = float(os.getenv("PROVIDER_REQUEST_TIMEOUT_S", "25"))
    total_deadline: float = float(os.getenv("TOTAL_DEADLINE_S", "75"))
    max_body_bytes: int = int(os.getenv("MAX_BODY_BYTES", str(4 * 1024 * 1024)))

    breaker_window_s: int = int(os.getenv("BREAKER_WINDOW_S", "30"))
    breaker_min_failures: int = int(os.getenv("BREAKER_MIN_FAILURES", "3"))
    breaker_failure_ratio: float = float(os.getenv("BREAKER_FAILURE_RATIO", "0.5"))
    breaker_cooldown_s: float = float(os.getenv("BREAKER_COOLDOWN_S", "15"))

    trace_retention_days: int = int(os.getenv("TRACE_RETENTION_DAYS", "45"))


settings = Settings()


def internal_key(service: str) -> str:
    """Deterministic API key for one of our own services; nothing to store or distribute."""
    digest = hmac.new(settings.master_secret.encode(), f"svc:{service}".encode(), hashlib.sha256)
    return "tk_svc_" + digest.hexdigest()[:40]


def hash_key(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()

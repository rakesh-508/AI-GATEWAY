"""Settings for every service, read from environment variables (or a .env file).

Why a settings class rather than calling os.getenv() everywhere:
- All settings live in one place, so it's easy to see what the app needs.
- Pydantic checks types at startup. A wrong value fails immediately, not halfway through a request.
- Tests can create a Settings object with different values (dependency inversion).
"""

from functools import lru_cache
from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict

# The repo root holds the .env file: backend/src/tomato/shared/config.py -> up 4 levels.
_REPO_ROOT = Path(__file__).resolve().parents[4]


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=_REPO_ROOT / ".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    environment: str = "local"
    log_level: str = "INFO"

    # 127.0.0.1, not "localhost": on Windows, "localhost" tries IPv6 first and each NEW connection
    # waits ~2 s before falling back to IPv4 (measured in the Step 16 load test).
    database_url: str = "postgresql://tomato:tomato@127.0.0.1:5433/tomato"
    redis_url: str = "redis://127.0.0.1:6379/0"

    groq_api_key: str = ""
    gemini_api_key: str = ""
    # Provider URLs. Only changed for the load test (Step 16), which points them at a local mock LLM.
    groq_base_url: str = "https://api.groq.com/openai/v1"
    gemini_base_url: str = "https://generativelanguage.googleapis.com/v1beta/openai"

    enable_eval_hooks: bool = False
    # The test hooks are public on the live site (graders call them), so they are fenced in:
    eval_team_default_budget_inr: float = 5.0   # a test team made without budget_inr gets this ₹ cap
    eval_team_max_per_ip_per_hour: int = 30     # stops anyone scripting thousands of teams on our free quota

    # --- Resilience (Step 6) ---
    provider_timeout_s: float = 30.0      # give up on one provider call after this, then fall back
    retry_max_attempts: int = 2           # per model: 1 try + 1 retry on 5xx/network (not timeouts)
    retry_base_delay_s: float = 0.2       # first backoff wait; doubles each retry (plus jitter)
    breaker_failure_threshold: int = 3    # failures in a row that open a provider's circuit breaker
    breaker_cooldown_s: float = 30.0      # how long it stays open before one test call

    # Semantic cache (Step 10). Per-team on/off, threshold and TTL live on the team row.
    # Keep the auth version in memory via Redis pub/sub (no Redis round trip per request). Tests turn it off
    # so a change made by the test is seen with certainty on the very next request (pub/sub takes ~1 ms).
    auth_version_watch: bool = True
    semantic_cache: bool = True            # master switch for the whole gateway
    shadow_max_in_flight: int = 4          # G3: shadow copies running at once per process; more → skipped

    # Control plane (Step 11): admins send "Authorization: Bearer <ADMIN_TOKEN>". Empty = admin API locked.
    admin_token: str = ""
    # Optional second login that can only LOOK (plus chat with the demo refund agent). Safe to share. Empty = off.
    reviewer_token: str = ""

    # Eval worker (Step 12): it calls the gateway like any app does.
    gateway_url: str = "http://127.0.0.1:8000"
    # Refund agent (Step 13): a normal app of one team, calling the gateway with that team's key.
    agent_api_key: str = ""
    agent_model: str = "auto"  # "auto" = the team's routing policy decides
    agent_url: str = "http://127.0.0.1:8002"  # where the control plane (admin UI) finds the agent service
    admin_ui_dir: str = ""  # built React admin UI; empty = <repo>/frontend/dist

    eval_concurrency: int = 2  # calls at once per run: free tiers allow only a few requests per second


@lru_cache
def get_settings() -> Settings:
    """Return one shared Settings object (created once, then reused)."""
    return Settings()

"""Central configuration. Everything is read from environment variables so the
same image runs locally, in tests and in production without code changes."""
from __future__ import annotations

import os
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _f(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, default))
    except ValueError:
        return default


def _i(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, default))
    except ValueError:
        return default


def _b(name: str, default: bool) -> bool:
    v = os.environ.get(name)
    if v is None:
        return default
    return v.strip().lower() in {"1", "true", "yes", "on"}


class Settings:
    """Read lazily (properties) so tests can monkeypatch env vars per test."""

    @property
    def db_path(self) -> str:
        return os.environ.get("DB_PATH", str(ROOT / "twiggy.db"))

    @property
    def data_dir(self) -> Path:
        return Path(os.environ.get("DATA_DIR", str(ROOT / "data")))

    # --- simulator: 1 simulated minute == this many real seconds -------------
    @property
    def sim_seconds_per_min(self) -> float:
        return _f("SIM_SECONDS_PER_MIN", 3.0)

    # --- confirmation / guardrails -----------------------------------------
    @property
    def confirmation_ttl_seconds(self) -> int:
        return _i("CONFIRMATION_TTL_SECONDS", 600)

    @property
    def high_value_threshold(self) -> int:
        return _i("HIGH_VALUE_THRESHOLD", 2000)

    @property
    def max_qty_per_line(self) -> int:
        return _i("MAX_QTY_PER_LINE", 25)

    @property
    def max_items_per_cart(self) -> int:
        return _i("MAX_ITEMS_PER_CART", 60)

    # --- auth ----------------------------------------------------------------
    @property
    def session_ttl_days(self) -> int:
        return _i("SESSION_TTL_DAYS", 30)

    @property
    def eval_token_ttl_hours(self) -> int:
        return _i("EVAL_TOKEN_TTL_HOURS", 72)

    @property
    def eval_token_rate_per_min(self) -> int:
        return _i("EVAL_TOKEN_RATE_PER_MIN", 600)

    # --- delivery model --------------------------------------------------------
    @property
    def courier_speed_kmph(self) -> float:
        return _f("COURIER_SPEED_KMPH", 24.0)

    @property
    def delivery_fee(self) -> int:
        # Deliberately 0: "total" == sum of dish prices, so a budget such as
        # "under 300" is unambiguous for users, tests and the agent.
        return _i("DELIVERY_FEE", 0)

    # --- LLM (any OpenAI-compatible chat-completions endpoint) -----------------
    @property
    def llm_base_url(self) -> str:
        return os.environ.get("LLM_BASE_URL", "https://api.groq.com/openai/v1").rstrip("/")

    @property
    def llm_api_key(self) -> str:
        return os.environ.get("LLM_API_KEY", "").strip()

    @property
    def llm_model(self) -> str:
        return os.environ.get("LLM_MODEL", "llama-3.3-70b-versatile")

    @property
    def llm_price_in(self) -> float:  # USD per 1M input tokens (for the eval cost column)
        return _f("LLM_PRICE_IN_PER_M", 0.59)

    @property
    def llm_price_out(self) -> float:
        return _f("LLM_PRICE_OUT_PER_M", 0.79)

    @property
    def agent_mode(self) -> str:
        """'llm' when a key is configured, otherwise the deterministic 'rules' agent."""
        forced = os.environ.get("AGENT_MODE", "").strip().lower()
        if forced in {"llm", "rules"}:
            return forced
        return "llm" if self.llm_api_key else "rules"

    @property
    def public_base_url(self) -> str:
        return os.environ.get("PUBLIC_BASE_URL", "").rstrip("/")


settings = Settings()

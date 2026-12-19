"""Settings, read from environment variables (or a .env file)."""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

try:
    from dotenv import load_dotenv

    load_dotenv()
except ImportError:  # dotenv is optional
    pass


def _f(name: str, default: float) -> float:
    return float(os.getenv(name, default))


def _i(name: str, default: int) -> int:
    return int(os.getenv(name, default))


LIVE_CONFIRM_PHRASE = "I_ACCEPT_THE_RISK"


@dataclass
class Config:
    mode: str = field(default_factory=lambda: os.getenv("MODE", "paper").lower())
    live_confirm: str = field(default_factory=lambda: os.getenv("LIVE_CONFIRM", ""))
    anthropic_api_key: str = field(default_factory=lambda: os.getenv("ANTHROPIC_API_KEY", ""))
    kraken_api_key: str = field(default_factory=lambda: os.getenv("KRAKEN_API_KEY", ""))
    kraken_api_secret: str = field(default_factory=lambda: os.getenv("KRAKEN_API_SECRET", ""))

    starting_cash_aud: float = field(default_factory=lambda: _f("STARTING_CASH_AUD", 250))
    pairs: list[str] = field(
        default_factory=lambda: [p.strip().upper() for p in os.getenv("PAIRS", "XBTAUD,ETHAUD").split(",") if p.strip()]
    )
    tick_minutes: int = field(default_factory=lambda: _i("TICK_MINUTES", 15))

    max_position_pct: float = field(default_factory=lambda: _f("MAX_POSITION_PCT", 45))
    max_total_exposure_pct: float = field(default_factory=lambda: _f("MAX_TOTAL_EXPOSURE_PCT", 90))
    daily_loss_limit_pct: float = field(default_factory=lambda: _f("DAILY_LOSS_LIMIT_PCT", 5))
    max_drawdown_pct: float = field(default_factory=lambda: _f("MAX_DRAWDOWN_PCT", 20))
    max_trades_per_day: int = field(default_factory=lambda: _i("MAX_TRADES_PER_DAY", 3))
    min_confidence: float = field(default_factory=lambda: _f("MIN_CONFIDENCE", 0.65))
    stop_loss_pct: float = field(default_factory=lambda: _f("STOP_LOSS_PCT", 4))
    take_profit_pct: float = field(default_factory=lambda: _f("TAKE_PROFIT_PCT", 6))
    # When price reaches take-profit, the stop is swapped for a limit sell (maker fee). If price then falls back
    # this many percentage points below the take-profit level before it fills, the limit is pulled and the stop re-armed.
    take_profit_fallback_pct: float = field(default_factory=lambda: _f("TAKE_PROFIT_FALLBACK_PCT", 1))
    order_timeout_minutes: int = field(default_factory=lambda: _i("ORDER_TIMEOUT_MINUTES", 60))

    maker_fee_pct: float = field(default_factory=lambda: _f("MAKER_FEE_PCT", 0.40))
    taker_fee_pct: float = field(default_factory=lambda: _f("TAKER_FEE_PCT", 0.80))

    llm_backend: str = field(default_factory=lambda: os.getenv("LLM_BACKEND", "claude_code").lower())
    claude_bin: str = field(default_factory=lambda: os.getenv("CLAUDE_BIN", "claude"))
    claude_timeout_s: int = field(default_factory=lambda: _i("CLAUDE_TIMEOUT_S", 300))
    analyst_model: str = field(default_factory=lambda: os.getenv("ANALYST_MODEL", "claude-haiku-5-5"))
    analyst_effort: str = field(default_factory=lambda: os.getenv("ANALYST_EFFORT", "low"))
    head_trader_model: str = field(default_factory=lambda: os.getenv("HEAD_TRADER_MODEL", "claude-opus-5-5"))
    head_trader_effort: str = field(default_factory=lambda: os.getenv("HEAD_TRADER_EFFORT", "medium"))
    max_debates_per_day: int = field(default_factory=lambda: _i("MAX_DEBATES_PER_DAY", 24))
    forced_review_hours: float = field(default_factory=lambda: _f("FORCED_REVIEW_HOURS", 4))

    telegram_bot_token: str = field(default_factory=lambda: os.getenv("TELEGRAM_BOT_TOKEN", ""))
    telegram_chat_id: str = field(default_factory=lambda: os.getenv("TELEGRAM_CHAT_ID", ""))
    heartbeat_url: str = field(default_factory=lambda: os.getenv("HEARTBEAT_URL", ""))

    timezone: str = field(default_factory=lambda: os.getenv("TIMEZONE", "Australia/Brisbane"))
    data_dir: Path = field(default_factory=lambda: Path(os.getenv("DATA_DIR", "./data")))

    @property
    def is_live(self) -> bool:
        return self.mode == "live"

    @property
    def round_trip_fee_pct(self) -> float:
        """Realistic round trip: limit (maker) entry, market (taker) exit on a stop-loss."""
        return self.maker_fee_pct + self.taker_fee_pct

    @property
    def kill_file(self) -> Path:
        return self.data_dir / "KILL"

    def validate(self) -> None:
        if self.mode not in ("paper", "live"):
            raise ValueError("MODE must be 'paper' or 'live'")
        if self.llm_backend not in ("claude_code", "api"):
            raise ValueError("LLM_BACKEND must be 'claude_code' or 'api'")
        if self.llm_backend == "api" and not self.anthropic_api_key:
            raise ValueError("ANTHROPIC_API_KEY is required when LLM_BACKEND=api")
        if self.is_live:
            if self.live_confirm != LIVE_CONFIRM_PHRASE:
                raise ValueError(f"Live mode needs LIVE_CONFIRM={LIVE_CONFIRM_PHRASE}")
            if not (self.kraken_api_key and self.kraken_api_secret):
                raise ValueError("Live mode needs KRAKEN_API_KEY and KRAKEN_API_SECRET")
        if not self.pairs:
            raise ValueError("PAIRS is empty")
        if self.take_profit_pct <= self.round_trip_fee_pct:
            raise ValueError("TAKE_PROFIT_PCT must be well above round-trip fees")

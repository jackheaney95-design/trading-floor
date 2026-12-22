"""Settings, from environment variables.

Secrets (OANDA_TOKEN) live in a file on the server, by default ~/.config/trading-floor/oanda.env, never in the repo.
Everything else has a sensible default and can be overridden in /opt/oanda-floor/.env.
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

try:
    from dotenv import load_dotenv

    load_dotenv()
    load_dotenv(os.path.expanduser(os.getenv("OANDA_ENV_FILE", "~/.config/trading-floor/oanda.env")))
except ImportError:  # dotenv is optional
    pass


def _f(name: str, default: float) -> float:
    return float(os.getenv(name, default))


def _i(name: str, default: int) -> int:
    return int(os.getenv(name, default))


def _list(name: str, default: str) -> list[str]:
    return [x.strip().upper() for x in os.getenv(name, default).split(",") if x.strip()]


LIVE_CONFIRM_PHRASE = "I_ACCEPT_THE_RISK"

# ASIC retail leverage caps (max notional / margin). OANDA applies these itself; we never exceed them.
ASIC_LEVERAGE = {"fx_major": 30.0, "fx_minor": 20.0, "gold": 20.0, "index_major": 20.0, "metal": 10.0,
                 "commodity": 10.0, "crypto": 2.0}
FX_MAJORS = {"EUR", "USD", "JPY", "GBP", "CHF", "CAD", "AUD", "NZD", "SEK", "NOK", "DKK"}


def asset_class(instrument: str) -> str:
    base, _, quote = instrument.partition("_")
    if base in {"BTC", "ETH", "LTC", "BCH"}:
        return "crypto"
    if base == "XAU":
        return "gold"
    if base in {"XAG", "XPT", "XPD"}:
        return "metal"
    if base in {"NAS100", "SPX500", "US30", "UK100", "DE30", "DE40", "JP225", "AU200", "FR40", "EU50"}:
        return "index_major"
    if base in {"WTICO", "BCO", "NATGAS", "CORN", "WHEAT", "SOYBN", "SUGAR"}:
        return "commodity"
    if base in FX_MAJORS and quote in FX_MAJORS:
        major = {"EUR", "USD", "JPY", "GBP", "CHF", "CAD", "AUD", "NZD"}
        return "fx_major" if base in major and quote in major else "fx_minor"
    return "fx_minor"


@dataclass
class Config:
    mode: str = field(default_factory=lambda: os.getenv("MODE", "paper").lower())
    live_confirm: str = field(default_factory=lambda: os.getenv("LIVE_CONFIRM", ""))
    oanda_token: str = field(default_factory=lambda: os.getenv("OANDA_TOKEN", ""))
    oanda_account_id: str = field(default_factory=lambda: os.getenv("OANDA_ACCOUNT_ID", ""))
    oanda_env: str = field(default_factory=lambda: os.getenv("OANDA_ENV", "practice").lower())

    # Core live markets and paper-only pods (Grok review, 21 Dec 2026).
    core_instruments: list[str] = field(
        default_factory=lambda: _list("CORE_INSTRUMENTS", "XAU_USD,NAS100_USD,USD_JPY,BTC_USD"))
    paper_instruments: list[str] = field(default_factory=lambda: _list("PAPER_INSTRUMENTS", "EUR_USD,AUD_USD"))
    # Virtual books (A$). In paper mode several books run side by side on one practice account.
    books: list[float] = field(default_factory=lambda: [float(x) for x in _list("BOOKS", "250,1000")])

    # YOLO squad (paper only): high risk, high reward, its own books.
    yolo_enabled: bool = field(default_factory=lambda: os.getenv("YOLO_ENABLED", "1") == "1")
    yolo_books: list[float] = field(default_factory=lambda: [float(x) for x in _list("YOLO_BOOKS", "250,1000")])
    yolo_instruments: list[str] = field(default_factory=lambda: _list(
        "YOLO_INSTRUMENTS", "NAS100_USD,XAU_USD,BTC_USD,ETH_USD,USD_JPY,GBP_JPY,XAG_USD,WTICO_USD,EUR_USD"))
    yolo_risk_pct: float = field(default_factory=lambda: _f("YOLO_RISK_PCT", 10))
    yolo_max_open_risk_pct: float = field(default_factory=lambda: _f("YOLO_MAX_OPEN_RISK_PCT", 30))
    yolo_max_min_size_risk_pct: float = field(default_factory=lambda: _f("YOLO_MAX_MIN_SIZE_RISK_PCT", 25))
    yolo_daily_loss_pause_pct: float = field(default_factory=lambda: _f("YOLO_DAILY_LOSS_PAUSE_PCT", 40))
    yolo_bust_pct: float = field(default_factory=lambda: _f("YOLO_BUST_PCT", 10))  # equity below 10% of start = busted

    risk_per_trade_pct: float = field(default_factory=lambda: _f("RISK_PER_TRADE_PCT", 2))
    a_grade_risk_pct: float = field(default_factory=lambda: _f("A_GRADE_RISK_PCT", 3))
    a_grade_min_equity: float = field(default_factory=lambda: _f("A_GRADE_MIN_EQUITY", 1000))
    max_min_size_risk_pct: float = field(default_factory=lambda: _f("MAX_MIN_SIZE_RISK_PCT", 5))
    max_open_risk_pct: float = field(default_factory=lambda: _f("MAX_OPEN_RISK_PCT", 6))
    max_usd_corr_risk_pct: float = field(default_factory=lambda: _f("MAX_USD_CORR_RISK_PCT", 4))
    # Total margin a virtual book may use, as % of its own equity. The books share one big practice account, so OANDA's
    # own margin check never protects them. 100 = what a real account of that size could open.
    max_margin_pct: float = field(default_factory=lambda: _f("MAX_MARGIN_PCT", 100))
    daily_loss_pause_pct: float = field(default_factory=lambda: _f("DAILY_LOSS_PAUSE_PCT", 6))
    drawdown_pauses_pct: list[float] = field(default_factory=lambda: [float(x) for x in _list("DRAWDOWN_PAUSES_PCT", "25,50")])
    drawdown_pause_hours: float = field(default_factory=lambda: _f("DRAWDOWN_PAUSE_HOURS", 48))
    event_halving_leverage: float = field(default_factory=lambda: _f("EVENT_HALVING_LEVERAGE", 10))
    max_orders_per_hour: int = field(default_factory=lambda: _i("MAX_ORDERS_PER_HOUR", 12))
    max_rejects_per_hour: int = field(default_factory=lambda: _i("MAX_REJECTS_PER_HOUR", 3))
    stop_atr_mult: float = field(default_factory=lambda: _f("STOP_ATR_MULT", 2.0))
    target_atr_mult: float = field(default_factory=lambda: _f("TARGET_ATR_MULT", 0))  # 0 = no fixed target, trail
    trail_atr_mult: float = field(default_factory=lambda: _f("TRAIL_ATR_MULT", 3.0))

    # Cadence
    tick_seconds: int = field(default_factory=lambda: _i("TICK_SECONDS", 300))
    news_watch_minutes: int = field(default_factory=lambda: _i("NEWS_WATCH_MINUTES", 30))
    brief_times: list[str] = field(default_factory=lambda: _list("BRIEF_TIMES", "07:30,18:00"))
    weekly_review_day: int = field(default_factory=lambda: _i("WEEKLY_REVIEW_DAY", 5))  # Mon=0, Sat=5
    weekly_review_time: str = field(default_factory=lambda: os.getenv("WEEKLY_REVIEW_TIME", "09:00"))
    academy_days: int = field(default_factory=lambda: _i("ACADEMY_DAYS", 14))
    min_trades_for_reweight: int = field(default_factory=lambda: _i("MIN_TRADES_FOR_REWEIGHT", 100))

    # Models: cheap for scanning, Opus only for the PM.
    claude_bin: str = field(default_factory=lambda: os.getenv("CLAUDE_BIN", "claude"))
    claude_timeout_s: int = field(default_factory=lambda: _i("CLAUDE_TIMEOUT_S", 300))
    scan_model: str = field(default_factory=lambda: os.getenv("SCAN_MODEL", "claude-haiku-5-5"))
    desk_model: str = field(default_factory=lambda: os.getenv("DESK_MODEL", "claude-sonnet-5-5"))
    pm_model: str = field(default_factory=lambda: os.getenv("PM_MODEL", "claude-opus-5-5"))
    grok_bin: str = field(default_factory=lambda: os.getenv("GROK_BIN", os.path.expanduser("~/.grok/bin/grok")))
    grok_model: str = field(default_factory=lambda: os.getenv("GROK_MODEL", "grok-4.7-build-fast"))
    grok_timeout_s: int = field(default_factory=lambda: _i("GROK_TIMEOUT_S", 300))
    max_llm_calls_per_day: int = field(default_factory=lambda: _i("MAX_LLM_CALLS_PER_DAY", 400))

    # Alerts: HQ's tg-notify (Bot Boi) if present, else a Telegram bot token.
    tg_notify_bin: str = field(default_factory=lambda: os.getenv("TG_NOTIFY_BIN", os.path.expanduser("~/bin/tg-notify")))
    telegram_bot_token: str = field(default_factory=lambda: os.getenv("TELEGRAM_BOT_TOKEN", ""))
    telegram_chat_id: str = field(default_factory=lambda: os.getenv("TELEGRAM_CHAT_ID", ""))
    heartbeat_url: str = field(default_factory=lambda: os.getenv("HEARTBEAT_URL", ""))

    timezone: str = field(default_factory=lambda: os.getenv("TIMEZONE", "Australia/Brisbane"))
    data_dir: Path = field(default_factory=lambda: Path(os.getenv("DATA_DIR", "./data")))
    user_agent: str = field(default_factory=lambda: os.getenv("HTTP_USER_AGENT", "oanda-floor/1.0 (research bot)"))

    @property
    def is_live(self) -> bool:
        return self.mode == "live"

    @property
    def instruments(self) -> list[str]:
        return self.core_instruments + ([] if self.is_live else self.paper_instruments)

    @property
    def api_url(self) -> str:
        return "https://api-fxtrade.oanda.com" if self.oanda_env == "live" else "https://api-fxpractice.oanda.com"

    @property
    def kill_file(self) -> Path:
        return self.data_dir / "KILL"

    def validate(self) -> None:
        if not 0 < self.max_margin_pct <= 100:
            raise ValueError("MAX_MARGIN_PCT must be above 0 and at most 100")
        if self.mode not in ("paper", "live"):
            raise ValueError("MODE must be 'paper' or 'live'")
        if not self.oanda_token or not self.oanda_account_id:
            raise ValueError("OANDA_TOKEN and OANDA_ACCOUNT_ID are required (put them in ~/.config/trading-floor/oanda.env)")
        if self.is_live:
            if self.live_confirm != LIVE_CONFIRM_PHRASE:
                raise ValueError(f"Live mode needs LIVE_CONFIRM={LIVE_CONFIRM_PHRASE}")
            if self.oanda_env != "live":
                raise ValueError("Live mode needs OANDA_ENV=live")
            if len(self.books) != 1:
                raise ValueError("Live mode runs exactly one book (BOOKS=<starting A$>)")
        elif self.oanda_env != "practice":
            raise ValueError("Paper mode must use OANDA_ENV=practice")

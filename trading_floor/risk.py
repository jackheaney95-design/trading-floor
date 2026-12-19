"""Hard guardrails. These are plain code: the AI can propose anything, but only what passes here is executed."""
from __future__ import annotations

from dataclasses import dataclass

from .config import Config


@dataclass
class RiskState:
    equity: float
    cash: float
    exposure_by_pair: dict[str, float]   # AUD value held per pair
    day_start_equity: float
    peak_equity: float
    trades_today: int
    killed: bool


@dataclass
class Verdict:
    ok: bool
    reason: str
    size_aud: float = 0.0


def halt_reason(cfg: Config, st: RiskState) -> str | None:
    """Return a reason if NO new buys should happen right now."""
    if st.killed:
        return "kill switch is on"
    if st.peak_equity > 0 and st.equity < st.peak_equity * (1 - cfg.max_drawdown_pct / 100):
        return f"max drawdown {cfg.max_drawdown_pct}% hit"
    if st.day_start_equity > 0 and st.equity < st.day_start_equity * (1 - cfg.daily_loss_limit_pct / 100):
        return f"daily loss limit {cfg.daily_loss_limit_pct}% hit"
    if st.trades_today >= cfg.max_trades_per_day:
        return f"max {cfg.max_trades_per_day} trades/day reached"
    return None


def check_buy(cfg: Config, st: RiskState, pair: str, requested_pct: float, confidence: float,
              min_order_aud: float) -> Verdict:
    stop = halt_reason(cfg, st)
    if stop:
        return Verdict(False, stop)
    if confidence < cfg.min_confidence:
        return Verdict(False, f"confidence {confidence:.2f} below {cfg.min_confidence}")
    # Edge must clearly beat fees: take-profit target vs a realistic round trip (limit in, market out).
    if cfg.take_profit_pct < 3 * cfg.round_trip_fee_pct:
        return Verdict(False, "take-profit target too small versus fees")

    requested = max(0.0, min(requested_pct, 100)) / 100 * st.equity
    held = st.exposure_by_pair.get(pair, 0.0)
    room_pair = cfg.max_position_pct / 100 * st.equity - held
    room_total = cfg.max_total_exposure_pct / 100 * st.equity - sum(st.exposure_by_pair.values())
    room_cash = st.cash / (1 + cfg.maker_fee_pct / 100)
    size = min(requested, room_pair, room_total, room_cash)
    if size < min_order_aud:
        return Verdict(False, f"size ${size:.2f} below exchange minimum ${min_order_aud:.2f} or no room left")
    return Verdict(True, "ok", round(size, 2))


def check_sell(cfg: Config, st: RiskState, pair: str) -> Verdict:
    # Selling (reducing risk) is always allowed if we hold something, even when halted.
    if st.exposure_by_pair.get(pair, 0.0) <= 0:
        return Verdict(False, "nothing to sell")
    return Verdict(True, "ok", st.exposure_by_pair[pair])


def exit_signal(cfg: Config, avg_price: float, price: float) -> str | None:
    """Automatic stop-loss / take-profit, independent of the AI."""
    if avg_price <= 0:
        return None
    chg = 100 * (price / avg_price - 1)
    if chg <= -cfg.stop_loss_pct:
        return f"stop-loss ({chg:.2f}%)"
    if chg >= cfg.take_profit_pct:
        return f"take-profit (+{chg:.2f}%)"
    return None

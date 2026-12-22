"""The risk office. Plain code with a veto: no LLM can override anything in this file.

Rules (Jack's quiz + Grok's review, 21 Dec 2026):
- 2% of book equity risked per trade (3% for A-grade only once the book is above ~A$1,000).
- Skip a trade if OANDA's minimum size would risk more than 5% of the book.
- Total open risk <= 6%. USD-linked positions <= 4% combined.
- Leverage = risk budget / stop distance, never above ASIC caps for the asset class.
- Total margin across a book's open trades <= 100% of that book's own equity, add-ons included.
- 6% down on the day -> no new trades until tomorrow (Brisbane).
- -25% / -50% drawdown from peak -> 48h pause and review, then auto-resume.
- Positions above 10:1 effective leverage halved before weekends and big US/JP events.
- Bug breaker: >12 orders/hour (main floor + YOLO squad) or repeated rejects -> halt until a human removes data/HALT.
- Kill switch: data/KILL closes everything the floor opened and stops new trades.
"""
from __future__ import annotations

import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from .config import ASIC_LEVERAGE, Config, asset_class
from .oanda import Instrument


@dataclass
class Sizing:
    ok: bool
    units: float = 0.0
    risk_aud: float = 0.0
    leverage: float = 0.0
    reason: str = ""


def usd_linked(instrument: str) -> bool:
    return "USD" in instrument.split("_")


def margin_rate(instrument: Instrument) -> float:
    """Margin per A$ of position: the stricter of ASIC's cap and what OANDA reports for the account."""
    return max(1 / ASIC_LEVERAGE[asset_class(instrument.name)], instrument.margin_rate)


def size_trade(cfg: Config, *, equity: float, instrument: Instrument, price: float, stop: float, side: str,
               quote_to_aud: float, open_risk_aud: float, open_usd_risk_aud: float, open_margin_aud: float,
               grade: str = "B", size_mult: float = 1.0, max_leverage: float | None = None) -> Sizing:
    """Units to trade, or why not. side is 'long' or 'short'. open_margin_aud is the margin the book's open trades
    already use; it has no default so that no caller can skip the book-wide cap."""
    if equity <= 0:
        return Sizing(False, reason="book equity is zero")
    dist = (price - stop) if side == "long" else (stop - price)
    if dist <= 0:
        return Sizing(False, reason="stop is on the wrong side of price")
    risk_pct = cfg.risk_per_trade_pct
    if grade == "A" and equity >= cfg.a_grade_min_equity:
        risk_pct = cfg.a_grade_risk_pct
    budget = equity * risk_pct / 100 * size_mult
    budget = min(budget, equity * cfg.max_open_risk_pct / 100 - open_risk_aud)
    if usd_linked(instrument.name):
        budget = min(budget, equity * cfg.max_usd_corr_risk_pct / 100 - open_usd_risk_aud)
    if budget <= 0:
        return Sizing(False, reason="open-risk limit reached")
    loss_per_unit = dist * quote_to_aud
    units = budget / loss_per_unit
    # Leverage cap (ASIC, or a tighter one around events)
    rate = margin_rate(instrument)
    cap = 1 / rate
    if max_leverage:
        cap = min(cap, max_leverage)
    notional_per_unit = price * quote_to_aud
    units = min(units, cap * equity / notional_per_unit)
    # Book-wide cap: this trade's margin has to fit beside everything the book already holds.
    margin_room = equity * cfg.max_margin_pct / 100 - open_margin_aud
    if margin_room <= 0:
        return Sizing(False, reason="book margin limit reached")
    units = min(units, margin_room / (notional_per_unit * rate))
    units = instrument.round_units(units)
    if units < instrument.min_units:
        min_risk = instrument.min_units * loss_per_unit
        if min_risk > equity * cfg.max_min_size_risk_pct / 100:
            return Sizing(False, reason=f"minimum size ({instrument.min_units} units) would risk "
                                        f"{100 * min_risk / equity:.1f}% of the book (limit {cfg.max_min_size_risk_pct}%)")
        if instrument.min_units * notional_per_unit > cap * equity:
            return Sizing(False, reason="minimum size breaks the leverage cap")
        if instrument.min_units * notional_per_unit * rate > margin_room:
            return Sizing(False, reason="minimum size would break the book margin limit")
        if open_risk_aud + min_risk > equity * cfg.max_open_risk_pct / 100:
            return Sizing(False, reason="minimum size would break the 6% open-risk limit")
        if usd_linked(instrument.name) and open_usd_risk_aud + min_risk > equity * cfg.max_usd_corr_risk_pct / 100:
            return Sizing(False, reason="minimum size would break the USD-linked risk limit")
        units = instrument.min_units
    risk = units * loss_per_unit
    lev = units * notional_per_unit / equity
    if side == "short":
        units = -units
    return Sizing(True, units, round(risk, 2), round(lev, 2), f"risk {100 * risk / equity:.2f}% of book, {lev:.1f}:1")


def in_event_window(now: datetime, calendar: list[dict]) -> str | None:
    """Weekend gap risk (Fri 18:00 UTC onwards) or a high-impact USD/JPY event in the next 24h."""
    if now.weekday() == 4 and now.hour >= 18 or now.weekday() == 5:
        return "weekend"
    for ev in calendar:
        if ev.get("impact") != "High" or ev.get("country") not in ("USD", "JPY"):
            continue
        t = ev.get("time")
        if isinstance(t, datetime) and now <= t <= now + timedelta(hours=24):
            title = ev.get("title", "")
            if any(k in title.upper() for k in ("CPI", "FOMC", "FEDERAL FUNDS", "BOJ", "POLICY RATE", "NON-FARM", "NFP")):
                return f"{ev['country']} {title}"
    return None


class RiskOffice:
    def __init__(self, cfg: Config, store):
        self.cfg, self.store = cfg, store

    # Global stops -------------------------------------------------------------------------------------------------
    def halted(self) -> str | None:
        if self.cfg.kill_file.exists():
            return "kill switch (data/KILL)"
        if (self.cfg.data_dir / "HALT").exists():
            return "bug breaker tripped (remove data/HALT once checked)"
        return None

    def check_bug_breaker(self) -> str | None:
        n, rejects = self.store.orders_last_hour()
        if n > self.cfg.max_orders_per_hour or rejects >= self.cfg.max_rejects_per_hour:
            reason = f"{n} orders / {rejects} rejects in the last hour"
            (self.cfg.data_dir / "HALT").write_text(reason + "\n")
            return reason
        return None

    # Per-book stops -----------------------------------------------------------------------------------------------
    def book_block(self, book: str, start: float, equity: float, day_start_equity: float) -> str | None:
        st = self.store.get(f"pause:{book}", {})
        if st.get("until", 0) > time.time():
            return f"drawdown pause until {datetime.fromtimestamp(st['until']).strftime('%a %H:%M')} ({st.get('why')})"
        peak = self.store.peak_equity(book, start)
        dd = 100 * (1 - equity / peak) if peak else 0
        hit = set(self.store.get(f"dd_levels:{book}", []))
        for lvl in sorted(self.cfg.drawdown_pauses_pct):
            if dd >= lvl and lvl not in hit:
                hit.add(lvl)
                until = time.time() + self.cfg.drawdown_pause_hours * 3600
                self.store.set(f"dd_levels:{book}", sorted(hit))
                self.store.set(f"pause:{book}", {"until": until, "why": f"-{lvl:g}% from peak"})
                return f"NEW: -{dd:.1f}% from peak: paused {self.cfg.drawdown_pause_hours:g}h for review"
        # Re-arm a level once the book has recovered above it.
        rearm = {l for l in hit if dd < l / 2}
        if rearm:
            self.store.set(f"dd_levels:{book}", sorted(hit - rearm))
        if day_start_equity and 100 * (1 - equity / day_start_equity) >= self.cfg.daily_loss_pause_pct:
            return f"down {100 * (1 - equity / day_start_equity):.1f}% today: no new trades until tomorrow"
        return None

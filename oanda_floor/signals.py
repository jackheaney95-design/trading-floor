"""The backbone: daily-bar trend following (Donchian breakouts in the direction of the trend, ATR stops).

Grok's tests found 1H/4H bars lost 24-56% a year after costs, so entries only come from completed daily bars.
"""
from __future__ import annotations

from dataclasses import dataclass


@dataclass
class Signal:
    instrument: str
    side: str          # long | short
    price: float
    stop: float
    atr: float
    strong: bool
    reason: str

    @property
    def expected_move(self) -> float:
        """Rough 2-4 week move for a trend trade, from ATR (computed in code, not by a model)."""
        return 3 * self.atr


def trend_signal(instrument: str, s: dict, stop_mult: float) -> Signal | None:
    a, d55, d20 = s.get("atr20"), s.get("donchian55"), s.get("donchian20")
    if not a or not d55 or not d20:
        return None
    c, e20, e50, e200 = s["last_close"], s["ema20"], s["ema50"], s.get("ema200")
    up = e50 > e200 if e200 else e20 > e50
    down = e50 < e200 if e200 else e20 < e50
    adx = s.get("adx14") or 0
    if c > d55[0] or (c > d20[0] and up):
        strong = c > d55[0] and adx >= 30 and e20 > e50 and (e200 is None or e50 > e200)
        why = "55-day high breakout" if c > d55[0] else "20-day high breakout in an uptrend"
        return Signal(instrument, "long", c, c - stop_mult * a, a, strong, f"{why}, ADX {adx:.0f}")
    if c < d55[1] or (c < d20[1] and down):
        strong = c < d55[1] and adx >= 30 and e20 < e50 and (e200 is None or e50 < e200)
        why = "55-day low breakdown" if c < d55[1] else "20-day low breakdown in a downtrend"
        return Signal(instrument, "short", c, c + stop_mult * a, a, strong, f"{why}, ADX {adx:.0f}")
    return None


def exit_reason(side: str, s: dict) -> str | None:
    """Close on the opposite 20-day channel break (classic trend exit). The trailing ATR stop sits on OANDA too."""
    d20 = s.get("donchian20")
    if not d20:
        return None
    if side == "long" and s["last_close"] < d20[1]:
        return "closed below the 20-day low"
    if side == "short" and s["last_close"] > d20[0]:
        return "closed above the 20-day high"
    return None


def trail_stop(side: str, extreme: float, atr: float, mult: float, current: float) -> float | None:
    """Chandelier stop. Returns a new stop only if it tightens the current one."""
    if side == "long":
        new = extreme - mult * atr
        return new if new > current else None
    new = extreme + mult * atr
    return new if new < current else None

"""Plain-Python technical indicators. The numbers are computed here; the AI only interprets them."""
from __future__ import annotations

from .kraken import Candle


def ema(values: list[float], period: int) -> list[float]:
    if not values:
        return []
    k = 2 / (period + 1)
    out = [values[0]]
    for v in values[1:]:
        out.append(v * k + out[-1] * (1 - k))
    return out


def rsi(values: list[float], period: int = 14) -> float | None:
    if len(values) <= period:
        return None
    gains, losses = 0.0, 0.0
    for i in range(1, period + 1):
        d = values[i] - values[i - 1]
        gains += max(d, 0)
        losses += max(-d, 0)
    avg_g, avg_l = gains / period, losses / period
    for i in range(period + 1, len(values)):
        d = values[i] - values[i - 1]
        avg_g = (avg_g * (period - 1) + max(d, 0)) / period
        avg_l = (avg_l * (period - 1) + max(-d, 0)) / period
    if avg_l == 0:
        return 100.0
    return 100 - 100 / (1 + avg_g / avg_l)


def atr_pct(candles: list[Candle], period: int = 14) -> float | None:
    if len(candles) <= period:
        return None
    trs = []
    for prev, c in zip(candles[-period - 1:-1], candles[-period:]):
        trs.append(max(c.high - c.low, abs(c.high - prev.close), abs(c.low - prev.close)))
    return 100 * (sum(trs) / period) / candles[-1].close


def pct_change(values: list[float], lookback: int) -> float | None:
    if len(values) <= lookback or values[-lookback - 1] == 0:
        return None
    return 100 * (values[-1] / values[-lookback - 1] - 1)


def summarize(candles: list[Candle]) -> dict:
    """Snapshot of hourly candles -> dict of indicator values."""
    closes = [c.close for c in candles]
    e20, e50 = ema(closes, 20), ema(closes, 50)
    vols = [c.volume for c in candles]
    avg_vol = sum(vols[-25:-1]) / 24 if len(vols) >= 25 else None
    s = {
        "price": closes[-1] if closes else None,
        "ema20": round(e20[-1], 2) if e20 else None,
        "ema50": round(e50[-1], 2) if e50 else None,
        "trend": None,
        "ema_cross": None,
        "rsi14": round(rsi(closes), 1) if rsi(closes) is not None else None,
        "atr_pct": round(atr_pct(candles), 2) if atr_pct(candles) is not None else None,
        "chg_1h_pct": _r(pct_change(closes, 1)),
        "chg_24h_pct": _r(pct_change(closes, 24)),
        "chg_7d_pct": _r(pct_change(closes, 168)),
        "volume_vs_24h_avg": round(vols[-1] / avg_vol, 2) if avg_vol else None,
    }
    if len(e20) > 2 and len(e50) > 2:
        s["trend"] = "up" if e20[-1] > e50[-1] else "down"
        if e20[-2] <= e50[-2] and e20[-1] > e50[-1]:
            s["ema_cross"] = "bullish_cross"
        elif e20[-2] >= e50[-2] and e20[-1] < e50[-1]:
            s["ema_cross"] = "bearish_cross"
    return s


def is_notable(s: dict) -> bool:
    """Cheap filter: only wake the (paid) AI debate when something is happening."""
    if s.get("ema_cross"):
        return True
    r = s.get("rsi14")
    if r is not None and (r < 30 or r > 70):
        return True
    if abs(s.get("chg_1h_pct") or 0) >= 1.5:
        return True
    if (s.get("volume_vs_24h_avg") or 0) >= 2.5:
        return True
    return False


def _r(v: float | None) -> float | None:
    return round(v, 2) if v is not None else None

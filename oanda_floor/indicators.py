"""Plain-Python indicators. Numbers (ATR, stops, expected move) are computed here, never by an LLM."""
from __future__ import annotations

from .oanda import Candle


def ema(values: list[float], period: int) -> list[float]:
    if not values:
        return []
    k = 2 / (period + 1)
    out = [values[0]]
    for v in values[1:]:
        out.append(v * k + out[-1] * (1 - k))
    return out


def atr(candles: list[Candle], period: int = 20) -> float | None:
    if len(candles) <= period:
        return None
    trs = [max(c.high - c.low, abs(c.high - p.close), abs(c.low - p.close)) for p, c in zip(candles[:-1], candles[1:])]
    a = sum(trs[:period]) / period
    for tr in trs[period:]:
        a = (a * (period - 1) + tr) / period  # Wilder smoothing
    return a


def rsi(values: list[float], period: int = 14) -> float | None:
    if len(values) <= period:
        return None
    g = l = 0.0
    for i in range(1, period + 1):
        d = values[i] - values[i - 1]
        g += max(d, 0)
        l += max(-d, 0)
    g, l = g / period, l / period
    for i in range(period + 1, len(values)):
        d = values[i] - values[i - 1]
        g = (g * (period - 1) + max(d, 0)) / period
        l = (l * (period - 1) + max(-d, 0)) / period
    return 100.0 if l == 0 else 100 - 100 / (1 + g / l)


def adx(candles: list[Candle], period: int = 14) -> float | None:
    if len(candles) < 2 * period + 1:
        return None
    pdm, ndm, trs = [], [], []
    for p, c in zip(candles[:-1], candles[1:]):
        up, dn = c.high - p.high, p.low - c.low
        pdm.append(up if up > dn and up > 0 else 0.0)
        ndm.append(dn if dn > up and dn > 0 else 0.0)
        trs.append(max(c.high - c.low, abs(c.high - p.close), abs(c.low - p.close)))

    def wilder(xs):
        s = sum(xs[:period])
        out = [s]
        for x in xs[period:]:
            s = s - s / period + x
            out.append(s)
        return out

    tr_s, p_s, n_s = wilder(trs), wilder(pdm), wilder(ndm)
    dxs = []
    for t, p, n in zip(tr_s, p_s, n_s):
        if t == 0:
            dxs.append(0.0)
            continue
        pdi, ndi = 100 * p / t, 100 * n / t
        dxs.append(0.0 if pdi + ndi == 0 else 100 * abs(pdi - ndi) / (pdi + ndi))
    a = sum(dxs[:period]) / period
    for d in dxs[period:]:
        a = (a * (period - 1) + d) / period
    return a


def donchian(candles: list[Candle], n: int) -> tuple[float, float] | None:
    """High/low of the n candles BEFORE the last one (so a breakout on the last candle can be detected)."""
    if len(candles) < n + 1:
        return None
    window = candles[-n - 1:-1]
    return max(c.high for c in window), min(c.low for c in window)


def pct_change(values: list[float], lookback: int) -> float | None:
    if len(values) <= lookback or values[-lookback - 1] == 0:
        return None
    return 100 * (values[-1] / values[-lookback - 1] - 1)


def summarize(candles: list[Candle]) -> dict:
    closes = [c.close for c in candles]
    e20, e50, e200 = ema(closes, 20), ema(closes, 50), ema(closes, 200)
    a = atr(candles)
    d55, d20 = donchian(candles, 55), donchian(candles, 20)
    last = closes[-1]
    return {
        "last_close": last, "last_bar": candles[-1].time,
        "chg_1d_pct": pct_change(closes, 1), "chg_5d_pct": pct_change(closes, 5),
        "chg_20d_pct": pct_change(closes, 20), "chg_60d_pct": pct_change(closes, 60),
        "ema20": e20[-1], "ema50": e50[-1], "ema200": e200[-1] if len(closes) >= 200 else None,
        "atr20": a, "atr20_pct": 100 * a / last if a else None,
        "rsi14": rsi(closes), "adx14": adx(candles),
        "donchian55": d55, "donchian20": d20,
    }

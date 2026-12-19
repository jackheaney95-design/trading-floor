"""Daily report: what happened, P&L, fees, and how it compares to just buying and holding."""
from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from .store import Store


def build_report(store: Store, since_ts: float, tz: str, mode: str) -> str:
    eq = store.equity_since(since_ts)
    trades = store.trades_since(since_ts)
    debates = store.debates_since(since_ts)
    zone = ZoneInfo(tz)
    now = datetime.now(zone)
    lines = [f"# Trading floor report ({mode.upper()}) — {now:%a %d %b %Y, %I:%M %p}", ""]

    if not eq:
        return "\n".join(lines + ["No data yet."])

    start, end = eq[0], eq[-1]
    pnl = end["equity_aud"] - start["equity_aud"]
    pnl_pct = 100 * pnl / start["equity_aud"] if start["equity_aud"] else 0
    fees = sum(t["fee_aud"] for t in trades)

    # Buy-and-hold benchmark: equal split across the pairs at the start prices
    p0, p1 = json.loads(start["prices"]), json.loads(end["prices"])
    common = [p for p in p0 if p in p1 and p0[p]]
    bh_pct = (sum(100 * (p1[p] / p0[p] - 1) for p in common) / len(common)) if common else 0.0

    lines += [
        "## Summary",
        f"- Equity: ${start['equity_aud']:.2f} → ${end['equity_aud']:.2f} ({pnl:+.2f}, {pnl_pct:+.2f}%)",
        f"- Buy-and-hold benchmark over the same period: {bh_pct:+.2f}%",
        f"- Verdict: {'beat' if pnl_pct > bh_pct else 'did not beat'} buy-and-hold",
        f"- Trades: {len(trades)}   Fees paid: ${fees:.2f}",
        f"- Debates held: {len(debates)}",
        "",
        "## Trades",
    ]
    if trades:
        for t in trades:
            ts = datetime.fromtimestamp(t["ts"], zone)
            lines.append(f"- {ts:%H:%M} {t['side'].upper()} {t['volume']:.6f} {t['pair']} @ ${t['price']:,.2f} "
                         f"(${t['value_aud']:.2f}, fee ${t['fee_aud']:.2f}) — {t['reason']}")
    else:
        lines.append("- None")
    lines += ["", "## Decisions"]
    for d in debates:
        ts = datetime.fromtimestamp(d["ts"], zone)
        dec = json.loads(d["decision"])
        lines.append(f"- {ts:%H:%M} {d['pair']}: **{dec.get('action', '?').upper()}** "
                     f"(conf {dec.get('confidence', 0):.2f}) — {dec.get('reason', '')} → {d['executed']}")
    if not debates:
        lines.append("- None")
    return "\n".join(lines) + "\n"


def write_report(store: Store, since_ts: float, tz: str, mode: str, out_dir: Path) -> Path:
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / f"{datetime.now(ZoneInfo(tz)):%Y-%m-%d_%H%M}.md"
    path.write_text(build_report(store, since_ts, tz, mode))
    return path

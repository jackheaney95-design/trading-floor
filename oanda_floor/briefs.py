"""Floor reviews: a brief at 7:30 AM and 6 PM Brisbane, and a weekly post-mortem on Saturday that also runs the
strategy team (case studies of verified winners) and feeds each desk its lessons.
"""
from __future__ import annotations

import json
import logging
import time
from datetime import datetime

from .desks import DESKS, FLOOR_CONTEXT

log = logging.getLogger(__name__)

STRATEGY_TEAM = (
    "You are the floor's strategy team. Research, with live web and X search, traders and small funds who have "
    "VERIFIED profitable track records (audited, broker-verified like Myfxbook/FX Blue verified, competition results, "
    "regulatory filings, or long public records), including new and individual traders and businesses that have "
    "recently won, on markets an Australian retail trader can reach via OANDA (FX, gold, US indices, BTC). Ignore "
    "unverified screenshots and course sellers. For each: who, evidence of the record, what they trade, how (timeframe, "
    "entries, risk), and what they are positioned for now if public. Then: 3 ideas the floor could test in a paper pod."
)


def _stats(trades) -> dict:
    pls = [(t["pl_aud"] or 0) + (t["financing_aud"] or 0) for t in trades]
    wins = [p for p in pls if p > 0]
    losses = [-p for p in pls if p < 0]
    return {"trades": len(pls), "net_aud": round(sum(pls), 2), "win_rate": round(len(wins) / len(pls), 2) if pls else None,
            "profit_factor": round(sum(wins) / sum(losses), 2) if losses else None,
            "swap_aud": round(sum(t["financing_aud"] or 0 for t in trades), 2)}


class Briefs:
    def __init__(self, floor):
        self.f = floor
        self.cfg, self.store = floor.cfg, floor.store
        (self.cfg.data_dir / "reports").mkdir(parents=True, exist_ok=True)
        (self.cfg.data_dir / "strategy").mkdir(parents=True, exist_ok=True)

    def _facts(self, since: float, oanda_open: dict) -> dict:
        return {
            "books": self.f.state(oanda_open),
            "closed_since_last": [{k: t[k] for k in ("book", "instrument", "side", "pl_aud", "financing_aud", "exit_reason")}
                                  for t in self.store.closed_trades(since)],
            "events": [f"{datetime.fromtimestamp(e['ts']).strftime('%a %H:%M')} {e['kind']}: {e['text']}"
                       for e in self.store.events_since(since)][-40:],
            "last_cycle": self.store.get("last_cycle"),
            "desk_scores": self.store.desk_scores(),
            "halted": self.f.risk.halted(),
        }

    def daily(self, label: str, oanda_open: dict) -> None:
        since = self.store.get("last_brief_ts", time.time() - 12 * 3600)
        facts = self._facts(since, oanda_open)
        try:
            text = self.f.claude.write(self.cfg.desk_model, FLOOR_CONTEXT + "\n\nYou write the floor review for Jack.",
                                       f"FACTS:\n{json.dumps(facts, default=str, indent=1)}\n\nWrite the {label} floor "
                                       "review for Jack's phone: under 900 characters, plain words, no tables. Lead with "
                                       "each book's equity vs start, then trades opened/closed, then what the desks "
                                       "see and what the floor is waiting for. Mention any pause or halt first.")
        except Exception as e:  # noqa: BLE001
            log.warning("brief failed: %s", e)
            text = "Floor review (model unavailable): " + "; ".join(
                f"{b}: A${v['equity']:.2f} (start {v['start']:g}), {len(v['open'])} open" for b, v in facts["books"].items())
        mode = "PAPER" if not self.cfg.is_live else "LIVE"
        self.f.notify.send(f"📋 {label} floor review ({mode})\n{text}")
        (self.cfg.data_dir / "reports" / f"brief-{time.strftime('%Y%m%d-%H%M')}.md").write_text(text)
        self.store.set("last_brief_ts", time.time())

    def weekly(self, oanda_open: dict) -> None:
        week = time.time() - 7 * 86400
        closed = self.store.closed_trades(week)
        stats = {b: _stats([t for t in closed if t["book"] == b]) for b in self.f.books}
        alltime = {b: _stats(self.store.closed_trades(0, b)) for b in self.f.books}
        # 1. Strategy team: case studies of verified winners (Grok with live search; Claude fallback).
        research = ""
        try:
            research = (self.f.grok.write(STRATEGY_TEAM, "Do this week's research now.") if self.f.grok.available
                        else self.f.claude.write(self.cfg.desk_model, STRATEGY_TEAM, "Do this week's research now.",
                                                 effort="medium", web=True))
            day = time.strftime("%Y-%m-%d")
            (self.cfg.data_dir / "strategy" / f"case-studies-{day}.md").write_text(research)
            (self.cfg.data_dir / "strategy" / "trader_watch.md").write_text(f"# Strategy team notes ({day})\n\n{research}")
        except Exception as e:  # noqa: BLE001
            log.warning("strategy team failed: %s", e)
        # 2. Academy: each desk gets its scored calls back as lessons.
        rows = self.f.store.db.execute("SELECT * FROM desk_calls WHERE resolved=1 AND ts>=?", (week - 7 * 86400,)).fetchall()
        for d in DESKS:
            self.f.academy.add_lessons(d.name, [r for r in rows if r["desk"] == d.name])
        # 3. Post-mortem.
        facts = {"this_week": stats, "all_time": alltime, "desk_scores": self.store.desk_scores(),
                 "trades": [{k: t[k] for k in ("book", "instrument", "side", "pl_aud", "exit_reason", "grade", "bypass")}
                            for t in closed],
                 "gate_2_check": "Gate 2 (scale up) needs 60-100+ trades, profit factor > 1.25 net, drawdown < 20%",
                 "strategy_team": research[:3000]}
        try:
            text = self.f.claude.write(self.cfg.desk_model, FLOOR_CONTEXT + "\n\nYou run the weekly floor post-mortem.",
                                       f"FACTS:\n{json.dumps(facts, default=str, indent=1)}\n\nWrite the weekly review for "
                                       "Jack's phone, under 1500 characters: results per book, what worked and what "
                                       "didn't, which desks are earning their keep (scorekeeper logs only, no "
                                       "reweighting before 100 trades), progress toward Gate 2, and the strategy "
                                       "team's best idea to test in paper.", effort="medium")
        except Exception as e:  # noqa: BLE001
            log.warning("weekly failed: %s", e)
            text = f"Weekly (model unavailable): {json.dumps(stats)}"
        self.f.notify.send(f"🗓 Weekly floor review\n{text}")
        (self.cfg.data_dir / "reports" / f"weekly-{time.strftime('%Y%m%d')}.md").write_text(text)

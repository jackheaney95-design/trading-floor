"""The floor: runs the daily cycle (score, manage, research, debate, decide, execute), the intraday watch, and
keeps the virtual books.
"""
from __future__ import annotations

import json
import logging
import time
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from . import indicators
from .config import Config
from .desks import (CALLS_SCHEMA, CASE_SCHEMA, DESKS, FLOOR_CONTEXT, HORIZON_DAYS, NEWS_ALERT_SCHEMA, PM_SCHEMA,
                    Academy)
from .feeds import Feeds, relevant
from .oanda import Oanda, OandaError
from .risk import RiskOffice, in_event_window, margin_rate, size_trade, usd_linked
from .signals import Signal, exit_reason, trail_stop, trend_signal

log = logging.getLogger(__name__)


def _j(x) -> str:
    return json.dumps(x, indent=1, default=str)


def _bar_ts(t: str) -> float:
    """OANDA RFC3339 time ('2026-12-18T22:00:00.000000000Z') -> unix seconds."""
    return datetime.strptime(t[:19], "%Y-%m-%dT%H:%M:%S").replace(tzinfo=timezone.utc).timestamp()


class Floor:
    def __init__(self, cfg: Config, broker: Oanda, store, claude, grok, feeds: Feeds, notifier):
        self.cfg, self.broker, self.store = cfg, broker, store
        self.claude, self.grok, self.feeds, self.notify = claude, grok, feeds, notifier
        self.risk = RiskOffice(cfg, store)
        self.academy = Academy(cfg, store, claude)
        self.tz = ZoneInfo(cfg.timezone)
        self.main_books = {f"book{int(b)}": b for b in cfg.books}
        self.yolo_books = {f"yolo{int(b)}": b for b in cfg.yolo_books} if cfg.yolo_enabled and not cfg.is_live else {}
        self.books = {**self.main_books, **self.yolo_books}
        self._calendar: list[dict] = []
        self._calendar_at = 0.0

    # ------------------------------------------------------------------------------------------------- helpers ----
    def calendar(self) -> list[dict]:
        if time.time() - self._calendar_at > 3 * 3600:
            self._calendar = self.feeds.calendar() or self._calendar
            self._calendar_at = time.time()
        return self._calendar

    def today(self) -> str:
        return datetime.now(self.tz).strftime("%Y-%m-%d")

    def quote_to_aud(self, instrument: str, conv: dict[str, float]) -> float:
        quote = instrument.split("_")[1]
        return 1.0 if quote == "AUD" else conv.get(quote, 0.0)

    def book_equity(self, book: str, oanda_open: dict[str, dict]) -> float:
        unreal = sum(float(oanda_open[t["oanda_id"]].get("unrealizedPL", 0))
                     for t in self.store.open_trades(book) if t["oanda_id"] in oanda_open)
        return self.books[book] + self.store.realized(book) + unreal

    def book_margin(self, book: str, oanda_open: dict[str, dict]) -> float:
        """A$ margin the book's open trades would need on an account of their own, at current prices. Raises
        OandaError if a price is missing, so a trade is never sized against an understated figure."""
        opens = self.store.open_trades(book)
        if not opens:
            return 0.0
        quotes, conv = self.broker.pricing(sorted({t["instrument"] for t in opens}))
        total = 0.0
        for t in opens:
            q, q2a = quotes.get(t["instrument"]), self.quote_to_aud(t["instrument"], conv)
            if not q or q2a <= 0:
                raise OandaError(f"no price for open position {t['instrument']}")
            units = abs(float(oanda_open.get(t["oanda_id"], {}).get("currentUnits", t["units"])))
            total += units * q.mid * q2a * margin_rate(self.broker.instrument(t["instrument"]))
        return total

    def day_start_equity(self, book: str, eq: float) -> float:
        key = f"day_start:{book}"
        st = self.store.get(key, {})
        if st.get("day") != self.today():
            st = {"day": self.today(), "eq": eq}
            self.store.set(key, st)
        return st["eq"]

    # ---------------------------------------------------------------------------------------------- sync & guard ----
    def sync(self) -> dict[str, dict]:
        """Match our records with OANDA: anything OANDA closed (stop hit) gets booked. Returns open trades by id."""
        oanda_open = {t["id"]: t for t in self.broker.open_trades()}
        for t in self.store.open_trades():
            if t["oanda_id"] in oanda_open:
                continue
            try:
                ot = self.broker.trade(t["oanda_id"])
                pl, fin = float(ot.get("realizedPL", 0)), float(ot.get("financing", 0))
            except OandaError as e:
                log.warning("couldn't read closed trade %s: %s", t["oanda_id"], e)
                pl, fin = 0.0, 0.0
            self.store.update_trade(t["id"], closed_at=time.time(), pl_aud=pl, financing_aud=fin,
                                    exit_reason=t["exit_reason"] or "stop hit on OANDA")
            self.notify.send(f"🔻 {t['book']} {t['instrument']} {t['side']} closed by its stop: {pl:+.2f} AUD "
                             f"(swap {fin:+.2f}).")
        for book in self.books:
            self.store.snap_equity(book, self.book_equity(book, oanda_open))
        return oanda_open

    def close(self, t, why: str) -> None:
        try:
            res = self.broker.close_trade(t["oanda_id"])
        except OandaError as e:
            self.store.order_attempt(False, f"close {t['oanda_id']}: {e}")
            log.warning("close failed: %s", e)
            return
        self.store.order_attempt(True, f"close {t['oanda_id']}")
        self.store.update_trade(t["id"], closed_at=time.time(), pl_aud=res["pl"], financing_aud=res["financing"],
                                exit_reason=why)
        self.notify.send(f"✅ {t['book']} closed {t['instrument']} {t['side']}: {res['pl']:+.2f} AUD. {why}")

    def guard(self, oanda_open: dict) -> str | None:
        """Kill switch, bug breaker and event de-risking. Returns a reason if trading is halted."""
        halted = self.risk.halted()
        if halted and self.cfg.kill_file.exists() and self.store.open_trades():
            for t in self.store.open_trades():
                self.close(t, "kill switch")
            self.notify.send("🛑 Kill switch: everything the floor opened is closed. Delete data/KILL to resume.")
        if halted:
            return halted
        trip = self.risk.check_bug_breaker()
        if trip:
            self.notify.send(f"🛑 Bug breaker tripped ({trip}). Trading halted until data/HALT is removed.")
            return trip
        window = in_event_window(datetime.now(timezone.utc), self.calendar())
        if window and oanda_open:
            _, conv = self.broker.pricing(list({t["instrument"] for t in self.store.open_trades()}) or ["EUR_USD"])
            for t in self.store.open_trades():
                th = json.loads(t["thesis"] or "{}")
                ot = oanda_open.get(t["oanda_id"])
                if t["book"] not in self.main_books or not ot or th.get("halved_for") == window:
                    continue
                units = abs(float(ot["currentUnits"]))
                eq = self.book_equity(t["book"], oanda_open)
                lev = units * float(ot["price"]) * self.quote_to_aud(t["instrument"], conv) / max(eq, 1e-9)
                if lev > self.cfg.event_halving_leverage:
                    inst = self.broker.instrument(t["instrument"])
                    half = inst.round_units(units / 2)
                    if half >= inst.min_units:
                        try:
                            self.broker.close_trade(t["oanda_id"], f"{half:.{inst.units_precision}f}")
                            self.store.order_attempt(True, f"halve {t['oanda_id']}")
                            self.notify.send(f"✂️ Halved {t['book']} {t['instrument']} ({lev:.0f}:1) before {window}.")
                        except OandaError as e:
                            self.store.order_attempt(False, f"halve {t['oanda_id']}: {e}")
                    th["halved_for"] = window
                    self.store.update_trade(t["id"], thesis=json.dumps(th))
        return None

    # ---------------------------------------------------------------------------------------------- research ----
    def market_data(self) -> tuple[dict, dict, dict]:
        """Summaries, raw candles and new-bar flags for every instrument."""
        summaries, raw, new = {}, {}, {}
        for i in self.cfg.instruments:
            try:
                cs = self.broker.candles(i, "D", 250)
            except OandaError as e:
                log.warning("candles %s: %s", i, e)
                continue
            if len(cs) < 60:
                continue
            raw[i] = cs
            summaries[i] = indicators.summarize(cs)
            new[i] = self.store.get(f"last_bar:{i}") != cs[-1].time
        return summaries, raw, new

    def desk_inputs(self, summaries: dict) -> dict[str, str]:
        insts = list(summaries)
        heads = relevant(self.feeds.headlines(), insts)[:50]
        cal = [{**e, "time": e["time"].strftime("%a %d %b %H:%M UTC")} for e in self.calendar()
               if e.get("impact") in ("High", "Medium") and e["time"] >= datetime.now(timezone.utc)][:25]
        books = {}
        for i in insts:
            pb = self.broker.position_book(i)
            if pb:
                books[i] = pb
        tw = self.cfg.data_dir / "strategy" / "trader_watch.md"
        prices = {i: {k: summaries[i][k] for k in ("last_close", "chg_1d_pct", "chg_5d_pct", "chg_20d_pct", "rsi14")}
                  for i in insts}
        return {
            "news": f"HEADLINES (newest first):\n{_j(heads)}\n\nUPCOMING EVENTS:\n{_j(cal)}",
            "reddit": f"REDDIT HOT POSTS:\n{_j(self.feeds.reddit())}\n\nPRICES:\n{_j(prices)}",
            "x": f"PRICES:\n{_j(prices)}",
            "geopolitics": f"WORLD NEWS (GDELT, last 24h):\n{_j(self.feeds.gdelt())}\n\nPREDICTION MARKETS:\n"
                           f"{_j(self.feeds.polymarket())}",
            "chart": f"DAILY INDICATORS:\n{_j(summaries)}",
            "positioning": f"OANDA RETAIL POSITIONING:\n{_j(books)}\n\nUPCOMING EVENTS:\n{_j(cal)}\n\nPRICES:\n{_j(prices)}",
            "value": f"PRICES AND TRENDS:\n{_j(prices)}\n\nHEADLINES:\n{_j(heads[:20])}",
            "trader_watch": f"STRATEGY TEAM NOTES:\n{tw.read_text()[-6000:] if tw.exists() else '(none yet)'}\n\n"
                            f"PRICES:\n{_j(prices)}",
        }

    def run_desks(self, summaries: dict) -> dict[str, dict]:
        inputs = self.desk_inputs(summaries)
        insts = list(summaries)
        out = {}
        for d in DESKS:
            system = f"{FLOOR_CONTEXT}\n\nYOUR ROLE: {d.role}\n\nYOUR PLAYBOOK:\n{self.academy.playbook(d.name)}"
            prompt = (f"Markets: {', '.join(insts)}.\n\n{inputs[d.name]}\n\nFor EACH market give p_up: the probability "
                      f"its price is higher {HORIZON_DAYS} trading days from now, and a one-line note. "
                      "Then a two-sentence summary of what you see.")
            if d.name == "x":
                prompt = (f"Search X and the web now for the last 24h of trader and analyst chatter on: {', '.join(insts)}."
                          f"\n\n{inputs['x']}\n\n" + prompt.split("\n\n", 1)[1])
            try:
                if d.engine == "grok" and self.grok.available:
                    res = self.grok.ask(system, prompt, CALLS_SCHEMA)
                else:
                    model = self.cfg.desk_model if d.engine == "sonnet" else self.cfg.scan_model
                    res = self.claude.ask(model, system, prompt, CALLS_SCHEMA, web=d.web)
            except Exception as e:  # noqa: BLE001
                log.warning("desk %s failed: %s", d.name, e)
                continue
            out[d.name] = res
            for c in res["calls"]:
                if c["instrument"] in summaries:
                    p = min(max(float(c["p_up"]), 0.01), 0.99)
                    self.store.add_call(d.name, c["instrument"], p, c["note"], summaries[c["instrument"]]["last_close"],
                                        HORIZON_DAYS)
        return out

    # ------------------------------------------------------------------------------------------------- debate ----
    def debate(self, cands: list[Signal], desk_views: dict, summaries: dict, state: dict) -> dict[str, dict]:
        scores = self.store.desk_scores()
        desk_brief = {}
        for name, v in desk_views.items():
            tag = "TRAINEE (still learning, weight lightly)" if self.academy.is_trainee(name, scores) else "qualified"
            desk_brief[name] = {"status": tag, "score": scores.get(name), "summary": v["summary"],
                                "calls": {c["instrument"]: [round(c["p_up"], 2), c["note"]] for c in v["calls"]
                                          if c["instrument"] in {s.instrument for s in cands}}}
        cand_brief = [{"instrument": s.instrument, "side": s.side, "price": s.price, "stop": s.stop,
                       "atr": s.atr, "expected_move_3atr": s.expected_move, "strong_trend": s.strong,
                       "signal": s.reason, "indicators": summaries[s.instrument]} for s in cands]
        case = f"PROPOSED TRADES (from the trend system):\n{_j(cand_brief)}\n\nDESK VIEWS:\n{_j(desk_brief)}"
        bull = bear = {"cases": []}
        try:
            bull = self.claude.ask(self.cfg.desk_model, f"{FLOOR_CONTEXT}\n\n{self.academy.playbook('bull')}",
                                   case + "\n\nYou are the Bull. For each proposed trade make the strongest honest case "
                                   "FOR it. conviction 0-1. kill=false.", CASE_SCHEMA)
        except Exception as e:  # noqa: BLE001
            log.warning("bull failed: %s", e)
        bear_prompt = (case + "\n\nYou are the Bear. For each proposed trade make the strongest honest case AGAINST it "
                       "(what the trend system is missing, event risk, crowding, fake breakout). conviction 0-1 that the "
                       "trade loses. kill=true only if you'd bet it fails.")
        bear_sys = f"{FLOOR_CONTEXT}\n\n{self.academy.playbook('bear')}"
        try:
            bear = (self.grok.ask(bear_sys, bear_prompt, CASE_SCHEMA) if self.grok.available
                    else self.claude.ask(self.cfg.desk_model, bear_sys, bear_prompt, CASE_SCHEMA))
        except Exception as e:  # noqa: BLE001
            log.warning("bear (grok) failed, falling back to Claude: %s", e)
            try:
                bear = self.claude.ask(self.cfg.desk_model, bear_sys, bear_prompt, CASE_SCHEMA)
            except Exception as e2:  # noqa: BLE001
                log.warning("bear fallback failed: %s", e2)
        pm = {"decisions": [], "book_note": "PM unavailable"}
        try:
            pm = self.claude.ask(
                self.cfg.pm_model, f"{FLOOR_CONTEXT}\n\nYOU ARE THE PM.\n{self.academy.playbook('pm')}",
                f"{case}\n\nBULL:\n{_j(bull)}\n\nBEAR (Grok):\n{_j(bear)}\n\nBOOKS AND OPEN POSITIONS:\n{_j(state)}\n\n"
                "Decide each proposed trade: take or not, grade A (exceptional), B (normal) or C (marginal), and "
                "size_mult 0.25-1 (1 = full 2% risk; the risk office sizes and can still veto). Trend signals win over "
                "time by taking most of them and cutting losers fast, so only skip with a concrete reason. Jack would "
                "rather take a 20% loss than miss a 40% rally.", PM_SCHEMA, effort="medium")
        except Exception as e:  # noqa: BLE001
            log.warning("PM failed: %s", e)
        out = {}
        bull_by = {c["instrument"]: c for c in bull["cases"]}
        bear_by = {c["instrument"]: c for c in bear["cases"]}
        pm_by = {d["instrument"]: d for d in pm["decisions"]}
        for s in cands:
            d, b = pm_by.get(s.instrument), bear_by.get(s.instrument, {})
            take, mult, grade, why = False, 0.0, "B", "PM gave no decision"
            if d:
                take, mult, grade, why = d["take"], min(max(float(d["size_mult"]), 0.25), 1.0), d["grade"], d["reason"]
            if take and b.get("kill") and not s.strong:
                take, why = False, f"consensus gate: Bear killed it ({b.get('argument', '')[:120]})"
            elif take and b.get("kill") and s.strong:
                mult, why = min(mult, 0.5), why + " | Bear objected; strong trend so half size"
            if not take and s.strong:
                take, mult, grade, why = True, 0.5, "B", f"strong-trend bypass at half size (PM/Bear said: {why[:120]})"
            out[s.instrument] = {"take": take, "mult": mult, "grade": grade, "why": why,
                                 "bull": bull_by.get(s.instrument, {}).get("argument", ""),
                                 "bear": b.get("argument", ""), "pm_note": pm.get("book_note", "")}
        return out

    # ------------------------------------------------------------------------------------------------ execute ----
    def state(self, oanda_open: dict) -> dict:
        st = {}
        for book in self.books:
            eq = self.book_equity(book, oanda_open)
            st[book] = {"start": self.books[book], "equity": round(eq, 2),
                        "open": [{"instrument": t["instrument"], "side": t["side"], "entry": t["entry"],
                                  "stop": t["stop"], "risk_aud": t["risk_aud"],
                                  "unrealized": float(oanda_open.get(t["oanda_id"], {}).get("unrealizedPL", 0))}
                                 for t in self.store.open_trades(book)]}
        return st

    def execute(self, s: Signal, verdict: dict, oanda_open: dict) -> None:
        quotes, conv = self.broker.pricing([s.instrument])
        q = quotes.get(s.instrument)
        if not q or not q.tradeable:
            self.store.event("skip", f"{s.instrument}: market closed / not tradeable")
            return
        price = q.ask if s.side == "long" else q.bid
        stop = s.stop
        if (s.side == "long" and stop >= price) or (s.side == "short" and stop <= price):
            self.store.event("skip", f"{s.instrument}: price already through the stop")
            return
        inst = self.broker.instrument(s.instrument)
        q2a = self.quote_to_aud(s.instrument, conv)
        window = in_event_window(datetime.now(timezone.utc), self.calendar())
        for book in self.main_books:
            if any(t["instrument"] == s.instrument for t in self.store.open_trades(book)):
                continue
            eq = self.book_equity(book, oanda_open)
            block = self.risk.book_block(book, self.books[book], eq, self.day_start_equity(book, eq))
            if block:
                if block.startswith("NEW"):
                    self.notify.send(f"⏸ {book}: {block[5:]}")
                self.store.event("block", f"{book} {s.instrument}: {block}")
                continue
            opens = self.store.open_trades(book)
            try:
                margin = self.book_margin(book, oanda_open)
            except OandaError as e:
                self.store.event("skip", f"{book} {s.instrument}: {e}")
                continue
            sz = size_trade(self.cfg, equity=eq, instrument=inst, price=price, stop=stop, side=s.side,
                            quote_to_aud=q2a, open_risk_aud=sum(t["risk_aud"] or 0 for t in opens),
                            open_usd_risk_aud=sum(t["risk_aud"] or 0 for t in opens if usd_linked(t["instrument"])),
                            open_margin_aud=margin, grade=verdict["grade"], size_mult=verdict["mult"],
                            max_leverage=self.cfg.event_halving_leverage if window else None)
            if not sz.ok:
                self.store.event("skip", f"{book} {s.instrument}: {sz.reason}")
                continue
            if self.risk.halted() or self.risk.check_bug_breaker():
                return
            try:
                fill = self.broker.market_order(s.instrument, sz.units, stop, tag=f"floor-{book}",
                                                comment=f"{s.reason[:60]} {verdict['grade']}")
            except OandaError as e:
                self.store.order_attempt(False, f"{book} {s.instrument}: {e}")
                self.store.event("reject", f"{book} {s.instrument}: {e}")
                continue
            self.store.order_attempt(True, f"{book} {s.instrument}")
            self.store.open_trade(book=book, instrument=s.instrument, oanda_id=fill["trade_id"], side=s.side,
                                  units=fill["units"], entry=fill["price"], stop=stop, risk_aud=sz.risk_aud,
                                  grade=verdict["grade"], bypass=int("bypass" in verdict["why"]), extreme=fill["price"],
                                  thesis={"signal": s.reason, "why": verdict["why"], "bull": verdict["bull"][:400],
                                          "bear": verdict["bear"][:400]})
            self.notify.send(f"🟢 {book} {'BUY' if s.side == 'long' else 'SELL'} {s.instrument} {abs(fill['units']):g} @ "
                             f"{fill['price']}, stop {inst.fmt_price(stop)} ({sz.reason}). {s.reason}. "
                             f"PM: {verdict['why'][:200]}")

    # ------------------------------------------------------------------------------------------------- cycles ----
    def manage(self, summaries: dict) -> None:
        """Daily: trail stops (on OANDA) and take trend exits."""
        for t in self.store.open_trades():
            if t["book"] not in self.main_books:
                continue  # the YOLO squad manages its own exits
            s = summaries.get(t["instrument"])
            if not s or not s.get("atr20"):
                continue
            why = exit_reason(t["side"], s)
            if why:
                self.close(t, why)
                continue
            extreme = max(t["extreme"] or t["entry"], s["last_close"]) if t["side"] == "long" else \
                min(t["extreme"] or t["entry"], s["last_close"])
            new = trail_stop(t["side"], extreme, s["atr20"], self.cfg.trail_atr_mult, t["stop"])
            upd = {"extreme": extreme}
            if new:
                try:
                    self.broker.set_stop(t["oanda_id"], t["instrument"], new)
                    upd["stop"] = new
                    locked = (new - t["entry"]) if t["side"] == "long" else (t["entry"] - new)
                    if locked >= 0:
                        upd["risk_aud"] = 0.0
                except OandaError as e:
                    log.warning("trail %s: %s", t["oanda_id"], e)
            self.store.update_trade(t["id"], **upd)

    def daily_cycle(self, force: bool = False) -> bool:
        summaries, raw, new = self.market_data()
        if not summaries or not (force or any(new.values())):
            return False
        log.info("daily cycle: new bars for %s", [i for i, n in new.items() if n])
        closes = {i: [(_bar_ts(c.time), c.close) for c in cs] for i, cs in raw.items()}
        scored = self.academy.score_due(closes)
        oanda_open = self.sync()
        halted = self.guard(oanda_open)
        self.manage(summaries)
        oanda_open = self.sync()
        desk_views = self.run_desks(summaries)
        open_insts = {t["instrument"] for t in self.store.open_trades() if t["book"] in self.main_books}
        cands = [s for i in summaries if (new.get(i) or force) and i not in open_insts
                 for s in [trend_signal(i, summaries[i], self.cfg.stop_atr_mult)] if s]
        verdicts = {}
        if cands and not halted:
            verdicts = self.debate(cands, desk_views, summaries, self.state(oanda_open))
            for s in cands:
                v = verdicts[s.instrument]
                self.store.event("verdict", f"{s.instrument} {s.side}: {'TAKE' if v['take'] else 'pass'} — {v['why']}")
                if v["take"]:
                    self.execute(s, v, oanda_open)
        for i, cs in raw.items():
            self.store.set(f"last_bar:{i}", cs[-1].time)
        self.store.set("last_cycle", {"ts": time.time(), "candidates": [s.instrument for s in cands],
                                      "desks": {k: v["summary"] for k, v in desk_views.items()},
                                      "scored_calls": scored})
        return True

    def news_watch(self) -> None:
        """Every ~30 min: fresh headlines that could hit an open position. High-severity adverse news -> PM decides."""
        opens = [t for t in self.store.open_trades() if t["book"] in self.main_books]
        last = self.store.get("news_seen_ts", time.time() - 3600)
        heads = [h for h in relevant(self.feeds.headlines(), self.cfg.instruments) if h["ts"] > last]
        if heads:
            self.store.set("news_seen_ts", max(h["ts"] for h in heads))
        if not heads or not opens:
            return
        pos = [{"instrument": t["instrument"], "side": t["side"]} for t in opens]
        try:
            res = self.claude.ask(self.cfg.scan_model, FLOOR_CONTEXT + "\n\nYou are the news desk on intraday watch.",
                                  f"OPEN POSITIONS:\n{_j(pos)}\n\nNEW HEADLINES:\n{_j(heads[:30])}\n\nFlag only headlines "
                                  "that could move these markets materially in the next hours.", NEWS_ALERT_SCHEMA)
        except Exception as e:  # noqa: BLE001
            log.warning("news watch failed: %s", e)
            return
        for a in res["alerts"]:
            if a["severity"] != "high":
                continue
            for t in [t for t in opens if t["instrument"] == a["instrument"]]:
                adverse = (t["side"] == "long" and a["direction"] == "down") or (t["side"] == "short" and a["direction"] == "up")
                if not adverse:
                    continue
                try:
                    d = self.claude.ask(self.cfg.desk_model, FLOOR_CONTEXT + "\n\nYou are the PM's deputy on intraday watch.",
                                        f"Position: {t['book']} {t['instrument']} {t['side']} entry {t['entry']} stop "
                                        f"{t['stop']}.\nNews: {a['why']}\nClose now, or hold and let the stop work?",
                                        {"type": "object", "properties": {"close": {"type": "boolean"},
                                                                          "reason": {"type": "string"}},
                                         "required": ["close", "reason"], "additionalProperties": False})
                except Exception as e:  # noqa: BLE001
                    log.warning("deputy failed: %s", e)
                    continue
                if d["close"]:
                    self.close(t, f"news: {a['why'][:150]}")
                else:
                    self.notify.send(f"⚠️ {t['instrument']}: {a['why'][:200]} — holding, stop at {t['stop']}. {d['reason'][:150]}")

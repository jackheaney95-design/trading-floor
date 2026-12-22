"""The YOLO squad: high risk, high reward, PAPER ONLY. Its own books (A$250 and A$1,000) run beside the main floor
for the 30-day trial so Jack can see what aggressive trading actually does to an account.

What it does that the main floor won't:
- 10% of the book risked per trade, up to 30% open at once, minimum sizes allowed up to 25% risk.
- Intraday momentum on 1-hour bars (24-hour breakouts with a volume surge), 1×ATR stops, 3R targets.
- NAS100 opening-range breakout at the New York open.
- A Grok "captain" who reads X and the headlines, picks which of these to fire, and adds one wild idea of its own.
- Pyramiding: a winner that's up 1R gets a second position, sized by the risk office like any other trade, and the
  first one's stop goes to break-even.
- No event de-risking; trades through CPI, FOMC and weekends.

What it keeps (non-negotiable): every order has a stop on OANDA's side, ASIC leverage caps, the book-wide margin cap,
the bug breaker, the kill switch, and a hard refusal to run in live mode. A book below 10% of its start is BUSTED and
stops trading.
"""
from __future__ import annotations

import dataclasses
import json
import logging
import time
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from . import indicators
from .desks import FLOOR_CONTEXT, lessons
from .oanda import OandaError
from .risk import Sizing, size_trade

log = logging.getLogger(__name__)
NY = ZoneInfo("America/New_York")

CAPTAIN_SCHEMA = {
    "type": "object",
    "properties": {
        "fire": {"type": "array", "items": {"type": "string"}},
        "wild_idea": {"type": "object", "properties": {
            "instrument": {"type": "string"}, "side": {"type": "string", "enum": ["long", "short", "none"]},
            "stop_atr": {"type": "number"}, "target_r": {"type": "number"}, "max_hold_h": {"type": "number"},
            "why": {"type": "string"}},
            "required": ["instrument", "side", "stop_atr", "target_r", "max_hold_h", "why"], "additionalProperties": False},
        "vibe": {"type": "string"},
    },
    "required": ["fire", "wild_idea", "vibe"], "additionalProperties": False,
}

CAPTAIN = ("You captain the YOLO squad, a PAPER-ONLY high-risk desk on an OANDA CFD floor. Your job is to find big "
           "asymmetric moves: momentum ignition, squeezes, news shocks, hype that's about to run. You risk 10% of the "
           "book per trade and accept that the book may blow up; what you must never do is take a trade with no "
           "clear catalyst or edge. Stops and sizes are computed in code: you choose direction, stop width in ATRs "
           "(0.5-3), target in R multiples (1-10) and max hold time.")


def _id(c) -> str:
    return f"{c['kind']}:{c['instrument']}:{c['side']}"


class Yolo:
    def __init__(self, floor):
        self.f = floor
        self.cfg, self.store = floor.cfg, floor.store
        self.rcfg = dataclasses.replace(
            self.cfg, risk_per_trade_pct=self.cfg.yolo_risk_pct, a_grade_risk_pct=self.cfg.yolo_risk_pct,
            max_open_risk_pct=self.cfg.yolo_max_open_risk_pct, max_usd_corr_risk_pct=self.cfg.yolo_max_open_risk_pct,
            max_min_size_risk_pct=self.cfg.yolo_max_min_size_risk_pct)

    @property
    def active(self) -> bool:
        return bool(self.f.yolo_books) and not self.cfg.is_live

    # ------------------------------------------------------------------------------------------------ signals ----
    def h1_signals(self) -> tuple[list[dict], dict]:
        out, atrs = [], {}
        for i in self.cfg.yolo_instruments:
            try:
                cs = self.f.broker.candles(i, "H1", 120)
            except OandaError:
                continue
            if len(cs) < 40:
                continue
            a = indicators.atr(cs, 14)
            atrs[i] = a
            if not a:
                continue
            last, prior = cs[-1], cs[-25:-1]
            if self.store.get(f"yolo_h1:{i}") == last.time:
                continue
            self.store.set(f"yolo_h1:{i}", last.time)
            vol_avg = sum(c.volume for c in cs[-49:-1]) / 48
            surge = last.volume > 1.5 * vol_avg
            hi, lo = max(c.high for c in prior), min(c.low for c in prior)
            if last.close > hi and surge:
                out.append({"kind": "momentum", "instrument": i, "side": "long", "price": last.close,
                            "stop": last.close - a, "target_r": 3, "max_hold_h": 24, "why": "24h high breakout on a volume surge"})
            elif last.close < lo and surge:
                out.append({"kind": "momentum", "instrument": i, "side": "short", "price": last.close,
                            "stop": last.close + a, "target_r": 3, "max_hold_h": 24, "why": "24h low breakdown on a volume surge"})
        return out, atrs

    def opening_range(self, now: datetime) -> list[dict]:
        ny = now.astimezone(NY)
        if ny.weekday() >= 5 or not (ny.hour == 9 and ny.minute >= 45 or ny.hour == 10 or (ny.hour == 11 and ny.minute < 30)):
            return []
        key = f"yolo_orb:{ny.strftime('%Y-%m-%d')}"
        if self.store.get(key):
            return []
        try:
            cs = self.f.broker.candles("NAS100_USD", "M5", 30)
        except OandaError:
            return []
        open_utc = ny.replace(hour=9, minute=30, second=0, microsecond=0).astimezone(timezone.utc)
        bars = [c for c in cs if datetime.strptime(c.time[:19], "%Y-%m-%dT%H:%M:%S").replace(tzinfo=timezone.utc) >= open_utc]
        if len(bars) < 4:
            return []
        rng, after = bars[:3], bars[3:]
        hi, lo = max(c.high for c in rng), min(c.low for c in rng)
        last = after[-1]
        side = "long" if last.close > hi else "short" if last.close < lo else None
        if not side:
            return []
        self.store.set(key, True)
        close_by = ny.replace(hour=15, minute=55)
        hold_h = max(0.5, (close_by - ny).total_seconds() / 3600)
        return [{"kind": "orb", "instrument": "NAS100_USD", "side": side, "price": last.close,
                 "stop": lo if side == "long" else hi, "target_r": 2, "max_hold_h": hold_h,
                 "why": "NY opening-range breakout (first 15 min)"}]

    # ------------------------------------------------------------------------------------------------ captain ----
    def captain(self, cands: list[dict], atrs: dict) -> tuple[list[dict], str]:
        if not cands and time.time() - self.store.get("yolo_captain_ts", 0) < 4 * 3600:
            return [], ""
        self.store.set("yolo_captain_ts", time.time())
        heads = self.f.feeds.headlines()[:30]
        prompt = (f"Markets: {', '.join(self.cfg.yolo_instruments)}.\nSIGNALS FIRING NOW:\n"
                  f"{json.dumps([{**c, 'id': _id(c)} for c in cands], indent=1, default=str)}\n\nHEADLINES:\n"
                  f"{json.dumps([h['title'] for h in heads], indent=1)}\n\nSearch X for what's running right now. "
                  "List the signal ids worth firing in 'fire' (can be empty), and give at most one wild idea of your own "
                  "(side 'none' if nothing is worth it). 'vibe' = one line on the market mood.")
        role = f"{CAPTAIN}\n\n{lessons('yolo')}"
        try:
            g = self.f.grok
            res = g.ask(role, prompt, CAPTAIN_SCHEMA) if g.available else \
                self.f.claude.ask(self.cfg.scan_model, FLOOR_CONTEXT + "\n\n" + role, prompt, CAPTAIN_SCHEMA, web=True)
        except Exception as e:  # noqa: BLE001
            log.warning("yolo captain failed, firing all signals: %s", e)
            return cands, "captain offline: firing every signal"
        fire = [c for c in cands if _id(c) in set(res["fire"])]
        w = res["wild_idea"]
        a = atrs.get(w["instrument"])
        if w["side"] in ("long", "short") and w["instrument"] in self.cfg.yolo_instruments and a:
            try:
                q, _ = self.f.broker.pricing([w["instrument"]])
                px = q[w["instrument"]].mid
                k = min(max(float(w["stop_atr"]), 0.5), 3.0)
                fire.append({"kind": "wild", "instrument": w["instrument"], "side": w["side"], "price": px,
                             "stop": px - k * a if w["side"] == "long" else px + k * a,
                             "target_r": min(max(float(w["target_r"]), 1), 10),
                             "max_hold_h": min(max(float(w["max_hold_h"]), 1), 168), "why": f"captain: {w['why'][:200]}"})
            except Exception as e:  # noqa: BLE001
                log.warning("wild idea skipped: %s", e)
        return fire, res["vibe"]

    # ------------------------------------------------------------------------------------------------ trading ----
    def busted(self, book: str, eq: float) -> bool:
        if self.store.get(f"busted:{book}"):
            return True
        if eq < self.f.books[book] * self.cfg.yolo_bust_pct / 100:
            self.store.set(f"busted:{book}", time.time())
            self.f.notify.send(f"💥 YOLO {book} is BUSTED at A${eq:.2f} (started A${self.f.books[book]:g}). It stops here; "
                               "that's the result for the trial.")
            return True
        return False

    def blocked(self, book: str, eq: float) -> bool:
        """Busted, or down past the squad's daily limit. Applies to new trades and add-ons alike."""
        if self.busted(book, eq):
            return True
        day0 = self.f.day_start_equity(book, eq)
        return bool(day0 and 100 * (1 - eq / day0) >= self.cfg.yolo_daily_loss_pause_pct)

    def fire(self, c: dict, oanda_open: dict) -> None:
        quotes, conv = self.f.broker.pricing([c["instrument"]])
        q = quotes.get(c["instrument"])
        if not q or not q.tradeable:
            return
        price = q.ask if c["side"] == "long" else q.bid
        stop = c["stop"]
        dist = price - stop if c["side"] == "long" else stop - price
        if dist <= 0:
            return
        tp = price + c["target_r"] * dist if c["side"] == "long" else price - c["target_r"] * dist
        inst = self.f.broker.instrument(c["instrument"])
        q2a = self.f.quote_to_aud(c["instrument"], conv)
        for book in self.f.yolo_books:
            opens = self.store.open_trades(book)
            if any(t["instrument"] == c["instrument"] for t in opens):
                continue
            eq = self.f.book_equity(book, oanda_open)
            if self.blocked(book, eq):
                continue
            try:
                margin = self.f.book_margin(book, oanda_open)
            except OandaError as e:
                self.store.event("yolo-skip", f"{book} {c['instrument']}: {e}")
                continue
            risk_open = sum(t["risk_aud"] or 0 for t in opens)
            sz = size_trade(self.rcfg, equity=eq, instrument=inst, price=price, stop=stop, side=c["side"],
                            quote_to_aud=q2a, open_risk_aud=risk_open, open_usd_risk_aud=risk_open,
                            open_margin_aud=margin)
            if not sz.ok:
                self.store.event("yolo-skip", f"{book} {c['instrument']}: {sz.reason}")
                continue
            if self.f.risk.halted() or self.f.risk.check_bug_breaker():
                return
            try:
                fill = self.f.broker.market_order(c["instrument"], sz.units, stop, tag=f"floor-{book}",
                                                  comment=f"YOLO {c['kind']}", take_profit=tp)
            except OandaError as e:
                self.store.order_attempt(False, f"{book} {c['instrument']}: {e}")
                continue
            self.store.order_attempt(True, f"{book} {c['instrument']}")
            self.store.open_trade(book=book, instrument=c["instrument"], oanda_id=fill["trade_id"], side=c["side"],
                                  units=fill["units"], entry=fill["price"], stop=stop, risk_aud=sz.risk_aud, grade="Y",
                                  extreme=fill["price"],
                                  thesis={"kind": c["kind"], "why": c["why"], "tp": tp, "max_hold_h": c["max_hold_h"],
                                          "pyramided": False})
            self.f.notify.send(f"🎲 YOLO {book} {'BUY' if c['side'] == 'long' else 'SELL'} {c['instrument']} "
                               f"{abs(fill['units']):g} @ {fill['price']}, stop {inst.fmt_price(stop)}, target "
                               f"{inst.fmt_price(tp)} ({sz.reason}). {c['why']}")

    def size_addon(self, t, oanda_open: dict) -> Sizing:
        """Size a pyramid through the risk office. Never bigger than the first position."""
        book, name = t["book"], t["instrument"]
        eq = self.f.book_equity(book, oanda_open)
        if self.blocked(book, eq):
            return Sizing(False, reason="book is busted or paused for the day")
        try:
            quotes, conv = self.f.broker.pricing([name])
            margin = self.f.book_margin(book, oanda_open)
        except OandaError as e:
            return Sizing(False, reason=str(e))
        q, q2a = quotes.get(name), self.f.quote_to_aud(name, conv)
        if not q or not q.tradeable or q2a <= 0:
            return Sizing(False, reason="market closed or no price")
        inst = self.f.broker.instrument(name)
        price = q.ask if t["side"] == "long" else q.bid
        # The first position still counts in full: its stop only moves to break-even after the add-on fills.
        risk_open = sum(o["risk_aud"] or 0 for o in self.store.open_trades(book))
        sz = size_trade(self.rcfg, equity=eq, instrument=inst, price=price, stop=t["stop"], side=t["side"],
                        quote_to_aud=q2a, open_risk_aud=risk_open, open_usd_risk_aud=risk_open, open_margin_aud=margin)
        first = abs(t["units"])
        if sz.ok and abs(sz.units) > first:
            k = first / abs(sz.units)
            sz = Sizing(True, first if sz.units > 0 else -first, round(sz.risk_aud * k, 2), round(sz.leverage * k, 2),
                        sz.reason)
        return sz

    def manage(self, oanda_open: dict) -> None:
        """Time stops and pyramiding."""
        for t in self.store.open_trades():
            if t["book"] not in self.f.yolo_books:
                continue
            th = json.loads(t["thesis"] or "{}")
            if time.time() - t["opened_at"] > float(th.get("max_hold_h", 24)) * 3600:
                self.f.close(t, f"YOLO time stop ({th.get('max_hold_h')}h)")
                continue
            ot = oanda_open.get(t["oanda_id"])
            if not ot or th.get("pyramided") or not t["risk_aud"]:
                continue
            if float(ot.get("unrealizedPL", 0)) >= t["risk_aud"]:  # up 1R
                sz = self.size_addon(t, oanda_open)
                if not sz.ok:
                    if not th.get("addon_skip"):  # log once, keep trying while the winner runs
                        self.store.event("yolo-skip", f"{t['book']} {t['instrument']} add-on: {sz.reason}")
                        self.store.update_trade(t["id"], thesis=json.dumps({**th, "addon_skip": True}))
                    continue
                if self.f.risk.halted() or self.f.risk.check_bug_breaker():
                    return
                try:
                    fill = self.f.broker.market_order(t["instrument"], sz.units, t["stop"], tag=f"floor-{t['book']}",
                                                      comment="YOLO pyramid", take_profit=th.get("tp"))
                except OandaError as e:
                    self.store.order_attempt(False, f"pyramid {t['oanda_id']}: {e}")
                    th["pyramided"] = True
                    self.store.update_trade(t["id"], thesis=json.dumps(th))
                    continue
                self.store.order_attempt(True, f"pyramid {t['oanda_id']}")
                th["pyramided"] = True
                # Record the fill before anything else can fail, so the add-on always counts towards risk and margin.
                self.store.update_trade(t["id"], thesis=json.dumps(th))
                self.store.open_trade(book=t["book"], instrument=t["instrument"], oanda_id=fill["trade_id"],
                                      side=t["side"], units=fill["units"], entry=fill["price"], stop=t["stop"],
                                      risk_aud=sz.risk_aud, grade="Y", extreme=fill["price"],
                                      thesis={**th, "kind": "pyramid", "pyramided": True})
                try:
                    self.f.broker.set_stop(t["oanda_id"], t["instrument"], t["entry"])
                    self.store.update_trade(t["id"], stop=t["entry"], risk_aud=0.0)
                    moved = "first one's stop moved to break-even"
                except OandaError as e:
                    log.warning("break-even stop %s: %s", t["oanda_id"], e)
                    moved = "but the first one's stop couldn't be moved, so its risk still counts"
                self.f.notify.send(f"🎲 YOLO {t['book']} pyramided {t['instrument']}: up 1R, added a second position, "
                                   f"{moved}.")

    def cycle(self, now: datetime | None = None) -> None:
        if not self.active or self.f.risk.halted():
            return
        now = now or datetime.now(timezone.utc)
        oanda_open = self.f.sync()
        self.manage(oanda_open)
        cands, atrs = self.h1_signals()
        cands += self.opening_range(now)
        fire, vibe = self.captain(cands, atrs)
        if vibe:
            self.store.set("yolo_vibe", vibe)
        for c in fire[:2]:  # at most two new ideas per cycle (each fires in both books)
            self.fire(c, self.f.sync())

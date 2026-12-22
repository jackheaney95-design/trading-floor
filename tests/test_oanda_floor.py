import json
import math
import time
from datetime import datetime, timezone

import pytest

from oanda_floor import indicators
from oanda_floor.briefs import Briefs
from oanda_floor.config import Config
from oanda_floor.floor import Floor
from oanda_floor.llm import Budget, extract_json
from oanda_floor.oanda import Candle, Instrument, OandaError, Quote
from oanda_floor.risk import RiskOffice, in_event_window, size_trade
from oanda_floor.signals import trend_signal
from oanda_floor.store import Store

INSTR = {
    "EUR_USD": Instrument("EUR_USD", 5, 0, 1, 0.0333, -4),
    "AUD_USD": Instrument("AUD_USD", 5, 0, 1, 0.0333, -4),
    "USD_JPY": Instrument("USD_JPY", 3, 0, 1, 0.0333, -2),
    "XAU_USD": Instrument("XAU_USD", 3, 1, 0.1, 0.05, -2),
    "NAS100_USD": Instrument("NAS100_USD", 1, 1, 0.1, 0.05, 0),
    "BTC_USD": Instrument("BTC_USD", 1, 2, 0.01, 0.5, 0),
}
PRICE = {"EUR_USD": 1.08, "AUD_USD": 0.63, "USD_JPY": 150.0, "XAU_USD": 2650.0, "NAS100_USD": 21000.0, "BTC_USD": 95000.0}
CONV = {"USD": 1.58, "JPY": 0.0105, "EUR": 1.71}


def cfg_for(tmp_path, **over):
    c = Config()
    c.data_dir = tmp_path
    c.mode, c.oanda_env, c.oanda_token, c.oanda_account_id = "paper", "practice", "t", "101-011-1-001"
    c.tg_notify_bin = str(tmp_path / "no-such-bin")
    c.telegram_bot_token = ""
    for k, v in over.items():
        setattr(c, k, v)
    return c


def trending(start, n=250, drift=0.004):
    out, p = [], start
    for i in range(n):
        o = p
        p = p * (1 + drift + 0.002 * math.sin(i / 2))
        t = datetime.fromtimestamp(1_700_000_000 + i * 86400, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000000000Z")
        out.append(Candle(t, o, max(o, p) * 1.003, min(o, p) * 0.997, p, 1000))
    last = out[-1]
    c = last.open * 1.02  # breakout bar
    out[-1] = Candle(last.time, last.open, c * 1.001, last.open * 0.999, c, 1000)
    return out


def flat(start, n=250):
    out = []
    for i in range(n):
        p = start * (1 + 0.01 * math.sin(i / 5))
        t = datetime.fromtimestamp(1_700_000_000 + i * 86400, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000000000Z")
        out.append(Candle(t, p, p * 1.004, p * 0.996, p, 1000))
    return out


class FakeBroker:
    def __init__(self, trend=("EUR_USD",)):
        self.trend = set(trend)
        self.trades = {}
        self.closed = {}
        self.orders = []
        self.n = 100
        self.reject = False

    def summary(self):
        return {"id": "x", "currency": "AUD", "NAV": "100000"}

    def instrument(self, name):
        return INSTR[name]

    def candles(self, name, granularity="D", count=250, complete_only=True):
        cs = trending(PRICE[name] / 2.5) if name in self.trend else flat(PRICE[name])
        return cs

    def pricing(self, names):
        q = {}
        for n in names:
            last = self.candles(n)[-1].close
            q[n] = Quote(n, last * 0.9999, last * 1.0001, True)
        return q, CONV

    def position_book(self, name):
        return {"retail_long_pct": 40.0}

    def market_order(self, name, units, stop_price, tag, comment, take_profit=None):
        if self.reject:
            raise OandaError("rejected: MARKET_HALTED")
        self.n += 1
        price = self.pricing([name])[0][name].ask
        self.trades[str(self.n)] = {"id": str(self.n), "instrument": name, "currentUnits": str(units), "price": str(price),
                                    "unrealizedPL": "0", "stop": stop_price, "tag": tag}
        self.orders.append((name, units, stop_price, tag))
        return {"trade_id": str(self.n), "price": price, "units": units}

    def open_trades(self):
        return list(self.trades.values())

    def trade(self, tid):
        return self.closed[tid]

    def close_trade(self, tid, units="ALL"):
        t = self.trades[tid]
        if units == "ALL":
            del self.trades[tid]
            self.closed[tid] = {"realizedPL": "-1.5", "financing": "-0.1"}
        else:
            t["currentUnits"] = str(float(t["currentUnits"]) / 2)
        return {"pl": -1.5, "financing": -0.1, "price": 1.0}

    def set_stop(self, tid, name, price):
        self.trades[tid]["stop"] = price

    def stop_out(self, tid, pl=-5.0):
        del self.trades[tid]
        self.closed[tid] = {"realizedPL": str(pl), "financing": "0"}


class FakeClaude:
    def __init__(self, take=True, bear_kill=False):
        self.calls, self.take, self.bear_kill = [], take, bear_kill

    def ask(self, model, system, prompt, schema, effort="low", web=False):
        self.calls.append((model, prompt[:80]))
        req = schema["required"]
        if "calls" in req:
            insts = [i for i in INSTR if i in prompt]
            return {"calls": [{"instrument": i, "p_up": 0.6, "note": "n"} for i in insts], "summary": "s"}
        if "cases" in req:
            insts = [i for i in INSTR if f'"instrument": "{i}"' in prompt]
            return {"cases": [{"instrument": i, "argument": "a", "conviction": 0.6, "kill": self.bear_kill and "Bear" in prompt}
                              for i in insts]}
        if "decisions" in req:
            insts = [i for i in INSTR if f'"instrument": "{i}"' in prompt.split("BULL:")[0]]
            return {"decisions": [{"instrument": i, "take": self.take, "grade": "B", "size_mult": 1, "reason": "trend"}
                                  for i in insts], "book_note": "ok"}
        if "alerts" in req:
            return {"alerts": [{"instrument": "EUR_USD", "severity": "high", "direction": "down", "why": "ECB shock"}]}
        if "close" in req:
            return {"close": True, "reason": "event risk"}
        raise AssertionError(req)

    def write(self, model, system, prompt, effort="low", web=False):
        return "text"


class NoGrok:
    available = False


class FakeFeeds:
    def headlines(self, limit_per_feed=25):
        return [{"source": "x", "title": "Euro slides after ECB surprise", "ts": time.time()}]

    def calendar(self):
        return []

    def reddit(self, per_sub=12):
        return []

    def gdelt(self, *a, **k):
        return []

    def polymarket(self, *a, **k):
        return []


class FakeNotify:
    def __init__(self):
        self.sent = []

    def send(self, text):
        self.sent.append(text)

    def heartbeat(self):
        pass


def make_floor(tmp_path, broker=None, claude=None, **over):
    cfg = cfg_for(tmp_path, **over)
    store = Store(tmp_path / "floor.db")
    return Floor(cfg, broker or FakeBroker(), store, claude or FakeClaude(), NoGrok(), FakeFeeds(), FakeNotify())


# ---------------------------------------------------------------------------------------------------- sizing ----
def test_gold_min_size_too_risky_at_250(tmp_path):
    cfg = cfg_for(tmp_path)
    # 0.1 oz gold with a 2xATR (~A$ 60/oz -> 2*30 USD) stop
    sz = size_trade(cfg, equity=250, instrument=INSTR["XAU_USD"], price=2650, stop=2650 - 2 * 140, side="long",
                    quote_to_aud=1.58, open_risk_aud=0, open_usd_risk_aud=0, open_margin_aud=0)
    assert not sz.ok and "minimum size" in sz.reason


def test_fx_sized_to_risk_budget(tmp_path):
    cfg = cfg_for(tmp_path)
    sz = size_trade(cfg, equity=1000, instrument=INSTR["EUR_USD"], price=1.08, stop=1.07, side="long",
                    quote_to_aud=1.58, open_risk_aud=0, open_usd_risk_aud=0, open_margin_aud=0)
    assert sz.ok
    assert sz.risk_aud == pytest.approx(20, rel=0.01)  # 2% of 1000
    assert sz.leverage <= 30


def test_short_units_negative_and_usd_cap(tmp_path):
    cfg = cfg_for(tmp_path)
    sz = size_trade(cfg, equity=1000, instrument=INSTR["USD_JPY"], price=150, stop=152, side="short",
                    quote_to_aud=0.0105, open_risk_aud=0, open_usd_risk_aud=30, open_margin_aud=0)
    assert sz.ok and sz.units < 0 and sz.risk_aud <= 10.01  # only 1% of USD-linked budget left


def test_leverage_cap_crypto(tmp_path):
    cfg = cfg_for(tmp_path)
    sz = size_trade(cfg, equity=1000, instrument=INSTR["BTC_USD"], price=95000, stop=94990, side="long",
                    quote_to_aud=1.58, open_risk_aud=0, open_usd_risk_aud=0, open_margin_aud=0)
    assert not sz.ok or sz.leverage <= 2.0


def test_open_risk_limit(tmp_path):
    cfg = cfg_for(tmp_path)
    sz = size_trade(cfg, equity=1000, instrument=INSTR["EUR_USD"], price=1.08, stop=1.07, side="long",
                    quote_to_aud=1.58, open_risk_aud=60, open_usd_risk_aud=0, open_margin_aud=0)
    assert not sz.ok


def test_event_window():
    fri = datetime(2026, 12, 18, 20, 0, tzinfo=timezone.utc)
    assert in_event_window(fri, []) == "weekend"
    tue = datetime(2026, 12, 15, 1, 0, tzinfo=timezone.utc)
    cal = [{"impact": "High", "country": "USD", "title": "CPI m/m", "time": datetime(2026, 12, 15, 13, 30, tzinfo=timezone.utc)}]
    assert "CPI" in in_event_window(tue, cal)


def test_drawdown_pause_and_daily_loss(tmp_path):
    cfg = cfg_for(tmp_path)
    store = Store(tmp_path / "f.db")
    ro = RiskOffice(cfg, store)
    store.snap_equity("book250", 250)
    assert ro.book_block("book250", 250, 245, 250) is None
    assert "today" in ro.book_block("book250", 250, 234, 250)          # -6.4% on the day
    assert ro.book_block("book250", 250, 180, 180).startswith("NEW")   # -28% from peak
    assert "pause" in ro.book_block("book250", 250, 180, 180)


# --------------------------------------------------------------------------------------------------- signals ----
def test_trend_signal_long_on_uptrend():
    s = indicators.summarize(trending(1.0))
    sig = trend_signal("EUR_USD", s, 2.0)
    assert sig and sig.side == "long" and sig.stop < sig.price


def test_no_signal_when_flat():
    assert trend_signal("EUR_USD", indicators.summarize(flat(1.0)), 2.0) is None


def test_extract_json():
    assert extract_json('Sure! ```json\n{"a": 1}\n``` done') == {"a": 1}
    assert extract_json('prefix {"a": {"b": 2}} suffix') == {"a": {"b": 2}}


# ------------------------------------------------------------------------------------------------ the floor ----
def test_daily_cycle_trades_both_books_with_stops(tmp_path):
    b = FakeBroker(trend=("EUR_USD",))
    f = make_floor(tmp_path, broker=b)
    assert f.daily_cycle(force=True)
    tags = sorted(o[3] for o in b.orders)
    assert tags == ["floor-book1000", "floor-book250"]
    for name, units, stop, _ in b.orders:
        assert name == "EUR_USD" and units > 0 and stop < PRICE["EUR_USD"] * 3
    assert len(f.store.open_trades()) == 2
    assert f.store.db.execute("SELECT COUNT(*) FROM desk_calls").fetchone()[0] > 0
    assert any("BUY EUR_USD" in s for s in f.notify.sent)
    # Second run with no new bars does nothing.
    assert not f.daily_cycle()


def test_pm_pass_blocks_normal_trend(tmp_path):
    b = FakeBroker(trend=("EUR_USD",))
    f = make_floor(tmp_path, broker=b, claude=FakeClaude(take=False))
    sig = trend_signal("EUR_USD", indicators.summarize(b.candles("EUR_USD")), 2.0)
    f.daily_cycle(force=True)
    if sig.strong:
        assert b.orders and all(abs(o[1]) > 0 for o in b.orders)  # strong-trend bypass at half size
    else:
        assert not b.orders


def test_stop_out_is_booked(tmp_path):
    b = FakeBroker(trend=("EUR_USD",))
    f = make_floor(tmp_path, broker=b)
    f.daily_cycle(force=True)
    tid = f.store.open_trades("book250")[0]["oanda_id"]
    b.stop_out(tid, -5.0)
    f.sync()
    assert f.store.realized("book250") == pytest.approx(-5.0)
    assert len(f.store.open_trades("book250")) == 0


def test_kill_switch_closes_everything(tmp_path):
    b = FakeBroker(trend=("EUR_USD",))
    f = make_floor(tmp_path, broker=b)
    f.daily_cycle(force=True)
    f.cfg.kill_file.write_text("stop")
    assert f.guard(f.sync())
    assert not f.store.open_trades() and not b.trades


def test_bug_breaker_halts(tmp_path):
    f = make_floor(tmp_path)
    for _ in range(3):
        f.store.order_attempt(False, "reject")
    assert f.guard({})
    assert (tmp_path / "HALT").exists()


def test_rejects_recorded_not_crash(tmp_path):
    b = FakeBroker(trend=("EUR_USD",))
    b.reject = True
    f = make_floor(tmp_path, broker=b)
    f.daily_cycle(force=True)
    assert not f.store.open_trades()
    assert f.store.orders_last_hour()[1] >= 1


def test_news_watch_can_close(tmp_path):
    b = FakeBroker(trend=("EUR_USD",))
    f = make_floor(tmp_path, broker=b)
    f.daily_cycle(force=True)
    f.store.set("news_seen_ts", 0)
    f.news_watch()
    assert not f.store.open_trades()


def test_academy_scores_calls(tmp_path):
    f = make_floor(tmp_path)
    f.store.add_call("chart", "EUR_USD", 0.8, "up", 1.0, 2)
    ts = time.time()
    n = f.academy.score_due({"EUR_USD": [(ts + 10, 1.1), (ts + 20, 1.2)]})
    assert n == 1
    assert f.store.desk_scores()["chart"]["brier"] == pytest.approx(0.04)


def test_budget_caps_calls(tmp_path):
    cfg = cfg_for(tmp_path, max_llm_calls_per_day=2)
    b = Budget(cfg, Store(tmp_path / "b.db"))
    assert b.take() and b.take() and not b.take()


def test_briefs_send(tmp_path):
    f = make_floor(tmp_path)
    Briefs(f).daily("Morning", {})
    assert any("Morning floor review (PAPER)" in s for s in f.notify.sent)


def test_config_validation(tmp_path):
    c = cfg_for(tmp_path)
    c.validate()
    c.mode = "live"
    with pytest.raises(ValueError):
        c.validate()


# ------------------------------------------------------------------------------------------------- YOLO squad ----
from oanda_floor.yolo import Yolo  # noqa: E402


class YoloBroker(FakeBroker):
    def candles(self, name, granularity="D", count=250, complete_only=True):
        if granularity == "H1":
            base = super().candles(name)[-1].close
            cs = flat(base / 1.03, 120)
            last = cs[-1]
            c = base
            cs[-1] = Candle(last.time, last.close, c * 1.001, last.close * 0.999, c, 5000)
            return cs
        return super().candles(name, granularity, count, complete_only)

    def pricing(self, names):
        q = {}
        for n in names:
            last = self.candles(n, "H1")[-1].close
            q[n] = Quote(n, last * 0.9999, last * 1.0001, True)
        return q, CONV

    def market_order(self, name, units, stop_price, tag, comment, take_profit=None):
        r = super().market_order(name, units, stop_price, tag, comment, take_profit)
        self.trades[r["trade_id"]]["tp"] = take_profit
        return r


def test_yolo_fires_with_stop_and_target(tmp_path):
    b = YoloBroker(trend=())
    f = make_floor(tmp_path, broker=b, yolo_instruments=["EUR_USD"])
    y = Yolo(f)
    y.cycle(datetime(2026, 12, 21, 3, 0, tzinfo=timezone.utc))  # captain offline (no grok, fake claude) -> fires all
    yolo_tags = [o[3] for o in b.orders]
    assert sorted(yolo_tags) == ["floor-yolo1000", "floor-yolo250"]
    for t in b.trades.values():
        assert t["tp"] and t["stop"] < float(t["price"]) < t["tp"]
    # 10% risk of the book on each
    t250 = f.store.open_trades("yolo250")[0]
    assert t250["risk_aud"] <= 25.5


def test_yolo_never_runs_live(tmp_path):
    f = make_floor(tmp_path, mode="live")
    assert not f.yolo_books and not Yolo(f).active


def test_yolo_busts_and_stops(tmp_path):
    f = make_floor(tmp_path, broker=YoloBroker(trend=()), yolo_instruments=["EUR_USD"])
    y = Yolo(f)
    assert y.busted("yolo250", 20)
    assert any("BUSTED" in s for s in f.notify.sent)


def test_yolo_time_stop(tmp_path):
    b = YoloBroker(trend=())
    f = make_floor(tmp_path, broker=b, yolo_instruments=["EUR_USD"])
    y = Yolo(f)
    y.cycle(datetime(2026, 12, 21, 3, 0, tzinfo=timezone.utc))
    for t in f.store.open_trades():
        f.store.update_trade(t["id"], opened_at=time.time() - 30 * 3600)
    y.manage(f.sync())
    assert not f.store.open_trades()


def test_main_floor_ignores_yolo_positions(tmp_path):
    b = YoloBroker(trend=("EUR_USD",))
    f = make_floor(tmp_path, broker=b, yolo_instruments=["EUR_USD"])
    Yolo(f).cycle(datetime(2026, 12, 21, 3, 0, tzinfo=timezone.utc))
    f.daily_cycle(force=True)
    books = sorted(t["book"] for t in f.store.open_trades())
    assert books == ["book1000", "book250", "yolo1000", "yolo250"]


# -------------------------------------------------------------------------------------------- book-wide margin ----
def test_margin_cap_shrinks_then_refuses(tmp_path):
    cfg = cfg_for(tmp_path)
    kw = dict(equity=1000, instrument=INSTR["EUR_USD"], price=1.08, stop=1.0795, side="long", quote_to_aud=1.58,
              open_risk_aud=0, open_usd_risk_aud=0)
    free = size_trade(cfg, open_margin_aud=0, **kw)
    tight = size_trade(cfg, open_margin_aud=900, **kw)
    assert free.ok and tight.ok and tight.units < free.units
    assert abs(tight.units) * 1.08 * 1.58 / 30 <= 100.01  # only A$100 of margin was left
    full = size_trade(cfg, open_margin_aud=1000, **kw)
    assert not full.ok and "margin" in full.reason


def test_margin_uses_stricter_of_asic_and_oanda(tmp_path):
    cfg = cfg_for(tmp_path)
    strict = Instrument("EUR_USD", 5, 0, 1, 0.10, -4)  # OANDA asks for 10%: 10:1, not ASIC's 30:1
    sz = size_trade(cfg, equity=1000, instrument=strict, price=1.08, stop=1.0799, side="long", quote_to_aud=1.58,
                    open_risk_aud=0, open_usd_risk_aud=0, open_margin_aud=0)
    assert sz.ok and sz.leverage <= 10


def test_caller_cannot_skip_margin(tmp_path):
    with pytest.raises(TypeError):
        size_trade(cfg_for(tmp_path), equity=1000, instrument=INSTR["EUR_USD"], price=1.08, stop=1.07, side="long",
                   quote_to_aud=1.58, open_risk_aud=0, open_usd_risk_aud=0)


def _signal(f, inst, stop_pct=0.0015):
    ask = f.broker.pricing([inst])[0][inst].ask
    return {"kind": "m", "instrument": inst, "side": "long", "price": ask, "stop": ask * (1 - stop_pct), "target_r": 3,
            "max_hold_h": 24, "why": "test"}


def test_squad_blow_up_cannot_repeat(tmp_path):
    """Many tight-stop trades at once: each passed the old per-trade cap, together they were hundreds of times equity."""
    names = ["EUR_USD", "AUD_USD", "USD_JPY", "XAU_USD", "NAS100_USD", "BTC_USD"]
    f = make_floor(tmp_path, broker=YoloBroker(trend=()), yolo_max_open_risk_pct=100)
    y = Yolo(f)
    for n in names:
        y.fire(_signal(f, n), f.sync())
    oo = f.sync()
    for book, eq in f.yolo_books.items():
        assert f.store.open_trades(book)
        assert f.book_margin(book, oo) <= eq * 1.001


def test_book_margin_needs_prices(tmp_path):
    f = make_floor(tmp_path, broker=YoloBroker(trend=()))
    Yolo(f).fire(_signal(f, "EUR_USD"), f.sync())
    f.broker.pricing = lambda names: ({}, CONV)
    with pytest.raises(OandaError):
        f.book_margin("yolo250", f.sync())


def _winner(tmp_path, stop_pct, **over):
    f = make_floor(tmp_path, broker=YoloBroker(trend=()), **over)
    y = Yolo(f)
    y.fire(_signal(f, "EUR_USD", stop_pct), f.sync())
    for t in f.store.open_trades():
        f.broker.trades[t["oanda_id"]]["unrealizedPL"] = str(t["risk_aud"] + 1)
    return f, y


def test_pyramid_goes_through_risk_office(tmp_path):
    f, y = _winner(tmp_path, 0.02)
    y.manage(f.sync())
    ts = f.store.open_trades("yolo1000")
    assert len(ts) == 2
    first, add = ts
    assert abs(add["units"]) <= abs(first["units"]) and add["risk_aud"] > 0
    assert f.broker.trades[first["oanda_id"]]["stop"] == first["entry"]


def test_pyramid_recorded_even_if_stop_move_fails(tmp_path):
    f, y = _winner(tmp_path, 0.02)

    def boom(*a):
        raise OandaError("stop rejected")
    f.broker.set_stop = boom
    y.manage(f.sync())
    first, add = f.store.open_trades("yolo1000")
    assert first["risk_aud"] > 0 and add["risk_aud"] > 0
    assert len(f.store.open_trades()) == len(f.broker.trades)


def test_pyramid_refused_when_margin_full_or_book_paused(tmp_path):
    f, y = _winner(tmp_path, 0.0015)  # tight stop: the first trade already uses all the margin
    for t in f.store.open_trades():
        f.broker.trades[t["oanda_id"]]["currentUnits"] = str(t["units"] * 1.5)
    n = len(f.broker.orders)
    y.manage(f.sync())
    y.manage(f.sync())
    assert len(f.broker.orders) == n
    skips = [e for e in f.store.events_since(0) if "add-on" in e["text"]]
    assert len(skips) == 2  # once per book, not once per cycle

    f2, y2 = _winner(tmp_path / "b", 0.02)
    for b in f2.yolo_books:
        f2.store.set(f"busted:{b}", 1)
    n = len(f2.broker.orders)
    y2.manage(f2.sync())
    assert len(f2.broker.orders) == n


# ------------------------------------------------------------------------------------------------ lessons ----
def test_every_seat_has_lessons_in_its_prompt(tmp_path):
    from oanda_floor.desks import DESKS, LESSONS_DIR, lessons
    f = make_floor(tmp_path)
    for seat in [d.name for d in DESKS] + ["bull", "bear", "pm", "yolo"]:
        assert (LESSONS_DIR / f"{seat}.md").exists(), seat
        assert len(lessons(seat)) < 5000
    f.academy.playbook_path("chart").write_text("# chart playbook\nmy own notes")
    pb = f.academy.playbook("chart")
    assert "RESEARCH LESSONS" in pb and "my own notes" in pb


def test_lessons_reach_the_models(tmp_path):
    seen = []

    class Spy(FakeClaude):
        def ask(self, model, system, prompt, schema, effort="low", web=False):
            seen.append(system)
            return super().ask(model, system, prompt, schema, effort, web)

    make_floor(tmp_path, claude=Spy()).daily_cycle(force=True)
    assert seen and all("RESEARCH LESSONS" in s for s in seen)

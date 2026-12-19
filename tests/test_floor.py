import math
import os

import pytest

from trading_floor import indicators, risk
from trading_floor.agents import Decision, run_debate
from trading_floor.config import Config
from trading_floor.kraken import Candle, Kraken, PairInfo
from trading_floor.main import Floor
from trading_floor.report import build_report
from trading_floor.store import Store


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    monkeypatch.setattr("trading_floor.main.fear_greed", lambda: {"value": 50, "label": "Neutral"})


def make_cfg(tmp_path, **over):
    os.environ.setdefault("ANTHROPIC_API_KEY", "test")
    cfg = Config()
    cfg.data_dir = tmp_path
    cfg.mode = "paper"
    for k, v in over.items():
        setattr(cfg, k, v)
    return cfg


def candles(n=200, start=100_000.0, drift=0.001, wobble=0.004):
    out, p = [], start
    for i in range(n):
        o = p
        p = p * (1 + drift + wobble * math.sin(i / 3))
        out.append(Candle(i * 3600, o, max(o, p) * 1.002, min(o, p) * 0.998, p, 10 + (i % 5)))
    return out


class FakeKraken:
    def __init__(self):
        self.price = {"XBTAUD": 150_000.0, "ETHAUD": 5_000.0}

    def pair_info(self, pair):
        return PairInfo(pair, pair, "X" + pair[:3], "ZAUD", 0.00005 if pair == "XBTAUD" else 0.002, 1, 8)

    def ticker(self, pair):
        p = self.price[pair]
        return {"ask": p * 1.0005, "bid": p * 0.9995, "last": p, "low_24h": p * 0.97,
                "high_24h": p * 1.03, "open_24h": p * 0.99, "volume_24h": 100}

    def ohlc(self, pair, interval=60):
        return candles(start=self.price[pair] / 1.2)


class FakeAlerts:
    def __init__(self):
        self.sent = []

    def send(self, text, key=None, every_s=0):
        self.sent.append(text)
        return True

    def heartbeat(self, failed=False):
        pass


class FakeLiveKraken(FakeKraken):
    """Kraken with Jack's own coins and cash in the account alongside the bot's budget."""

    def __init__(self):
        super().__init__()
        self.bal = {"ZAUD": 1000.0, "XXBT": 0.5}  # $1000 AUD and 0.5 BTC that are NOT the bot's
        self.orders, self.n = {}, 0

    def balance(self):
        return dict(self.bal)

    def add_order(self, pair, side, volume, ordertype="limit", price=None, post_only=True, validate=False):
        if validate:
            assert ordertype == "stop-loss"
            return {"descr": {}}
        self.n += 1
        oid = f"O{self.n}"
        self.orders[oid] = dict(pair=pair, side=side, vol=volume, type=ordertype, price=price, status="open")
        if ordertype == "market":
            self._fill(oid, self.ticker(pair)["bid"], 0.8)
        return {"txid": [oid]}

    def _fill(self, oid, price, fee_pct):
        o = self.orders[oid]
        base = "X" + o["pair"][:3]
        sign = 1 if o["side"] == "buy" else -1
        fee = o["vol"] * price * fee_pct / 100
        self.bal[base] = self.bal.get(base, 0) + sign * o["vol"]
        self.bal["ZAUD"] -= sign * o["vol"] * price + fee
        o.update(status="closed", fill=price, fee=fee)

    def query_orders(self, txids):
        out = {}
        for t in txids:
            o = self.orders[t]
            out[t] = {"status": o["status"], "vol_exec": o["vol"] if o["status"] == "closed" else 0,
                      "price": o.get("fill", 0), "fee": o.get("fee", 0)}
        return out

    def cancel_order(self, txid):
        if self.orders[txid]["status"] == "open":
            self.orders[txid]["status"] = "canceled"
        return {}


class FakeLLM:
    def __init__(self, action="buy", veto=False, size=40, conf=0.8):
        self.action, self.veto, self.size, self.conf = action, veto, size, conf
        self.calls = 0
        self.usage = {}

    def ask(self, model, effort, system, prompt, schema):
        self.calls += 1
        props = schema["properties"]
        if "view" in props:
            return {"view": "bullish", "confidence": 0.7, "argument": "trend is up"}
        if "veto" in props:
            return {"objections": "fees", "max_size_pct": 30, "veto": self.veto}
        return {"action": self.action, "size_pct": self.size, "limit_offset_pct": -0.1,
                "confidence": self.conf, "reason": "test"}


# ---------- indicators ----------
def test_indicators_uptrend():
    s = indicators.summarize(candles())
    assert s["trend"] == "up"
    assert 0 <= s["rsi14"] <= 100
    assert s["chg_24h_pct"] > 0


def test_rsi_bounds():
    assert indicators.rsi([1] * 5) is None
    assert indicators.rsi(list(range(1, 40))) == 100.0


# ---------- kraken signing (example from Kraken docs) ----------
def test_kraken_signature_matches_docs():
    secret = "kQH5HW/8p1uGOVjbgWA7FunAmGO8lsSUXNsu3eow76sz84Q18fWxnyRzBHCd3pd5nE9qa99HAZtuZuj6F1huXg=="
    data = {"nonce": "1616492376594", "ordertype": "limit", "pair": "XBTUSD", "price": 37500,
            "type": "buy", "volume": 1.25}
    sig = Kraken.sign("/0/private/AddOrder", data, secret)
    assert sig == "4/dpxb3iT4tp/ZCVEwSnEsLxx0bqyhLpdfOpc6fn7OR8+UClSV5n9E6aSS8MPtnRfp32bAb0nmbRn6H8ndwLUQ=="


# ---------- risk ----------
def test_risk_caps_size(tmp_path):
    cfg = make_cfg(tmp_path)
    st = risk.RiskState(250, 250, {}, 250, 250, 0, False)
    v = risk.check_buy(cfg, st, "XBTAUD", 80, 0.9, 10)
    assert v.ok and v.size_aud == pytest.approx(112.5)  # 45% cap


def test_risk_blocks_low_confidence_and_daily_loss(tmp_path):
    cfg = make_cfg(tmp_path)
    st = risk.RiskState(250, 250, {}, 250, 250, 0, False)
    assert not risk.check_buy(cfg, st, "XBTAUD", 30, 0.5, 10).ok
    st2 = risk.RiskState(230, 230, {}, 250, 250, 0, False)  # -8% today
    assert "daily loss" in risk.check_buy(cfg, st2, "XBTAUD", 30, 0.9, 10).reason


def test_risk_kill_switch_and_trade_limit(tmp_path):
    cfg = make_cfg(tmp_path)
    assert not risk.check_buy(cfg, risk.RiskState(250, 250, {}, 250, 250, 0, True), "XBTAUD", 30, 0.9, 10).ok
    assert not risk.check_buy(cfg, risk.RiskState(250, 250, {}, 250, 250, 3, False), "XBTAUD", 30, 0.9, 10).ok


def test_exit_signals(tmp_path):
    cfg = make_cfg(tmp_path)
    assert "stop-loss" in risk.exit_signal(cfg, 100, 95.9)
    assert "take-profit" in risk.exit_signal(cfg, 100, 106.1)
    assert risk.exit_signal(cfg, 100, 101) is None


# ---------- debate ----------
def test_debate_flow_and_veto(tmp_path):
    cfg = make_cfg(tmp_path)
    llm = FakeLLM()
    d, transcript = run_debate(cfg, llm, "XBTAUD", {"price": 1}, {"equity": 250})
    assert d.action == "buy" and d.size_pct == 30  # capped by risk manager
    assert [t["round"] for t in transcript].count("opening") == 3
    assert llm.calls == 8  # 3 openings + 3 rebuttals + risk + head trader
    d2, _ = run_debate(cfg, FakeLLM(veto=True), "XBTAUD", {"price": 1}, {"equity": 250})
    assert d2.action == "hold"


# ---------- end to end paper trading ----------
def test_paper_round_trip(tmp_path):
    cfg = make_cfg(tmp_path, pairs=["XBTAUD"], forced_review_hours=0)
    k = FakeKraken()
    floor = Floor(cfg, kraken=k, llm=FakeLLM(), store=Store(tmp_path / "t.db"))
    floor.tick()
    orders = floor.store.open_orders()
    assert len(orders) == 1 and orders[0]["side"] == "buy"
    # price dips through the limit -> fills as maker
    k.price["XBTAUD"] *= 0.998
    floor.llm = FakeLLM(action="hold")
    floor.tick()
    pos = floor.store.positions()["XBTAUD"]
    assert pos["volume"] > 0
    cash_after_buy = floor.broker.cash()
    assert cash_after_buy < 250
    # a stop-loss is now resting "on the exchange"
    stops = floor.store.open_orders("XBTAUD", ("stop",))
    assert len(stops) == 1 and stops[0]["volume"] == pos["volume"]
    # price jumps 10% -> the stop is swapped for a take-profit limit sell...
    k.price["XBTAUD"] *= 1.10
    floor.tick()
    assert floor.store.open_orders("XBTAUD", ("stop",)) == []
    assert len(floor.store.open_orders("XBTAUD", ("tp",))) == 1
    # ...which fills as a maker order when buyers reach it
    k.price["XBTAUD"] *= 1.002
    floor.tick()
    assert "XBTAUD" not in floor.store.positions()
    sell = floor.store.trades_since(0)[-1]
    assert sell["fee_aud"] == pytest.approx(sell["value_aud"] * cfg.maker_fee_pct / 100)
    assert floor.broker.cash() > 250  # profitable after fees
    trades = floor.store.trades_since(0)
    assert [t["side"] for t in trades] == ["buy", "sell"]
    assert all(t["fee_aud"] > 0 for t in trades)
    report = build_report(floor.store, 0, cfg.timezone, cfg.mode)
    assert "Buy-and-hold" in report and "SELL" in report


def test_paper_stop_loss(tmp_path):
    cfg = make_cfg(tmp_path, pairs=["XBTAUD"], forced_review_hours=0)
    k = FakeKraken()
    floor = Floor(cfg, kraken=k, llm=FakeLLM(), store=Store(tmp_path / "t.db"))
    floor.tick()
    k.price["XBTAUD"] *= 0.998
    floor.llm = FakeLLM(action="hold")
    floor.tick()
    k.price["XBTAUD"] *= 0.94
    floor.tick()
    assert "XBTAUD" not in floor.store.positions()
    assert "stop-loss" in floor.store.trades_since(0)[-1]["reason"]


def test_kill_file_blocks_and_flattens(tmp_path):
    cfg = make_cfg(tmp_path, pairs=["XBTAUD"], forced_review_hours=0)
    k = FakeKraken()
    floor = Floor(cfg, kraken=k, llm=FakeLLM(), store=Store(tmp_path / "t.db"))
    floor.tick()
    k.price["XBTAUD"] *= 0.998
    floor.llm = FakeLLM(action="hold")
    floor.tick()
    cfg.kill_file.write_text("stop")
    floor.tick()
    assert floor.store.positions() == {}


def test_live_mode_requires_confirmation(tmp_path):
    cfg = make_cfg(tmp_path, mode="live", kraken_api_key="k", kraken_api_secret="s")
    with pytest.raises(ValueError):
        cfg.validate()
    cfg.live_confirm = "I_ACCEPT_THE_RISK"
    cfg.validate()


def test_hold_decision_helper():
    assert Decision.hold("x").action == "hold"


def _bought(tmp_path, kraken=None, **over):
    cfg = make_cfg(tmp_path, pairs=["XBTAUD"], forced_review_hours=0, **over)
    k = kraken or FakeKraken()
    alerts = FakeAlerts()
    floor = Floor(cfg, kraken=k, llm=FakeLLM(), store=Store(tmp_path / "t.db"), alerts=alerts)
    floor.tick()
    return cfg, k, floor, alerts


def test_exchange_stop_fills_at_market_with_taker_fee(tmp_path):
    cfg, k, floor, alerts = _bought(tmp_path)
    k.price["XBTAUD"] *= 0.998
    floor.llm = FakeLLM(action="hold")
    floor.tick()
    stop = floor.store.open_orders("XBTAUD", ("stop",))[0]
    avg = floor.store.positions()["XBTAUD"]["avg_price"]
    assert stop["price"] == pytest.approx(avg * 0.96, rel=1e-3)
    k.price["XBTAUD"] *= 0.95
    floor.tick()
    assert "XBTAUD" not in floor.store.positions()
    sell = floor.store.trades_since(0)[-1]
    assert "on exchange" in sell["reason"]
    assert sell["fee_aud"] == pytest.approx(sell["value_aud"] * cfg.taker_fee_pct / 100)
    assert any(m.startswith("SELL") for m in alerts.sent) and any(m.startswith("BUY") for m in alerts.sent)


def test_take_profit_falls_back_to_stop(tmp_path):
    cfg, k, floor, _ = _bought(tmp_path)
    k.price["XBTAUD"] *= 0.998
    floor.llm = FakeLLM(action="hold")
    floor.tick()
    k.price["XBTAUD"] *= 1.07
    floor.tick()
    assert floor.store.open_orders("XBTAUD", ("tp",))
    k.price["XBTAUD"] /= 1.03  # falls back well below take-profit before filling
    floor.tick()
    assert floor.store.open_orders("XBTAUD", ("tp",)) == []
    assert len(floor.store.open_orders("XBTAUD", ("stop",))) == 1


def test_ai_sell_releases_stop(tmp_path):
    cfg, k, floor, _ = _bought(tmp_path)
    k.price["XBTAUD"] *= 0.998
    floor.llm = FakeLLM(action="hold")
    floor.tick()
    floor.llm = FakeLLM(action="sell", size=100)
    floor.tick()
    assert floor.store.open_orders("XBTAUD", ("stop",)) == []
    assert len(floor.store.open_orders("XBTAUD", ("exit",))) == 1


def test_live_bot_only_trades_its_own_money(tmp_path):
    k = FakeLiveKraken()
    cfg, k, floor, alerts = _bought(tmp_path, kraken=k, mode="live")
    # budget is STARTING_CASH_AUD, not the $1000 in the account; Jack's 0.5 BTC isn't counted
    assert floor.broker.cash() == pytest.approx(250)
    assert floor.broker.holdings() == {}
    buy = floor.store.open_orders("XBTAUD", ("entry",))[0]
    assert buy["volume"] * buy["price"] <= 250 * 0.45 + 1
    k._fill(buy["id"], buy["price"], 0.4)
    floor.llm = FakeLLM(action="hold")
    floor.tick()
    held = floor.broker.holdings()["XBTAUD"]
    assert held == pytest.approx(buy["volume"])  # only the bot's coins
    assert floor.broker.cash() < 250
    stop = floor.store.open_orders("XBTAUD", ("stop",))[0]
    assert k.orders[stop["id"]]["type"] == "stop-loss" and k.orders[stop["id"]]["vol"] == pytest.approx(held)
    # kill switch sells the bot's coins only; Jack's 0.5 BTC stays
    cfg.kill_file.write_text("stop")
    floor.tick()
    floor.tick()
    assert k.bal["XXBT"] == pytest.approx(0.5)
    assert floor.store.positions() == {}
    assert any("halted" in m for m in alerts.sent)


def test_prompt_uses_realistic_round_trip_fee(tmp_path):
    cfg = make_cfg(tmp_path)
    seen = []

    class Spy(FakeLLM):
        def ask(self, model, effort, system, prompt, schema):
            seen.append(system)
            return super().ask(model, effort, system, prompt, schema)

    run_debate(cfg, Spy(), "XBTAUD", {"price": 1}, {"equity": 250})
    assert "about 1.2%" in seen[0]

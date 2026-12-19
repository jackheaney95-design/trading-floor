"""Main loop. Run with:  python -m trading_floor.main  [--once] [--report]"""
from __future__ import annotations

import argparse
import logging
import signal
import sys
import time
from datetime import datetime
from zoneinfo import ZoneInfo

import requests

from . import indicators, risk
from .agents import LLM, Decision, run_debate
from .broker import LiveBroker, PaperBroker
from .config import Config
from .kraken import Kraken
from .report import write_report
from .store import Store

log = logging.getLogger("trading_floor")


def fear_greed() -> dict | None:
    try:
        r = requests.get("https://api.alternative.me/fng/", timeout=10).json()["data"][0]
        return {"value": int(r["value"]), "label": r["value_classification"]}
    except Exception:  # noqa: BLE001
        return None


class Floor:
    def __init__(self, cfg: Config, kraken: Kraken | None = None, llm: LLM | None = None, store: Store | None = None):
        self.cfg = cfg
        self.kraken = kraken or Kraken(cfg.kraken_api_key, cfg.kraken_api_secret)
        self.store = store or Store(cfg.data_dir / f"floor_{cfg.mode}.db")
        self.llm = llm or LLM(cfg)
        self.pairs = {p: self.kraken.pair_info(p) for p in cfg.pairs}
        broker_cls = LiveBroker if cfg.is_live else PaperBroker
        self.broker = broker_cls(cfg, self.store, self.kraken, self.pairs)
        self.tz = ZoneInfo(cfg.timezone)
        self.running = True

    # ----- helpers -----
    def today(self) -> str:
        return datetime.now(self.tz).strftime("%Y-%m-%d")

    def day_start_ts(self) -> float:
        now = datetime.now(self.tz)
        return now.replace(hour=0, minute=0, second=0, microsecond=0).timestamp()

    def risk_state(self, prices: dict[str, float]) -> risk.RiskState:
        holdings = self.broker.holdings()
        exposure = {p: v * prices[p] for p, v in holdings.items() if p in prices}
        cash = self.broker.available_cash()
        equity = self.broker.cash() + sum(exposure.values())
        if self.store.get("day") != self.today():
            self.store.set("day", self.today())
            self.store.set("day_start_equity", equity)
            self.store.set("debates_today", 0)
        trades_today = len([t for t in self.store.trades_since(self.day_start_ts()) if t["side"] == "buy"])
        return risk.RiskState(
            equity=equity, cash=cash, exposure_by_pair=exposure,
            day_start_equity=self.store.get("day_start_equity", equity),
            peak_equity=max(self.store.peak_equity() or equity, equity),
            trades_today=trades_today, killed=self.cfg.kill_file.exists(),
        )

    # ----- one cycle -----
    def tick(self) -> None:
        tickers = {p: self.kraken.ticker(p) for p in self.pairs}
        prices = {p: t["last"] for p, t in tickers.items()}
        self.broker.poll(tickers)
        st = self.risk_state(prices)
        self.store.add_equity(st.equity, self.broker.cash(), prices)
        log.info("Equity $%.2f | cash $%.2f | %s", st.equity, st.cash,
                 ", ".join(f"{p} ${v:.2f}" for p, v in st.exposure_by_pair.items()) or "no positions")

        # Kill switch / max drawdown: flatten everything.
        if st.killed or (st.peak_equity and st.equity < st.peak_equity * (1 - self.cfg.max_drawdown_pct / 100)):
            for p in list(self.broker.holdings()):
                self.broker.market_sell_all(p, tickers[p]["bid"], "kill switch / max drawdown")
            log.warning("Trading halted: %s", risk.halt_reason(self.cfg, st))
            return

        # Automatic exits (no AI involved)
        for p, pos in self.store.positions().items():
            if p in tickers:
                why = risk.exit_signal(self.cfg, pos["avg_price"], tickers[p]["bid"])
                if why:
                    self.broker.market_sell_all(p, tickers[p]["bid"], why)

        fng = fear_greed()
        for pair in self.pairs:
            self.consider(pair, tickers, prices, fng)

    def consider(self, pair: str, tickers: dict, prices: dict, fng: dict | None) -> None:
        candles = self.kraken.ohlc(pair, interval=60)
        summary = indicators.summarize(candles)
        overdue = time.time() - self.store.last_debate_ts(pair) > self.cfg.forced_review_hours * 3600
        if not (indicators.is_notable(summary) or overdue):
            return
        if self.store.get("debates_today", 0) >= self.cfg.max_debates_per_day:
            log.info("Debate budget for today used up; skipping %s", pair)
            return
        if any(o["pair"] == pair for o in self.store.open_orders()):
            return  # wait for the open order to fill or expire

        st = self.risk_state(prices)
        t = tickers[pair]
        market = {
            **summary,
            "bid": t["bid"], "ask": t["ask"],
            "range_24h": [t["low_24h"], t["high_24h"]],
            "fear_greed_index": fng,
            "other_pairs_24h_pct": {p: round(100 * (tickers[p]["last"] / tickers[p]["open_24h"] - 1), 2)
                                    for p in tickers if p != pair},
        }
        pos = self.store.positions().get(pair)
        portfolio = {
            "equity": round(st.equity, 2),
            "cash_available": round(st.cash, 2),
            "holding_this_pair_aud": round(st.exposure_by_pair.get(pair, 0.0), 2),
            "entry_price": round(pos["avg_price"], 2) if pos else None,
            "unrealised_pct": round(100 * (t["bid"] / pos["avg_price"] - 1), 2) if pos else None,
            "other_holdings_aud": {p: round(v, 2) for p, v in st.exposure_by_pair.items() if p != pair},
            "trades_today": st.trades_today,
            "halted_reason": risk.halt_reason(self.cfg, st),
        }
        self.store.set("debates_today", self.store.get("debates_today", 0) + 1)
        log.info("Convening the floor on %s (notable=%s, overdue=%s)", pair, indicators.is_notable(summary), overdue)
        decision, transcript = run_debate(self.cfg, self.llm, pair, market, portfolio)
        executed = self.execute(pair, decision, st, t)
        self.store.add_debate(pair, transcript, decision.__dict__, executed)
        log.info("Decision %s: %s (%s) -> %s", pair, decision.action, decision.reason, executed)

    def execute(self, pair: str, d: Decision, st: risk.RiskState, t: dict) -> str:
        if d.action == "buy":
            price = self.broker.price_for(pair, min(t["bid"] * (1 + d.limit_offset_pct / 100), t["bid"]))
            v = risk.check_buy(self.cfg, st, pair, d.size_pct, d.confidence, self.broker.min_order_aud(pair, price))
            if not v.ok:
                return f"blocked: {v.reason}"
            vol = self.broker.volume_for(pair, v.size_aud, price)
            oid = self.broker.place_limit(pair, "buy", vol, price, d.reason[:200])
            return f"buy order {oid} {vol} @ {price}" if oid else "order rejected"
        if d.action == "sell":
            v = risk.check_sell(self.cfg, st, pair)
            if not v.ok:
                return f"blocked: {v.reason}"
            held = self.broker.holdings().get(pair, 0.0)
            frac = max(0.0, min(d.size_pct, 100)) / 100
            vol = round(held * frac, self.pairs[pair].lot_decimals)
            if frac >= 0.99 or vol * t["ask"] < self.broker.min_order_aud(pair, t["ask"]):
                vol = held
            price = self.broker.price_for(pair, max(t["ask"] * (1 + abs(d.limit_offset_pct) / 100), t["ask"]))
            oid = self.broker.place_limit(pair, "sell", vol, price, d.reason[:200])
            return f"sell order {oid} {vol} @ {price}" if oid else "order rejected"
        return "held"

    # ----- loop -----
    def run(self) -> None:
        signal.signal(signal.SIGTERM, lambda *_: setattr(self, "running", False))
        log.info("Trading floor starting in %s mode on %s", self.cfg.mode.upper(), ", ".join(self.pairs))
        last_report_day = self.store.get("last_report_day")
        while self.running:
            started = time.time()
            try:
                self.tick()
            except Exception:  # noqa: BLE001
                log.exception("Tick failed; will retry next cycle")
            # Daily report just after midnight local time, plus a rolling one every tick
            today = self.today()
            if last_report_day and last_report_day != today:
                path = write_report(self.store, self.day_start_ts() - 86400, self.cfg.timezone, self.cfg.mode,
                                    self.cfg.data_dir / "reports")
                log.info("Daily report written: %s", path)
            last_report_day = today
            self.store.set("last_report_day", today)
            self._write_latest()
            sleep_for = max(5, self.cfg.tick_minutes * 60 - (time.time() - started))
            while self.running and sleep_for > 0:
                time.sleep(min(5, sleep_for))
                sleep_for -= 5
        log.info("Stopped. AI token usage this run: %s", self.llm.usage)

    def _write_latest(self) -> None:
        from .report import build_report
        first = self.store.get("first_ts")
        if first is None:
            first = time.time()
            self.store.set("first_ts", first)
        (self.cfg.data_dir / "latest_report.md").write_text(
            build_report(self.store, first, self.cfg.timezone, self.cfg.mode))


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="AI trading floor")
    ap.add_argument("--once", action="store_true", help="run a single cycle and exit")
    ap.add_argument("--report", action="store_true", help="print the report since the start and exit")
    args = ap.parse_args(argv)

    cfg = Config()
    cfg.data_dir.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        handlers=[logging.StreamHandler(sys.stdout), logging.FileHandler(cfg.data_dir / "floor.log")],
    )
    if args.report:
        from .report import build_report
        store = Store(cfg.data_dir / f"floor_{cfg.mode}.db")
        print(build_report(store, store.get("first_ts", 0), cfg.timezone, cfg.mode))
        return 0
    cfg.validate()
    floor = Floor(cfg)
    if args.once:
        floor.tick()
        floor._write_latest()
    else:
        floor.run()
    return 0


if __name__ == "__main__":
    sys.exit(main())

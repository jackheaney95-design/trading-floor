"""Brokers. PaperBroker simulates fills on live prices; LiveBroker sends real orders to Kraken.

Both expose the same interface so the rest of the bot doesn't care which one is running.
"""
from __future__ import annotations

import logging
import time
import uuid

from .config import Config
from .kraken import Kraken, PairInfo
from .store import Store

log = logging.getLogger(__name__)


def _round_down(x: float, decimals: int) -> float:
    f = 10 ** decimals
    return int(x * f) / f


class BaseBroker:
    mode = "base"

    def __init__(self, cfg: Config, store: Store, kraken: Kraken, pairs: dict[str, PairInfo]):
        self.cfg, self.store, self.kraken, self.pairs = cfg, store, kraken, pairs

    # -- interface --
    def cash(self) -> float: ...
    def holdings(self) -> dict[str, float]: ...
    def place_limit(self, pair: str, side: str, volume: float, price: float, reason: str) -> str | None: ...
    def market_sell_all(self, pair: str, price_hint: float, reason: str) -> None: ...
    def poll(self, tickers: dict[str, dict]) -> None: ...

    # -- shared --
    def volume_for(self, pair: str, aud: float, price: float) -> float:
        return _round_down(aud / price, self.pairs[pair].lot_decimals)

    def price_for(self, pair: str, price: float) -> float:
        return round(price, self.pairs[pair].price_decimals)

    def min_order_aud(self, pair: str, price: float) -> float:
        return self.pairs[pair].ordermin * price * 1.02

    def _record_fill(self, pair: str, side: str, volume: float, price: float, fee: float, oid: str, reason: str):
        self.store.add_trade(dict(ts=time.time(), pair=pair, side=side, price=price, volume=volume,
                                  value_aud=volume * price, fee_aud=fee, order_id=oid, reason=reason, mode=self.mode))
        pos = self.store.positions().get(pair)
        if side == "buy":
            old_v = pos["volume"] if pos else 0.0
            old_p = pos["avg_price"] if pos else 0.0
            new_v = old_v + volume
            # avg cost includes the fee so P&L is honest
            new_p = (old_v * old_p + volume * price + fee) / new_v
            self.store.set_position(pair, new_v, new_p, pos["opened_ts"] if pos else None)
        else:
            if pos:
                self.store.set_position(pair, max(0.0, pos["volume"] - volume), pos["avg_price"], pos["opened_ts"])
        log.info("FILL %s %s %.8f @ %.2f fee %.4f (%s)", side, pair, volume, price, fee, reason)

    def cancel_stale(self) -> None:
        cutoff = time.time() - self.cfg.order_timeout_minutes * 60
        for o in self.store.open_orders():
            if o["ts"] < cutoff:
                self._cancel(o)

    def _cancel(self, o: dict) -> None:
        self.store.update_order(o["id"], status="cancelled")
        log.info("Cancelled stale order %s", o["id"])


class PaperBroker(BaseBroker):
    """Simulated money. Limit orders fill (as maker) if the market trades through the limit price."""

    mode = "paper"

    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        if self.store.get("paper_cash") is None:
            self.store.set("paper_cash", self.cfg.starting_cash_aud)

    def cash(self) -> float:
        return float(self.store.get("paper_cash"))

    def _reserved_cash(self) -> float:
        return sum(o["price"] * o["volume"] * (1 + self.cfg.maker_fee_pct / 100)
                   for o in self.store.open_orders() if o["side"] == "buy")

    def available_cash(self) -> float:
        return self.cash() - self._reserved_cash()

    def holdings(self) -> dict[str, float]:
        return {p: v["volume"] for p, v in self.store.positions().items()}

    def place_limit(self, pair, side, volume, price, reason):
        oid = "paper-" + uuid.uuid4().hex[:10]
        self.store.add_order(dict(id=oid, ts=time.time(), pair=pair, side=side, ordertype="limit", price=price,
                                  volume=volume, status="open", reason=reason, mode=self.mode))
        log.info("PAPER order %s %s %.8f @ %.2f (%s)", side, pair, volume, price, reason)
        return oid

    def market_sell_all(self, pair, price_hint, reason):
        vol = self.holdings().get(pair, 0.0)
        if vol <= 0:
            return
        for o in self.store.open_orders():
            if o["pair"] == pair:
                self._cancel(o)
        fee = vol * price_hint * self.cfg.taker_fee_pct / 100
        self.store.set("paper_cash", self.cash() + vol * price_hint - fee)
        self._record_fill(pair, "sell", vol, price_hint, fee, "paper-mkt", reason)

    def poll(self, tickers):
        for o in self.store.open_orders():
            t = tickers.get(o["pair"])
            if not t:
                continue
            touched = (o["side"] == "buy" and t["ask"] <= o["price"]) or \
                      (o["side"] == "sell" and t["bid"] >= o["price"])
            if not touched:
                continue
            fee = o["volume"] * o["price"] * self.cfg.maker_fee_pct / 100
            value = o["volume"] * o["price"]
            if o["side"] == "buy":
                if value + fee > self.cash() + 1e-9:
                    self._cancel(o)
                    continue
                self.store.set("paper_cash", self.cash() - value - fee)
            else:
                held = self.holdings().get(o["pair"], 0.0)
                if held + 1e-12 < o["volume"]:
                    self._cancel(o)
                    continue
                self.store.set("paper_cash", self.cash() + value - fee)
            self.store.update_order(o["id"], status="filled", filled_ts=time.time(), fill_price=o["price"], fee_aud=fee)
            self._record_fill(o["pair"], o["side"], o["volume"], o["price"], fee, o["id"], o["reason"])
        self.cancel_stale()


class LiveBroker(BaseBroker):
    """Real money on Kraken. Uses post-only limit orders for entries (maker fees) and market orders for exits."""

    mode = "live"

    def _bal(self) -> dict[str, float]:
        return self.kraken.balance()

    def cash(self) -> float:
        b = self._bal()
        quote = next(iter(self.pairs.values())).quote  # e.g. ZAUD
        return b.get(quote, 0.0)

    def available_cash(self) -> float:
        reserved = sum(o["price"] * o["volume"] * (1 + self.cfg.maker_fee_pct / 100)
                       for o in self.store.open_orders() if o["side"] == "buy")
        return self.cash() - reserved

    def holdings(self) -> dict[str, float]:
        b = self._bal()
        return {p: b.get(info.base, 0.0) for p, info in self.pairs.items() if b.get(info.base, 0.0) > 0}

    def place_limit(self, pair, side, volume, price, reason):
        try:
            res = self.kraken.add_order(pair, side, volume, "limit", price=price, post_only=True)
        except Exception as e:  # noqa: BLE001
            log.error("Order rejected: %s", e)
            return None
        oid = res["txid"][0]
        self.store.add_order(dict(id=oid, ts=time.time(), pair=pair, side=side, ordertype="limit", price=price,
                                  volume=volume, status="open", reason=reason, mode=self.mode))
        log.info("LIVE order %s %s %s %.8f @ %.2f (%s)", oid, side, pair, volume, price, reason)
        return oid

    def market_sell_all(self, pair, price_hint, reason):
        for o in self.store.open_orders():
            if o["pair"] == pair:
                self._cancel(o)
        vol = _round_down(self.holdings().get(pair, 0.0), self.pairs[pair].lot_decimals)
        if vol < self.pairs[pair].ordermin:
            return
        try:
            res = self.kraken.add_order(pair, "sell", vol, "market", post_only=False)
        except Exception as e:  # noqa: BLE001
            log.error("Market sell failed: %s", e)
            return
        oid = res["txid"][0]
        self.store.add_order(dict(id=oid, ts=time.time(), pair=pair, side="sell", ordertype="market",
                                  price=price_hint, volume=vol, status="open", reason=reason, mode=self.mode))

    def poll(self, tickers):
        opens = self.store.open_orders()
        if opens:
            info = self.kraken.query_orders([o["id"] for o in opens])
            for o in opens:
                k = info.get(o["id"])
                if not k:
                    continue
                if k["status"] == "closed":
                    vol = float(k["vol_exec"])
                    price = float(k["price"]) or o["price"]
                    fee = float(k["fee"])
                    self.store.update_order(o["id"], status="filled", filled_ts=time.time(), fill_price=price, fee_aud=fee)
                    self._record_fill(o["pair"], o["side"], vol, price, fee, o["id"], o["reason"])
                elif k["status"] in ("canceled", "expired"):
                    self._close_cancelled(o, k)
        self.cancel_stale()

    def _close_cancelled(self, o: dict, k: dict) -> None:
        vol = float(k.get("vol_exec", 0) or 0)
        if vol > 0:  # partially filled before cancel: book the filled part
            price = float(k.get("price") or 0) or o["price"]
            fee = float(k.get("fee", 0) or 0)
            self._record_fill(o["pair"], o["side"], vol, price, fee, o["id"], o["reason"] + " (partial)")
        self.store.update_order(o["id"], status="cancelled")

    def _cancel(self, o):
        try:
            self.kraken.cancel_order(o["id"])
            k = self.kraken.query_orders([o["id"]]).get(o["id"], {})
            if k.get("status") == "closed":  # filled just before we cancelled
                self.store.update_order(o["id"], status="filled", filled_ts=time.time())
                self._record_fill(o["pair"], o["side"], float(k["vol_exec"]), float(k["price"]) or o["price"],
                                  float(k["fee"]), o["id"], o["reason"])
                return
            self._close_cancelled(o, k)
        except Exception as e:  # noqa: BLE001
            log.warning("Cancel failed for %s: %s", o["id"], e)

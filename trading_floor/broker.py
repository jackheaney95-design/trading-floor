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
    def place_limit(self, pair: str, side: str, volume: float, price: float, reason: str,
                    role: str | None = None) -> str | None: ...
    def place_stop(self, pair: str, volume: float, trigger: float, reason: str) -> str | None: ...
    def market_sell_all(self, pair: str, price_hint: float, reason: str) -> None: ...
    def poll(self, tickers: dict[str, dict]) -> None: ...

    # -- shared --
    def volume_for(self, pair: str, aud: float, price: float) -> float:
        return _round_down(aud / price, self.pairs[pair].lot_decimals)

    def price_for(self, pair: str, price: float) -> float:
        return round(price, self.pairs[pair].price_decimals)

    def min_order_aud(self, pair: str, price: float) -> float:
        return self.pairs[pair].ordermin * price * 1.02

    @staticmethod
    def _role(side: str, role: str | None) -> str:
        return role or ("entry" if side == "buy" else "exit")

    def cancel(self, o: dict) -> None:
        self._cancel(o)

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
        # Protective stop-loss and take-profit orders stay until they fill or the bot replaces them.
        for o in self.store.open_orders(roles=("entry", "exit")):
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

    def place_limit(self, pair, side, volume, price, reason, role=None):
        oid = "paper-" + uuid.uuid4().hex[:10]
        self.store.add_order(dict(id=oid, ts=time.time(), pair=pair, side=side, ordertype="limit", price=price,
                                  volume=volume, status="open", reason=reason, mode=self.mode,
                                  role=self._role(side, role)))
        log.info("PAPER order %s %s %.8f @ %.2f (%s)", side, pair, volume, price, reason)
        return oid

    def place_stop(self, pair, volume, trigger, reason):
        oid = "paper-stop-" + uuid.uuid4().hex[:8]
        self.store.add_order(dict(id=oid, ts=time.time(), pair=pair, side="sell", ordertype="stop-loss",
                                  price=trigger, volume=volume, status="open", reason=reason, mode=self.mode,
                                  role="stop"))
        log.info("PAPER stop-loss %s %.8f triggers at %.2f", pair, volume, trigger)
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
            if o["ordertype"] == "stop-loss":
                # Simulates Kraken's stop: once the price falls to the trigger it sells at market (taker fee).
                if t["bid"] > o["price"]:
                    continue
                fill, fee_pct = t["bid"], self.cfg.taker_fee_pct
            else:
                touched = (o["side"] == "buy" and t["ask"] <= o["price"]) or \
                          (o["side"] == "sell" and t["bid"] >= o["price"])
                if not touched:
                    continue
                fill, fee_pct = o["price"], self.cfg.maker_fee_pct
            fee = o["volume"] * fill * fee_pct / 100
            value = o["volume"] * fill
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
            self.store.update_order(o["id"], status="filled", filled_ts=time.time(), fill_price=fill, fee_aud=fee)
            self._record_fill(o["pair"], o["side"], o["volume"], fill, fee, o["id"], o["reason"])
        self.cancel_stale()


class LiveBroker(BaseBroker):
    """Real money on Kraken. Post-only limit orders for entries (maker fees), a stop-loss resting on the exchange
    for every position, and market orders for emergency exits.

    The bot only ever trades its own money. It keeps its own ledger: cash starts at STARTING_CASH_AUD and moves
    only with the bot's own fills, and holdings are only the coins the bot itself bought. Anything else in the
    Kraken account (your own coins or AUD) is never counted, sold or touched, not even by the kill switch.
    A dedicated Kraken account or subaccount is still the safest setup.
    """

    mode = "live"

    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        if self.store.get("live_cash") is None:
            on_exchange = self._exchange_cash()
            start = min(self.cfg.starting_cash_aud, on_exchange)
            if on_exchange < self.cfg.starting_cash_aud:
                log.warning("Kraken holds only $%.2f AUD, less than STARTING_CASH_AUD; the bot will use $%.2f",
                            on_exchange, start)
            self.store.set("live_cash", start)
            log.info("Live budget set to $%.2f AUD (the bot will never use more than this plus its own profits)",
                     start)
        self.preflight_error = self._preflight()

    def _preflight(self) -> str | None:
        """Ask Kraken to validate (not place) a stop-loss for each pair, so a bad parameter shows up at start-up."""
        for p, info in self.pairs.items():
            try:
                px = self.kraken.ticker(p)["bid"]
                self.kraken.add_order(p, "sell", max(info.ordermin, 10 ** -info.lot_decimals), "stop-loss",
                                      price=self.price_for(p, px * 0.5), post_only=False, validate=True)
            except Exception as e:  # noqa: BLE001
                log.error("Kraken would refuse the protective stop-loss for %s: %s", p, e)
                return f"{p}: {e}"
        return None

    def _bal(self) -> dict[str, float]:
        return self.kraken.balance()

    def _exchange_cash(self, b: dict | None = None) -> float:
        b = b if b is not None else self._bal()
        quote = next(iter(self.pairs.values())).quote  # e.g. ZAUD
        return b.get(quote, 0.0)

    def cash(self) -> float:
        return max(0.0, min(float(self.store.get("live_cash", 0.0)), self._exchange_cash()))

    def available_cash(self) -> float:
        reserved = sum(o["price"] * o["volume"] * (1 + self.cfg.maker_fee_pct / 100)
                       for o in self.store.open_orders() if o["side"] == "buy")
        return self.cash() - reserved

    def holdings(self) -> dict[str, float]:
        b = self._bal()
        out = {}
        for p, pos in self.store.positions().items():
            if p in self.pairs:
                vol = min(pos["volume"], b.get(self.pairs[p].base, 0.0))
                if vol > 0:
                    out[p] = vol
        return out

    def _record_fill(self, pair, side, volume, price, fee, oid, reason):
        value = volume * price
        delta = -(value + fee) if side == "buy" else (value - fee)
        self.store.set("live_cash", float(self.store.get("live_cash", 0.0)) + delta)
        super()._record_fill(pair, side, volume, price, fee, oid, reason)

    def _add(self, pair, side, volume, ordertype, price, reason, role, post_only):
        try:
            res = self.kraken.add_order(pair, side, volume, ordertype, price=price, post_only=post_only)
        except Exception as e:  # noqa: BLE001
            log.error("Order rejected (%s %s %s): %s", ordertype, side, pair, e)
            return None
        oid = res["txid"][0]
        self.store.add_order(dict(id=oid, ts=time.time(), pair=pair, side=side, ordertype=ordertype, price=price,
                                  volume=volume, status="open", reason=reason, mode=self.mode, role=role))
        log.info("LIVE %s %s %s %s %.8f @ %.2f (%s)", ordertype, oid, side, pair, volume, price or 0, reason)
        return oid

    def place_limit(self, pair, side, volume, price, reason, role=None):
        return self._add(pair, side, volume, "limit", price, reason, self._role(side, role), True)

    def place_stop(self, pair, volume, trigger, reason):
        return self._add(pair, "sell", volume, "stop-loss", trigger, reason, "stop", False)

    def market_sell_all(self, pair, price_hint, reason):
        for o in self.store.open_orders(pair=pair):
            self._cancel(o)
        vol = _round_down(self.holdings().get(pair, 0.0), self.pairs[pair].lot_decimals)
        if vol < self.pairs[pair].ordermin:
            return
        self._add(pair, "sell", vol, "market", price_hint, reason, "exit", False)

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

"""Thin client for the OANDA v20 REST API (practice or live).

Only the calls the floor needs. Every order carries a stop-loss on fill, so a position is protected on OANDA's
side even if this server dies.
"""
from __future__ import annotations

import logging
import time
from dataclasses import dataclass

import requests

log = logging.getLogger(__name__)


@dataclass
class Candle:
    time: str
    open: float
    high: float
    low: float
    close: float
    volume: int


@dataclass
class Instrument:
    name: str
    display_precision: int
    units_precision: int
    min_units: float
    margin_rate: float
    pip_location: int

    def fmt_price(self, p: float) -> str:
        return f"{p:.{self.display_precision}f}"

    def round_units(self, u: float) -> float:
        q = 10 ** self.units_precision
        return int(abs(u) * q) / q * (1 if u >= 0 else -1)


@dataclass
class Quote:
    instrument: str
    bid: float
    ask: float
    tradeable: bool

    @property
    def mid(self) -> float:
        return (self.bid + self.ask) / 2

    @property
    def spread(self) -> float:
        return self.ask - self.bid


class OandaError(RuntimeError):
    pass


class Oanda:
    def __init__(self, token: str, account_id: str, base_url: str, timeout: float = 20):
        self.account_id = account_id
        self.base = base_url.rstrip("/") + "/v3"
        self.s = requests.Session()
        self.s.headers.update({"Authorization": f"Bearer {token}", "Content-Type": "application/json",
                               "Accept-Datetime-Format": "RFC3339"})
        self.timeout = timeout
        self._instruments: dict[str, Instrument] = {}

    # -- plumbing -------------------------------------------------------------------------------------------------
    def _req(self, method: str, path: str, **kw) -> dict:
        url = self.base + path
        for attempt in range(4):
            try:
                r = self.s.request(method, url, timeout=self.timeout, **kw)
            except requests.RequestException as e:
                if attempt == 3:
                    raise OandaError(f"{method} {path}: {e}") from e
                time.sleep(2 ** attempt)
                continue
            if r.status_code in (429, 500, 502, 503, 504) and attempt < 3:
                time.sleep(2 ** attempt)
                continue
            try:
                body = r.json() if r.content else {}
            except ValueError:
                body = {"raw": r.text[:300]}
            if r.status_code >= 400:
                # Order rejects come back as 400 with the reject transaction in the body.
                raise OandaError(f"{method} {path} -> {r.status_code}: {str(body)[:500]}")
            return body
        raise OandaError(f"{method} {path}: gave up")

    @property
    def _acct(self) -> str:
        return f"/accounts/{self.account_id}"

    # -- account & instruments ------------------------------------------------------------------------------------
    def summary(self) -> dict:
        return self._req("GET", self._acct + "/summary")["account"]

    def instrument(self, name: str) -> Instrument:
        if name not in self._instruments:
            data = self._req("GET", self._acct + "/instruments", params={"instruments": name})["instruments"]
            if not data:
                raise OandaError(f"instrument {name} not available on this account")
            d = data[0]
            self._instruments[name] = Instrument(
                name=name, display_precision=int(d["displayPrecision"]),
                units_precision=int(d.get("tradeUnitsPrecision", 0)),
                min_units=float(d.get("minimumTradeSize", 1)), margin_rate=float(d.get("marginRate", 0.05)),
                pip_location=int(d.get("pipLocation", -4)))
        return self._instruments[name]

    def candles(self, name: str, granularity: str = "D", count: int = 250, complete_only: bool = True) -> list[Candle]:
        params = {"granularity": granularity, "count": count, "price": "M"}
        if granularity == "D":
            params.update(dailyAlignment=17, alignmentTimezone="America/New_York")
        data = self._req("GET", f"/instruments/{name}/candles", params=params)["candles"]
        out = []
        for c in data:
            if complete_only and not c.get("complete", False):
                continue
            m = c["mid"]
            out.append(Candle(c["time"], float(m["o"]), float(m["h"]), float(m["l"]), float(m["c"]), int(c["volume"])))
        return out

    def pricing(self, names: list[str]) -> tuple[dict[str, Quote], dict[str, float]]:
        """Quotes, plus how many account-currency (AUD) units one unit of each currency is worth for a loss."""
        body = self._req("GET", self._acct + "/pricing",
                         params={"instruments": ",".join(names), "includeHomeConversions": "true"})
        quotes = {}
        for p in body.get("prices", []):
            bid = float(p["bids"][0]["price"]) if p.get("bids") else float(p.get("closeoutBid", 0))
            ask = float(p["asks"][0]["price"]) if p.get("asks") else float(p.get("closeoutAsk", 0))
            quotes[p["instrument"]] = Quote(p["instrument"], bid, ask, bool(p.get("tradeable", True)))
        conv = {}
        for h in body.get("homeConversions", []):
            conv[h["currency"]] = float(h.get("accountLoss") or h.get("positionValue") or 1)
        return quotes, conv

    def position_book(self, name: str) -> dict | None:
        """Retail long/short positioning snapshot. Not offered for every instrument; returns None then."""
        try:
            b = self._req("GET", f"/instruments/{name}/positionBook")["positionBook"]
        except OandaError:
            return None
        long_pct = sum(float(x["longCountPercent"]) for x in b.get("buckets", []))
        short_pct = sum(float(x["shortCountPercent"]) for x in b.get("buckets", []))
        tot = long_pct + short_pct
        return {"time": b.get("time"), "retail_long_pct": round(100 * long_pct / tot, 1) if tot else None}

    # -- trading --------------------------------------------------------------------------------------------------
    def market_order(self, name: str, units: float, stop_price: float, tag: str, comment: str,
                     take_profit: float | None = None) -> dict:
        """Market order with a stop-loss attached on fill. Returns {'trade_id', 'price', 'units'} or raises."""
        inst = self.instrument(name)
        u = inst.round_units(units)
        if u == 0:
            raise OandaError("units round to zero")
        order = {
            "type": "MARKET", "instrument": name, "units": f"{u:.{inst.units_precision}f}",
            "timeInForce": "FOK", "positionFill": "DEFAULT",
            "stopLossOnFill": {"price": inst.fmt_price(stop_price), "timeInForce": "GTC"},
            "clientExtensions": {"tag": tag[:120], "comment": comment[:120]},
            "tradeClientExtensions": {"tag": tag[:120], "comment": comment[:120]},
        }
        if take_profit:
            order["takeProfitOnFill"] = {"price": inst.fmt_price(take_profit), "timeInForce": "GTC"}
        body = self._req("POST", self._acct + "/orders", json={"order": order})
        fill = body.get("orderFillTransaction")
        if not fill or not fill.get("tradeOpened"):
            reason = (body.get("orderCancelTransaction") or {}).get("reason") or str(body)[:300]
            raise OandaError(f"order not filled: {reason}")
        t = fill["tradeOpened"]
        return {"trade_id": t["tradeID"], "price": float(t.get("price", fill.get("price", 0))),
                "units": float(t["units"])}

    def open_trades(self) -> list[dict]:
        return self._req("GET", self._acct + "/openTrades").get("trades", [])

    def trade(self, trade_id: str) -> dict:
        return self._req("GET", self._acct + f"/trades/{trade_id}")["trade"]

    def close_trade(self, trade_id: str, units: str = "ALL") -> dict:
        body = self._req("PUT", self._acct + f"/trades/{trade_id}/close", json={"units": units})
        fill = body.get("orderFillTransaction") or {}
        return {"pl": float(fill.get("pl", 0) or 0), "financing": float(fill.get("financing", 0) or 0),
                "price": float(fill.get("price", 0) or 0)}

    def set_stop(self, trade_id: str, name: str, price: float) -> None:
        inst = self.instrument(name)
        self._req("PUT", self._acct + f"/trades/{trade_id}/orders",
                  json={"stopLoss": {"price": inst.fmt_price(price), "timeInForce": "GTC"}})

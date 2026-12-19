"""Minimal Kraken REST client: public market data plus the few private calls the bot needs.

Docs: https://docs.kraken.com/api/
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import time
import urllib.parse
from dataclasses import dataclass

import requests

API_URL = "https://api.kraken.com"


class KrakenError(RuntimeError):
    pass


@dataclass
class PairInfo:
    pair: str          # what we asked for, e.g. XBTAUD
    key: str           # Kraken's internal key, e.g. XXBTZAUD
    base: str          # base asset code used in Balance, e.g. XXBT
    quote: str         # quote asset code, e.g. ZAUD
    ordermin: float
    price_decimals: int
    lot_decimals: int


@dataclass
class Candle:
    time: int
    open: float
    high: float
    low: float
    close: float
    volume: float


class Kraken:
    def __init__(self, api_key: str = "", api_secret: str = "", session: requests.Session | None = None):
        self.api_key = api_key
        self.api_secret = api_secret
        self.http = session or requests.Session()
        self._nonce = 0

    # ---------- plumbing ----------
    def _result(self, resp: requests.Response) -> dict:
        resp.raise_for_status()
        data = resp.json()
        if data.get("error"):
            raise KrakenError("; ".join(data["error"]))
        return data["result"]

    def _public(self, method: str, **params) -> dict:
        for attempt in range(4):
            try:
                return self._result(self.http.get(f"{API_URL}/0/public/{method}", params=params, timeout=20))
            except (requests.RequestException, KrakenError):
                if attempt == 3:
                    raise
                time.sleep(2 ** attempt)
        raise AssertionError("unreachable")

    def _next_nonce(self) -> str:
        self._nonce = max(self._nonce + 1, int(time.time() * 1000))
        return str(self._nonce)

    @staticmethod
    def sign(urlpath: str, data: dict, secret_b64: str) -> str:
        postdata = urllib.parse.urlencode(data)
        message = urlpath.encode() + hashlib.sha256((str(data["nonce"]) + postdata).encode()).digest()
        mac = hmac.new(base64.b64decode(secret_b64), message, hashlib.sha512)
        return base64.b64encode(mac.digest()).decode()

    def _private(self, method: str, **params) -> dict:
        if not (self.api_key and self.api_secret):
            raise KrakenError("Private call without API keys")
        urlpath = f"/0/private/{method}"
        data = {"nonce": self._next_nonce(), **params}
        headers = {"API-Key": self.api_key, "API-Sign": self.sign(urlpath, data, self.api_secret)}
        return self._result(self.http.post(API_URL + urlpath, data=data, headers=headers, timeout=20))

    # ---------- public ----------
    def pair_info(self, pair: str) -> PairInfo:
        res = self._public("AssetPairs", pair=pair)
        key, info = next(iter(res.items()))
        return PairInfo(
            pair=pair,
            key=key,
            base=info["base"],
            quote=info["quote"],
            ordermin=float(info.get("ordermin", 0)),
            price_decimals=int(info.get("pair_decimals", 2)),
            lot_decimals=int(info.get("lot_decimals", 8)),
        )

    def ohlc(self, pair: str, interval: int = 60) -> list[Candle]:
        res = self._public("OHLC", pair=pair, interval=interval)
        rows = next(v for k, v in res.items() if k != "last")
        return [Candle(int(r[0]), float(r[1]), float(r[2]), float(r[3]), float(r[4]), float(r[6])) for r in rows]

    def ticker(self, pair: str) -> dict:
        res = self._public("Ticker", pair=pair)
        t = next(iter(res.values()))
        return {
            "ask": float(t["a"][0]),
            "bid": float(t["b"][0]),
            "last": float(t["c"][0]),
            "low_24h": float(t["l"][1]),
            "high_24h": float(t["h"][1]),
            "open_24h": float(t["o"]),
            "volume_24h": float(t["v"][1]),
        }

    # ---------- private ----------
    def balance(self) -> dict[str, float]:
        return {k: float(v) for k, v in self._private("Balance").items()}

    def add_order(self, pair: str, side: str, volume: float, ordertype: str = "limit",
                  price: float | None = None, post_only: bool = True, validate: bool = False) -> dict:
        """ordertype: limit, market or stop-loss (price is then the trigger; it sells at market once hit)."""
        params = {"pair": pair, "type": side, "ordertype": ordertype, "volume": f"{volume:.8f}"}
        if price is not None:
            params["price"] = str(price)
        # fciq: always take the fee in AUD, so the coin volume we receive equals the volume executed.
        params["oflags"] = "post,fciq" if (ordertype == "limit" and post_only) else "fciq"
        if validate:
            params["validate"] = "true"
        return self._private("AddOrder", **params)

    def query_orders(self, txids: list[str]) -> dict:
        return self._private("QueryOrders", txid=",".join(txids))

    def cancel_order(self, txid: str) -> dict:
        return self._private("CancelOrder", txid=txid)

    def open_orders(self) -> dict:
        return self._private("OpenOrders").get("open", {})

"""Free data feeds for the research desks. Every function is best-effort: on any failure it returns [] / {} and the
desk simply works with less. Nothing here can place or change a trade.
"""
from __future__ import annotations

import logging
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime

import requests

log = logging.getLogger(__name__)

NEWS_RSS = {
    "FinancialJuice": "https://www.financialjuice.com/feed.ashx?xy=rss",
    "Fed": "https://www.federalreserve.gov/feeds/press_all.xml",
    "ECB": "https://www.ecb.europa.eu/rss/press.html",
    "RBA": "https://www.rba.gov.au/rss/rss-cb-media-releases.xml",
    "BoJ": "https://www.boj.or.jp/en/rss/whatsnew.xml",
}
CALENDAR_URL = "https://nfs.faireconomy.media/ff_calendar_thisweek.json"
GDELT_URL = "https://api.gdeltproject.org/api/v2/doc/doc"
POLYMARKET_URL = "https://gamma-api.polymarket.com/markets"
SUBREDDITS = ["Forex", "Gold", "wallstreetbets", "Bitcoin", "stocks"]

# Words that tie a headline to the markets the floor trades.
KEYWORDS = {
    "XAU_USD": ["gold", "xau", "bullion"], "NAS100_USD": ["nasdaq", "nas100", "tech stocks", "nvidia", "apple", "microsoft"],
    "USD_JPY": ["yen", "jpy", "boj", "bank of japan", "usdjpy", "usd/jpy"], "BTC_USD": ["bitcoin", "btc", "crypto"],
    "EUR_USD": ["euro", "ecb", "eurusd", "eur/usd"], "AUD_USD": ["aussie", "rba", "aud", "australia"],
}
MACRO = ["fed", "fomc", "powell", "cpi", "inflation", "payrolls", "nfp", "tariff", "treasury", "yields", "dollar"]


class Feeds:
    def __init__(self, user_agent: str, timeout: float = 15):
        self.s = requests.Session()
        self.s.headers["User-Agent"] = user_agent
        self.timeout = timeout

    def _get(self, url: str, **kw):
        r = self.s.get(url, timeout=self.timeout, **kw)
        r.raise_for_status()
        return r

    # -- news -----------------------------------------------------------------------------------------------------
    def headlines(self, limit_per_feed: int = 25) -> list[dict]:
        out = []
        for src, url in NEWS_RSS.items():
            try:
                root = ET.fromstring(self._get(url).content)
            except Exception as e:  # noqa: BLE001
                log.info("feed %s failed: %s", src, e)
                continue
            items = root.findall(".//item") or root.findall(".//{http://www.w3.org/2005/Atom}entry")
            for it in items[:limit_per_feed]:
                title = (it.findtext("title") or it.findtext("{http://www.w3.org/2005/Atom}title") or "").strip()
                when = it.findtext("pubDate") or it.findtext("{http://www.w3.org/2005/Atom}updated") or ""
                try:
                    ts = parsedate_to_datetime(when).timestamp() if when and "," in when else \
                        datetime.fromisoformat(when.replace("Z", "+00:00")).timestamp()
                except Exception:  # noqa: BLE001
                    ts = 0.0
                if title:
                    out.append({"source": src, "title": title[:300], "ts": ts})
        out.sort(key=lambda h: h["ts"], reverse=True)
        return out

    def calendar(self) -> list[dict]:
        try:
            data = self._get(CALENDAR_URL).json()
        except Exception as e:  # noqa: BLE001
            log.info("calendar failed: %s", e)
            return []
        out = []
        for ev in data:
            try:
                t = datetime.fromisoformat(ev["date"]).astimezone(timezone.utc)
            except Exception:  # noqa: BLE001
                continue
            out.append({"time": t, "country": ev.get("country"), "title": ev.get("title", ""),
                        "impact": ev.get("impact"), "forecast": ev.get("forecast"), "previous": ev.get("previous")})
        return out

    # -- crowd ----------------------------------------------------------------------------------------------------
    def reddit(self, per_sub: int = 12) -> list[dict]:
        out = []
        for sub in SUBREDDITS:
            for host in ("https://www.reddit.com", "https://old.reddit.com"):
                try:
                    data = self._get(f"{host}/r/{sub}/hot.json", params={"limit": per_sub}).json()
                    for c in data["data"]["children"]:
                        d = c["data"]
                        if not d.get("stickied"):
                            out.append({"sub": sub, "title": d.get("title", "")[:200], "score": d.get("score", 0),
                                        "comments": d.get("num_comments", 0)})
                    break
                except Exception as e:  # noqa: BLE001
                    log.info("reddit %s via %s failed: %s", sub, host, e)
        return out

    # -- geopolitics ----------------------------------------------------------------------------------------------
    def gdelt(self, query: str = "(sanctions OR war OR missile OR tariff OR coup OR election OR blockade)",
              maxrecords: int = 30) -> list[dict]:
        try:
            data = self._get(GDELT_URL, params={"query": f"{query} sourcelang:english", "mode": "artlist",
                                                "format": "json", "maxrecords": maxrecords, "timespan": "24h",
                                                "sort": "hybridrel"}).json()
        except Exception as e:  # noqa: BLE001
            log.info("gdelt failed: %s", e)
            return []
        return [{"title": a.get("title", "")[:200], "domain": a.get("domain"), "country": a.get("sourcecountry")}
                for a in data.get("articles", [])]

    def polymarket(self, limit: int = 25) -> list[dict]:
        try:
            data = self._get(POLYMARKET_URL, params={"active": "true", "closed": "false", "order": "volume24hr",
                                                     "ascending": "false", "limit": limit}).json()
        except Exception as e:  # noqa: BLE001
            log.info("polymarket failed: %s", e)
            return []
        out = []
        for m in data:
            out.append({"question": m.get("question", "")[:200], "prices": m.get("outcomePrices"),
                        "volume24h": m.get("volume24hr")})
        return out


def relevant(headlines: list[dict], instruments: list[str]) -> list[dict]:
    """Headlines that mention a traded market or a macro driver."""
    words = set(MACRO)
    for i in instruments:
        words.update(KEYWORDS.get(i, [i.split("_")[0].lower()]))
    return [h for h in headlines if any(w in h["title"].lower() for w in words)]

"""SQLite storage: portfolio state, orders, trades, debates and equity snapshots."""
from __future__ import annotations

import json
import sqlite3
import time
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS kv (k TEXT PRIMARY KEY, v TEXT);
CREATE TABLE IF NOT EXISTS orders (
    id TEXT PRIMARY KEY, ts REAL, pair TEXT, side TEXT, ordertype TEXT, price REAL, volume REAL,
    status TEXT, reason TEXT, filled_ts REAL, fill_price REAL, fee_aud REAL, mode TEXT, role TEXT);
CREATE TABLE IF NOT EXISTS trades (
    id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL, pair TEXT, side TEXT, price REAL, volume REAL,
    value_aud REAL, fee_aud REAL, order_id TEXT, reason TEXT, mode TEXT);
CREATE TABLE IF NOT EXISTS positions (pair TEXT PRIMARY KEY, volume REAL, avg_price REAL, opened_ts REAL);
CREATE TABLE IF NOT EXISTS debates (
    id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL, pair TEXT, transcript TEXT, decision TEXT, executed TEXT);
CREATE TABLE IF NOT EXISTS equity (ts REAL, equity_aud REAL, cash_aud REAL, prices TEXT);
"""


class Store:
    def __init__(self, path: Path | str):
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(str(path))
        self.db.row_factory = sqlite3.Row
        self.db.executescript(SCHEMA)
        cols = {r["name"] for r in self.db.execute("PRAGMA table_info(orders)")}
        if "role" not in cols:  # databases created before protective orders existed
            self.db.execute("ALTER TABLE orders ADD COLUMN role TEXT")
        self.db.commit()

    # ---- key/value ----
    def get(self, k: str, default=None):
        row = self.db.execute("SELECT v FROM kv WHERE k=?", (k,)).fetchone()
        return json.loads(row["v"]) if row else default

    def set(self, k: str, v) -> None:
        self.db.execute("INSERT OR REPLACE INTO kv (k, v) VALUES (?, ?)", (k, json.dumps(v)))
        self.db.commit()

    # ---- positions ----
    def positions(self) -> dict[str, dict]:
        return {r["pair"]: dict(r) for r in self.db.execute("SELECT * FROM positions WHERE volume > 0")}

    def set_position(self, pair: str, volume: float, avg_price: float, opened_ts: float | None = None) -> None:
        if volume <= 1e-12:
            self.db.execute("DELETE FROM positions WHERE pair=?", (pair,))
        else:
            self.db.execute(
                "INSERT OR REPLACE INTO positions (pair, volume, avg_price, opened_ts) VALUES (?,?,?,?)",
                (pair, volume, avg_price, opened_ts or time.time()),
            )
        self.db.commit()

    # ---- orders ----
    def add_order(self, o: dict) -> None:
        cols = ",".join(o)
        self.db.execute(f"INSERT INTO orders ({cols}) VALUES ({','.join('?' * len(o))})", tuple(o.values()))
        self.db.commit()

    def update_order(self, oid: str, **fields) -> None:
        sets = ",".join(f"{k}=?" for k in fields)
        self.db.execute(f"UPDATE orders SET {sets} WHERE id=?", (*fields.values(), oid))
        self.db.commit()

    def open_orders(self, pair: str | None = None, roles: tuple[str, ...] | None = None) -> list[dict]:
        """Open orders, optionally for one pair and/or with given roles.

        Roles: entry (limit buy), exit (AI or emergency sell), stop (protective stop-loss resting on the
        exchange), tp (take-profit limit sell). Orders from before roles existed have role NULL = entry/exit.
        """
        rows = [dict(r) for r in self.db.execute("SELECT * FROM orders WHERE status='open'")]
        if pair:
            rows = [o for o in rows if o["pair"] == pair]
        if roles:
            rows = [o for o in rows if (o.get("role") or ("entry" if o["side"] == "buy" else "exit")) in roles]
        return rows

    # ---- trades ----
    def add_trade(self, t: dict) -> None:
        cols = ",".join(t)
        self.db.execute(f"INSERT INTO trades ({cols}) VALUES ({','.join('?' * len(t))})", tuple(t.values()))
        self.db.commit()

    def trades_after_id(self, last_id: int) -> list[dict]:
        return [dict(r) for r in self.db.execute("SELECT * FROM trades WHERE id>? ORDER BY id", (last_id,))]

    def max_trade_id(self) -> int:
        return self.db.execute("SELECT COALESCE(MAX(id), 0) AS m FROM trades").fetchone()["m"]

    def trades_since(self, ts: float) -> list[dict]:
        return [dict(r) for r in self.db.execute("SELECT * FROM trades WHERE ts>=? ORDER BY ts", (ts,))]

    # ---- debates ----
    def add_debate(self, pair: str, transcript: list, decision: dict, executed: str) -> None:
        self.db.execute(
            "INSERT INTO debates (ts, pair, transcript, decision, executed) VALUES (?,?,?,?,?)",
            (time.time(), pair, json.dumps(transcript), json.dumps(decision), executed),
        )
        self.db.commit()

    def debates_since(self, ts: float) -> list[dict]:
        return [dict(r) for r in self.db.execute("SELECT * FROM debates WHERE ts>=? ORDER BY ts", (ts,))]

    def last_debate_ts(self, pair: str) -> float:
        row = self.db.execute("SELECT MAX(ts) AS m FROM debates WHERE pair=?", (pair,)).fetchone()
        return row["m"] or 0.0

    # ---- equity ----
    def add_equity(self, equity: float, cash: float, prices: dict) -> None:
        self.db.execute("INSERT INTO equity VALUES (?,?,?,?)", (time.time(), equity, cash, json.dumps(prices)))
        self.db.commit()

    def equity_since(self, ts: float) -> list[dict]:
        return [dict(r) for r in self.db.execute("SELECT * FROM equity WHERE ts>=? ORDER BY ts", (ts,))]

    def peak_equity(self) -> float | None:
        row = self.db.execute("SELECT MAX(equity_aud) AS m FROM equity").fetchone()
        return row["m"]

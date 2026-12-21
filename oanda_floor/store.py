"""SQLite store: trades, equity, desk calls (for scoring), events and small bits of state."""
from __future__ import annotations

import json
import sqlite3
import time
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS trades (
  id INTEGER PRIMARY KEY, book TEXT, instrument TEXT, oanda_id TEXT, side TEXT, units REAL,
  entry REAL, stop REAL, risk_aud REAL, opened_at REAL, closed_at REAL, pl_aud REAL, financing_aud REAL,
  exit_reason TEXT, grade TEXT, bypass INTEGER DEFAULT 0, thesis TEXT, extreme REAL
);
CREATE TABLE IF NOT EXISTS equity (ts REAL, book TEXT, equity REAL);
CREATE TABLE IF NOT EXISTS desk_calls (
  id INTEGER PRIMARY KEY, ts REAL, desk TEXT, instrument TEXT, p_up REAL, note TEXT, price REAL,
  horizon_days INTEGER, resolved INTEGER DEFAULT 0, outcome INTEGER, brier REAL
);
CREATE TABLE IF NOT EXISTS events (ts REAL, kind TEXT, text TEXT);
CREATE TABLE IF NOT EXISTS orders (ts REAL, ok INTEGER, text TEXT);
CREATE TABLE IF NOT EXISTS kv (k TEXT PRIMARY KEY, v TEXT);
"""


class Store:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(str(path))
        self.db.row_factory = sqlite3.Row
        self.db.executescript(SCHEMA)

    # kv
    def get(self, k: str, default=None):
        r = self.db.execute("SELECT v FROM kv WHERE k=?", (k,)).fetchone()
        return json.loads(r["v"]) if r else default

    def set(self, k: str, v) -> None:
        self.db.execute("INSERT OR REPLACE INTO kv VALUES (?,?)", (k, json.dumps(v)))
        self.db.commit()

    def event(self, kind: str, text: str) -> None:
        self.db.execute("INSERT INTO events VALUES (?,?,?)", (time.time(), kind, text))
        self.db.commit()

    def events_since(self, ts: float) -> list[sqlite3.Row]:
        return self.db.execute("SELECT * FROM events WHERE ts>=? ORDER BY ts", (ts,)).fetchall()

    # orders (bug breaker)
    def order_attempt(self, ok: bool, text: str) -> None:
        self.db.execute("INSERT INTO orders VALUES (?,?,?)", (time.time(), int(ok), text))
        self.db.commit()

    def orders_last_hour(self) -> tuple[int, int]:
        rows = self.db.execute("SELECT ok FROM orders WHERE ts>=?", (time.time() - 3600,)).fetchall()
        return len(rows), sum(1 for r in rows if not r["ok"])

    # trades
    def open_trade(self, **kw) -> int:
        kw.setdefault("opened_at", time.time())
        kw["thesis"] = json.dumps(kw.get("thesis") or {})
        cols = ",".join(kw)
        cur = self.db.execute(f"INSERT INTO trades ({cols}) VALUES ({','.join('?' * len(kw))})", tuple(kw.values()))
        self.db.commit()
        return cur.lastrowid

    def update_trade(self, tid: int, **kw) -> None:
        sets = ",".join(f"{k}=?" for k in kw)
        self.db.execute(f"UPDATE trades SET {sets} WHERE id=?", (*kw.values(), tid))
        self.db.commit()

    def open_trades(self, book: str | None = None) -> list[sqlite3.Row]:
        q, a = "SELECT * FROM trades WHERE closed_at IS NULL", ()
        if book:
            q, a = q + " AND book=?", (book,)
        return self.db.execute(q, a).fetchall()

    def closed_trades(self, since: float = 0, book: str | None = None) -> list[sqlite3.Row]:
        q, a = "SELECT * FROM trades WHERE closed_at IS NOT NULL AND closed_at>=?", (since,)
        if book:
            q, a = q + " AND book=?", (since, book)
        return self.db.execute(q + " ORDER BY closed_at", a).fetchall()

    def realized(self, book: str) -> float:
        r = self.db.execute("SELECT COALESCE(SUM(pl_aud),0)+COALESCE(SUM(financing_aud),0) s FROM trades "
                            "WHERE book=? AND closed_at IS NOT NULL", (book,)).fetchone()
        return float(r["s"])

    # equity
    def snap_equity(self, book: str, eq: float) -> None:
        self.db.execute("INSERT INTO equity VALUES (?,?,?)", (time.time(), book, eq))
        self.db.commit()

    def peak_equity(self, book: str, start: float) -> float:
        r = self.db.execute("SELECT MAX(equity) m FROM equity WHERE book=?", (book,)).fetchone()
        return max(start, float(r["m"] or start))

    def equity_at(self, book: str, ts: float, default: float) -> float:
        r = self.db.execute("SELECT equity FROM equity WHERE book=? AND ts<=? ORDER BY ts DESC LIMIT 1",
                            (book, ts)).fetchone()
        return float(r["equity"]) if r else default

    # desk calls
    def add_call(self, desk: str, instrument: str, p_up: float, note: str, price: float, horizon_days: int) -> None:
        self.db.execute("INSERT INTO desk_calls (ts,desk,instrument,p_up,note,price,horizon_days) VALUES (?,?,?,?,?,?,?)",
                        (time.time(), desk, instrument, p_up, note[:500], price, horizon_days))
        self.db.commit()

    def unresolved_calls(self) -> list[sqlite3.Row]:
        return self.db.execute("SELECT * FROM desk_calls WHERE resolved=0").fetchall()

    def resolve_call(self, cid: int, outcome: int, brier: float) -> None:
        self.db.execute("UPDATE desk_calls SET resolved=1, outcome=?, brier=? WHERE id=?", (outcome, brier, cid))
        self.db.commit()

    def desk_scores(self) -> dict[str, dict]:
        rows = self.db.execute("SELECT desk, COUNT(*) n, AVG(brier) b, MIN(ts) first FROM desk_calls "
                               "WHERE resolved=1 GROUP BY desk").fetchall()
        firsts = {r["desk"]: r["f"] for r in self.db.execute("SELECT desk, MIN(ts) f FROM desk_calls GROUP BY desk")}
        out = {d: {"resolved": 0, "brier": None, "first_call": f} for d, f in firsts.items()}
        for r in rows:
            out[r["desk"]].update(resolved=r["n"], brier=round(r["b"], 4))
        return out

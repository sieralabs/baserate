#!/usr/bin/env python3
"""SQLite birth registry for Solana pools (shared by driver, daemon, tools).

Schema:
  pools     - one row per pool address, first-sighting (birth) snapshot
  windows   - one row per 5-minute creation window swept, with coverage stats
  api_calls - per-day CoinGecko call budget accounting, per source
"""

import json
import os
import sqlite3
import time

SCHEMA = """
CREATE TABLE IF NOT EXISTS pools(
  address TEXT PRIMARY KEY,
  name TEXT,
  created_at TEXT NOT NULL,
  dex TEXT,
  base_token TEXT,
  quote_token TEXT,
  fdv_usd REAL, mcap_usd REAL, price_usd REAL, reserve_usd REAL,
  vol_h24_usd REAL, tx_h24 INTEGER, buys_h24 INTEGER, sells_h24 INTEGER,
  first_seen TEXT NOT NULL,
  last_seen TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_pools_created ON pools(created_at);
CREATE INDEX IF NOT EXISTS idx_pools_dex ON pools(dex);
CREATE TABLE IF NOT EXISTS windows(
  window_start INTEGER PRIMARY KEY,
  pages INTEGER, pools INTEGER, new_pools INTEGER, calls INTEGER,
  status TEXT, completed_at TEXT
);
CREATE TABLE IF NOT EXISTS api_calls(
  day TEXT, source TEXT, calls INTEGER,
  PRIMARY KEY(day, source)
);
"""

POOL_INSERT = """INSERT OR IGNORE INTO pools(
  address, name, created_at, dex, base_token, quote_token,
  fdv_usd, mcap_usd, price_usd, reserve_usd,
  vol_h24_usd, tx_h24, buys_h24, sells_h24, first_seen, last_seen)
VALUES(:address,:name,:created_at,:dex,:base_token,:quote_token,
  :fdv_usd,:mcap_usd,:price_usd,:reserve_usd,
  :vol_h24_usd,:tx_h24,:buys_h24,:sells_h24,:seen_at,:seen_at)"""

POOL_LAST_SEEN = "UPDATE pools SET last_seen=:seen_at WHERE address=:address"


def connect(db_path: str) -> sqlite3.Connection:
    os.makedirs(os.path.dirname(db_path), exist_ok=True)
    con = sqlite3.connect(db_path)
    con.executescript(SCHEMA)
    return con


def import_records(con: sqlite3.Connection, records: list[dict]) -> int:
    """Insert records (first sighting wins), update last_seen for repeats."""
    if not records:
        return 0
    with con:
        cur = con.executemany(POOL_INSERT, records)
        new = cur.rowcount if cur.rowcount and cur.rowcount > 0 else 0
        con.executemany(
            POOL_LAST_SEEN,
            [{"address": r["address"], "seen_at": r["seen_at"]} for r in records])
    return new


def import_batch_file(con: sqlite3.Connection, path: str, source: str) -> tuple[int, int]:
    """Import one NDJSON batch file. Returns (records, new_pools)."""
    records = []
    with open(path) as f:
        for line in f:
            line = line.strip()
            if line:
                records.append(json.loads(line))
    new = import_records(con, records)
    window_start = int(os.path.basename(path)[1:].split(".")[0])
    log_window(con, window_start, len(records), new, source)
    log_calls(con, source, 0)
    return len(records), new


def log_window(con: sqlite3.Connection, window_start: int, pools: int,
               new_pools: int, source: str, pages: int | None = None,
               status: str = "ok"):
    with con:
        con.execute(
            """INSERT INTO windows(window_start, pools, new_pools, calls, status, completed_at)
               VALUES(?,?,?,?,?,?)
               ON CONFLICT(window_start) DO UPDATE SET
                 pools=pools+excluded.pools, new_pools=new_pools+excluded.new_pools,
                 completed_at=excluded.completed_at""",
            (window_start, pools, new_pools, pages or 0, status,
             time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())))


def log_calls(con: sqlite3.Connection, source: str, calls: int):
    day = time.strftime("%Y-%m-%d", time.gmtime())
    with con:
        con.execute(
            """INSERT INTO api_calls(day, source, calls) VALUES(?,?,?)
               ON CONFLICT(day, source) DO UPDATE SET calls=calls+excluded.calls""",
            (day, source, calls))


def counts(con: sqlite3.Connection) -> dict:
    n = con.execute("SELECT COUNT(*) FROM pools").fetchone()[0]
    w = con.execute("SELECT COUNT(*) FROM windows WHERE status='ok'").fetchone()[0]
    by_day = con.execute(
        "SELECT substr(created_at,1,10) d, COUNT(*) FROM pools GROUP BY d ORDER BY d").fetchall()
    by_dex = con.execute(
        "SELECT dex, COUNT(*) FROM pools GROUP BY dex ORDER BY 2 DESC LIMIT 15").fetchall()
    return {"pools": n, "windows": w, "by_day": by_day, "by_dex": by_dex}

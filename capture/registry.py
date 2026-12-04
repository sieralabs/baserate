#!/usr/bin/env python3
"""SQLite birth registry for Solana pools (shared by driver, daemon, tools).

Schema:
  pools     - one row per pool address, first-sighting (birth) snapshot.
              Since 4 Dec 2026 the full megafilter attributes row is stored
              in raw_megafilter (all fields, not a subset), and the birth
              snapshot is enriched from pools/multi in raw_multi, with the
              launchpad columns (completed, completed_at, graduation
              percentage, locked liquidity, pool fee, migrated pool) lifted
              out for querying.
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

# Columns added after Day 1. connect() migrates existing databases in place
# (never destructive: additive ALTERs only; back up the DB before migrating).
EXTRA_POOL_COLUMNS = [
    ("raw_megafilter", "TEXT",
     "full megafilter attributes JSON at first sighting"),
    ("raw_multi", "TEXT",
     "full pools/multi attributes JSON captured at birth"),
    ("launchpad_completed", "INTEGER", "launchpad_details.completed"),
    ("launchpad_completed_at", "TEXT", "launchpad_details.completed_at"),
    ("graduation_percentage", "REAL", "launchpad_details.graduation_percentage"),
    ("locked_liquidity_percentage", "REAL", "locked_liquidity_percentage"),
    ("pool_fee_percentage", "REAL", "pool_fee_percentage"),
    ("migrated_pool_address", "TEXT",
     "launchpad_details.migrated_destination_pool_address"),
]

_POOL_COLUMNS = [
    "address", "name", "created_at", "dex", "base_token", "quote_token",
    "fdv_usd", "mcap_usd", "price_usd", "reserve_usd",
    "vol_h24_usd", "tx_h24", "buys_h24", "sells_h24",
    "first_seen", "last_seen",
    "raw_megafilter", "raw_multi", "launchpad_completed",
    "launchpad_completed_at", "graduation_percentage",
    "locked_liquidity_percentage", "pool_fee_percentage",
    "migrated_pool_address",
]

POOL_INSERT = ("INSERT OR IGNORE INTO pools(" + ",".join(_POOL_COLUMNS) +
               ") VALUES(" + ",".join(":" + c for c in _POOL_COLUMNS) + ")")

POOL_LAST_SEEN = "UPDATE pools SET last_seen=:seen_at WHERE address=:address"


def connect(db_path: str) -> sqlite3.Connection:
    d = os.path.dirname(db_path)
    if d:
        os.makedirs(d, exist_ok=True)
    con = sqlite3.connect(db_path)
    con.executescript(SCHEMA)
    # Additive migration for pre-4-Dec databases.
    have = {r[1] for r in con.execute("PRAGMA table_info(pools)")}
    for col, kind, _doc in EXTRA_POOL_COLUMNS:
        if col not in have:
            con.execute(f"ALTER TABLE pools ADD COLUMN {col} {kind}")
    con.commit()
    return con


def _normalize(record: dict) -> dict:
    out = {c: record.get(c) for c in _POOL_COLUMNS}
    out["address"] = record.get("address")
    out["created_at"] = record.get("created_at")
    out["first_seen"] = record.get("seen_at")
    out["last_seen"] = record.get("seen_at")
    return out


def import_records(con: sqlite3.Connection, records: list[dict]) -> list[str]:
    """Insert records (first sighting wins), update last_seen for repeats.

    Returns the list of addresses that were NEW in this batch (used by the
    daemon to enrich birth snapshots from pools/multi).
    """
    if not records:
        return []
    addresses = [r["address"] for r in records]
    existing = set()
    for i in range(0, len(addresses), 500):
        chunk = addresses[i:i + 500]
        q = ",".join("?" * len(chunk))
        existing.update(r[0] for r in con.execute(
            f"SELECT address FROM pools WHERE address IN ({q})", chunk))
    new = [a for a in addresses if a not in existing]
    with con:
        con.executemany(POOL_INSERT, [_normalize(r) for r in records])
        con.executemany(
            POOL_LAST_SEEN,
            [{"address": r["address"], "seen_at": r["seen_at"]}
             for r in records])
    return new


def enrich_launchpad(con: sqlite3.Connection, multi_attributes: dict) -> int:
    """Apply pools/multi attributes to existing pool rows (birth enrichment).

    multi_attributes: {address: attributes-dict} as returned by
    capture/cgapi.pools_multi. Stores the full attributes JSON in raw_multi
    and lifts the launchpad columns out. Never overwrites a non-null
    raw_multi (the birth snapshot is the first sighting).
    """
    rows = []
    for addr, a in multi_attributes.items():
        lp = a.get("launchpad_details") or {}
        def fnum(v):
            try:
                return float(v)
            except (TypeError, ValueError):
                return None
        rows.append({
            "address": addr,
            "raw_multi": json.dumps(a, separators=(",", ":")),
            "launchpad_completed": (1 if lp.get("completed") else 0)
            if lp.get("completed") is not None else None,
            "launchpad_completed_at": lp.get("completed_at"),
            "graduation_percentage": fnum(lp.get("graduation_percentage")),
            "locked_liquidity_percentage": fnum(a.get("locked_liquidity_percentage")),
            "pool_fee_percentage": fnum(a.get("pool_fee_percentage")),
            "migrated_pool_address": lp.get("migrated_destination_pool_address"),
        })
    if not rows:
        return 0
    with con:
        con.executemany("""UPDATE pools SET
            raw_multi=COALESCE(:raw_multi, raw_multi),
            launchpad_completed=COALESCE(:launchpad_completed, launchpad_completed),
            launchpad_completed_at=COALESCE(:launchpad_completed_at, launchpad_completed_at),
            graduation_percentage=COALESCE(:graduation_percentage, graduation_percentage),
            locked_liquidity_percentage=COALESCE(:locked_liquidity_percentage, locked_liquidity_percentage),
            pool_fee_percentage=COALESCE(:pool_fee_percentage, pool_fee_percentage),
            migrated_pool_address=COALESCE(:migrated_pool_address, migrated_pool_address)
            WHERE address=:address""", rows)
    return len(rows)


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
    log_window(con, window_start, len(records), len(new), source)
    log_calls(con, source, 0)
    return len(records), len(new)


def log_window(con: sqlite3.Connection, window_start: int, pools: int,
               new_pools: int, source: str, pages: int | None = None,
               status: str = "ok"):
    with con:
        con.execute(
            """INSERT INTO windows(window_start, pools, new_pools, calls, status, completed_at)
               VALUES(?,?,?,?,?,?)
               ON CONFLICT(window_start) DO UPDATE SET
                 pools=excluded.pools, new_pools=excluded.new_pools,
                 calls=excluded.calls, status=excluded.status,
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

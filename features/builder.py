#!/usr/bin/env python3
"""Build the labelled cohort in the registry DB: candles, features, outcomes.

Two idempotent commands:

  import  read an OHLCV NDJSON file (one line per pool, see
          ohlcv/pull_ohlcv.py) into the registry DB: raw candles plus
          per-pool cohort metadata (launchpad, birth, observation end).
  build   compute the point-in-time feature grid and the birth-anchored
          outcomes for every cohort pool not built yet.

New tables (added to the birth registry, never touching Day-1 tables):
  ohlcv_candles  raw hourly candles, one row per pool-hour
  pool_cohort    one row per labelled pool: launchpad, birth, observation
                 end (pull completion), survivorship stratum flag
  pool_features  feature vector at a fixed grid of ages (hours): 1..24,
                 then 30,36,42,48,60,72,84,96,108,120,132,144,156,168
  pool_outcomes  birth-anchored outcomes (dead@24h/48h/7d, 2x@24h,
                 2x/5x@7d) with an observable flag; unobservable horizons
                 are stored as observable=0 and value=NULL - never guessed.

The engine (engine/lookalike.py) recomputes features at arbitrary query
ages from ohlcv_candles; the stored grid is what tests verify against.
"""

import argparse
import calendar
import json
import os
import sqlite3
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import features

SCHEMA = """
CREATE TABLE IF NOT EXISTS ohlcv_candles(
  pool_address TEXT NOT NULL,
  ts INTEGER NOT NULL,
  open REAL, high REAL, low REAL, close REAL, volume REAL,
  PRIMARY KEY(pool_address, ts));
CREATE TABLE IF NOT EXISTS pool_cohort(
  address TEXT PRIMARY KEY,
  dex TEXT, created_at TEXT NOT NULL,
  unbiased INTEGER NOT NULL DEFAULT 0,
  ohlcv_file TEXT, obs_end TEXT NOT NULL,
  candle_count INTEGER, imported_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS pool_features(
  address TEXT NOT NULL,
  age_hours REAL NOT NULL,
  cum_volume_usd REAL, vol_last_1h REAL, vol_last_6h REAL,
  price_multiple REAL, drawdown REAL, traded_hours INTEGER,
  PRIMARY KEY(address, age_hours));
CREATE TABLE IF NOT EXISTS pool_outcomes(
  address TEXT NOT NULL,
  outcome TEXT NOT NULL,
  value INTEGER, observable INTEGER NOT NULL,
  PRIMARY KEY(address, outcome));
"""

GRID_HOURS = list(range(1, 25)) + [30, 36, 42, 48, 60, 72, 84, 96,
                                   108, 120, 132, 144, 156, 168]
OUTCOMES = [
    # (name, kind, age_hours)
    ("dead_24h", "dead", 24),
    ("dead_48h", "dead", 48),
    ("dead_7d", "dead", 168),
    ("reached_2x_24h", "mult", 24, 2.0),
    ("reached_2x_7d", "mult", 168, 2.0),
    ("reached_5x_7d", "mult", 168, 5.0),
]


def to_ts(iso):
    return calendar.timegm(time.strptime(iso, "%Y-%m-%dT%H:%M:%SZ"))


def ensure_schema(con):
    con.executescript(SCHEMA)


def _candle_step(rows):
    """Smallest positive start-time gap, or None when it cannot be inferred."""
    best = None
    for prev, cur in zip(rows, rows[1:]):
        gap = cur[0] - prev[0]
        if gap > 0 and (best is None or gap < best):
            best = gap
    return best


def _covers_full_history(rows, birth_ts, raw_count):
    """Whether a bounded API window still reaches the pool birth."""
    if raw_count < 1000:
        return True
    return bool(rows) and rows[0][0] <= birth_ts


def import_ndjson(con, ndjson_path: str, obs_end: str,
                  unbiased_from: str = "2026-11-27T18:00:00Z") -> tuple[int, int]:
    """Import one OHLCV NDJSON file (see ohlcv/pull_ohlcv.py).

    obs_end is the instant THIS pull completed: candles in this file cannot
    be trusted beyond it, and censoring downstream is honest only if this
    value is per-pull, never per-day. Returns (pools, unbiased_pools).
    """
    recs = []
    bad = 0
    with open(ndjson_path) as f:
        for line in f:
            if not line.strip():
                continue
            try:
                rec = json.loads(line)
                if not rec.get("address") or not rec.get("created_at"):
                    raise ValueError("missing address/created_at")
                recs.append(rec)
            except Exception as e:
                bad += 1
                print(f"skipping malformed NDJSON line: {str(e)[:80]}")
    if bad:
        print(f"{bad} malformed records skipped in {ndjson_path}")
    ensure_schema(con)
    con.execute("BEGIN IMMEDIATE")
    try:
        ub_cutoff = to_ts(unbiased_from)
        now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        replace_candles, ignore_candles, meta = [], [], []
        stale_addresses, reset_addresses, mixed_resolution_skips = [], [], 0
        for rec in recs:
            addr = rec["address"]
            created = rec["created_at"]
            unbiased = 1 if to_ts(created) >= ub_cutoff else 0
            cl = features.parse_candles(rec["candles"])
            prior = con.execute(
                "SELECT created_at, obs_end, candle_count FROM pool_cohort WHERE address=?",
                (addr,)).fetchone()
            prior_candles = con.execute(
                "SELECT ts, open, high, low, close, volume FROM ohlcv_candles "
                "WHERE pool_address=? ORDER BY ts", (addr,)).fetchall()
            incoming_rows = [tuple(c) for c in cl]
            if prior is not None and prior[0] != created:
                raise ValueError(f"conflicting birth timestamp for pool {addr}")
            use_incoming = prior is None or obs_end >= prior[1]
            prior_step = _candle_step(prior_candles)
            incoming_step = _candle_step(incoming_rows)
            if (prior_step is not None and incoming_step is not None and
                    prior_step != incoming_step):
                birth_ts = to_ts(created)
                if use_incoming and _covers_full_history(
                        incoming_rows, birth_ts, len(rec.get("candles") or [])):
                    reset_addresses.append((addr,))
                    prior_candles = []
                else:
                    mixed_resolution_skips += 1
                    print(f"skipping {addr}: mixed candle intervals would corrupt labels")
                    continue
            merged = {row[0]: row[1:] for row in prior_candles}
            for row in incoming_rows:
                if use_incoming or row[0] not in merged:
                    merged[row[0]] = row[1:]
            merged_rows = [(ts,) + merged[ts] for ts in sorted(merged)]
            if (prior is None or prior[2] != len(merged_rows) or
                    (use_incoming and obs_end != prior[1]) or
                    merged_rows != prior_candles):
                stale_addresses.append((addr,))
            target = replace_candles if use_incoming else ignore_candles
            for c in incoming_rows:
                target.append((addr,) + c)
            meta.append((addr, rec.get("dex") or "unknown", created, unbiased,
                         os.path.basename(ndjson_path), obs_end,
                         len(merged_rows), now))
        with con:
            con.executemany("DELETE FROM pool_features WHERE address=?", stale_addresses)
            con.executemany("DELETE FROM pool_outcomes WHERE address=?", stale_addresses)
            con.executemany("""INSERT INTO pool_cohort(address, dex, created_at,
                unbiased, ohlcv_file, obs_end, candle_count, imported_at)
                VALUES(?,?,?,?,?,?,?,?)
                ON CONFLICT(address) DO UPDATE SET dex=excluded.dex,
                  created_at=excluded.created_at, unbiased=excluded.unbiased,
                  ohlcv_file=CASE WHEN excluded.obs_end >= pool_cohort.obs_end
                        THEN excluded.ohlcv_file ELSE pool_cohort.ohlcv_file END,
                  obs_end=CASE WHEN excluded.obs_end > pool_cohort.obs_end
                        THEN excluded.obs_end ELSE pool_cohort.obs_end END,
                  candle_count=excluded.candle_count,
                  imported_at=excluded.imported_at""",
                meta)
            con.executemany("DELETE FROM ohlcv_candles WHERE pool_address=?",
                            reset_addresses)
            con.executemany("""INSERT OR REPLACE INTO ohlcv_candles
                (pool_address, ts, open, high, low, close, volume)
                VALUES(?,?,?,?,?,?,?)""", replace_candles)
            con.executemany("""INSERT OR IGNORE INTO ohlcv_candles
                (pool_address, ts, open, high, low, close, volume)
                VALUES(?,?,?,?,?,?,?)""", ignore_candles)
    except Exception:
        con.rollback()
        raise
    n_unb = sum(1 for m in meta if m[3])
    if mixed_resolution_skips:
        print(f"skipped {mixed_resolution_skips} pools with mixed candle intervals")
    print(f"imported {len(meta)} pools ({n_unb} unbiased), "
          f"{len(replace_candles) + len(ignore_candles)} candles from {ndjson_path}")
    return len(meta), n_unb


def build_missing(con, rebuild_file: str | None = None,
                  rebuild_pool: str | None = None) -> None:
    """Compute the feature grid + outcomes for pools not built yet.

    With rebuild_file, every pool whose current ohlcv_file matches is
    rebuilt even if it already has features (used after a D+9 re-read:
    the re-read extends observation, so previously-censored outcomes
    become observable and must be recomputed).
    """
    ensure_schema(con)
    if rebuild_file:
        pools = con.execute("""
            SELECT c.address, c.created_at, c.obs_end, c.candle_count
            FROM pool_cohort c
            WHERE c.candle_count > 0 AND (
                  c.ohlcv_file = ? OR
                  NOT EXISTS (SELECT 1 FROM pool_features f WHERE f.address = c.address) OR
                  NOT EXISTS (SELECT 1 FROM pool_outcomes o WHERE o.address = c.address))
            ORDER BY c.created_at""", (rebuild_file,)).fetchall()
    elif rebuild_pool:
        pools = con.execute("""
            SELECT c.address, c.created_at, c.obs_end, c.candle_count
            FROM pool_cohort c
            WHERE c.address = ? AND c.candle_count > 0""", (rebuild_pool,)).fetchall()
    else:
        pools = con.execute("""
            SELECT c.address, c.created_at, c.obs_end, c.candle_count
            FROM pool_cohort c
            LEFT JOIN pool_features f ON f.address = c.address
            WHERE f.address IS NULL AND c.candle_count > 0
            ORDER BY c.created_at""").fetchall()
    _build_pools(con, pools)


def _build_pools(con, pools):
    print(f"building features + outcomes for {len(pools)} pools "
          f"(grid: {len(GRID_HOURS)} ages)", flush=True)
    t0 = time.time()
    feat_rows, out_rows = [], []
    for i, (addr, created, obs_end, _) in enumerate(pools):
        birth = to_ts(created)
        obs_age = to_ts(obs_end) - birth
        candles = con.execute(
            "SELECT ts, open, high, low, close, volume FROM ohlcv_candles "
            "WHERE pool_address=? ORDER BY ts", (addr,)).fetchall()
        for h in GRID_HOURS:
            age_s = h * features.HOUR
            if age_s > obs_age:
                break
            fv = features.features_at(candles, birth, age_s)
            if fv is None:
                continue
            feat_rows.append((addr, h, fv["cum_volume_usd"], fv["vol_last_1h"],
                              fv["vol_last_6h"], fv["price_multiple"],
                              fv["drawdown"], fv["traded_hours"]))
        for oc in OUTCOMES:
            name, kind, age_h = oc[0], oc[1], oc[2]
            age_s = age_h * features.HOUR
            if age_s > obs_age:
                out_rows.append((addr, name, None, 0))
                continue
            if kind == "dead":
                v = features.dead_at(candles, birth, age_s)
                out_rows.append((addr, name, 1 if v else 0, 1))
            else:
                mult = oc[3]
                v = features.reached_multiple(candles, birth, 0, mult, age_s)
                if v is None:
                    out_rows.append((addr, name, None, 0))
                else:
                    out_rows.append((addr, name, 1 if v else 0, 1))
        if (i + 1) % 500 == 0:
            with con:
                con.executemany("INSERT OR REPLACE INTO pool_features "
                    "(address, age_hours, cum_volume_usd, vol_last_1h, "
                    "vol_last_6h, price_multiple, drawdown, traded_hours) "
                    "VALUES(?,?,?,?,?,?,?,?)", feat_rows)
                con.executemany("INSERT OR REPLACE INTO pool_outcomes "
                    "(address, outcome, value, observable) VALUES(?,?,?,?)",
                    out_rows)
            feat_rows, out_rows = [], []
            print(f"  {i+1}/{len(pools)} elapsed={int(time.time()-t0)}s",
                  flush=True)
    if feat_rows or out_rows:
        with con:
            con.executemany("INSERT OR REPLACE INTO pool_features "
                "(address, age_hours, cum_volume_usd, vol_last_1h, "
                "vol_last_6h, price_multiple, drawdown, traded_hours) "
                "VALUES(?,?,?,?,?,?,?,?)", feat_rows)
            con.executemany("INSERT OR REPLACE INTO pool_outcomes "
                "(address, outcome, value, observable) VALUES(?,?,?,?)",
                out_rows)
    n_f = con.execute("SELECT COUNT(*) FROM pool_features").fetchone()[0]
    n_o = con.execute("SELECT COUNT(*) FROM pool_outcomes").fetchone()[0]
    n_obs = con.execute(
        "SELECT COUNT(*) FROM pool_outcomes WHERE observable=1").fetchone()[0]
    print(f"BUILD-DONE pools={len(pools)} feature_rows={n_f} "
          f"outcome_rows={n_o} observable_outcomes={n_obs} "
          f"elapsed={int(time.time()-t0)}s")


def cmd_import(args):
    con = sqlite3.connect(args.registry)
    import_ndjson(con, args.ndjson, args.obs_end, args.unbiased_from)


def cmd_build(args):
    con = sqlite3.connect(args.registry)
    if args.rebuild_file:
        build_missing(con, rebuild_file=args.rebuild_file)
    elif args.rebuild_pool:
        build_missing(con, rebuild_pool=args.rebuild_pool)
    else:
        build_missing(con)


def main():
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("import")
    p.add_argument("--ndjson", required=True)
    p.add_argument("--registry", default="/root/long-tail/data/registry.db")
    p.add_argument("--obs-end", required=True,
                   help="ISO instant the OHLCV pull completed; candles "
                        "cannot be trusted beyond it")
    p.add_argument("--unbiased-from", default="2026-11-27T18:00:00Z",
                   help="births at/after this instant were still younger "
                        "than 7 days at capture time (survivorship-free)")
    p.set_defaults(func=cmd_import)

    p = sub.add_parser("build")
    p.add_argument("--registry", default="/root/long-tail/data/registry.db")
    p.add_argument("--rebuild-file",
                   help="rebuild every pool whose ohlcv_file is this file "
                        "(after a re-read that extended observation)")
    p.add_argument("--rebuild-pool",
                   help="rebuild a single pool by address")
    p.set_defaults(func=cmd_build)

    args = ap.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()

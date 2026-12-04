#!/usr/bin/env python3
"""Bulk labelled-cohort puller: 4 workers, one shared rate limiter.

Pulls 15-minute OHLCV (one call per pool) for registry pools of a birth
day or range, skipping pools that were already read with full coverage,
writes one NDJSON file per run, imports it (per-run obs_end: censoring
stays honest), and builds the feature grid + outcomes.

Two forms:

  D+9 daily timer (from 5 Dec): each birth day is pulled exactly once at
  age >= 8 days, so every call returns a fully labelled pool (24h and 7d
  windows fully inside the 1000 x 15-minute candle span). Every launchpad
  except pump.fun is pulled in full; pump.fun is sampled (default 5000).
  Pools whose stored observation already covers >= 8 days are skipped, so
  the timer never re-pays for a pool it has already fully read - and the
  pools that were pulled early (partial observation) get their 7-day
  re-read here, at one credit each.

  Deficit pull (--since/--until --dexes --cap-per-dex): tops up launch-
  pads with thin labelled coverage, oldest births first (their outcome
  windows have fully elapsed), skipping any pool that already has a
  cohort row.

Budget: default 450 calls/min (the capture daemon keeps ~50/min of the
500/min Analyst plan; bulk jobs never exceed 450). All calls are logged
to the registry's api_calls table. Measured throughput with 4 workers:
~400 calls/min against the shared limiter.
"""

import argparse
import calendar
import json
import os
import random
import sqlite3
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor

BASE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(BASE)
sys.path.insert(0, os.path.join(ROOT, "capture"))
sys.path.insert(0, os.path.join(ROOT, "features"))
sys.path.insert(0, BASE)
import registry
import builder
from pull_ohlcv import KeyRing, fetch_ohlcv

PUMP_FUN = "pump-fun"
MIN_OBS_DAYS_FULL = 8


def select_pools(con, args, since: str, until: str) -> list:
    """Registry pools in range, minus already-fully-read ones."""
    rows = con.execute(
        "SELECT p.address, p.dex, p.created_at, c.obs_end, p.created_at "
        "FROM pools p LEFT JOIN pool_cohort c ON c.address = p.address "
        "WHERE p.created_at >= ? AND p.created_at < ? "
        "ORDER BY p.created_at, p.address",
        (since, until)).fetchall()
    dexes = None
    if args.dexes:
        dexes = set(args.dexes.split(","))
    selected = []
    by_dex = {}
    for addr, dex, created, obs_end, created2 in rows:
        if dexes is not None and dex not in dexes:
            continue
        if obs_end:
            obs_days = (calendar.timegm(time.strptime(
                            obs_end, "%Y-%m-%dT%H:%M:%SZ")) - calendar.timegm(
                time.strptime(created, "%Y-%m-%dT%H:%M:%SZ"))) / 86400.0
            fully_read = obs_days >= MIN_OBS_DAYS_FULL
            if args.skip_existing or fully_read:
                continue
        by_dex.setdefault(dex, []).append((addr, dex, created))

    # pump.fun: stratified-by-hour random sample (matches pull_ohlcv)
    if PUMP_FUN in by_dex and args.pumpfun_sample and \
            len(by_dex[PUMP_FUN]) > args.pumpfun_sample:
        rng = random.Random(args.seed)
        by_hour = {}
        for r in by_dex[PUMP_FUN]:
            by_hour.setdefault(r[2][11:13], []).append(r)
        per_hour = max(1, round(args.pumpfun_sample / len(by_hour)))
        sample = []
        for h, lst in sorted(by_hour.items()):
            rng.shuffle(lst)
            sample.extend(lst[:per_hour])
        rng.shuffle(sample)
        by_dex[PUMP_FUN] = sample[:args.pumpfun_sample]

    # per-dex caps (deficit pulls): oldest first
    caps = {}
    if args.cap_per_dex:
        for part in args.cap_per_dex.split(","):
            name, n = part.split(":")
            caps[name] = int(n)
    for dex, lst in by_dex.items():
        if dex in caps:
            lst = lst[:caps[dex]]
        selected.extend(lst)
    selected.sort(key=lambda r: r[2])
    return selected


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--day", help="UTC birth day YYYY-MM-DD (D+9 form)")
    ap.add_argument("--since", help="explicit birth instant lower bound")
    ap.add_argument("--until", help="explicit birth instant upper bound")
    ap.add_argument("--dexes", help="comma-separated launchpad filter")
    ap.add_argument("--cap-per-dex",
                    help="dex:count,dex:count caps (deficit pull)")
    ap.add_argument("--pumpfun-sample", type=int, default=5000,
                    help="pump.fun sample size when a day is pulled (0 = all)")
    ap.add_argument("--skip-existing", action="store_true",
                    help="skip any pool that already has a cohort row")
    ap.add_argument("--registry", default="/root/long-tail/data/registry.db")
    ap.add_argument("--key-file", default="/root/long-tail/coingecko-api-key")
    ap.add_argument("--out", default="/root/long-tail/data/ohlcv")
    ap.add_argument("--rate-per-min", type=int, default=450)
    ap.add_argument("--workers", type=int, default=4)
    ap.add_argument("--seed", type=int, default=42)
    ap.add_argument("--no-import", action="store_true",
                    help="stop after writing the NDJSON file")
    args = ap.parse_args()

    if args.day:
        since = args.day + "T00:00:00Z"
        # UTC day boundary: timegm, never mktime (host-local)
        until = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(
            calendar.timegm(time.strptime(args.day, "%Y-%m-%d")) + 86400))
        if not args.dexes and not args.cap_per_dex:
            args.pumpfun_sample = args.pumpfun_sample  # default 5000
    else:
        if not (args.since and args.until):
            ap.error("need --day or --since/--until")
        since, until = args.since, args.until

    with open(args.key_file) as f:
        key = f.read().strip()
    con = sqlite3.connect(args.registry, timeout=120)
    pools = select_pools(con, args, since, until)
    print(f"pulling {len(pools)} pools born [{since}, {until}) "
          f"at {args.rate_per_min}/min with {args.workers} workers",
          flush=True)
    if not pools:
        print("nothing to pull")
        return 0

    os.makedirs(args.out, exist_ok=True)
    tag = time.strftime("%Y%m%dT%H%M%S", time.gmtime())
    day_tag = args.day or "range"
    path = os.path.join(args.out, f"day-{day_tag}-r{tag}.ndjson")
    ring = KeyRing(args.rate_per_min)
    lock = threading.Lock()
    done = []
    failures = []
    calls = [0]
    t0 = time.time()

    def work(item):
        addr, dex, created = item
        candles, code = fetch_ohlcv(addr, key, ring)
        with lock:
            calls[0] += 1
            if candles is None:
                failures.append((addr, code))
                return
            if candles:
                done.append({"address": addr, "dex": dex,
                             "created_at": created, "candles": candles})
            else:
                # A pool the API knows but with zero candles never traded:
                # record it (candle_count=0) so the D+9 timer stops paying
                # for it and the odds can count it as dead from birth.
                done.append({"address": addr, "dex": dex,
                             "created_at": created, "candles": []})
        if calls[0] % 400 == 0:
            print(f"  {calls[0]}/{len(pools)} pools={len(done)} "
                  f"failed={len(failures)} elapsed={int(time.time()-t0)}s",
                  flush=True)

    with ThreadPoolExecutor(max_workers=args.workers) as ex:
        list(ex.map(work, pools))

    with open(path, "w") as f:
        for rec in done:
            f.write(json.dumps(rec, separators=(",", ":")) + "\n")
    registry.log_calls(con, "bulk-ohlcv", calls[0])
    con.close()
    rate = calls[0] / max(1.0, (time.time() - t0) / 60.0)
    print(f"PULL-DONE pools={len(done)} failed={len(failures)} "
          f"calls={calls[0]} elapsed={int(time.time()-t0)}s "
          f"rate={rate:.0f}/min file={path}", flush=True)
    if failures:
        with open(path + ".failures.json", "w") as f:
            json.dump(failures, f)

    if args.no_import:
        return 0

    obs_end = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    icon = sqlite3.connect(args.registry, timeout=120)
    builder.import_ndjson(icon, path, obs_end)
    builder.build_missing(icon, rebuild_file=os.path.basename(path))
    icon.close()
    print("IMPORT+BUILD-DONE")
    return 0


if __name__ == "__main__":
    sys.exit(main())

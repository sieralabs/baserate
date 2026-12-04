#!/usr/bin/env python3
"""OHLCV pull for registry pools (labelled cohort).

Samples pools born on a given UTC day from the birth registry, pulls their
full OHLCV history from the CoinGecko Pro API (one call per pool), and
writes one NDJSON file with one line per pool:

  {"address": ..., "dex": ..., "created_at": ..., "candles": [[ts,o,h,l,c,v], ...]}

Since 4 Dec 2026 candles are pulled from the 15-minute endpoint with
include_empty_intervals=true: 1000 buckets x 15 minutes = 10.4 days of
coverage at 4x the resolution of the hourly endpoint, for the same
1 credit per call. Empty intervals inside the trading span are returned
explicitly (a zero-volume bucket is data, not absence), so "no trade
volume in the 24h before the check" is graded on recorded buckets rather
than inferred from missing rows. Buckets are uniform, so downstream code
(features/features.py) infers the bucket length from the candle list.

Definitions used downstream (documented in the v0 odds script):
  - candles are UTC buckets in USD; a bucket exists for every interval
    inside the pool's trading span (zero volume included), but not before
    the first or after the last trade the API recorded
  - a pool is "dead at the age-A check" when it had no trade volume in
    the 24 hours ending at age A, or its close at age A is at or below
    10% of the maximum close up to age A
"""

import argparse
import json
import os
import random
import sqlite3
import sys
import time
import urllib.parse
import urllib.request

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "capture"))
import registry

API = ("https://pro-api.coingecko.com/api/v3/onchain/networks/solana"
       "/pools/%s/ohlcv/minute")
API_PARAMS = {"aggregate": 15, "limit": 1000, "currency": "usd",
              "include_empty_intervals": "true"}


class KeyRing:
    def __init__(self, rate_per_min: int):
        self.interval = 60.0 / rate_per_min
        self.lock = __import__("threading").Lock()
        self.next_ok = 0.0

    def wait(self):
        with self.lock:
            import time as _t
            now = _t.monotonic()
            if now < self.next_ok:
                delay = self.next_ok - now
                self.next_ok += self.interval
            else:
                delay = 0.0
                self.next_ok = now + self.interval
        if delay > 0:
            time.sleep(delay)


def fetch_ohlcv(address: str, key: str, ring: KeyRing, retries: int = 4):
    url = API % address + "?" + urllib.parse.urlencode(API_PARAMS)
    for attempt in range(retries):
        ring.wait()
        req = urllib.request.Request(url, headers={"X-Cg-Pro-Api-Key": key,
                                                   "User-Agent": "baserate-ohlcv/1.0"})
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                d = json.loads(resp.read().decode())
                return d["data"]["attributes"]["ohlcv_list"], 200
        except urllib.error.HTTPError as e:
            if e.code in (429, 500, 502, 503, 504) and attempt < retries - 1:
                time.sleep(min(2 ** attempt * 5, 60))
                continue
            return None, e.code
        except Exception:
            if attempt < retries - 1:
                time.sleep(5)
                continue
            return None, 0
    return None, 0


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--day", required=True, help="UTC birth day, YYYY-MM-DD")
    ap.add_argument("--sample", type=int, default=5000)
    ap.add_argument("--registry", default="/root/long-tail/data/registry.db")
    ap.add_argument("--key-file", default="/root/long-tail/coingecko-api-key")
    ap.add_argument("--out", default="/root/long-tail/data/ohlcv")
    ap.add_argument("--rate-per-min", type=int, default=450)
    ap.add_argument("--seed", type=int, default=42)
    args = ap.parse_args()

    with open(args.key_file) as f:
        key = f.read().strip()
    con = sqlite3.connect(args.registry)

    # Stratified sample by birth hour so the day is covered evenly.
    rows = con.execute(
        "SELECT address, dex, created_at FROM pools WHERE created_at LIKE ? ORDER BY created_at",
        (args.day + "%",)).fetchall()
    if not rows:
        print(f"no pools born {args.day} in registry", file=sys.stderr)
        sys.exit(2)
    by_hour = {}
    for r in rows:
        by_hour.setdefault(r[2][11:13], []).append(r)
    random.seed(args.seed)
    sample = []
    if len(rows) <= args.sample:
        sample = rows
    else:
        per_hour = max(1, round(args.sample / len(by_hour)))
        for h, lst in sorted(by_hour.items()):
            random.shuffle(lst)
            sample.extend(lst[:per_hour])
        random.shuffle(sample)
        sample = sample[:args.sample]
    print(f"{len(rows)} pools born {args.day}, sampling {len(sample)}", flush=True)

    os.makedirs(args.out, exist_ok=True)
    path = os.path.join(args.out, f"day-{args.day}.ndjson")
    done_path = path + ".done"
    done = set()
    if os.path.exists(done_path):
        with open(done_path) as f:
            done = set(json.load(f))

    ring = KeyRing(args.rate_per_min)
    out_records = []
    failures = []
    t0 = time.time()
    for i, (address, dex, created_at) in enumerate(sample):
        if address in done:
            continue
        candles, code = fetch_ohlcv(address, key, ring)
        registry.log_calls(con, "ohlcv", 1)
        if candles is None:
            failures.append((address, code))
            continue
        out_records.append({"address": address, "dex": dex,
                            "created_at": created_at, "candles": candles})
        done.add(address)
        if len(out_records) % 200 == 0:
            # checkpoint
            with open(path + ".part", "a") as f:
                for rec in out_records:
                    f.write(json.dumps(rec, separators=(",", ":")) + "\n")
            out_records = []
            with open(done_path, "w") as f:
                json.dump(sorted(done), f)
            print(f"progress: {len(done)}/{len(sample)} failed={len(failures)} "
                  f"elapsed={int(time.time()-t0)}s", flush=True)
    if out_records:
        with open(path + ".part", "a") as f:
            for rec in out_records:
                f.write(json.dumps(rec, separators=(",", ":")) + "\n")
        out_records = []

    # Merge part file into the final file (idempotent on re-run).
    merged = {}
    if os.path.exists(path):
        with open(path) as f:
            for line in f:
                rec = json.loads(line)
                merged[rec["address"]] = rec
    if os.path.exists(path + ".part"):
        with open(path + ".part") as f:
            for line in f:
                rec = json.loads(line)
                merged[rec["address"]] = rec
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        for rec in merged.values():
            f.write(json.dumps(rec, separators=(",", ":")) + "\n")
    os.rename(tmp, path)
    if os.path.exists(path + ".part"):
        os.remove(path + ".part")
    with open(done_path, "w") as f:
        json.dump(sorted(done), f)

    print(f"OHLCV-DONE day={args.day} pools={len(merged)} failed={len(failures)} "
          f"elapsed={int(time.time()-t0)}s")
    if failures:
        with open(os.path.join(args.out, f"day-{args.day}-failures.json"), "w") as f:
            json.dump(failures, f)


if __name__ == "__main__":
    main()

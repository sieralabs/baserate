#!/usr/bin/env python3
"""v0 odds: launchpad-by-age survival base rates from the labelled cohort.

Input: the OHLCV NDJSON for a birth day (see ohlcv/pull_ohlcv.py) plus the
birth registry. Output: a JSON file with base rates per launchpad (DEX), and
age-band transitions used by the forward logger, each with N and a Wilson
95% confidence interval. Numbers are only computed from windows that have
fully elapsed for the cohort; censored observations are excluded and counted.

Definitions (matching the product spec):
  - candles: hourly USD OHLCV; a candle exists only for hours with trades
  - dead at the age-A check: no trade volume in the 24 hours ending at age A,
    or close at age A <= 10% of the maximum close up to age A
  - 2x by age A: maximum high up to age A >= 2x the first candle's open
  - alive at age A: any candle with volume > 0 in [birth, birth + A)
Transitions published by age band (all conditional on alive at band start):
  1h band  : dead at the 24h check
  6h band  : dead at the 24h check
  24h band : dead at the 48h check
  48h band : dead at the 96h check
Older transitions are omitted while the cohort has not fully aged past them.
"""

import argparse
import json
import math
import os
from collections import defaultdict


def wilson(p, n, z=1.96):
    if n == 0:
        return (0.0, 1.0)
    phat = p / n
    denom = 1 + z * z / n
    centre = (phat + z * z / (2 * n)) / denom
    half = z * math.sqrt(phat * (1 - phat) / n + z * z / (4 * n * n)) / denom
    return (max(0.0, centre - half), min(1.0, centre + half))


def parse_candles(raw):
    """Return list of (ts, open, high, low, close, volume), ascending by ts."""
    out = []
    for c in raw:
        try:
            out.append((int(c[0]), float(c[1]), float(c[2]), float(c[3]),
                        float(c[4]), float(c[5])))
        except (TypeError, ValueError, IndexError):
            continue
    out.sort(key=lambda x: x[0])
    return out


def birth_ts(rec, created_at_to_ts):
    return created_at_to_ts(rec["created_at"])


def dead_at(candles, birth, age_s):
    """Dead at the age-A check, and whether the check is observable."""
    lo, hi = birth + age_s - 86400, birth + age_s
    window = [c for c in candles if lo <= c[0] < hi]
    if not window:
        return True, True  # no trade in the 24h before the check
    closes = [c[4] for c in candles if c[0] < hi]
    peak = max(closes)
    last = window[-1][4]
    return (True if last <= 0.1 * peak else False), True


def alive_at(candles, birth, age_s):
    return any(c[0] < birth + age_s and c[5] > 0 for c in candles)


def reached_multiple(candles, multiple, until_age_s, birth):
    """2x by age A. Caller must ensure the pool has aged past until_age_s."""
    if not candles:
        return None
    first_open = candles[0][1]
    if first_open <= 0:
        return None
    hi = birth + until_age_s
    if any(c[0] < hi and c[2] >= multiple * first_open for c in candles):
        return True
    # the pool has aged past hi, so an early end of the candle series means
    # it stopped trading without reaching the multiple
    return False


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--ohlcv", required=True, help="NDJSON file from pull_ohlcv.py")
    ap.add_argument("--out", default="/root/long-tail/data/odds/v0-odds.json")
    ap.add_argument("--cohort-label", default="pools born 27 Nov 2026 (UTC)")
    ap.add_argument("--model-version", default="v0")
    ap.add_argument("--unbiased-from", default="2026-11-27T18:00:00Z",
                    help="births at or after this instant were still younger "
                         "than 7 days at capture time, so the stratum is "
                         "survivorship-free; earlier births are survivors "
                         "of the day-7 megafilter drop")
    args = ap.parse_args()

    import calendar
    import time as _time

    def to_ts(iso):
        return calendar.timegm(_time.strptime(iso, "%Y-%m-%dT%H:%M:%SZ"))

    now = _time.time()
    recs = []
    with open(args.ohlcv) as f:
        for line in f:
            if line.strip():
                recs.append(json.loads(line))
    print(f"loaded {len(recs)} pools from {args.ohlcv}")

    # bands: (name, alive_age_s, check_age_s)
    bands = [("1h", 3600, 86400), ("6h", 6 * 3600, 86400),
             ("24h", 86400, 2 * 86400), ("48h", 2 * 86400, 4 * 86400)]
    per_dex_band = defaultdict(lambda: [0, 0])   # dex -> band -> [dead, n]
    per_dex_24h = defaultdict(lambda: [0, 0])    # dex -> dead at 24h check, all births
    per_dex_2x24 = defaultdict(lambda: [0, 0])   # dex -> 2x by 24h
    # unbiased stratum: births new enough to be fully listed at capture time
    ub_cutoff = to_ts(args.unbiased_from)
    per_dex_24h_ub = defaultdict(lambda: [0, 0])
    per_dex_2x24_ub = defaultdict(lambda: [0, 0])
    per_dex_band_ub = defaultdict(lambda: [0, 0])
    censored = 0
    for rec in recs:
        candles = parse_candles(rec["candles"])
        if not candles:
            censored += 1
            continue
        birth = to_ts(rec["created_at"])
        dex = rec.get("dex") or "unknown"
        unbiased = birth >= ub_cutoff
        # observable dead-at-24h only once the pool is older than 24h
        if now - birth >= 86400:
            d, _ = dead_at(candles, birth, 86400)
            per_dex_24h[dex][0] += 1 if d else 0
            per_dex_24h[dex][1] += 1
            r = reached_multiple(candles, 2.0, 86400, birth)
            if r is not None:
                per_dex_2x24[dex][0] += 1 if r else 0
                per_dex_2x24[dex][1] += 1
            if unbiased:
                if d:
                    per_dex_24h_ub[dex][0] += 1
                per_dex_24h_ub[dex][1] += 1
                if r is not None:
                    if r:
                        per_dex_2x24_ub[dex][0] += 1
                    per_dex_2x24_ub[dex][1] += 1
        for name, alive_s, check_s in bands:
            if now - birth < check_s:
                continue  # outcome window not fully elapsed for this pool
            if not alive_at(candles, birth, alive_s):
                continue
            d, _ = dead_at(candles, birth, check_s)
            key = (dex, name)
            per_dex_band[key][0] += 1 if d else 0
            per_dex_band[key][1] += 1
            if unbiased:
                if d:
                    per_dex_band_ub[key][0] += 1
                per_dex_band_ub[key][1] += 1

    def table(counter):
        rows = []
        for (dex), (d, n) in sorted(counter.items()):
            lo, hi = wilson(d, n)
            rows.append({"launchpad": dex, "n": n, "dead": d,
                         "p_dead": round(d / n, 4) if n else None,
                         "ci95": [round(lo, 4), round(hi, 4)]})
        return rows

    def band_table(counter):
        rows = []
        for (dex, band), (d, n) in sorted(counter.items()):
            lo, hi = wilson(d, n)
            rows.append({"launchpad": dex, "age_band": band, "n": n, "dead": d,
                         "p_dead": round(d / n, 4) if n else None,
                         "ci95": [round(lo, 4), round(hi, 4)]})
        return rows

    out = {
        "model": "v0",
        "model_version": args.model_version,
        "cohort": args.cohort_label,
        "definitions": {
            "dead": "no trade volume in the 24 hours ending at the check, or close at the check <= 10% of the max close to date",
            "alive": "at least one candle with volume > 0 in [birth, band start)",
            "censoring": "pools whose outcome window has not fully elapsed are excluded from that outcome",
            "interval": "Wilson 95%",
        },
        "odds_hidden_below_n": 300,
        "survivorship_note": "The megafilter drops pools that stopped trading "
                             "soon after day 7. Births before " + args.unbiased_from +
                             " were captured only if they survived to sweep time, "
                             "so full-day rates understate death. The "
                             "unbiased_stratum tables contain only births from "
                             + args.unbiased_from + " onward and are the v0 "
                             "headline numbers.",
        "unbiased_from": args.unbiased_from,
        "dead_at_24h": table(per_dex_24h),
        "dead_at_24h_unbiased_stratum": table(per_dex_24h_ub),
        "reached_2x_by_24h": [{"launchpad": r["launchpad"], "n": r["n"],
                               "p_2x": r["p_dead"], "ci95": r["ci95"]}
                              for r in table(per_dex_2x24)],
        "reached_2x_by_24h_unbiased_stratum": [
            {"launchpad": r["launchpad"], "n": r["n"],
             "p_2x": r["p_dead"], "ci95": r["ci95"]}
            for r in table(per_dex_2x24_ub)],
        "age_band_transitions": band_table(per_dex_band),
        "age_band_transitions_unbiased_stratum": band_table(per_dex_band_ub),
        "censored_no_candles": censored,
        "generated_at": _time.strftime("%Y-%m-%dT%H:%M:%SZ", _time.gmtime()),
    }
    os.makedirs(os.path.dirname(args.out), exist_ok=True)
    with open(args.out, "w") as f:
        json.dump(out, f, indent=1)
    print(f"v0 odds written to {args.out}")
    for r in out["dead_at_24h_unbiased_stratum"]:
        print(f"  [unbiased] {r['launchpad']}: dead@24h {r['p_dead']} N={r['n']} CI={r['ci95']}")


if __name__ == "__main__":
    main()

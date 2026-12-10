#!/usr/bin/env python3
"""Lookalike engine v1: cohort odds from the 500 nearest pools.

Given a query pool (launchpad + current age + point-in-time features),
find the K=500 nearest labelled pools in the SAME launchpad that were
observable at the same age, and report the cohort's outcomes after that
age, each with N and a Wilson 95% confidence interval. Odds are hidden
(returned as "insufficient data", no number) when N < 300.

Distance (defined exactly, computed the same way for every query):
  1. Every candidate is featurized at the query's exact age A with the
     point-in-time builder (features/features.py): only candles complete
     by age A, no look-ahead. Age is therefore identical for every
     candidate and is not a distance feature.
  2. Each feature is transformed to a comparable scale:
       log1p(cumulative volume), log1p(last-1h volume),
       log1p(last-6h volume), log(price multiple since first trade),
       drawdown (raw, already 0..1), log1p(traded hours)
  3. Each transformed feature is converted to its WITHIN-POPULATION
     PERCENTILE: for a value x, the fraction of the candidate population
     strictly below x (percentile ranks are robust to the heavy tails of
     volume features; a candidate's percentile excludes ties, the query's
     percentile is computed against the same population). Features with
     zero variance in the population are dropped from the distance.
  4. Distance = Euclidean norm over the percentile vectors.
  5. The K nearest are taken; ties broken by pool address (deterministic).

Candidate population: labelled pools from the birth cohort, same
launchpad as the query, survivorship-free stratum only (births younger
than 7 days at capture time), with at least one candle complete by age
A, so they can be featurized honestly at the query's age. The query
pool itself is excluded.

Neighbors are selected PER OUTCOME: for each horizon the K nearest are
taken among candidates OBSERVABLE AT A + HORIZON (their candles extend
past the horizon - a pool observable at A but censored before the
horizon is not counted as a neighbor and then dropped; it never enters
that outcome's denominator). Percentile ranks for the distance are
computed once over all candidates observable at A; filtering to a
per-horizon subset preserves the ordering, so the subset's K nearest are
the same pools a fresh K-search on the subset would return.

Outcomes (each over its own K neighbors, all observable at the horizon):
  dead_next24h  dead at age A+24h   (quiet 24h or <=10% of peak high)
  dead_7d       dead at age A+7d
  reached_2x_7d reached 2x the first open between age A and A+7d;
                neighbors that had already reached 2x by age A are
                excluded from this outcome's denominator (the outcome
                would be already known, not forecast)
  reached_5x_7d same, 5x

An outcome with no observable neighbors is reported as
"insufficient data" - never guessed.
"""

import argparse
import calendar
import json
import math
import os
import sqlite3
import sys
import time

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                "..", "features"))
import features

K_DEFAULT = 500
ODDS_HIDDEN_BELOW_N = 300
HOUR = 3600
DAY = 86400

TRANSFORMS = [
    # (feature key, transform for the distance space)
    ("cum_volume_usd", math.log1p),
    ("vol_last_1h", math.log1p),
    ("vol_last_6h", math.log1p),
    ("price_multiple", math.log),
    ("drawdown", lambda x: x),
    ("traded_hours", math.log1p),
]


def age_band(age_hours):
    if age_hours < 6:
        return "1h"
    if age_hours < 24:
        return "6h"
    if age_hours < 48:
        return "24h"
    return "48h"


class LookalikeEngine:
    def __init__(self, registry_db, unbiased_only=True, include_files=None,
                 connection=None):
        """include_files: optional list of ohlcv_file names that defines the
        fit cohort (used by the held-out calibration to keep the test day
        out of training). None = every labelled pool."""
        self.pools = []       # {address, dex, birth, obs_age, candles}
        self.by_dex = {}
        con = (connection if connection is not None else
               sqlite3.connect(f"file:{registry_db}?mode=ro", uri=True))
        rows = con.execute("""
            SELECT c.address, c.dex, c.created_at, c.obs_end, c.unbiased,
                   c.ohlcv_file
            FROM pool_cohort c WHERE c.candle_count > 0""").fetchall()
        for address, dex, created_at, obs_end, unbiased, ohlcv_file in rows:
            if unbiased_only and not unbiased:
                continue
            if include_files is not None and ohlcv_file not in include_files:
                continue
            birth = calendar.timegm(
                time.strptime(created_at, "%Y-%m-%dT%H:%M:%SZ"))
            obs_age = calendar.timegm(
                time.strptime(obs_end, "%Y-%m-%dT%H:%M:%SZ")) - birth
            candles = con.execute(
                "SELECT ts, open, high, low, close, volume FROM ohlcv_candles"
                " WHERE pool_address=? ORDER BY ts", (address,)).fetchall()
            p = {"address": address, "dex": dex, "birth": birth,
                 "obs_age": obs_age, "candles": candles}
            self.pools.append(p)
            self.by_dex.setdefault(dex, []).append(p)
        if connection is None:
            con.close()

    def _population(self, launchpad, age_s):
        """Candidate population: same launchpad, observable at age A."""
        out = []
        for p in self.by_dex.get(launchpad, []):
            if p["obs_age"] >= age_s:
                out.append(p)
        return out

    @staticmethod
    def _vec(fv):
        v = []
        for key, tf in TRANSFORMS:
            x = fv[key]
            if tf is math.log:
                x = max(x, 1e-12)          # price multiple: keep log defined
            elif tf is math.log1p:
                x = max(x, 0.0)           # volumes and counts are >= 0
            else:
                x = min(max(x, 0.0), 1.0)  # drawdown lives in [0, 1]
            v.append(tf(x))
        return v

    def score(self, launchpad, age_s, query_candles, query_birth,
               query_address=None, k=K_DEFAULT, include_hidden_rates=False):
        """Odds for one query pool. Returns a dict, never raises on
        missing data - the reason field explains what is missing.

        include_hidden_rates=True keeps p and ci95 on odds with N below
        the display threshold (still flagged odds_display_hidden). It is
        used by the forward logger, which pre-registers flagged rates so
        the model can be graded on every scored pool; the public API hides
        the number."""
        age_h = age_s / HOUR
        fv = features.features_at(query_candles, query_birth, age_s)
        if fv is None:
            return {"reason": "no_candles_by_age",
                    "age_hours": age_h, "launchpad": launchpad}
        population = self._population(launchpad, age_s)
        # features at age A for every candidate
        cand = []
        for p in population:
            cfv = features.features_at(p["candles"], p["birth"], age_s)
            if cfv is None:
                continue
            cand.append((p, cfv))
        if not cand:
            return {"reason": "no_candidates",
                    "age_hours": age_h, "launchpad": launchpad}
        qvec = self._vec(fv)
        vecs = [self._vec(cfv) for _, cfv in cand]
        # percentile ranks over the candidate population EXCLUDING the
        # query pool (it is not a candidate of itself)
        dim = len(TRANSFORMS)
        pop = [(p["address"], vecs[i]) for i, (p, _) in enumerate(cand)
               if p["address"] != query_address]
        n = len(pop)
        if n == 0:
            return {"reason": "no_candidates",
                    "age_hours": age_h, "launchpad": launchpad}
        cols = [sorted(v[j] for _, v in pop) for j in range(dim)]
        keep = [j for j in range(dim)
                if n < 2 or cols[j][0] != cols[j][-1]]
        import bisect

        def pct(j, x):
            return bisect.bisect_left(cols[j], x) / n

        pq = [pct(j, qvec[j]) for j in keep]

        addr_to_pool = {p["address"]: p for p, _ in cand}
        dists = []
        for addr, v in pop:
            s = 0.0
            for jj, j in enumerate(keep):
                d = pct(j, v[j]) - pq[jj]
                s += d * d
            dists.append((math.sqrt(s), addr, v))

        def neighbors_at(horizon_s: float):
            """K nearest among candidates observable at A + horizon.

            The distance ordering is shared across horizons (percentiles
            are computed once over all A-observable candidates), so each
            outcome gets its own full K of neighbors that are never
            censored before that outcome's check time."""
            elig = [t for t in dists
                    if addr_to_pool[t[1]]["obs_age"] >= age_s + horizon_s]
            elig.sort()
            return [addr_to_pool[addr] for _, addr, _ in elig[:k]]

        odds = {}
        # dead horizons: neighbors observable at A + horizon
        for name, horizon in [("dead_next24h", DAY), ("dead_7d", 7 * DAY)]:
            obs = neighbors_at(horizon)
            if not obs:
                odds[name] = {"status": "insufficient_data", "n": 0}
                continue
            dead = sum(1 for p in obs
                       if features.dead_at(p["candles"], p["birth"],
                                           age_s + horizon))
            odds[name] = self._rate(name, dead, len(obs))
        # upside horizons: neighbors observable at A + 7d, excluding
        # those that already reached the multiple by age A
        for name, mult in [("reached_2x_7d", 2.0), ("reached_5x_7d", 5.0)]:
            obs = neighbors_at(7 * DAY)
            eligible = []
            already = 0
            for p in obs:
                hit = features.reached_multiple(p["candles"], p["birth"], 0,
                                                mult, age_s)
                if hit is None:
                    continue
                if hit:
                    already += 1
                    continue
                eligible.append(p)
            if not eligible:
                odds[name] = {"status": "insufficient_data", "n": 0,
                              "n_excluded_already_reached": already}
                continue
            hit = sum(1 for p in eligible
                      if features.reached_multiple(p["candles"], p["birth"],
                                                  age_s, mult, age_s + 7 * DAY))
            r = self._rate(name, hit, len(eligible))
            r["n_excluded_already_reached"] = already
            odds[name] = r
        if not include_hidden_rates:
            odds = {name: self._hide(o) for name, o in odds.items()}
        return {
            "age_hours": round(age_h, 3),
            "age_band": age_band(age_h),
            "launchpad": launchpad,
            "n_candidates": len(cand),
            "n_neighbors_per_outcome": {name: o.get("n", 0)
                                        for name, o in odds.items()},
            "k_requested": k,
            "features": fv,
            "odds": odds,
            "estimate_source": "lookalike_v1_same_launchpad",
        }

    @staticmethod
    def _rate(name, success, n):
        lo, hi = features.wilson(success, n)
        out = {"status": "ok", "n": n, "successes": success,
               "p": round(success / n, 4),
               "ci95": [round(lo, 4), round(hi, 4)],
               "odds_display_hidden": n < ODDS_HIDDEN_BELOW_N}
        if n < ODDS_HIDDEN_BELOW_N:
            out["status"] = "insufficient_data"
        return out

    @staticmethod
    def _hide(out):
        """Public contract: below N=300 no number is returned."""
        if out.get("odds_display_hidden"):
            r = dict(out)
            r.pop("p", None)
            r.pop("ci95", None)
            return r
        return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--registry", default="/root/long-tail/data/registry.db")
    ap.add_argument("--address", help="score a cohort pool by address")
    ap.add_argument("--launchpad", help="launchpad (when not in the cohort)")
    ap.add_argument("--age-hours", type=float, required=True)
    ap.add_argument("--candles-json",
                    help="JSON file with the query pool's raw candles "
                         "[[ts,o,h,l,c,v],...] (for pools outside the "
                         "cohort, e.g. a live pool)")
    ap.add_argument("--birth",
                    help="pool creation instant (ISO Z) - required with "
                         "--candles-json; features are anchored to birth")
    ap.add_argument("--k", type=int, default=K_DEFAULT)
    args = ap.parse_args()

    eng = LookalikeEngine(args.registry)
    if args.address:
        p = next((p for p in eng.pools if p["address"] == args.address), None)
        if p is None:
            sys.exit("address not in the labelled cohort")
        res = eng.score(p["dex"], args.age_hours * HOUR, p["candles"],
                        p["birth"], query_address=p["address"], k=args.k)
    elif args.candles_json and args.launchpad and args.birth:
        with open(args.candles_json) as f:
            candles = features.parse_candles(json.load(f))
        birth = calendar.timegm(
            time.strptime(args.birth, "%Y-%m-%dT%H:%M:%SZ"))
        res = eng.score(args.launchpad, args.age_hours * HOUR, candles,
                        birth, k=args.k)
    else:
        sys.exit("need --address or --candles-json + --launchpad")
    print(json.dumps(res, indent=1, default=str))


if __name__ == "__main__":
    main()

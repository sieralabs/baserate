#!/usr/bin/env python3
"""Lookalike engine v1 cohort test: score 100 held-out labelled pools.

Holds out 100 pools from the survivorship-free labelled cohort (27 Nov
births from 18:00 UTC plus the sampled 28 Nov births), scores each
leave-one-out at age 6h with the lookalike engine, and checks the odds
are sane:

  1. common launchpads (>= 300 unbiased pools): the +24h odds are shown
     with N >= 300 and a Wilson 95% interval;
  2. rare launchpads: every odd is hidden ("insufficient data"), with
     the small N reported honestly;
  3. the interval narrows as N grows (K=100 vs K=500 neighbours);
  4. pools still trading at the query age get lower death odds than
     pools that already went quiet - the features do the talking;
  5. 7-day horizons follow the same hiding rule as every other
     horizon (they were honestly censored before the 5-7 Dec
     re-reads extended the candles past 7 days).

Writes the full per-pool report to
/root/long-tail/data/odds/engine-test-27nov.json and prints a summary.

Run:  python3 tests/test_engine_cohort.py
"""

import json
import os
import random
import sys
import time
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "engine"))
sys.path.insert(0, os.path.join(ROOT, "features"))
import lookalike

REGISTRY = "/root/long-tail/data/registry.db"
REPORT = "/root/long-tail/data/odds/engine-test-27nov.json"
QUERY_AGE_H = 6
N_HELDOUT = 100


@unittest.skipUnless(os.path.exists(REGISTRY), "registry DB not present")
class TestEngineOn27NovCohort(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        t0 = time.time()
        cls.engine = lookalike.LookalikeEngine(REGISTRY)
        rng = random.Random(27)
        cls.queries = rng.sample(cls.engine.pools, N_HELDOUT)
        cls.results = []
        for p in cls.queries:
            res = cls.engine.score(p["dex"], QUERY_AGE_H * 3600,
                                   p["candles"], p["birth"],
                                   query_address=p["address"], k=500)
            res["address"] = p["address"]
            cls.results.append(res)
        # K sweep for the interval-width check (pump.fun only). The N<300
        # hiding rule is relaxed inside the sweep only, so the K=100 run
        # also reports a rate; the product never does this.
        cls.widths = {"k100": [], "k500": []}
        pf = [r for r in cls.results
              if r["launchpad"] == "pump-fun"
              and r["odds"]["dead_next24h"].get("status") == "ok"]
        old_hide = lookalike.ODDS_HIDDEN_BELOW_N
        lookalike.ODDS_HIDDEN_BELOW_N = 50
        try:
            for r in pf[:: max(1, len(pf) // 20)][:20]:
                p = next(q for q in cls.queries
                         if q["address"] == r["address"])
                for k, key in [(100, "k100"), (500, "k500")]:
                    res = cls.engine.score(p["dex"], QUERY_AGE_H * 3600,
                                           p["candles"], p["birth"],
                                           query_address=p["address"], k=k)
                    o = res["odds"]["dead_next24h"]
                    if o.get("status") == "ok":
                        cls.widths[key].append(o["ci95"][1] - o["ci95"][0])
        finally:
            lookalike.ODDS_HIDDEN_BELOW_N = old_hide
        cls.elapsed = time.time() - t0
        os.makedirs(os.path.dirname(REPORT), exist_ok=True)
        with open(REPORT, "w") as f:
            json.dump({
                "test": "lookalike-v1 held-out scoring, unbiased labelled "
                        "cohort (27 Nov 18:00 UTC + 28 Nov births)",
                "query_age_hours": QUERY_AGE_H,
                "n_heldout": len(cls.results),
                "k": 500,
                "elapsed_s": round(cls.elapsed, 1),
                "results": cls.results,
            }, f, indent=1)

    def test_common_launchpads_have_n_ge_300(self):
        for r in self.results:
            if r["launchpad"] == "pump-fun":
                o = r["odds"]["dead_next24h"]
                self.assertEqual(o["status"], "ok", r["address"])
                self.assertGreaterEqual(o["n"], 300)
                self.assertIsNotNone(o["ci95"])

    def test_rare_launchpads_hidden(self):
        rare = [r for r in self.results if r["launchpad"] != "pump-fun"]
        self.assertGreater(len(rare), 0)
        for r in rare:
            for name, o in r["odds"].items():
                if o.get("n", 0) < 300:
                    self.assertEqual(o["status"], "insufficient_data")
                    self.assertNotIn("p", o)

    def test_interval_narrows_with_n(self):
        self.assertGreaterEqual(len(self.widths["k100"]), 10)
        self.assertGreaterEqual(len(self.widths["k500"]), 10)
        w100 = sum(self.widths["k100"]) / len(self.widths["k100"])
        w500 = sum(self.widths["k500"]) / len(self.widths["k500"])
        self.assertLess(w500, w100)
        print(f"\n  mean CI width: K=100 {w100:.4f}  K=500 {w500:.4f}")

    def test_pools_trading_beyond_hour_one_get_lower_odds(self):
        # most of the cohort trades only its birth hour; pools that were
        # still trading at age 6h must get visibly lower death odds
        act, quiet = [], []
        for r in self.results:
            o = r["odds"]["dead_next24h"]
            if o.get("status") != "ok":
                continue
            (act if r["features"]["traded_hours"] >= 2
             else quiet).append(o["p"])
        self.assertGreaterEqual(len(act), 5)
        self.assertGreaterEqual(len(quiet), 10)
        m_act = sum(act) / len(act)
        m_quiet = sum(quiet) / len(quiet)
        self.assertLess(m_act, m_quiet)
        print(f"\n  mean p_dead_next24h: traded >=2h by 6h {m_act:.3f} "
              f"(n={len(act)})  quiet since birth hour {m_quiet:.3f} "
              f"(n={len(quiet)})")

    def test_7d_horizons_hiding_rule(self):
        # The 5-7 Dec re-reads extended the 27-28 Nov candles past the
        # 7-day horizon, so 7-day odds are no longer censored on this
        # cohort - the same hiding rule as every other horizon applies:
        # published only with at least ODDS_HIDDEN_BELOW_N neighbours,
        # and pump.fun (the large launchpad) always fills its full K of
        # horizon-observable neighbours.
        for r in self.results:
            for name in ("dead_7d", "reached_2x_7d", "reached_5x_7d"):
                o = r["odds"][name]
                if o.get("status") == "ok":
                    self.assertGreaterEqual(o["n"],
                                           lookalike.ODDS_HIDDEN_BELOW_N,
                                           f"{r['address']} {name}")
                    self.assertIsNotNone(o.get("ci95"))
                    self.assertIsNotNone(o.get("p"))
                else:
                    self.assertNotIn("p", o)
            if r["launchpad"] == "pump-fun":
                self.assertEqual(r["odds"]["dead_7d"]["status"], "ok",
                                 r["address"])
                self.assertEqual(r["odds"]["dead_7d"]["n"], 500,
                                 r["address"])

    def test_odds_in_range(self):
        for r in self.results:
            for name, o in r["odds"].items():
                if o.get("status") == "ok":
                    self.assertGreaterEqual(o["p"], 0.0)
                    self.assertLessEqual(o["p"], 1.0)
                    self.assertLessEqual(o["ci95"][0], o["p"])
                    self.assertLessEqual(o["p"], o["ci95"][1])


if __name__ == "__main__":
    unittest.main(verbosity=2)

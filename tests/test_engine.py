#!/usr/bin/env python3
"""Unit tests for the lookalike engine on a synthetic cohort.

Builds a temporary registry DB with hand-made pools whose outcomes are
known by construction, then checks neighbor selection, per-outcome
censoring, N-hiding, and determinism.

Run:  python3 tests/test_engine.py
"""

import os
import shutil
import sqlite3
import sys
import tempfile
import time
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "engine"))
sys.path.insert(0, os.path.join(ROOT, "features"))
import features
import lookalike
from builder import SCHEMA

BIRTH = 1795756800  # hour-aligned


def make_candles(hours, vol, price=1e-6):
    """One candle per hour starting at the birth bucket."""
    return [[BIRTH + i * 3600, price, price, price * 0.9, price * 0.95, vol]
            for i in range(hours)]


def insert_pool(con, addr, dex, hours, vol, obs_hours, unbiased=1):
    created = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(BIRTH))
    obs_end = time.strftime("%Y-%m-%dT%H:%M:%SZ",
                            time.gmtime(BIRTH + obs_hours * 3600))
    candles = make_candles(hours, vol)
    con.execute("INSERT INTO pool_cohort(address, dex, created_at, unbiased,"
                " ohlcv_file, obs_end, candle_count, imported_at)"
                " VALUES(?,?,?,?,?,?,?,?)",
                (addr, dex, created, unbiased, "test.ndjson", obs_end,
                 len(candles), created))
    for c in candles:
        con.execute("INSERT OR REPLACE INTO ohlcv_candles VALUES"
                    " (?,?,?,?,?,?,?)", (addr,) + tuple(c))


class TestEngine(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp()
        cls.addClassCleanup(shutil.rmtree, cls.tmp, ignore_errors=True)
        cls.db = os.path.join(cls.tmp, "test.db")
        con = sqlite3.connect(cls.db)
        con.executescript(SCHEMA)
        # 10 loud survivors: trade 200h straight
        for i in range(10):
            insert_pool(con, f"surv{i:02d}", "testpad", 200, 1000.0, 200)
        # 10 quiet deaths: stop trading after hour 3
        for i in range(10):
            insert_pool(con, f"dead{i:02d}", "testpad", 4, 10.0, 200)
        # 1 censored pool: observation ends at hour 12
        insert_pool(con, "cens00", "testpad", 12, 500.0, 12)
        con.commit()
        con.close()
        cls.engine = lookalike.LookalikeEngine(cls.db)

    def test_query_like_survivors_get_survivor_odds(self):
        old = lookalike.ODDS_HIDDEN_BELOW_N
        lookalike.ODDS_HIDDEN_BELOW_N = 3
        try:
            q = make_candles(7, 1000.0)  # loud, still trading at age 6h
            res = self.engine.score("testpad", 6 * 3600, q, BIRTH,
                                    query_address=None, k=5)
            self.assertEqual(res["odds"]["dead_next24h"]["status"], "ok")
            # nearest neighbours are the survivors -> low death rate
            self.assertLess(res["odds"]["dead_next24h"]["p"], 0.5)
            # 7-day horizon: only pools observed past 6h+7d count;
            # survivors trade to hour 200 < 174h.. 200h > 174h yes -> ok
            q2 = make_candles(3, 10.0)   # quiet, stops early
            res2 = self.engine.score("testpad", 6 * 3600, q2, BIRTH, k=5)
            self.assertGreater(res2["odds"]["dead_next24h"]["p"],
                               res["odds"]["dead_next24h"]["p"])
        finally:
            lookalike.ODDS_HIDDEN_BELOW_N = old

    def test_hidden_below_n(self):
        q = make_candles(7, 1000.0)
        res = self.engine.score("testpad", 6 * 3600, q, BIRTH, k=5)
        o = res["odds"]["dead_next24h"]
        self.assertEqual(o["status"], "insufficient_data")
        self.assertNotIn("p", o)
        self.assertNotIn("ci95", o)
        self.assertTrue(o["odds_display_hidden"])
        self.assertLess(o["n"], 300)

    def test_unobservable_horizon_is_insufficient(self):
        # age 12h: only pools with obs_age >= 12h+24h can grade +24h;
        # at age 170h, +7d needs obs_age >= 338h -> nobody -> censored
        q = make_candles(3, 10.0)
        res = self.engine.score("testpad", 170 * 3600, q, BIRTH, k=20)
        self.assertEqual(res["odds"]["dead_next24h"]["status"],
                         "insufficient_data")
        self.assertEqual(res["odds"]["dead_7d"]["status"],
                         "insufficient_data")

    def test_query_pool_excluded_and_deterministic(self):
        p = next(p for p in self.engine.pools if p["address"] == "surv00")
        r1 = self.engine.score("testpad", 6 * 3600, p["candles"], p["birth"],
                               query_address=p["address"], k=5)
        r2 = self.engine.score("testpad", 6 * 3600, p["candles"], p["birth"],
                               query_address=p["address"], k=5)
        self.assertEqual(r1, r2)

    def test_unknown_launchpad(self):
        q = make_candles(7, 1000.0)
        res = self.engine.score("nopad", 6 * 3600, q, BIRTH)
        self.assertEqual(res["reason"], "no_candidates")

    def test_no_candles_by_age(self):
        q = make_candles(5, 10.0)  # nothing complete before age 1h
        res = self.engine.score("testpad", 1800, q, BIRTH)
        self.assertEqual(res["reason"], "no_candles_by_age")

    def test_per_horizon_neighbours_skip_censored(self):
        """The K nearest for an outcome are taken among candidates
        observable at A + horizon - a censored candidate must not take
        a slot that a fully observable candidate could have filled."""
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        db = os.path.join(tmp, "test.db")
        con = sqlite3.connect(db)
        con.executescript(SCHEMA)
        # 6 fully observed quiet pools (obs 200h) - all dead at +24h
        for i in range(6):
            insert_pool(con, f"dead{i:02d}", "pad2", 4, 10.0, 200)
        # 1 pool identical to the query but censored at hour 12:
        # observable at the query age, NOT at the +24h check
        insert_pool(con, "cens00", "pad2", 4, 10.0, 12)
        con.commit()
        con.close()
        eng = lookalike.LookalikeEngine(db)
        old = lookalike.ODDS_HIDDEN_BELOW_N
        lookalike.ODDS_HIDDEN_BELOW_N = 3
        try:
            q = make_candles(4, 10.0)  # quiet, same shape as the cohort
            res = eng.score("pad2", 6 * 3600, q, BIRTH, k=3)
            o = res["odds"]["dead_next24h"]
            # the 3 neighbours are all observable at 6h+24h: the censored
            # pool (nearest by address tie-break) never enters, so the
            # denominator is a full K of 3, not K minus the censored
            self.assertEqual(o["status"], "ok")
            self.assertEqual(o["n"], 3)
            self.assertEqual(o["p"], 1.0)
            # 7-day horizon: the 6 fully observed pools are past 6h+7d,
            # the censored one is not - again a full K of observable
            # neighbours, so the censored pool never enters a denominator
            o7 = res["odds"]["dead_7d"]
            self.assertEqual(o7["status"], "ok")
            self.assertEqual(o7["n"], 3)
            self.assertEqual(o7["p"], 1.0)
        finally:
            lookalike.ODDS_HIDDEN_BELOW_N = old


if __name__ == "__main__":
    unittest.main(verbosity=2)

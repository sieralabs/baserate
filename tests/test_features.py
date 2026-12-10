#!/usr/bin/env python3
"""Tests for the point-in-time feature/outcome builder.

Two layers:
  - synthetic tests (always run): prove there is no look-ahead - features
    and outcomes at age A never change when future candles are appended;
  - data tests (run when the registry DB and the 27 Nov NDJSON are
    present): recompute a pool's features and outcomes straight from the
    raw candles and match the stored rows.

Run:  python3 tests/test_features.py
"""

import json
import os
import sqlite3
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "features"))
import features

NDJSON = "/root/long-tail/data/ohlcv/day-2026-11-27.ndjson"
REGISTRY = "/root/long-tail/data/registry.db"


def synthetic_candles(birth, hours=10, spike_at=None):
    """A pool that trades a little every hour, 10x-spikes once, then dies."""
    out = []
    for i in range(hours):
        ts = birth + i * 3600 - (birth % 3600)
        o = 1e-6
        h = 1e-6
        if spike_at is not None and i == spike_at:
            h = 1e-5
        out.append([ts, o, h, o * 0.9, o * 0.95, 100.0 + i])
    return out


class TestNoLookAhead(unittest.TestCase):
    def test_bucket_sec_inference(self):
        """15-minute grids are detected from any sub-hourly gap; sparse
        hour-aligned lists are hourly; a single candle falls back."""
        grid15 = features.parse_candles(
            [[0, 1, 1, 1, 1, 5], [900, 1, 1, 1, 1, 0],
             [1800, 1, 1, 1, 1, 3], [2700, 1, 1, 1, 1, 0],
             [3600, 1, 1, 1, 1, 4]])
        self.assertEqual(features.bucket_sec(grid15), 900)
        sparse_hourly = features.parse_candles(
            [[0, 1, 1, 1, 1, 5], [151200, 1, 1, 1, 1, 5]])
        self.assertEqual(features.bucket_sec(sparse_hourly), 3600)
        single = features.parse_candles([[0, 1, 1, 1, 1, 5]])
        self.assertEqual(features.bucket_sec(single), 3600)

    def test_15m_and_hourly_features_agree(self):
        """The same trading history expressed as hourly buckets or as a
        15-minute grid (the hour's volume split evenly, zero-volume
        buckets included) produces the same point-in-time features."""
        hourly = [[0, 1, 1, 1, 1, 10], [3600, 1, 1, 1, 1, 20],
                  [7200, 1, 2, 1, 2, 30]]
        grid = []
        for c in hourly:
            for q in (0, 900, 1800, 2700):
                grid.append([c[0] + q, c[1], c[2], c[3], c[4], c[5] / 4])
        grid.sort(key=lambda x: x[0])
        fh = features.features_at(features.parse_candles(hourly), 0, 3 * 3600)
        fm = features.features_at(features.parse_candles(grid), 0, 3 * 3600)
        self.assertEqual(fh["cum_volume_usd"], fm["cum_volume_usd"])
        self.assertEqual(fh["vol_last_1h"], fm["vol_last_1h"])
        self.assertEqual(fh["vol_last_6h"], fm["vol_last_6h"])
        self.assertEqual(fh["traded_hours"], fm["traded_hours"])
        self.assertEqual(fh["price_multiple"], fm["price_multiple"])
        self.assertEqual(
            features.dead_at(features.parse_candles(hourly), 0, 8 * 3600),
            features.dead_at(features.parse_candles(grid), 0, 8 * 3600))

    def test_features_ignore_future_candles(self):
        birth = 1795700000 - (1795700000 % 3600)
        full = synthetic_candles(birth, hours=10, spike_at=7)
        truncated = [c for c in full if c[0] + 3600 <= birth + 5 * 3600]
        f_full = features.features_at(full, birth, 5 * 3600)
        f_trunc = features.features_at(truncated, birth, 5 * 3600)
        self.assertEqual(f_full, f_trunc)
        # the hour-7 spike must not be visible at hour 5
        self.assertLess(f_full["price_multiple"], 2.0)
        self.assertLess(f_full["drawdown"], 0.1)

    def test_features_require_one_complete_candle(self):
        birth = 1795700000 - (1795700000 % 3600) + 1800  # born mid-hour
        # first bucket starts AT birth, so nothing is complete before age 1h
        cl = [[birth, 1e-6, 1e-6, 1e-6, 1e-6, 100.0]]
        self.assertIsNone(features.features_at(cl, birth, 1800))
        self.assertIsNotNone(features.features_at(cl, birth, 3600))

    def test_dead_at_ignores_future_candles(self):
        birth = 1795700000 - (1795700000 % 3600)
        full = synthetic_candles(birth, hours=10)
        cut = [c for c in full if c[0] + 3600 <= birth + 6 * 3600]
        self.assertEqual(features.dead_at(full, birth, 6 * 3600),
                         features.dead_at(cut, birth, 6 * 3600))

    def test_dead_definitions(self):
        birth = 1795700000 - (1795700000 % 3600)
        # quiet: trades stop at hour 2 -> dead at the 24h+ check
        cl = synthetic_candles(birth, hours=3)
        self.assertTrue(features.dead_at(cl, birth, 27 * 3600))
        # still trading -> alive
        cl = synthetic_candles(birth, hours=30)
        self.assertFalse(features.dead_at(cl, birth, 27 * 3600))
        # crash: last close <= 10% of peak high
        cl = synthetic_candles(birth, hours=30, spike_at=5)
        cl[-1][4] = 1e-8  # final close collapses
        self.assertTrue(features.dead_at(cl, birth, 30 * 3600))

    def test_wilson(self):
        lo, hi = features.wilson(228, 1011)
        self.assertAlmostEqual(lo, 0.2008, places=3)
        self.assertAlmostEqual(hi, 0.2523, places=3)


@unittest.skipUnless(os.path.exists(NDJSON) and os.path.exists(REGISTRY),
                     "registry DB / NDJSON not present")
class TestStoredRowsMatchRawCandles(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        con = sqlite3.connect(f"file:{REGISTRY}?mode=ro", uri=True)
        with open(NDJSON) as f:
            ndjson_addrs = set()
            for line in f:
                if line.strip():
                    ndjson_addrs.add(json.loads(line)["address"])
        # one pool with a rich candle history whose CURRENT pull is this
        # NDJSON file (so the stored grid was built from exactly these raw
        # candles - pools re-read by the later day-*-r* pulls have 15m
        # candles in the DB and a grid rebuilt from them, which this
        # file's hourly raw can no longer match), one with a single candle
        cls.pools = con.execute(
            "SELECT c.address, c.created_at, c.obs_end FROM pool_cohort c "
            "JOIN ohlcv_candles o ON o.pool_address = c.address "
            "WHERE c.address IN (SELECT address FROM pool_cohort) "
            "AND c.ohlcv_file = ? "
            "GROUP BY c.address HAVING COUNT(*) >= 20 "
            "ORDER BY COUNT(*) DESC", (os.path.basename(NDJSON),)).fetchall()
        cls.pools = [p for p in cls.pools if p[0] in ndjson_addrs][:1]
        cls.single = con.execute(
            "SELECT c.address, c.created_at, c.obs_end FROM pool_cohort c "
            "WHERE c.candle_count = 1 LIMIT 1").fetchall()
        cls.con = con
        with open(NDJSON) as f:
            for line in f:
                if not line.strip():
                    continue
                rec = json.loads(line)
                if cls.pools and rec["address"] == cls.pools[0][0]:
                    cls.raw = features.parse_candles(rec["candles"])
                    break
        if not cls.pools or not hasattr(cls, "raw"):
            raise unittest.SkipTest(
                "no cohort pool with >= 20 candles found in the NDJSON file")
        cls.addClassCleanup(con.close)

    def test_features_grid_matches_raw(self):
        import calendar
        addr, created, obs_end = self.pools[0]
        import time as _t
        birth = calendar.timegm(_t.strptime(created, "%Y-%m-%dT%H:%M:%SZ"))
        rows = self.con.execute(
            "SELECT age_hours, cum_volume_usd, vol_last_1h, vol_last_6h, "
            "price_multiple, drawdown, traded_hours FROM pool_features "
            "WHERE address=? ORDER BY age_hours", (addr,)).fetchall()
        self.assertGreater(len(rows), 20)
        for (h, cv, v1, v6, pm, dd, th) in rows:
            fv = features.features_at(self.raw, birth, h * 3600)
            self.assertIsNotNone(fv)
            self.assertAlmostEqual(cv, fv["cum_volume_usd"], places=6)
            self.assertAlmostEqual(v1, fv["vol_last_1h"], places=6)
            self.assertAlmostEqual(v6, fv["vol_last_6h"], places=6)
            self.assertAlmostEqual(pm, fv["price_multiple"], places=9)
            self.assertAlmostEqual(dd, fv["drawdown"], places=9)
            self.assertEqual(th, fv["traded_hours"])

    def test_outcomes_match_raw(self):
        import calendar
        import time as _t
        for addr, created, obs_end in self.pools + self.single:
            birth = calendar.timegm(_t.strptime(created, "%Y-%m-%dT%H:%M:%SZ"))
            obs_age = calendar.timegm(
                _t.strptime(obs_end, "%Y-%m-%dT%H:%M:%SZ")) - birth
            candles = self.con.execute(
                "SELECT ts, open, high, low, close, volume FROM "
                "ohlcv_candles WHERE pool_address=? ORDER BY ts",
                (addr,)).fetchall()
            for name, kind, age_h in [("dead_24h", "dead", 24),
                                      ("dead_7d", "dead", 168),
                                      ("reached_2x_7d", "mult", 168)]:
                row = self.con.execute(
                    "SELECT value, observable FROM pool_outcomes "
                    "WHERE address=? AND outcome=?", (addr, name)).fetchone()
                self.assertIsNotNone(row, f"{addr} {name}")
                if row[1] == 0:
                    self.assertIsNone(row[0])
                    self.assertGreater(age_h * 3600, obs_age)
                    continue
                if kind == "dead":
                    v = features.dead_at(candles, birth, age_h * 3600)
                    self.assertEqual(row[0], 1 if v else 0)
                else:
                    v = features.reached_multiple(candles, birth, 0, 2.0,
                                                  age_h * 3600)
                    self.assertEqual(row[0], 1 if v else 0)

    def test_censored_never_guessed(self):
        # 7-day outcomes must be censored for every 27 Nov pool
        # (candles were pulled ~6.1 days after birth at the latest)
        n = self.con.execute(
            "SELECT COUNT(*) FROM pool_outcomes o JOIN pool_cohort c "
            "ON c.address = o.address WHERE o.outcome='dead_7d' "
            "AND c.ohlcv_file='day-2026-11-27.ndjson' AND o.observable=1"
        ).fetchone()[0]
        self.assertEqual(n, 0)


if __name__ == "__main__":
    unittest.main(verbosity=2)

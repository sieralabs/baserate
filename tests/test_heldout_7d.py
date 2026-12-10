#!/usr/bin/env python3
"""Targeted tests for the 7-day held-out calibration report.

Uses tiny synthetic registry SQLite databases for the end-to-end coverage
checks and exact integer-row inputs for the calibration-boundary logic.

Run:  python3 tests/test_heldout_7d.py
"""

import calendar
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "engine"))
sys.path.insert(0, os.path.join(ROOT, "features"))
from builder import SCHEMA
import lookalike
from odds import heldout_7d

FIT_BIRTH = calendar.timegm(time.strptime("2026-11-28T00:00:00Z",
                                          "%Y-%m-%dT%H:%M:%SZ"))
TEST_BIRTH = calendar.timegm(time.strptime("2026-11-29T00:00:00Z",
                                           "%Y-%m-%dT%H:%M:%SZ"))


def iso(ts):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts))


def make_candles(birth, hours):
    return [[birth + i * 3600, 1.0, 1.0, 0.9, 0.95, 1000.0]
            for i in range(hours)]


def insert_pool(con, address, birth, candles, ohlcv_file, obs_hours=180):
    con.execute(
        "INSERT INTO pool_cohort(address, dex, created_at, unbiased,"
        " ohlcv_file, obs_end, candle_count, imported_at)"
        " VALUES(?,?,?,?,?,?,?,?)",
        (address, "testpad", iso(birth), 1, ohlcv_file,
         iso(birth + obs_hours * 3600), len(candles), iso(birth)))
    for c in candles:
        con.execute("INSERT OR REPLACE INTO ohlcv_candles VALUES"
                    " (?,?,?,?,?,?,?)", (address,) + tuple(c))


def scored_row(p, actual):
    return {"p": p, "actual": actual, "odds_display_hidden": False}


class TestHeldout7d(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.db = os.path.join(self.tmp, "registry.db")

    def open_registry(self):
        con = sqlite3.connect(self.db)
        con.executescript(SCHEMA)
        return con

    def run_report(self, extra_args=()):
        out_json = os.path.join(self.tmp, "heldout.json")
        out_md = os.path.join(self.tmp, "heldout.md")
        cmd = [sys.executable, os.path.join(ROOT, "odds", "heldout_7d.py"),
               "--registry", self.db, "--out-json", out_json,
               "--out-md", out_md] + list(extra_args)
        cp = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
        doc = None
        if os.path.exists(out_json):
            with open(out_json) as f:
                doc = json.load(f)
        return cp, doc

    def write_boundary_registry(self):
        con = self.open_registry()
        for i in range(25):
            alive = i == 0
            insert_pool(con, f"fit{i:02d}", FIT_BIRTH,
                        make_candles(FIT_BIRTH, 180 if alive else 6),
                        "fit.ndjson")
        for i in range(100):
            alive = i == 0
            insert_pool(con, f"test{i:03d}", TEST_BIRTH,
                        make_candles(TEST_BIRTH, 180 if alive else 6),
                        "test.ndjson")
        con.commit()
        con.close()

    def test_exact_three_point_boundary_passes_end_to_end(self):
        self.write_boundary_registry()
        cp, doc = self.run_report()
        self.assertEqual(cp.returncode, 0, cp.stderr)
        self.assertEqual(doc["n_test_scored"], 100)
        self.assertEqual(len(doc["bins"]), 1)
        b = doc["bins"][0]
        self.assertEqual(b["n"], 100)
        self.assertEqual(b["mean_predicted"], 0.96)
        self.assertEqual(b["actual_dead_rate"], 0.99)
        self.assertEqual(b["gap_points"], 3.0)
        self.assertTrue(b["within_3_points"])
        self.assertEqual(doc["misses_published"], [])
        self.assertTrue(doc["verdict"].startswith("met:"), doc["verdict"])

    def test_gap_over_three_points_is_a_miss(self):
        rows = [scored_row(0.96, 1) for _ in range(99)]
        rows.append(scored_row(0.95, 0))
        summary = heldout_7d.calibration_summary(rows)
        self.assertEqual(len(summary["bins"]), 1)
        b = summary["bins"][0]
        self.assertEqual(b["n"], 100)
        self.assertEqual(b["mean_predicted"], 0.9599)
        self.assertEqual(b["actual_dead_rate"], 0.99)
        self.assertFalse(b["within_3_points"])
        self.assertEqual(summary["misses_published"], [b])
        self.assertTrue(summary["verdict"].startswith("missed:"),
                        summary["verdict"])

    def test_small_calibrated_bins_are_not_misses_but_advisory_misses_remain(self):
        rows = [scored_row(0.9, 1 if i < 45 else 0) for i in range(50)]
        rows += [scored_row(0.8, 1 if i < 45 else 0) for i in range(50)]
        summary = heldout_7d.calibration_summary(rows)
        calibrated = next(b for b in summary["bins"] if b["bin"] == [0.9, 0.95])
        advisory_miss = next(b for b in summary["bins"] if b["bin"] == [0.8, 0.85])
        self.assertEqual(calibrated["n"], 50)
        self.assertEqual(calibrated["actual_dead_rate"], 0.9)
        self.assertTrue(calibrated["within_3_points"])
        self.assertNotIn(calibrated, summary["misses_published"])
        self.assertFalse(advisory_miss["within_3_points"])
        self.assertIn(advisory_miss, summary["misses_published"])
        self.assertEqual(summary["target_bins"], [])
        self.assertTrue(summary["verdict"].startswith("insufficient data:"),
                        summary["verdict"])

    def test_empty_target_bins_are_insufficient_data(self):
        summary = heldout_7d.calibration_summary([])
        self.assertEqual(summary["bins"], [])
        self.assertEqual(summary["target_bins"], [])
        self.assertEqual(summary["misses_published"], [])
        self.assertTrue(summary["verdict"].startswith("insufficient data:"),
                        summary["verdict"])

    def test_window_is_normalized_and_zero_candle_births_count(self):
        con = self.open_registry()
        insert_pool(con, "fit00", FIT_BIRTH, make_candles(FIT_BIRTH, 6),
                    "fit.ndjson")
        insert_pool(con, "zero-in-window", TEST_BIRTH, [], "test.ndjson")
        insert_pool(con, "zero-after-window", TEST_BIRTH + 29 * 3600, [],
                    "test.ndjson")
        con.commit()
        con.close()

        cp, doc = self.run_report(["--test-to", "2026-11-30T0:00:00Z"])
        self.assertEqual(cp.returncode, 0, cp.stderr)
        self.assertEqual(doc["test_window"], ["2026-11-29T00:00:00Z",
                                              "2026-11-30T00:00:00Z"])
        self.assertEqual(doc["n_test_births"], 1)
        self.assertEqual(doc["n_no_candles_at_6h"], 1)
        self.assertEqual(doc["n_test_scored"], 0)
        self.assertEqual(doc["bins"], [])
        self.assertTrue(doc["verdict"].startswith("insufficient data:"),
                        doc["verdict"])
        with open(os.path.join(self.tmp, "heldout.md")) as f:
            self.assertIn("Bins with N >= 100: none.", f.read())

    def test_engine_uses_one_consistent_external_read_snapshot(self):
        con = self.open_registry()
        con.execute("PRAGMA journal_mode=WAL")
        insert_pool(con, "fit00", FIT_BIRTH, make_candles(FIT_BIRTH, 6),
                    "fit.ndjson")
        con.commit()
        con.close()

        snapshot = sqlite3.connect(f"file:{self.db}?mode=ro", uri=True)
        snapshot.execute("BEGIN")
        snapshot.execute("SELECT COUNT(*) FROM pool_cohort").fetchone()
        writer = sqlite3.connect(self.db)
        insert_pool(writer, "fit01", FIT_BIRTH, make_candles(FIT_BIRTH, 6),
                    "fit.ndjson")
        writer.commit()
        writer.close()

        eng = lookalike.LookalikeEngine(self.db, connection=snapshot)
        self.assertEqual([p["address"] for p in eng.pools], ["fit00"])
        self.assertEqual(snapshot.execute("SELECT 1").fetchone()[0], 1)
        snapshot.close()

    def test_heldout_24h_counts_zero_candle_rows_as_unscored(self):
        con = self.open_registry()
        insert_pool(con, "fit00", FIT_BIRTH, make_candles(FIT_BIRTH, 40),
                    "fit.ndjson", obs_hours=60)
        insert_pool(con, "zero-candle", TEST_BIRTH, [], "test.ndjson",
                    obs_hours=60)
        con.commit()
        con.close()
        out_json = os.path.join(self.tmp, "heldout-24h.json")
        out_md = os.path.join(self.tmp, "heldout-24h.md")
        cp = subprocess.run(
            [sys.executable, os.path.join(ROOT, "odds", "heldout_24h.py"),
             "--registry", self.db, "--fit-files", "fit.ndjson",
             "--test-file", "test.ndjson", "--out-json", out_json,
             "--out-md", out_md],
            capture_output=True, text=True, timeout=60)
        self.assertEqual(cp.returncode, 0, cp.stderr)
        with open(out_json) as f:
            doc = json.load(f)
        self.assertEqual(doc["n_test_scored"], 0)
        self.assertEqual(doc["n_no_candles_at_6h"], 1)

    def test_pair_publication_restores_prior_files_when_second_replace_fails(self):
        json_path = os.path.join(self.tmp, "report.json")
        md_path = os.path.join(self.tmp, "report.md")
        with open(json_path, "w") as f:
            f.write("old json")
        with open(md_path, "w") as f:
            f.write("old md")

        real_replace = os.replace
        failed = False

        def flaky_replace(src, dst):
            nonlocal failed
            if not failed and os.path.abspath(dst) == os.path.abspath(md_path):
                failed = True
                raise OSError("simulated Markdown replacement failure")
            return real_replace(src, dst)

        heldout_7d.os.replace = flaky_replace
        try:
            with self.assertRaises(OSError):
                heldout_7d._write_output_pair_atomic(
                    json_path, "new json", md_path, "new md")
        finally:
            heldout_7d.os.replace = real_replace

        self.assertTrue(failed)
        with open(json_path) as f:
            self.assertEqual(f.read(), "old json")
        with open(md_path) as f:
            self.assertEqual(f.read(), "old md")

    def test_window_timestamp_parser_normalizes_and_rejects_invalid(self):
        canonical, ts = heldout_7d.parse_window_ts("2026-11-30T0:0:0Z",
                                                   "--test-to")
        self.assertEqual(canonical, "2026-11-30T00:00:00Z")
        self.assertEqual(ts, calendar.timegm(time.strptime(
            "2026-11-30T00:00:00Z", "%Y-%m-%dT%H:%M:%SZ")))
        with self.assertRaises(ValueError) as cm:
            heldout_7d.parse_window_ts("30 Nov 2026", "--test-to")
        self.assertIn("--test-to", str(cm.exception))


if __name__ == "__main__":
    unittest.main(verbosity=2)

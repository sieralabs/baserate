#!/usr/bin/env python3
"""Tests and fixture end-to-end checks for Ask the cohort.

The fixture registry is built from candle data through features/builder.py,
so the outcome labels used by the ask module are the engine's own labels.
The API end-to-end checks then recompute the expected outcomes directly
from the candles with features.dead_at and compare the answers.

Run:  python3 tests/test_ask.py
"""

import http.client
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from datetime import datetime

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "capture"))
sys.path.insert(0, os.path.join(ROOT, "features"))
sys.path.insert(0, os.path.join(ROOT, "web"))

import calendar
import features                              # noqa: E402
from ask import UnsupportedQuestion, answer_question, parse_question  # noqa: E402
from builder import SCHEMA as COHORT_SCHEMA, build_missing, import_ndjson  # noqa: E402
from registry import SCHEMA as REGISTRY_SCHEMA  # noqa: E402
import service as web_service               # noqa: E402

HOUR = 3600
ISO = "%Y-%m-%dT%H:%M:%SZ"
BIRTH = 1795500000                       # fixed, on an hour boundary
DAY0 = time.strftime("%Y-%m-%d", time.gmtime(BIRTH))
OBS_HOURS = 150


def iso(ts):
    return time.strftime(ISO, time.gmtime(ts))


def hourly(birth, hours, vol=100.0, p0=1e-6, drift=1.0):
    start = (int(birth) // HOUR) * HOUR
    out, price = [], p0
    for h in range(hours):
        nxt = price * drift
        out.append([start + h * HOUR, price, max(price, nxt) * 1.02,
                    min(price, nxt) * 0.98, nxt, vol])
        price = nxt
    return out


def survivor(birth):
    return hourly(birth, 100, drift=1.01)


def dead_crash(birth):
    # At the 24h check the last close is at most 10% of the peak high.
    return hourly(birth, 2, drift=0.05)


def add_ask_pool(con, address, dex, birth, candles, mcap):
    con.execute(
        "INSERT INTO pools(address, name, created_at, dex, fdv_usd, mcap_usd,"
        " price_usd, vol_h24_usd, first_seen, last_seen)"
        " VALUES(?,?,?,?,?,?,?,?,?,?)",
        (address, f"{address.upper()} / SOL", iso(birth), dex, mcap, mcap,
         1e-6, 1000.0, iso(birth + 60), iso(birth + 600)))
    shifted = [[c[0]] + c[1:] for c in candles]
    con.execute(
        "INSERT INTO pool_cohort(address, dex, created_at, unbiased,"
        " ohlcv_file, obs_end, candle_count, imported_at)"
        " VALUES(?,?,?,?,?,?,?,?)",
        (address, dex, iso(birth), 1, "ask-fixture.ndjson",
         iso(birth + OBS_HOURS * HOUR), len(shifted), iso(birth)))
    con.executemany("INSERT INTO ohlcv_candles VALUES (?,?,?,?,?,?,?)",
                    [(address, *c) for c in shifted])


def build_fixture(path):
    con = sqlite3.connect(path)
    con.executescript(REGISTRY_SCHEMA)
    con.executescript(COHORT_SCHEMA)
    specs = [
        ("pa", "pump-fun", 50_000, survivor),
        ("pb", "pump-fun", 80_000, dead_crash),
        ("pc", "pump-fun", 150_000, survivor),
        ("ta", "testpad", 20_000, survivor),
        ("tb", "testpad", 90_000, survivor),
    ]
    for i, (address, dex, mcap, shape) in enumerate(specs):
        birth = BIRTH + i * 60
        add_ask_pool(con, address, dex, birth, shape(birth), mcap)
    con.commit()
    build_missing(con)
    con.close()


def fixture_rows(path):
    con = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        rows = con.execute(
            "SELECT c.address, c.dex, c.created_at, p.mcap_usd "
            "FROM pool_cohort c LEFT JOIN pools p ON p.address = c.address"
        ).fetchall()
        out = []
        for address, dex, created, mcap in rows:
            candles = con.execute(
                "SELECT ts, open, high, low, close, volume FROM ohlcv_candles"
                " WHERE pool_address=? ORDER BY ts", (address,)).fetchall()
            birth = calendar.timegm(time.strptime(created, ISO))
            out.append({"address": address, "dex": dex, "created_at": created,
                        "mcap": mcap, "candles": candles, "birth": birth})
        return out
    finally:
        con.close()


def expected_dead24(rows, predicate):
    matched = [r for r in rows if predicate(r)]
    dead = sum(1 for r in matched
               if features.dead_at(r["candles"], r["birth"], 24 * HOUR))
    return dead, len(matched)


def http_get(port, path):
    con = http.client.HTTPConnection("127.0.0.1", port, timeout=30)
    con.request("GET", path)
    res = con.getresponse()
    body = res.read()
    headers = {k.lower(): v for k, v in res.getheaders()}
    con.close()
    return res.status, headers, body


class TestAskParser(unittest.TestCase):
    NOW = datetime(2026, 12, 5, 12, 0, 0)

    def test_user_comparison_example_parses_deterministically(self):
        plan = parse_question(
            "which launchpad has the lowest dead@24h for tokens under $100k mcap?",
            now=self.NOW)
        self.assertEqual(plan["kind"], "launchpad_comparison")
        self.assertEqual(plan["direction"], "asc")
        self.assertEqual(plan["outcome"], "dead_24h")
        self.assertEqual(plan["metric_filters"][0]["column"], "mcap_usd")
        self.assertEqual(plan["metric_filters"][0]["op"], "<")
        self.assertEqual(plan["metric_filters"][0]["value"], 100_000.0)


    def test_unknown_meteora_variant_does_not_use_base_meteora(self):
        with self.assertRaises(UnsupportedQuestion):
            parse_question("what are the odds for meteora dbc pools?", now=self.NOW)

    def test_dash_before_volume_does_not_truncate_decimal_price(self):
        plan = parse_question(
            "what are the odds for pools with price below $1.25-24h volume above $500?",
            now=self.NOW)
        price = next(f for f in plan["metric_filters"] if f["metric"] == "price")
        self.assertEqual(price["value"], 1.25)

    def test_qualified_second_launchpad_after_conjunction_rejects(self):
        with self.assertRaises(UnsupportedQuestion):
            parse_question(
                "what are the odds for pump.fun pools and all stonkfun tokens?",
                now=self.NOW)

    def test_age_qualified_launchpad_question_rejects(self):
        with self.assertRaises(UnsupportedQuestion):
            parse_question("what are the odds for 48h old pump.fun tokens?", now=self.NOW)

    def test_ordinary_cohort_qualifiers_are_not_launchpads(self):
        for phrase in ("all tokens", "new pools", "meme coins"):
            plan = parse_question(
                f"what are the odds for {phrase} launched yesterday?", now=self.NOW)
            self.assertIsNone(plan["launchpad"])

    def test_underscored_compound_launchpad_counts_once(self):
        plan = parse_question("what are the odds for raydium_launchlab pools?", now=self.NOW)
        self.assertEqual(plan["launchpad"], "raydium-launchlab")


    def test_terminal_period_keeps_launchpad_and_decimal_metric(self):
        plan = parse_question("what are the odds for pump.fun.?", now=self.NOW)
        self.assertEqual(plan["launchpad"], "pump-fun")
        plan = parse_question("what are the odds for pools with price below $1.25.", now=self.NOW)
        self.assertEqual(plan["metric_filters"][0]["value"], 1.25)

    def test_multiword_launchpad_after_launched_on_rejects(self):
        with self.assertRaises(UnsupportedQuestion):
            parse_question("what are the odds for new pools launched on lets bonk?", now=self.NOW)

    def test_month_date_after_launched_on_remains_time_filter(self):
        plan = parse_question(
            "what are the odds for pools launched on november 27 2026?", now=self.NOW)
        self.assertIsNone(plan["launchpad"])
        self.assertEqual(plan["time"]["kind"], "date")

    def test_alias_preposition_and_repeated_nouns_do_not_invalidate(self):
        plan = parse_question("what are the odds on raydium for pools?", now=self.NOW)
        self.assertEqual(plan["launchpad"], "raydium")
        plan = parse_question("what are the odds for pump.fun pools and tokens?", now=self.NOW)
        self.assertEqual(plan["launchpad"], "pump-fun")


    def test_launchpad_after_launched_on_preserves_trailing_filters(self):
        plan = parse_question(
            "what are the odds for pools launched on pump.fun yesterday?", now=self.NOW)
        self.assertEqual(plan["launchpad"], "pump-fun")
        self.assertEqual(plan["time"]["kind"], "date")
        plan = parse_question(
            "what are the odds for pools launched on raydium under 100k mcap?", now=self.NOW)
        self.assertEqual(plan["launchpad"], "raydium")
        self.assertEqual(plan["metric_filters"][0]["metric"], "mcap")

    def test_relative_date_after_launched_on_remains_time_filter(self):
        plan = parse_question("what are the odds for pools launched on today?", now=self.NOW)
        self.assertIsNone(plan["launchpad"])
        self.assertEqual(plan["time"]["kind"], "date")

    def test_age_constraint_rejects_before_postlaunch_launchpad(self):
        with self.assertRaises(UnsupportedQuestion):
            parse_question(
                "what are the odds for 48h old pools launched on pump.fun?", now=self.NOW)


    def test_postlaunch_alias_suffix_and_unsupported_wording_reject(self):
        with self.assertRaises(UnsupportedQuestion):
            parse_question("what are the odds for pools launched on meteora dbc?", now=self.NOW)
        with self.assertRaises(UnsupportedQuestion):
            parse_question("what are the odds for pools launched on pump.fun excluding yesterday?", now=self.NOW)

    def test_postlaunch_custom_and_alias_conjunction_rejects(self):
        with self.assertRaises(UnsupportedQuestion):
            parse_question("what are the odds for pools launched on meteora-dbc and pump.fun?", now=self.NOW)

    def test_metric_first_filter_after_postlaunch_custom_is_allowed(self):
        plan = parse_question(
            "what are the odds for pools launched on testpad mcap under $100k?", now=self.NOW)
        self.assertEqual(plan["launchpad"], "testpad")
        self.assertEqual(plan["metric_filters"][0]["metric"], "mcap")


    def test_symbolic_metric_operator_fails_closed(self):
        with self.assertRaises(UnsupportedQuestion):
            parse_question(
                "what are the odds for pools launched on testpad market cap ≥ $100k?",
                now=self.NOW)

    def test_spelled_and_spaced_supported_outcome_durations_are_allowed(self):
        for phrase in ("seven days", "one week", "24 h", "7 d"):
            plan = parse_question(
                f"what is the death rate at {phrase} for pools?", now=self.NOW)
            self.assertIn(plan["outcome"], {"dead_24h", "dead_7d"})


    def test_spelled_and_spaced_duration_birth_windows_parse(self):
        plan = parse_question(
            "how many pools launched in the last seven days?", now=self.NOW)
        self.assertEqual(plan["time"]["kind"], "rolling")
        plan = parse_question(
            "how many pools launched in the last 24 h?", now=self.NOW)
        self.assertEqual(plan["time"]["kind"], "rolling")

    def test_unsupported_spelled_death_horizon_fails_closed(self):
        with self.assertRaises(UnsupportedQuestion):
            parse_question("what is the death rate at seven hours for pools?", now=self.NOW)


    def test_cohort_clause_before_death_or_multiple_horizon_parses(self):
        plan = parse_question("what is the death rate for pools at two days?", now=self.NOW)
        self.assertEqual(plan["outcome"], "dead_48h")
        plan = parse_question("what is the 2x rate for pools at 24h?", now=self.NOW)
        self.assertEqual(plan["outcome"], "reached_2x_24h")

    def test_birth_window_does_not_reverse_death_horizon(self):
        plan = parse_question("how many pools launched in the last two days died?", now=self.NOW)
        self.assertEqual(plan["outcome"], "dead_24h")
        self.assertEqual(plan["time"]["kind"], "rolling")

    def test_volume_duration_is_not_birth_window(self):
        plan = parse_question(
            "what are the odds for pools with last 24h volume above $10k?", now=self.NOW)
        self.assertIsNone(plan["time"])
        self.assertEqual(plan["metric_filters"][0]["metric"], "volume")

    def test_compound_or_ranged_birth_windows_reject(self):
        for question in (
                "how many pools launched in the last seven to ten days?",
                "how many pools launched in the past 2d 12h?",
                "how many pools launched in the past 2 days 12 hours died at 48h?"):
            with self.assertRaises(UnsupportedQuestion, msg=question):
                parse_question(question, now=self.NOW)


    def test_launched_rolling_window_can_share_volume_duration(self):
        plan = parse_question(
            "how many pools launched in the last 24h volume above $10k?", now=self.NOW)
        self.assertEqual(plan["time"]["kind"], "rolling")
        self.assertEqual(plan["metric_filters"][0]["metric"], "volume")

    def test_cumulative_death_with_cohort_clause_rejects(self):
        with self.assertRaises(UnsupportedQuestion):
            parse_question("what is the death rate for pools within 48h?", now=self.NOW)

    def test_birth_window_can_precede_death_checkpoint(self):
        plan = parse_question("what is the last two days 48h death rate?", now=self.NOW)
        self.assertEqual(plan["outcome"], "dead_48h")
        self.assertEqual(plan["time"]["kind"], "rolling")


    def test_solana_asset_or_chain_wording_fails_closed(self):
        for question in (
                "will solana reach 2x?",
                "what are the odds the solana token reaches 2x?",
                "how many solana token pools launched yesterday?"):
            with self.assertRaises(UnsupportedQuestion, msg=question):
                parse_question(question, now=self.NOW)
        plan = parse_question("what are the odds for pancakeswap-v3-solana pools?", now=self.NOW)
        self.assertEqual(plan["launchpad"], "pancakeswap-v3-solana")
        plan = parse_question("what are the odds for pancakeswap_v3_solana pools?", now=self.NOW)
        self.assertEqual(plan["launchpad"], "pancakeswap-v3-solana")
        with self.assertRaises(UnsupportedQuestion):
            parse_question("how many solana-based pools launched yesterday?", now=self.NOW)
        with self.assertRaises(UnsupportedQuestion):
            parse_question("how many solana-only pools launched yesterday?", now=self.NOW)
        plan = parse_question("what are the odds for solana-based-pad pools?", now=self.NOW)
        self.assertEqual(plan["launchpad"], "solana-based-pad")
        plan = parse_question("what are the odds for solana.fun pools?", now=self.NOW)
        self.assertEqual(plan["launchpad"], "solana-fun")

    def test_user_launchpad_yesterday_example_parses(self):
        plan = parse_question(
            "what are the odds for pump.fun tokens launched yesterday?",
            now=self.NOW)
        self.assertEqual(plan["kind"], "cohort_rate")
        self.assertEqual(plan["outcome"], "dead_24h")
        self.assertEqual(plan["launchpad"], "pump-fun")
        self.assertEqual(plan["time"]["start"], "2026-12-04T00:00:00Z")
        self.assertEqual(plan["time"]["end"], "2026-12-05T00:00:00Z")

    def test_abbreviated_hours_in_birth_windows(self):
        plan = parse_question(
            "what is the death rate at exactly 48 hrs for pools launched in the last 24 hrs?",
            now=self.NOW)
        self.assertEqual(plan["outcome"], "dead_48h")
        self.assertEqual(plan["time"]["kind"], "rolling")
        self.assertEqual(plan["time"]["start"], "2026-12-04T12:00:00Z")

    def test_death_horizon_ignores_dates_and_volume_windows(self):
        plan = parse_question(
            "what is the death rate at 24h for pools with 24 hours volume above $10k on 5 december 2026?",
            now=self.NOW)
        self.assertEqual(plan["outcome"], "dead_24h")
        self.assertEqual(plan["metric_filters"][0]["column"], "vol_h24_usd")

    def test_reverse_metric_filter_and_explicit_date(self):
        plan = parse_question(
            "what is the death rate at 24h for raydium pools with mcap below $2m on 2026-11-27?",
            now=self.NOW)
        self.assertEqual(plan["outcome"], "dead_24h")
        self.assertEqual(plan["launchpad"], "raydium")
        self.assertEqual(plan["metric_filters"][0]["value"], 2_000_000.0)
        self.assertEqual(plan["time"]["start"], "2026-11-27T00:00:00Z")

    def test_unsupported_question_fails_closed(self):
        with self.assertRaises(UnsupportedQuestion):
            parse_question("which wallets sniped the most tokens?", now=self.NOW)

    def test_ambiguous_rankings_fail_closed(self):
        for question in (
                "what is the lowest death rate for pump.fun tokens?",
                "which launchpad has the lowest dead@24h for pump.fun tokens?"):
            with self.assertRaises(UnsupportedQuestion, msg=question):
                parse_question(question, now=self.NOW)

    def test_unsupported_outcomes_fail_closed(self):
        for question in (
                "what is the death rate at 72h for pump.fun pools?",
                "what share of pump.fun pools died within 24 hours?",
                "what share of pump.fun tokens died at 24h and reached 2x by 7d?",
                "how many dead pools within 48 hours?",
                "what is the death rate in 1 week volume below $100k?",
                "what is the death rate in 1 month volume below $100k?",
                "how many 3x tokens?",
                "what is the 24h death rate for 3x tokens?",
                "what share of pump.fun pools died by 24h?",
                "what share of pump.fun pools died in the first 24 hours?",
                "what is the 72h death rate for pump.fun pools?",
                "what is the death rate at 2 weeks for pump.fun pools?",
                "what is the 2 week death rate for pump.fun pools?",
                "what is the 5x rate by 3 weeks for pump.fun pools?",
                "what share first reached 2x at exactly 24 hours?",
                "what is the 48h 2x rate for pump.fun pools?",
                "what is the 5x by 24h rate for pump.fun pools?",
                "what is the liquidity-lock rate for pump.fun pools?",
                "what is the rug rate for pump.fun pools?",
                "how often do pools hit both 2x and 5x by seven days?"):
            with self.assertRaises(UnsupportedQuestion, msg=question):
                parse_question(question, now=self.NOW)

    def test_exact_outcome_timing_is_not_a_metric_filter(self):
        for hours, outcome in ((24, "dead_24h"), (48, "dead_48h")):
            plan = parse_question(
                f"what is the death rate at exactly {hours} hours for pump.fun pools?",
                now=self.NOW)
            self.assertEqual(plan["outcome"], outcome)
            self.assertEqual(plan["metric_filters"], [])
        plan = parse_question("what is the death rate at exactly 1 week for pump.fun pools?",
                              now=self.NOW)
        self.assertEqual(plan["outcome"], "dead_7d")
        with self.assertRaises(UnsupportedQuestion):
            parse_question(
                "what is the death rate at exactly 24 hours for pools with mcap exactly $100k?",
                now=self.NOW)

    def test_one_week_is_the_supported_seven_day_death_outcome(self):
        for question in ("what is the death rate at 1 week for pump.fun pools?",
                         "what is the 1 week death rate for pump.fun pools?"):
            plan = parse_question(question, now=self.NOW)
            self.assertEqual(plan["outcome"], "dead_7d", question)

    def test_mortality_is_a_death_outcome(self):
        plan = parse_question("what is the mortality rate at 48h for pump.fun pools?",
                              now=self.NOW)
        self.assertEqual(plan["outcome"], "dead_48h")
        plan = parse_question("what is the mortality rate at 48 hrs for pump.fun pools?",
                              now=self.NOW)
        self.assertEqual(plan["outcome"], "dead_48h")

    def test_one_day_volume_is_the_stored_24h_metric(self):
        plan = parse_question("what are the odds for pump.fun tokens with 1d volume over $10k?",
                              now=self.NOW)
        self.assertEqual(plan["metric_filters"][0]["column"], "vol_h24_usd")
        self.assertEqual(plan["metric_filters"][0]["column"], "vol_h24_usd")

    def test_after_launch_outcome_window_is_not_a_birth_filter(self):
        plan = parse_question(
            "what is the 2x rate within 24 hours after launch for pump.fun pools?",
            now=self.NOW)
        self.assertEqual(plan["outcome"], "reached_2x_24h")
        plan = parse_question(
            "what is the 2x rate 24 hours after launch for pump.fun pools?",
            now=self.NOW)
        self.assertEqual(plan["outcome"], "reached_2x_24h")
        self.assertIsNone(plan["time"])

    def test_metric_and_birth_windows_do_not_change_multiple_horizon(self):
        for question in (
                "what is the 2x rate for pools with 24h volume above $10k?",
                "what is the 2x rate at 24h volume below $100k?",
                "what is the 2x rate for pools launched in the last 24 hours?"):
            plan = parse_question(question, now=self.NOW)
            self.assertEqual(plan["outcome"], "reached_2x_7d", question)
        for question in ("what is the 2x by 24h rate for pump.fun pools?",
                         "what is the 2x rate at 24h for pump.fun pools?",
                         "what is the 24h 2x rate for pump.fun pools?"):
            plan = parse_question(question, now=self.NOW)
            self.assertEqual(plan["outcome"], "reached_2x_24h", question)

    def test_that_most_often_is_a_comparison_word(self):
        plan = parse_question("which launchpad has pools that most often reach 2x?",
                              now=self.NOW)
        self.assertEqual(plan["kind"], "launchpad_comparison")
        self.assertEqual(plan["direction"], "desc")

    def test_conjoined_metric_filters_before_launchpad_are_allowed(self):
        cases = (
            ("what are the odds for pools with mcap under 100k and volume above 10k for pump.fun tokens?", 2),
            ("what are the odds for pools with reserve above 10k and price below 1 for pump.fun tokens?", 2),
            ("what are the odds for pools with mcap under 100k and 1d volume above 10k USD for pump.fun tokens?", 2),
            ("what are the odds for pools with mcap under 100k and 24 hours volume above 10k for pump.fun tokens?", 2),
            ("what are the odds for pools with mcap under 100k and with volume above 10k for pump.fun tokens?", 2),
            ("what are the odds for pools under $100k mcap and for pump.fun tokens?", 1),
        )
        for question, filter_count in cases:
            plan = parse_question(question, now=self.NOW)
            self.assertEqual(plan["launchpad"], "pump-fun", question)
            self.assertEqual(len(plan["metric_filters"]), filter_count, question)

    def test_nonfinite_metric_filters_fail_closed(self):
        with self.assertRaises(UnsupportedQuestion):
            parse_question(
                "what are the odds for pools with mcap over " + "9" * 400 + "?",
                now=self.NOW)

    def test_parenthesized_comma_amount_is_not_truncated(self):
        plan = parse_question(
            "what are the odds for pools with mcap under $100,000?",
            now=self.NOW)
        self.assertEqual(plan["metric_filters"][0]["value"], 100000.0)

    def test_trailing_comma_after_amount_is_sentence_punctuation(self):
        for question in (
                "what are the odds for pools with mcap under $100k, for pump.fun tokens?",
                "what are the odds for pools with mcap under $1.25, for pump.fun tokens?"):
            plan = parse_question(question, now=self.NOW)
            expected = 100000.0 if "100k" in question else 1.25
            self.assertEqual(plan["metric_filters"][0]["value"], expected, question)

    def test_percentage_metric_thresholds_fail_closed(self):
        with self.assertRaises(UnsupportedQuestion):
            parse_question(
                "what are the odds for pools with liquidity below 10% of market cap?",
                now=self.NOW)

    def test_time_qualified_nonvolume_metrics_fail_closed(self):
        for question in (
                "what are the odds for pools under $100k 7d market cap?",
                "what are the odds for pump.fun tokens with above $10k 48h liquidity?"):
            with self.assertRaises(UnsupportedQuestion, msg=question):
                parse_question(question, now=self.NOW)

    def test_reimport_invalidates_stale_feature_and_outcome_rows(self):
        with tempfile.TemporaryDirectory() as td:
            registry = os.path.join(td, "registry.db")
            ndjson = os.path.join(td, "pools.ndjson")
            candles = hourly(BIRTH, 100)
            record = {"address": "refresh-pool", "dex": "pump-fun",
                      "created_at": iso(BIRTH), "candles": candles}
            with open(ndjson, "w") as f:
                f.write(json.dumps(record) + "\n")
            con = sqlite3.connect(registry)
            import_ndjson(con, ndjson, iso(BIRTH + 150 * HOUR))
            build_missing(con)
            self.assertGreater(con.execute(
                "SELECT COUNT(*) FROM pool_outcomes").fetchone()[0], 0)
            import_ndjson(con, ndjson, iso(BIRTH + 150 * HOUR))
            self.assertGreater(con.execute(
                "SELECT COUNT(*) FROM pool_features").fetchone()[0], 0)
            import_ndjson(con, ndjson, iso(BIRTH + 151 * HOUR))
            self.assertEqual(con.execute(
                "SELECT COUNT(*) FROM pool_features").fetchone()[0], 0)
            build_missing(con)
            import_ndjson(con, ndjson, iso(BIRTH + 150 * HOUR))
            self.assertGreater(con.execute(
                "SELECT COUNT(*) FROM pool_features").fetchone()[0], 0)
            self.assertGreater(con.execute(
                "SELECT COUNT(*) FROM pool_outcomes").fetchone()[0], 0)
            con.close()


    def test_older_pull_does_not_overwrite_newer_candle_series(self):
        with tempfile.TemporaryDirectory() as td:
            registry = os.path.join(td, "registry.db")
            ndjson = os.path.join(td, "pools.ndjson")
            candles = hourly(BIRTH, 100)
            record = {"address": "merge-pool", "dex": "pump-fun",
                      "created_at": iso(BIRTH), "candles": candles}
            with open(ndjson, "w") as f:
                f.write(json.dumps(record) + "\n")
            con = sqlite3.connect(registry)
            import_ndjson(con, ndjson, iso(BIRTH + 151 * HOUR))
            older = [list(c) for c in candles]
            older[10][5] = 999999.0
            record["candles"] = older
            with open(ndjson, "w") as f:
                f.write(json.dumps(record) + "\n")
            import_ndjson(con, ndjson, iso(BIRTH + 150 * HOUR))
            stored = con.execute(
                "SELECT volume FROM ohlcv_candles WHERE pool_address=? ORDER BY ts LIMIT 1 OFFSET 10",
                ("merge-pool",)).fetchone()[0]
            self.assertEqual(stored, candles[10][5])
            self.assertEqual(con.execute(
                "SELECT obs_end FROM pool_cohort WHERE address=?",
                ("merge-pool",)).fetchone()[0], iso(BIRTH + 151 * HOUR))
            record["candles"] = candles[20:]
            with open(ndjson, "w") as f:
                f.write(json.dumps(record) + "\n")
            import_ndjson(con, ndjson, iso(BIRTH + 152 * HOUR))
            rows = con.execute(
                "SELECT ts, volume FROM ohlcv_candles WHERE pool_address=? ORDER BY ts",
                ("merge-pool",)).fetchall()
            self.assertEqual(len(rows), 100)
            self.assertEqual(rows[0][0], candles[0][0])
            con.close()


    def write_import_record(self, path, address, created, candles, dex="pump-fun"):
        with open(path, "w") as f:
            f.write(json.dumps({"address": address, "dex": dex,
                                "created_at": created, "candles": candles}) + "\n")

    def test_mixed_interval_reread_replaces_complete_history(self):
        with tempfile.TemporaryDirectory() as td:
            registry = os.path.join(td, "registry.db")
            ndjson = os.path.join(td, "pools.ndjson")
            self.write_import_record(ndjson, "mixed-pool", iso(BIRTH), hourly(BIRTH, 100))
            con = sqlite3.connect(registry)
            import_ndjson(con, ndjson, iso(BIRTH + 151 * HOUR))
            quarter = []
            price = 1e-6
            for i in range(100):
                quarter.append([BIRTH + i * 900, price, price, price, price, 100.0])
            self.write_import_record(ndjson, "mixed-pool", iso(BIRTH), quarter)
            import_ndjson(con, ndjson, iso(BIRTH + 152 * HOUR))
            rows = con.execute(
                "SELECT ts FROM ohlcv_candles WHERE pool_address=? ORDER BY ts",
                ("mixed-pool",)).fetchall()
            self.assertEqual(len(rows), 100)
            self.assertEqual(rows[1][0] - rows[0][0], 900)
            con.close()

    def test_truncated_mixed_interval_reread_fails_closed(self):
        with tempfile.TemporaryDirectory() as td:
            registry = os.path.join(td, "registry.db")
            ndjson = os.path.join(td, "pools.ndjson")
            self.write_import_record(ndjson, "mixed-pool", iso(BIRTH), hourly(BIRTH, 100))
            con = sqlite3.connect(registry)
            import_ndjson(con, ndjson, iso(BIRTH + 151 * HOUR))
            quarter = [[BIRTH + (i + 1) * 900, 1e-6, 1e-6, 1e-6, 1e-6, 100.0]
                       for i in range(1000)]
            quarter[500] = quarter[500][:5]
            self.write_import_record(ndjson, "mixed-pool", iso(BIRTH), quarter)
            import_ndjson(con, ndjson, iso(BIRTH + 152 * HOUR))
            self.assertEqual(con.execute(
                "SELECT COUNT(*) FROM ohlcv_candles WHERE pool_address=?",
                ("mixed-pool",)).fetchone()[0], 100)
            self.assertEqual(con.execute(
                "SELECT obs_end FROM pool_cohort WHERE address=?",
                ("mixed-pool",)).fetchone()[0], iso(BIRTH + 151 * HOUR))
            con.close()

    def test_older_gap_fill_is_rebuilt_by_backfill_file(self):
        with tempfile.TemporaryDirectory() as td:
            registry = os.path.join(td, "registry.db")
            newer = os.path.join(td, "newer.ndjson")
            older = os.path.join(td, "older.ndjson")
            full = hourly(BIRTH, 100)
            gapped = full[:5] + full[6:]
            self.write_import_record(newer, "gap-pool", iso(BIRTH), gapped)
            con = sqlite3.connect(registry)
            import_ndjson(con, newer, iso(BIRTH + 151 * HOUR))
            build_missing(con)
            self.write_import_record(older, "gap-pool", iso(BIRTH), full)
            import_ndjson(con, older, iso(BIRTH + 150 * HOUR))
            self.assertEqual(con.execute(
                "SELECT COUNT(*) FROM pool_outcomes WHERE address=?",
                ("gap-pool",)).fetchone()[0], 0)
            build_missing(con, rebuild_file="older.ndjson")
            self.assertGreater(con.execute(
                "SELECT COUNT(*) FROM pool_outcomes WHERE address=?",
                ("gap-pool",)).fetchone()[0], 0)
            con.close()

    def test_max_calendar_date_fails_closed(self):
        with self.assertRaises(UnsupportedQuestion):
            parse_question("what are the odds for tokens on 9999-12-31?", now=self.NOW)

    def test_date_before_launchpad_is_not_a_second_launchpad(self):
        plan = parse_question(
            "what are the odds for tokens born on 2026-11-24 for pump.fun tokens?",
            now=self.NOW)
        self.assertEqual(plan["launchpad"], "pump-fun")
        self.assertEqual(plan["time"]["kind"], "date")

    def test_custom_launched_on_date_preserves_time_filter(self):
        plan = parse_question(
            "what are the odds for stonkfun-launched-on 2026-11-24 tokens?",
            now=self.NOW)
        self.assertEqual(plan["launchpad"], "stonkfun")
        self.assertEqual(plan["time"]["start"], "2026-11-24T00:00:00Z")

    def test_spaced_thousands_separator_fails_closed(self):
        with self.assertRaises(UnsupportedQuestion):
            parse_question(
                "what are the odds for pools with mcap under $100, 000?",
                now=self.NOW)

    def test_confidence_interval_wording_is_not_a_metric_threshold(self):
        plan = parse_question(
            "what is the dead@24h rate with a 95% confidence interval?",
            now=self.NOW)
        self.assertEqual(plan["outcome"], "dead_24h")
        with self.assertRaises(UnsupportedQuestion):
            parse_question(
                "what is the dead@24h rate with a 90% confidence interval?",
                now=self.NOW)

    def test_comma_form_month_date_is_not_a_malformed_amount(self):
        plan = parse_question(
            "what are the odds for tokens launched on november 27, 2026?",
            now=self.NOW)
        self.assertEqual(plan["time"]["start"], "2026-11-27T00:00:00Z")

    def test_singular_article_is_not_a_launchpad(self):
        plan = parse_question(
            "what are the odds for a token launched yesterday?",
            now=self.NOW)
        self.assertIsNone(plan["launchpad"])
        self.assertEqual(plan["time"]["label"], "born yesterday (UTC)")

    def test_joined_pool_nouns_do_not_corrupt_launchpad(self):
        plan = parse_question(
            "what are the odds for stonkfun pools and tokens?",
            now=self.NOW)
        self.assertEqual(plan["launchpad"], "stonkfun")

    def test_hyphenated_launchpad_does_not_use_token_as_pool_noun(self):
        plan = parse_question(
            "what are the odds for a token-mill pool?",
            now=self.NOW)
        self.assertEqual(plan["launchpad"], "token-mill")

    def test_suffixed_spaced_thousands_separator_fails_closed(self):
        with self.assertRaises(UnsupportedQuestion):
            parse_question(
                "what are the odds for pools with mcap under $1, 000k?",
                now=self.NOW)

    def test_em_dash_after_token_noun_preserves_launchpad(self):
        plan = parse_question(
            "what are the odds for testpad tokens—today?",
            now=self.NOW)
        self.assertEqual(plan["launchpad"], "testpad")

    def test_en_dash_inside_names_and_dates_is_a_hyphen(self):
        plan = parse_question(
            "what are the odds for raydium–launchlab tokens on 2026–11–24?",
            now=self.NOW)
        self.assertEqual(plan["launchpad"], "raydium-launchlab")
        self.assertEqual(plan["time"]["start"], "2026-11-24T00:00:00Z")

    def test_en_dash_sentence_punctuation_remains_a_separator(self):
        plan = parse_question(
            "what are the odds for testpad tokens–today?",
            now=self.NOW)
        self.assertEqual(plan["launchpad"], "testpad")
        self.assertEqual(plan["time"]["label"], "born today (UTC)")

    def test_en_dash_compound_launchpads_stay_joined(self):
        for question, launchpad in (
                ("what are the odds for meteora–damm–v2 pools?", "meteora-damm-v2"),
                ("what are the odds for a token–mill pool?", "token-mill")):
            plan = parse_question(question, now=self.NOW)
            self.assertEqual(plan["launchpad"], launchpad, question)

    def test_dashed_metric_ranges_fail_closed(self):
        with self.assertRaises(UnsupportedQuestion):
            parse_question(
                "what are the odds for pools with mcap under $100k–$1m?",
                now=self.NOW)

    def test_raydium_launchlab_is_not_collapsed_to_raydium(self):
        plan = parse_question(
            "what are the odds for raydium launchlab pools?",
            now=self.NOW)
        self.assertEqual(plan["launchpad"], "raydium-launchlab")
        with self.assertRaises(UnsupportedQuestion):
            parse_question(
                "what are the odds for raydium and raydium launchlab tokens?",
                now=self.NOW)

    def test_bracketed_metric_filter_is_sentence_punctuation(self):
        plan = parse_question(
            "what are the odds for pools with [price below $1]?",
            now=self.NOW)
        self.assertEqual(plan["metric_filters"][0]["value"], 1.0)

    def test_underscore_launchpad_does_not_use_token_as_pool_noun(self):
        plan = parse_question(
            "what are the odds for a token_mill pool?",
            now=self.NOW)
        self.assertEqual(plan["launchpad"], "token-mill")

    def test_articles_and_quantifiers_do_not_duplicate_aliases(self):
        for question, launchpad in (
                ("what are the odds for an orca pool?", "orca"),
                ("what are the odds for all pump.fun tokens?", "pump-fun")):
            plan = parse_question(question, now=self.NOW)
            self.assertEqual(plan["launchpad"], launchpad, question)

    def test_shared_noun_custom_launchpad_conjunction_fails_closed(self):
        with self.assertRaises(UnsupportedQuestion):
            parse_question(
                "what are the odds for testpad and otherpad tokens?",
                now=self.NOW)

    def test_arithmetic_amounts_fail_closed(self):
        with self.assertRaises(UnsupportedQuestion):
            parse_question(
                "what are the odds for pools with price below $1/2?",
                now=self.NOW)

    def test_meme_descriptor_is_not_part_of_launchpad(self):
        plan = parse_question(
            "what are the odds for pump.fun meme coins?",
            now=self.NOW)
        self.assertEqual(plan["launchpad"], "pump-fun")

    def test_outcome_words_before_launchpad_fail_closed(self):
        with self.assertRaises(UnsupportedQuestion):
            parse_question(
                "what are the odds for 48h dead pump.fun tokens?",
                now=self.NOW)

    def test_nonusd_currency_symbols_fail_closed(self):
        with self.assertRaises(UnsupportedQuestion):
            parse_question(
                "what are the odds for pools with mcap below 100k€?",
                now=self.NOW)

    def test_comma_before_volume_filter_is_sentence_punctuation(self):
        plan = parse_question(
            "what are the odds for pools with mcap under $100k, 24h volume above $10k?",
            now=self.NOW)
        self.assertEqual(len(plan["metric_filters"]), 2)

    def test_dash_before_duration_clause_is_sentence_punctuation(self):
        plan = parse_question(
            "what are the odds for pools with mcap under $100k - 24h volume above $10k?",
            now=self.NOW)
        self.assertEqual(len(plan["metric_filters"]), 2)

    def test_metric_operator_words_do_not_reverse_comparison(self):
        plan = parse_question(
            "which launchpad has the lowest dead@24h for tokens with mcap at most $100k?",
            now=self.NOW)
        self.assertEqual(plan["direction"], "asc")
        plan = parse_question(
            "which launchpad has the lowest dead@24h for tokens with mcap at least $100k?",
            now=self.NOW)
        self.assertEqual(plan["direction"], "asc")

    def test_compound_launchpad_names_and_pumpswap_registry_key(self):
        plan = parse_question("what are the odds for raydium-launchlab tokens?",
                              now=self.NOW)
        self.assertEqual(plan["launchpad"], "raydium-launchlab")
        plan = parse_question("what are the odds for pumpswap tokens?",
                              now=self.NOW)
        self.assertEqual(plan["launchpad"], "pumpswap")
        plan = parse_question("what are the odds for pump.fun-launched tokens?",
                              now=self.NOW)
        self.assertEqual(plan["launchpad"], "pump-fun")
        plan = parse_question("what are the odds for pump.fun-launched-on 2026-11-24 tokens?",
                              now=self.NOW)
        self.assertEqual(plan["time"]["start"], "2026-11-24T00:00:00Z")
        plan = parse_question("what are the odds of pump.fun-launched tokens?",
                              now=self.NOW)
        self.assertEqual(plan["launchpad"], "pump-fun")
        plan = parse_question("what are the odds for pump.swap-launched tokens?",
                              now=self.NOW)
        self.assertEqual(plan["launchpad"], "pumpswap")
        plan = parse_question("what is the 2x rate for dead-cat tokens?",
                              now=self.NOW)
        self.assertEqual(plan["launchpad"], "dead-cat")
        self.assertEqual(plan["outcome"], "reached_2x_7d")
        plan = parse_question("how many dead-2x tokens?", now=self.NOW)
        self.assertEqual(plan["launchpad"], "dead-2x")
        self.assertFalse(plan["outcome_explicit"])
        plan = parse_question("how many dead-2x tokens died at 24h?", now=self.NOW)
        self.assertEqual(plan["launchpad"], "dead-2x")
        self.assertTrue(plan["outcome_explicit"])
        plan = parse_question("how many liquidity-locked-pad tokens?", now=self.NOW)
        self.assertEqual(plan["launchpad"], "liquidity-locked-pad")

    def test_custom_launchpad_in_count_question(self):
        plan = parse_question("how many testpad tokens launched yesterday?",
                              now=self.NOW)
        self.assertEqual(plan["kind"], "cohort_count")
        self.assertEqual(plan["launchpad"], "testpad")
        for question in ("how many tokens launched yesterday?",
                         "how many new tokens launched yesterday?"):
            plan = parse_question(question, now=self.NOW)
            self.assertIsNone(plan["launchpad"], question)

    def test_unrepresentable_constraints_fail_closed(self):
        for question in (
                "what are the odds for pump.fun tokens with holders above 100?",
                "what are the odds for pump.fun tokens with holders >= 100?",
                "what are the odds for pump.fun tokens launched today and yesterday?",
                "what are the odds for pump.fun and pumpswap tokens?",
                "what share of pools are dead at both 24 hours and 48 hours?",
                "what share of pools are dead at 24h and 48h?",
                "what share of pools are dead at 24h and 48 hrs?",
                "what share of pools are dead at both 24 hours and seven days?",
                "what are the odds for pump.fun and raydium-launchlab tokens?",
                "what are the odds for pump.fun tokens and for raydium-launchlab tokens?",
                "what are the odds for pump.fun tokens and for testpad tokens?",
                "what are the odds for pump.fun tokens and on testpad tokens?",
                "what are the odds for pump.fun tokens launched today and in the last 24 hours?",
                "what are the odds for pump.fun tokens launched in the last 30 days and before 2026-01-01?",
                "what are the odds for pump.fun tokens launched in the last 30 days and 2 days ago?",
                "what are the odds for pump.fun tokens launched on december 5?",
                "what are the odds for pump.fun tokens launched on 5 december?",
                "what are the odds for pump.fun tokens launched on 2026-12?",
                "what are the odds for tokens launched after launchpad migration?",
                "what is the 2x rate 48 hours after launch for pump.fun pools?",
                "what is the death rate at approximately 48 hours for pump.fun pools?",
                "what are the odds for pump.fun tokens with price exactly 1SOL?",
                "what is the 2x rate at 48h volume below $100k?",
                "what are the odds for pump.fun tokens launched last week?",
                "what are the odds for pump.fun tokens launched in the last 2 weeks?",
                "how many pools have exactly 24 hrs of trading history?",
                "how many pools have mcap under $100k and liquidity locked in their pools?",
                "what are the odds for liquidity locked tokens?",
                "what are the odds for pump.fun tokens launched 2 days ago?",
                "what are the odds for pump.fun tokens with mcap between $100k and $1m?",
                "what are the odds for pump.fun tokens with mcap exactly $100k?",
                "what are the odds for pump.fun tokens with mcap under $100k or over $1m?"):
            with self.assertRaises(UnsupportedQuestion, msg=question):
                parse_question(question, now=self.NOW)


class TestAskFixture(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp()
        cls.addClassCleanup(shutil.rmtree, cls.tmp, ignore_errors=True)
        cls.db = os.path.join(cls.tmp, "registry.db")
        build_fixture(cls.db)
        cls.rows = fixture_rows(cls.db)

    def test_stored_labels_match_engine_dead_at(self):
        con = sqlite3.connect(f"file:{self.db}?mode=ro", uri=True)
        try:
            stored = dict(con.execute(
                "SELECT address, value FROM pool_outcomes"
                " WHERE outcome='dead_24h' AND observable=1").fetchall())
        finally:
            con.close()
        self.assertEqual(len(stored), len(self.rows))
        for row in self.rows:
            engine_value = int(features.dead_at(
                row["candles"], row["birth"], 24 * HOUR))
            self.assertEqual(stored[row["address"]], engine_value,
                             row["address"])

    def test_cohort_rate_matches_direct_engine_computation(self):
        q = (f"what are the odds for pump.fun tokens under $100k mcap "
             f"launched on {DAY0}?")
        payload = answer_question(self.db, q, now=datetime(2026, 12, 5))
        expected_dead, expected_n = expected_dead24(
            self.rows,
            lambda r: r["dex"] == "pump-fun" and r["mcap"] < 100_000
            and r["created_at"].startswith(DAY0))
        result = payload["result"]
        self.assertEqual((result["successes"], result["n"]),
                         (expected_dead, expected_n))
        self.assertEqual(expected_n, 2)
        self.assertEqual(expected_dead, 1)
        self.assertAlmostEqual(result["p"], expected_dead / expected_n)
        self.assertIn("N=2", payload["answer"])
        self.assertIn("pool_outcomes", payload["query"]["sql"])
        self.assertNotIn("50,000", payload["query"]["sql"])   # values are parameterized

    def test_launchpad_comparison_matches_direct_engine_computation(self):
        payload = answer_question(
            self.db,
            "which launchpad has the lowest dead@24h for tokens under $100k mcap?",
            now=datetime(2026, 12, 5))
        rows = {r["launchpad"]: r for r in payload["result"]["rows"]}
        for dex in ("pump-fun", "testpad"):
            dead, n = expected_dead24(
                self.rows, lambda r, dex=dex: r["dex"] == dex and r["mcap"] < 100_000)
            self.assertEqual((rows[dex]["successes"], rows[dex]["n"]), (dead, n))
        self.assertEqual(payload["result"]["winner"]["launchpad"], "testpad")
        self.assertEqual(payload["result"]["winner"]["p"], 0.0)

    def test_no_data_is_plainly_answered(self):
        payload = answer_question(
            self.db, "what are the odds for pump.fun tokens launched yesterday?",
            now=datetime(2026, 12, 5, 12))
        self.assertEqual(payload["result"]["n"], 0)
        self.assertIn("cannot be answered", payload["answer"])
        self.assertIsNone(payload["result"]["p"])

    def test_registry_error_does_not_expose_paths_or_sqlite_details(self):
        missing = os.path.join(self.tmp, "missing", "registry.db")
        svc = web_service.CardService(
            missing, cache_dir=os.path.join(self.tmp, "ask-missing-cache"),
            key_file=os.path.join(self.tmp, "no-such-key"))
        payload, status = svc.ask("what are the odds for pump.fun tokens?")
        self.assertEqual(status, 503)
        self.assertEqual(payload["error"], "cohort_unavailable")
        self.assertNotIn(missing, payload["detail"])
        self.assertNotIn("sqlite", payload["detail"].lower())

    def test_outcome_qualified_count(self):
        out = answer_question(
            self.db, "how many pump.fun tokens died at 24h?", now=datetime(2026, 12, 5))
        self.assertEqual(out["result"]["successes"], 1)
        self.assertEqual(out["result"]["n"], 3)
        self.assertIn("1 of 3", out["answer"])
        self.assertIn("pool_outcomes", out["query"]["source_tables"])

    def test_outcome_count_does_not_treat_outcome_as_launchpad(self):
        out = answer_question(
            self.db, "how many dead pools at 24h?", now=datetime(2026, 12, 5))
        self.assertIsNone(out["parsed"]["launchpad"])
        self.assertEqual(out["result"]["successes"], 1)
        self.assertEqual(out["result"]["n"], 5)
        plan = parse_question("how many dead pools at 48h?", now=datetime(2026, 12, 5))
        self.assertEqual(plan["outcome"], "dead_48h")

    def test_volume_window_is_not_a_death_horizon(self):
        plan = parse_question(
            "what is the death rate in 24h volume below $100k?",
            now=datetime(2026, 12, 5))
        self.assertEqual(plan["outcome"], "dead_24h")
        self.assertEqual(plan["metric_filters"][0]["column"], "vol_h24_usd")


    def test_missing_outcome_rows_are_reported_separately(self):
        with tempfile.TemporaryDirectory() as td:
            db = os.path.join(td, "registry.db")
            shutil.copy(self.db, db)
            con = sqlite3.connect(db)
            con.execute("DELETE FROM pool_outcomes WHERE address=? AND outcome=?",
                        ("pa", "dead_24h"))
            con.commit()
            con.close()
            payload = answer_question(
                db, "what are the odds for pump.fun tokens?", now=datetime(2026, 12, 5))
            self.assertEqual(payload["result"]["matched"], 3)
            self.assertEqual(payload["result"]["n"], 2)
            self.assertEqual(payload["result"]["missing_labels"], 1)
            self.assertEqual(payload["result"]["censored"], 0)
            self.assertIn("no stored outcome label", payload["answer"])


    def test_no_data_answer_discloses_missing_labels(self):
        with tempfile.TemporaryDirectory() as td:
            db = os.path.join(td, "registry.db")
            shutil.copy(self.db, db)
            con = sqlite3.connect(db)
            con.execute("DELETE FROM pool_outcomes WHERE outcome=? AND address IN (?,?,?)",
                        ("dead_24h", "pa", "pb", "pc"))
            con.commit()
            con.close()
            payload = answer_question(
                db, "what are the odds for pump.fun tokens?", now=datetime(2026, 12, 5))
            self.assertEqual(payload["result"]["n"], 0)
            self.assertEqual(payload["result"]["missing_labels"], 3)
            self.assertIn("no stored outcome label", payload["answer"])

    def test_count_query(self):
        payload = answer_question(
            self.db, f"how many pump.fun tokens launched on {DAY0}?",
            now=datetime(2026, 12, 5))
        self.assertEqual(payload["result"]["matched"], 3)
        self.assertIn("N=3", payload["answer"])


class TestAskAPIEndToEnd(unittest.TestCase):
    """Fixture e2e through the real web server and /api/ask."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp()
        cls.addClassCleanup(shutil.rmtree, cls.tmp, ignore_errors=True)
        cls.db = os.path.join(cls.tmp, "registry.db")
        build_fixture(cls.db)
        cls.rows = fixture_rows(cls.db)
        cls.proc = subprocess.Popen(
            [sys.executable, os.path.join(ROOT, "web", "server.py"),
             "--port", "0", "--registry", cls.db, "--no-warm",
             "--cache-dir", os.path.join(cls.tmp, "cache"),
             "--key-file", os.path.join(cls.tmp, "no-such-key")],
            stderr=subprocess.PIPE, stdout=subprocess.DEVNULL, text=True)
        cls.addClassCleanup(cls.proc.stderr.close)
        cls.addClassCleanup(cls.proc.wait, 10)
        cls.addClassCleanup(cls.proc.terminate)
        port, log = None, []
        deadline = time.time() + 30
        while time.time() < deadline:
            line = cls.proc.stderr.readline()
            if not line:
                break
            log.append(line)
            m = re.match(r"serving http://127\.0\.0\.1:(\d+)", line)
            if m:
                port = int(m.group(1))
                break
        if port is None:
            raise AssertionError("server did not start:\n" + "".join(log))
        cls.port = port

    def ask(self, question):
        from urllib.parse import quote
        status, headers, body = http_get(
            self.port, "/api/ask?q=" + quote(question))
        self.assertTrue(headers["content-type"].startswith("application/json"))
        return status, json.loads(body)

    def test_three_fixture_questions_through_api_match_engine_numbers(self):
        questions = [
            (f"what are the odds for pump.fun tokens under $100k mcap launched on {DAY0}?",
             lambda r: r["dex"] == "pump-fun" and r["mcap"] < 100_000
             and r["created_at"].startswith(DAY0)),
            ("what is the death rate at 24h for pump.fun pools?",
             lambda r: r["dex"] == "pump-fun"),
            ("which launchpad has the lowest dead@24h for tokens under $100k mcap?",
             None),
        ]
        for question, predicate in questions[:2]:
            status, payload = self.ask(question)
            self.assertEqual(status, 200, payload)
            dead, n = expected_dead24(self.rows, predicate)
            self.assertEqual((payload["result"]["successes"], payload["result"]["n"]),
                             (dead, n), question)
            self.assertIn("query", payload)
            self.assertIn("Wilson 95% CI", payload["answer"])

        status, payload = self.ask(questions[2][0])
        self.assertEqual(status, 200, payload)
        by_dex = {r["launchpad"]: r for r in payload["result"]["rows"]}
        for dex, row in by_dex.items():
            dead, n = expected_dead24(
                self.rows, lambda r, dex=dex: r["dex"] == dex and r["mcap"] < 100_000)
            self.assertEqual((row["successes"], row["n"]), (dead, n), dex)
        self.assertEqual(payload["result"]["winner"]["launchpad"], "testpad")

    def test_api_rejects_unsupported_question(self):
        status, payload = self.ask("which wallets sniped the most tokens?")
        self.assertEqual(status, 400)
        self.assertEqual(payload["error"], "unsupported_question")

    def test_card_page_serves_the_ask_form(self):
        status, headers, body = http_get(self.port, "/")
        self.assertEqual(status, 200)
        self.assertIn(b'id="askform"', body)
        self.assertIn(b'Ask the cohort', body)

    def test_cli_answers_with_the_query(self):
        question = f"how many pump.fun tokens launched on {DAY0}?"
        proc = subprocess.run(
            [sys.executable, "-m", "ask", "--registry", self.db, question],
            cwd=ROOT, text=True, capture_output=True, timeout=30)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("N=3", proc.stdout)
        self.assertIn("Query run:", proc.stdout)
        self.assertIn("SELECT COUNT", proc.stdout)


if __name__ == "__main__":
    unittest.main(verbosity=2)

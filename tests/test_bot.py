#!/usr/bin/env python3
"""Tests for the Telegram bot: address handling, mint resolution,
reply formatting and the message pipeline - plus one integration
pass where the bot's answer() runs over the REAL card layer
(web/service.py CardService + the lookalike engine) on a throwaway
registry with a stubbed CoinGecko layer. No network, no real token.

Run:  python3 tests/test_bot.py
"""

import os
import shutil
import sqlite3
import sys
import tempfile
import time
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "bot"))
sys.path.insert(0, os.path.join(ROOT, "web"))
sys.path.insert(0, os.path.join(ROOT, "features"))
sys.path.insert(0, os.path.join(ROOT, "capture"))

import bot                                    # noqa: E402
import reply                                  # noqa: E402
import service                                # noqa: E402
from builder import SCHEMA as COHORT_SCHEMA   # noqa: E402
from registry import SCHEMA as REGISTRY_SCHEMA  # noqa: E402

HOUR = 3600
ISO = "%Y-%m-%dT%H:%M:%SZ"
B58 = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"
NOW = time.time()
COHORT_BIRTH = (int(NOW) // HOUR) * HOUR - 8 * 86400   # 8 days ago
OBS_HOURS = 150
N_PUMP = 340                                          # >= 300: odds shown
N_RARE = 25                                           # < 300: odds hidden


def iso(ts):
    return time.strftime(ISO, time.gmtime(ts))


def addr(tag, i):
    """Deterministic, valid-looking base58 address (fixed-width counter,
    so no two (tag, i) pairs collide)."""
    s, n = "", i
    while True:
        s = B58[n % 58] + s
        n //= 58
        if not n:
            break
    out = (tag + s.rjust(6, "1")).ljust(40, "x")
    assert reply.extract_address(out), out     # tags must be base58 too
    return out


def hourly(birth, hours, vol, p0=1e-6, drift=1.0):
    """One traded candle per hour from the birth bucket."""
    start = (int(birth) // HOUR) * HOUR
    out, price = [], p0
    for h in range(hours):
        nxt = price * drift
        out.append([start + h * HOUR, price, max(price, nxt) * 1.02,
                    min(price, nxt) * 0.98, nxt, vol])
        price = nxt
    return out


def cohort_shape(i):
    vol = 100.0 + 7 * i
    kind = i % 4
    if kind == 0:
        return hourly(0, 100, vol, drift=1.01)     # runner
    if kind == 1:
        return hourly(0, 30, vol, drift=0.9)       # fader
    if kind == 2:
        return hourly(0, 2, vol)                   # flash
    return hourly(0, 1, vol)                       # dud


def add_pool_row(con, address, name, dex, created, base_token=None,
                 price=1e-6, fdv=1000.0, vol=10.0):
    con.execute(
        "INSERT INTO pools(address, name, created_at, dex, base_token,"
        " fdv_usd, mcap_usd, price_usd, vol_h24_usd, first_seen,"
        " last_seen) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
        (address, name, iso(created), dex, base_token, fdv, None, price,
         vol, iso(created + 120), iso(created + 600)))


def add_cohort_pool(con, address, dex, birth, candles,
                    obs_hours=OBS_HOURS):
    shifted = [[c[0] + (int(birth) // HOUR) * HOUR] + c[1:] for c in candles]
    con.execute(
        "INSERT INTO pool_cohort(address, dex, created_at, unbiased,"
        " ohlcv_file, obs_end, candle_count, imported_at)"
        " VALUES(?,?,?,?,?,?,?,?)",
        (address, dex, iso(birth), 1, "test.ndjson",
         iso(birth + obs_hours * HOUR), len(shifted), iso(birth)))
    con.executemany("INSERT INTO ohlcv_candles VALUES (?,?,?,?,?,?,?)",
                    [(address, *c) for c in shifted])


class FakeLive:
    """Stands in for web/live.LivePools: candles from a dict, nothing
    known anywhere else (so pool_missing is True for unknown pools)."""

    ttl = 120

    def __init__(self, rows):
        self.rows = rows

    def pool(self, address, meter=None):
        return None, None

    def candles(self, address, meter=None):
        return self.rows.get(address, (None, None))

    def multi_meta(self, addresses):
        return {}

    def pool_missing(self, address):
        return address not in self.rows


def msg(text, chat_id=77):
    return {"message": {"update_id": 1, "chat": {"id": chat_id},
                         "text": text}}


# ---- pure reply logic -------------------------------------------------

class TestExtractAddress(unittest.TestCase):
    def test_takes_address_out_of_text(self):
        a = addr("Somewhere", 5)
        self.assertEqual(reply.extract_address(f"mint: {a} ?"), a)
        self.assertEqual(reply.extract_address(a), a)

    def test_rejects_non_base58_and_empty(self):
        self.assertIsNone(reply.extract_address("hello world"))
        self.assertIsNone(reply.extract_address(""))
        self.assertIsNone(reply.extract_address(None))
        self.assertIsNone(
            reply.extract_address("1234567890123456789012345678901"
                                  "2345678901234567890"))   # contains 0

    def test_first_of_many(self):
        a, b = addr("First", 1), addr("Second", 2)
        self.assertEqual(reply.extract_address(f"{a} then {b}"), a)


class TestResolvePool(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp()
        cls.db = os.path.join(cls.tmp, "r.db")
        cls.mint = addr("Mint", 3)
        cls.pool = addr("Pool", 4)
        cls.old, cls.new = addr("Old", 5), addr("New", 6)
        con = sqlite3.connect(cls.db)
        con.executescript(REGISTRY_SCHEMA)
        add_pool_row(con, cls.pool, "P / SOL", "pump-fun", NOW - 6 * HOUR)
        add_pool_row(con, cls.old, "OLD / SOL", "pump-fun",
                     NOW - 20 * HOUR, base_token="solana_" + cls.mint)
        add_pool_row(con, cls.new, "NEW / SOL", "pump-fun",
                     NOW - 2 * HOUR, base_token="solana_" + cls.mint)
        con.commit()
        con.close()

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def test_pool_address_is_itself(self):
        self.assertEqual(reply.resolve_pool(self.db, self.pool), self.pool)

    def test_mint_resolves_to_newest_pool(self):
        self.assertEqual(reply.resolve_pool(self.db, self.mint), self.new)

    def test_unknown_is_none(self):
        self.assertIsNone(reply.resolve_pool(self.db, addr("Nope", 0)))


class TestFormatCard(unittest.TestCase):
    def base_payload(self, **odds_over):
        odds = {
            "dead_next24h": {"status": "ok", "n": 500, "p": 0.71,
                             "ci95": [0.67, 0.75],
                             "odds_display_hidden": False},
            "reached_2x_7d": {"status": "ok", "n": 480, "p": 0.04,
                              "ci95": [0.03, 0.06],
                              "odds_display_hidden": False},
        }
        odds.update(odds_over)
        return {
            "ok": True,
            "pool": {"address": "A", "name": "TOKEN / SOL",
                     "launchpad": "pump-fun", "age_hours": 9.25,
                     "data": "live", "as_of": "2026-12-05T10:00:00Z"},
            "score": {"odds": odds,
                      "n_neighbors_per_outcome": {
                          "dead_next24h": 500, "reached_2x_7d": 480}},
            "path": {
                "price": {"points": [
                    {"h": 1, "p50": 0.9, "p25": 0.5, "p75": 1.4, "n": 900},
                    {"h": 9, "p50": 0.35, "p25": 0.1, "p75": 0.9,
                     "n": 640}]},
                "exit": {"entry_hour": 9, "n_entry": 412,
                         "query_traded": True,
                         "exit": {"horizon_h": 24, "n_trading": 260,
                                  "share_trading": 0.63,
                                  "share_below_50pct": 0.38,
                                  "share_below_10pct": 0.22}},
            },
        }

    def test_full_card(self):
        out = reply.format_card(self.base_payload())
        self.assertIn("TOKEN / SOL", out)
        self.assertIn("pump-fun", out)
        self.assertIn("dead within 24h: 71% (95% CI 67%-75%, N=500)", out)
        self.assertIn("reached 2x within 7d: 4% (95% CI 3%-6%, N=480)", out)
        self.assertIn("of the 500 most similar pools", out)
        self.assertIn("Median path: at 9h", out)
        self.assertIn("0.35x", out)
        self.assertIn("Exit check (next 24h)", out)
        self.assertIn("63% still traded", out)
        self.assertIn("Scored on live candles", out)

    def test_hidden_odds_never_show_numbers(self):
        hidden = {"status": "insufficient_data", "n": 25,
                  "odds_display_hidden": True}
        out = reply.format_card(self.base_payload(
            dead_next24h=hidden, reached_2x_7d=dict(hidden, n=0)))
        self.assertIn("dead within 24h: hidden - only 25 comparable pools",
                      out)
        self.assertIn("reached 2x within 7d: no comparable pools with a "
                      "fully elapsed outcome window", out)
        self.assertNotIn("95% CI", out)

    def test_score_reason_and_missing_path(self):
        payload = self.base_payload()
        payload["score"] = {"reason": "no_candidates",
                            "age_hours": 3, "launchpad": "pump-fun"}
        payload["path"] = None
        out = reply.format_card(payload)
        self.assertIn("no cohort score", out)
        self.assertIn("no_candidates", out)
        self.assertNotIn("Median path", out)
        self.assertNotIn("Exit check", out)

    def test_idle_pool_exit_check(self):
        payload = self.base_payload()
        payload["path"]["exit"]["query_traded"] = False
        out = reply.format_card(payload)
        self.assertIn("printed no trade in the last hour", out)
        self.assertNotIn("still traded a day later", out)

    def test_nameless_pool_falls_back_to_address(self):
        payload = self.base_payload()
        payload["pool"]["name"] = None
        self.assertIn("Base Rate - A", reply.format_card(payload))


class TestErrorText(unittest.TestCase):
    def test_every_card_error_maps_to_a_short_message(self):
        for err in ("bad_address", "unknown_pool", "pool_unavailable",
                    "candles_unavailable", "no_birth",
                    "history_truncated", "rate_limited", "daily_limit"):
            text = reply.error_text(err)
            self.assertLess(len(text), 400, err)
            self.assertNotIn("Traceback", text)
        self.assertEqual(reply.error_text("nonsense"), reply.FAILED)


# ---- the bot pipeline (stubs) ----------------------------------------

class RecordingBot(bot.Bot):
    """Bot with the network and the card layer stubbed out."""

    def __init__(self, card, resolve=lambda a: None):
        super().__init__("test-token", card, resolve, api="http://x")
        self.sent = []

    def send(self, chat_id, text):
        self.sent.append((chat_id, text))
        return True


class TestBotAnswers(unittest.TestCase):
    def setUp(self):
        self.calls = []

    def card_ok(self, address, client):
        self.calls.append((address, client))
        return ({"ok": True,
                 "pool": {"address": address, "name": "X / SOL",
                          "launchpad": "pump-fun", "age_hours": 5.0,
                          "data": "live", "as_of": "t"},
                 "score": {"odds": {
                     "dead_next24h": {"status": "ok", "n": 500, "p": 0.5,
                                      "ci95": [0.45, 0.55],
                                      "odds_display_hidden": False},
                     "reached_2x_7d": {"status": "insufficient_data",
                                       "n": 40,
                                       "odds_display_hidden": True}},
                     "n_neighbors_per_outcome": {"dead_next24h": 500}},
                 "path": None}, 200)

    def test_start_and_help(self):
        b = RecordingBot(self.card_ok)
        for command in ("/start", "/help", "help", "/start@baserate_solana_bot"):
            self.assertEqual(b.answer(msg(command)["message"]),
                             reply.INTRO)
        self.assertEqual(self.calls, [])           # no card built

    def test_plain_text_without_address(self):
        b = RecordingBot(self.card_ok)
        self.assertEqual(b.answer(msg("what is this?")["message"]),
                         reply.HINT)

    def test_mint_resolved_and_card_sent(self):
        mint, pool = addr("Mint", 1), addr("Pool", 2)
        b = RecordingBot(self.card_ok, resolve=lambda a: pool)
        upd = msg(f"check {mint} please")
        b.handle(upd["message"])
        self.assertEqual(self.calls, [(pool, "tg:77")])
        text = b.sent[-1][1]
        self.assertIn("dead within 24h: 50%", text)
        self.assertIn("hidden - only 40 comparable pools", text)

    def test_unresolvable_address_still_tried_as_pool(self):
        a = addr("Fresh", 7)
        b = RecordingBot(lambda addr_, c: ({"ok": False,
                                           "error": "unknown_pool"}, 404))
        self.assertIn("I don't know this address",
                      b.answer(msg(a)["message"]))
        self.assertEqual(self.calls, [])

    def test_card_error_and_crash(self):
        b = RecordingBot(lambda a, c: ({"ok": False,
                                       "error": "daily_limit"}, 429))
        self.assertEqual(b.answer(msg(addr("E", 1))["message"]),
                         reply.error_text("daily_limit"))

        def boom(a, c):
            raise RuntimeError("synthetic card failure")
        b2 = RecordingBot(boom)
        self.assertEqual(b2.answer(msg(addr("E", 2))["message"]),
                         reply.FAILED)

    def test_no_text_no_reply(self):
        b = RecordingBot(self.card_ok)
        self.assertIsNone(b.answer({"chat": {"id": 1}}))
        self.assertIsNone(b.answer({"chat": {"id": 1}, "text": ""}))
        self.assertEqual(b.sent, [])


# ---- the real card layer, offline ------------------------------------

class TestBotRealCard(unittest.TestCase):
    """answer() over the real CardService + lookalike engine on a
    throwaway registry; a stub stands in for CoinGecko."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp()
        cls.addClassCleanup(shutil.rmtree, cls.tmp, ignore_errors=True)
        db = os.path.join(cls.tmp, "registry.db")
        cls.mint = addr("Mint", 10)
        cls.qpump, cls.qrtst = addr("Qpump", 0), addr("Qrare", 0)
        con = sqlite3.connect(db)
        con.executescript(REGISTRY_SCHEMA)
        con.executescript(COHORT_SCHEMA)
        for i in range(N_PUMP):
            a = addr("Pump", i)
            birth = COHORT_BIRTH + (i % 60) * 60
            add_pool_row(con, a, f"TOK{i} / SOL", "pump-fun", birth)
            add_cohort_pool(con, a, "pump-fun", birth, cohort_shape(i))
        for i in range(N_RARE):
            a = addr("Rare", i)
            birth = COHORT_BIRTH + i * 60
            add_pool_row(con, a, f"RARE{i} / SOL", "testpad", birth)
            add_cohort_pool(con, a, "testpad", birth, cohort_shape(i))
        add_pool_row(con, cls.qpump, "QPAD / SOL", "pump-fun",
                     NOW - 6 * HOUR, base_token="solana_" + cls.mint)
        add_pool_row(con, cls.qrtst, "QRARE / SOL", "testpad",
                     NOW - 6 * HOUR,
                     base_token="solana_" + addr("Mint", 11))
        con.commit()
        con.close()

        cls.svc = service.CardService(
            db, cache_dir=os.path.join(cls.tmp, "cache"),
            key_file=os.path.join(cls.tmp, "no-such-key"))
        now = time.time()
        cls.svc.live = FakeLive({
            cls.qpump: (hourly(NOW - 6 * HOUR, 6, 500.0), now),
            cls.qrtst: (hourly(NOW - 6 * HOUR, 6, 500.0), now),
        })
        cls.bot = RecordingBot(
            lambda a, c: cls.svc.card(a, client=c),
            resolve=lambda a: reply.resolve_pool(db, a))

    def answer(self, text):
        return self.bot.answer(msg(text)["message"])

    def test_mint_gets_real_odds_card(self):
        out = self.answer(self.mint)
        self.assertIn("QPAD / SOL", out)
        self.assertIn("pump-fun launchpad", out)
        self.assertIn("dead within 24h: ", out)
        self.assertIn("95% CI", out)
        self.assertIn("reached 2x within 7d", out)
        self.assertIn("Median path", out)
        self.assertIn("Scored on live candles", out)

    def test_pool_address_direct(self):
        out = self.answer(self.qpump)
        self.assertIn("QPAD / SOL", out)
        self.assertIn("dead within 24h: ", out)

    def test_rare_launchpad_hides_odds(self):
        out = self.answer(addr("Mint", 11))
        self.assertIn("QRARE / SOL", out)
        self.assertIn("hidden - only 25 comparable pools", out)
        self.assertNotIn("95% CI", out)

    def test_unknown_address_is_a_short_message(self):
        out = self.answer(addr("Never", 9))
        self.assertTrue(out and len(out) < 400)
        self.assertNotIn("Traceback", out)
        self.assertIn("CoinGecko", out)      # offline: unanswerable


if __name__ == "__main__":
    unittest.main(verbosity=2)

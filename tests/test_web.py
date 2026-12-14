#!/usr/bin/env python3
"""Tests for the web card: server start, API shape, error handling, path stats.

Builds a throwaway registry (pool rows + a labelled cohort with known
shapes), then
  * starts the real web/server.py as a subprocess with no CoinGecko key
    and checks it boots, answers /api/health and serves the cohort
    snapshot from /api/featured;
  * runs the same server in-process with a stub CoinGecko layer and
    checks /api/featured and /api/score payloads, the fallbacks and
    every error path;
  * unit-tests the path statistics on hand-made candle lists.
No network: the stub stands in for CoinGecko.

Run:  python3 tests/test_web.py
"""

import base64
import calendar
import http.client
import ipaddress
import json
import os
import re
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import types
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "web"))
sys.path.insert(0, os.path.join(ROOT, "features"))
sys.path.insert(0, os.path.join(ROOT, "capture"))
import blink                                       # noqa: E402
import pathstats                                   # noqa: E402
import server                                      # noqa: E402
import service                                     # noqa: E402
from builder import SCHEMA as COHORT_SCHEMA        # noqa: E402
import live                                        # noqa: E402
from live import ADDRESS_RE, LivePools, SpendRefused  # noqa: E402
from registry import SCHEMA as REGISTRY_SCHEMA     # noqa: E402

HOUR = 3600
ISO = "%Y-%m-%dT%H:%M:%SZ"
B58 = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"
NOW = time.time()
COHORT_BIRTH = (int(NOW) // HOUR) * HOUR - 8 * 86400   # 8 days ago, on the hour
OBS_HOURS = 150                                       # +24h and 48h horizons observable
N_PUMP = 340                                          # >= 300: odds are shown
N_RARE = 25                                           # < 300: odds are hidden


def iso(ts):
    return time.strftime(ISO, time.gmtime(ts))


def addr(tag, i):
    """Deterministic, valid-looking base58 pool address (fixed-width
    counter, so no two (tag, i) pairs collide)."""
    s, n = "", i
    while True:
        s = B58[n % 58] + s
        n //= 58
        if not n:
            break
    out = (tag + s.rjust(6, "1")).ljust(40, "x")
    assert ADDRESS_RE.match(out), out      # tags must be base58 too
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
    """Four pool shapes with known outcomes."""
    vol = 100.0 + 7 * i
    kind = i % 4
    if kind == 0:
        return hourly(0, 100, vol, drift=1.01)     # runner: trades 100h
    if kind == 1:
        return hourly(0, 30, vol, drift=0.9)       # fader: 30h, sinks
    if kind == 2:
        return hourly(0, 2, vol)                   # flash: 2h then quiet
    return hourly(0, 1, vol)                       # dud: one candle


def add_pool_row(con, address, name, dex, created, price=1e-6, fdv=1000.0,
                 vol=10.0, base_token=None, quote_token=None):
    con.execute(
        "INSERT INTO pools(address, name, created_at, dex, base_token,"
        " quote_token, fdv_usd, mcap_usd, price_usd, vol_h24_usd,"
        " first_seen, last_seen)"
        " VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
        (address, name, iso(created), dex, base_token, quote_token, fdv,
         None, price, vol, iso(created + 120), iso(created + 600)))


def add_cohort_pool(con, address, dex, birth, candles, obs_hours=OBS_HOURS):
    shifted = [[c[0] + (int(birth) // HOUR) * HOUR] + c[1:] for c in candles]
    con.execute(
        "INSERT INTO pool_cohort(address, dex, created_at, unbiased,"
        " ohlcv_file, obs_end, candle_count, imported_at)"
        " VALUES(?,?,?,?,?,?,?,?)",
        (address, dex, iso(birth), 1, "test.ndjson",
         iso(birth + obs_hours * HOUR), len(shifted), iso(birth)))
    con.executemany("INSERT INTO ohlcv_candles VALUES (?,?,?,?,?,?,?)",
                    [(address, *c) for c in shifted])


def build_registry(path):
    con = sqlite3.connect(path)
    con.executescript(REGISTRY_SCHEMA)
    con.executescript(COHORT_SCHEMA)
    wsol = "So11111111111111111111111111111111111111112"
    for i in range(N_PUMP):
        a = addr("Pump", i)
        birth = COHORT_BIRTH + (i % 60) * 60
        add_pool_row(con, a, f"TOK{i} / SOL", "pump-fun", birth,
                     base_token="solana_" + addr("Mint", i), quote_token=wsol)
        add_cohort_pool(con, a, "pump-fun", birth, cohort_shape(i))
    for i in range(N_RARE):
        a = addr("Rare", i)
        birth = COHORT_BIRTH + i * 60
        add_pool_row(con, a, f"RARE{i} / SOL", "testpad", birth,
                     base_token=addr("RareMint", i), quote_token=wsol)
        add_cohort_pool(con, a, "testpad", birth, cohort_shape(i))
    blink_pool = addr("BmkPond", 0)
    add_pool_row(con, blink_pool, "BLINK / SOL", "pump-fun", COHORT_BIRTH,
                 base_token="solana_" + addr("BmkMint", 0), quote_token=wsol)
    add_cohort_pool(con, blink_pool, "pump-fun", COHORT_BIRTH,
                    hourly(0, 6, 500.0), obs_hours=6)
    for tag, hours_ago, vol in LIVE_POOLS:
        add_pool_row(con, addr(tag, 0), f"{tag.upper()} / SOL", "pump-fun",
                     NOW - hours_ago * HOUR, price=2e-6, fdv=2000.0, vol=vol,
                     base_token="solana_" + addr(tag + "Mint", 0),
                     quote_token=wsol)
    add_pool_row(con, ANCIENT, "ANCIENT / SOL", "pump-fun", NOW - 30 * 86400)
    con.commit()
    con.close()


# registry pools younger than the cohort (featured candidates, 3-14h old)
LIVE_POOLS = [("Live", 6, 9000.0),      # fresh candles + fresh market data
              ("Aged", 7, 8000.0),      # candles last read 3h ago
              ("Bare", 8, 7000.0),      # candles, but no market data
              ("Gone", 5, 6000.0),      # CoinGecko returns no candles
              ("Boom", 4, 5000.0)]      # the live layer raises
NEW_POOL = addr("New", 0)               # only CoinGecko knows this one
OFFLINE = addr("Unreach", 0)            # CoinGecko cannot be reached for it
ANCIENT = addr("Ancient", 0)            # 30 days old: 1,000 candles miss its birth


class FakeLive:
    """Stands in for web/live.LivePools: same methods, canned answers."""

    ttl = 120

    def __init__(self):
        self.meta = {}
        self.rows = {}
        self.boom = set()
        self.unreachable = set()
        self.costly = set()

    def _pay(self, address, meter):
        # a "costly" pool makes a call: the meter is charged as LivePools does
        if address in self.costly and meter is not None:
            meter.before_call()
            meter.call_sent()

    def pool(self, address, meter=None):
        if address in self.boom:
            raise RuntimeError("synthetic live-layer failure")
        self._pay(address, meter)
        return self.meta.get(address, (None, None))

    def candles(self, address, meter=None):
        if address in self.boom:
            raise RuntimeError("synthetic live-layer failure")
        self._pay(address, meter)
        return self.rows.get(address, (None, None))

    def multi_meta(self, addresses):
        return {}

    def pool_missing(self, address):
        # CoinGecko "answers 404" for anything the stub does not know,
        # except the addresses marked as unreachable
        return address not in self.meta and address not in self.unreachable


def fresh_meta(address, launchpad=None, created=None):
    return {"address": address, "name": "FRESH / SOL", "launchpad": launchpad,
            "created_at": iso(created) if created else None,
            "price_usd": 7.5e-6, "fdv_usd": 7500.0, "mcap_usd": None,
            "vol_h24_usd": 123456.0}


class TestPathStats(unittest.TestCase):
    BIRTH = 1795755600  # on the hour (498821 * 3600)

    def test_15min_buckets_inferred_and_empty_buckets_skipped(self):
        b = self.BIRTH
        q = 900
        candles = [(b, 1.0, 1.0, 1.0, 1.0, 50.0),          # trade, ends +15m
                   (b + q, 1.0, 1.0, 1.0, 1.0, 0.0),       # empty interval
                   (b + 2 * q, 1.0, 1.0, 1.0, 1.0, 0.0),   # empty interval
                   (b + 5 * q, 2.0, 2.0, 2.0, 2.0, 10.0)]  # trade, ends +1h30m
        s = pathstats.hourly_series(candles, b, 10 * HOUR)
        self.assertEqual(s[0], (None, None, None))
        self.assertEqual(s[1], (1.0, q, 1.0))       # not +1h: real 15m bucket
        self.assertEqual(s[2], (2.0, 6 * q, 1.0))   # base: first traded open
        self.assertTrue(pathstats.traded_in_hour(s, 1))
        self.assertTrue(pathstats.traded_in_hour(s, 2))
        self.assertFalse(pathstats.traded_in_hour(s, 3))   # empty, not a trade

    def test_hourly_series_reads_only_complete_candles(self):
        b = self.BIRTH + 1800                       # born mid-hour
        candles = hourly(b, 3, 5.0)
        s = pathstats.hourly_series(candles, b, 6 * HOUR)
        self.assertEqual(s[0], (None, None, None))
        self.assertEqual(s[1][1], 1800)             # birth bucket ends +30m
        self.assertEqual(s[3][1], 1800 + 2 * HOUR)
        self.assertEqual(s[6], s[3])                # quiet: last print kept

    def test_cohort_life_is_monotone_and_skips_censored_pools(self):
        b = self.BIRTH
        pop = [pathstats.hourly_series(hourly(b, h, 1.0), b, 80 * HOUR)
               for h in (1, 5, 30, 50)]
        censored = pathstats.hourly_series(hourly(b, 2, 1.0), b, 60 * HOUR)
        life = pathstats.cohort_life(pop + [censored], horizon=48)
        self.assertEqual(life["n_pools"], 4)        # censored pool left out
        alive = [p["alive"] for p in life["points"]]
        self.assertEqual(alive, sorted(alive, reverse=True))
        at1 = life["points"][0]
        self.assertEqual((at1["h"], at1["n_alive"], at1["alive"]), (1, 4, 1.0))
        at10 = next(p for p in life["points"] if p["h"] == 10)
        self.assertEqual(at10["n_alive"], 2)

    def test_exit_check_needs_20_entries_and_drops_censored(self):
        b = self.BIRTH
        series = pathstats.hourly_series
        steady = [series(hourly(b, 40, 1.0), b, 60 * HOUR) for _ in range(15)]
        stop = [series(hourly(b, 6, 1.0), b, 60 * HOUR) for _ in range(5)]
        fade = [series(hourly(b, 10, 1.0, drift=0.6), b, 60 * HOUR)
                for _ in range(5)]
        censored = [series(hourly(b, 40, 1.0), b, 20 * HOUR)
                    for _ in range(30)]
        ex = pathstats.exit_check(steady + stop + fade + censored, 6.7, 24)
        self.assertEqual((ex["entry_hour"], ex["n_entry"]), (6, 25))
        e = ex["exit"]
        self.assertEqual(e["n_trading"], 20)        # stop: last trade was the entry
        self.assertEqual(e["share_trading"], 0.8)
        self.assertEqual(e["n_below_50pct"], 5)     # fade: 0.6^4 of entry
        self.assertEqual(e["n_below_10pct"], 0)
        few = pathstats.exit_check(steady, 6, 24)
        self.assertEqual(few["n_entry"], 15)
        self.assertIsNone(few["exit"])
        self.assertIsNone(pathstats.exit_check(steady + stop, 0.5)["exit"])

    def test_stats_do_not_depend_on_how_long_a_pull_ran(self):
        """Identical pools (trade 0-6h, then once at 100h) pulled to 80h or
        150h must read the same: the 100h trade is past every look-ahead,
        and only the longer pull can see it."""
        b = self.BIRTH

        def pool(obs_h):
            c = hourly(b, 6, 1.0)
            c.append([c[0][0] + 99 * HOUR, 1.0, 1.0, 1.0, 1.0, 5.0])
            return pathstats.hourly_series(c, b, obs_h * HOUR)

        short = [pool(80) for _ in range(20)]
        long_ = [pool(150) for _ in range(20)]
        for stat in (lambda pop: pathstats.cohort_life(pop),
                     lambda pop: pathstats.exit_check(pop, 6, 24)):
            self.assertEqual(stat(short), stat(long_))
        ex = pathstats.exit_check(short + long_, 6, 24)
        self.assertEqual(ex["exit"]["n_trading"], 0)   # the 100h trade is past +24h
        life = pathstats.cohort_life(short + long_)
        self.assertEqual(life["points"][-1]["h"], 6)   # nobody trading past 6h

    def test_query_traded_in_hour(self):
        b = self.BIRTH
        candles = hourly(b, 3, 1.0)
        self.assertTrue(pathstats.query_traded_in_hour(candles, b, 3 * HOUR))
        self.assertFalse(pathstats.query_traded_in_hour(candles, b, 6 * HOUR))
        self.assertFalse(pathstats.query_traded_in_hour(candles, b, 1800))

    def test_median_price_path_counts_only_hours_with_trades(self):
        b = self.BIRTH
        movers = [pathstats.hourly_series(hourly(b, 10, 1.0, drift=1.1), b,
                                          60 * HOUR) for _ in range(40)]
        frozen = [pathstats.hourly_series(hourly(b, 1, 1.0), b, 60 * HOUR)
                  for _ in range(200)]
        path = pathstats.median_price_path(movers + frozen)
        pts = path["points"]
        self.assertEqual(path["n_pools"], 240)
        self.assertEqual(pts[0]["h"], 1)
        self.assertEqual(pts[0]["n"], 240)          # hour 1: everyone traded
        self.assertEqual(pts[1]["n"], 40)           # frozen prints never count
        # base = first-trade open: two hours of +10% are 1.21x
        self.assertAlmostEqual(pts[1]["p50"], 1.21, places=3)
        self.assertEqual(pts[-1]["h"], 10)          # stops below 30 samples


def http_get(port, path, method="GET"):
    con = http.client.HTTPConnection("127.0.0.1", port, timeout=60)
    con.request(method, path)
    r = con.getresponse()
    body = r.read()
    headers = {k.lower(): v for k, v in r.getheaders()}
    con.close()
    return r.status, headers, body


class TestServerStartup(unittest.TestCase):
    """The real entry point: python3 web/server.py, no CoinGecko key."""

    def test_server_starts_and_serves_the_cohort_snapshot(self):
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        db = os.path.join(tmp, "registry.db")
        build_registry(db)
        proc = subprocess.Popen(
            [sys.executable, os.path.join(ROOT, "web", "server.py"),
             "--port", "0", "--registry", db,
             "--cache-dir", os.path.join(tmp, "cache"),
             "--state-dir", os.path.join(tmp, "state"),
             "--key-file", os.path.join(tmp, "no-such-key")],
            stderr=subprocess.PIPE, stdout=subprocess.DEVNULL, text=True)
        self.addCleanup(proc.stderr.close)
        self.addCleanup(proc.wait, 10)
        self.addCleanup(proc.terminate)
        port, log = None, []
        deadline = time.time() + 90
        while time.time() < deadline:
            line = proc.stderr.readline()
            if not line:
                break
            log.append(line)
            m = re.match(r"serving http://127\.0\.0\.1:(\d+)", line)
            if m:
                port = int(m.group(1))
                break
        self.assertIsNotNone(port, "server did not start:\n" + "".join(log))
        self.assertIn(f"{N_PUMP + N_RARE + 1} labelled pools", "".join(log))
        self.assertTrue(os.path.isfile(os.path.join(tmp, "state", "api_keys.db")))
        self.assertFalse(os.path.exists(os.path.join(tmp, "cache", "api_keys.db")))

        status, _, body = http_get(port, "/api/health")
        self.assertEqual(status, 200)
        health = json.loads(body)
        self.assertTrue(health["ok"])
        self.assertEqual(health["registry_pools"],
                         N_PUMP + N_RARE + len(LIVE_POOLS) + 2)   # + blink fixture + ANCIENT
        self.assertEqual(health["cohort_unbiased"], N_PUMP + N_RARE + 1)

        status, _, body = http_get(port, "/health")
        self.assertEqual(status, 200)
        root_health = json.loads(body)
        self.assertEqual(root_health, health)

        status, _, body = http_get(port, "/api/featured")
        self.assertEqual(status, 200)
        items = json.loads(body)["items"]
        self.assertEqual(len(items), 6)
        for it in items:
            # no key: no live read, so the honest offline snapshot
            self.assertEqual(it["pool"]["data"], "cohort_snapshot")
            self.assertEqual(it["pool"]["market_source"], "birth_snapshot")
            self.assertEqual(it["pool"]["age_hours"], 6.0)
            self.assertIsNotNone(it["score"]["odds"]["dead_next24h"]["p"])

        status, headers, body = http_get(port, "/")
        self.assertEqual(status, 200)
        self.assertTrue(headers["content-type"].startswith("text/html"))
        self.assertIn(b"Base Rate", body)

        # End-to-end blink fixture: the real server process resolves a mint,
        # builds a card through the engine and answers the Action POST.
        mint = addr("BmkMint", 0)
        status, _, body = http_get(port, f"/api/blink?mint={mint}")
        self.assertEqual(status, 200)
        metadata = json.loads(body)
        self.assertIn("dead@24h: ", metadata["description"])
        self.assertIn("95% CI", metadata["description"])
        self.assertRegex(metadata["description"], r"N=3\d\d")
        con = http.client.HTTPConnection("127.0.0.1", port, timeout=60)
        con.request("POST", f"/api/blink?mint={mint}",
                    body=json.dumps({"account": NEW_POOL}),
                    headers={"Content-Type": "application/json"})
        response = con.getresponse()
        action = json.loads(response.read())
        con.close()
        self.assertEqual(response.status, 200)
        self.assertEqual(action["type"], "post")
        completed = action["links"]["next"]["action"]
        self.assertEqual(completed["type"], "completed")
        self.assertIn("dead@24h: ", completed["description"])
        self.assertIn("95% CI", completed["description"])
        self.assertRegex(completed["description"], r"N=3\d\d")


class _TestAPIBase(unittest.TestCase):
    """Shared in-process server fixture with a stub CoinGecko layer."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp()
        cls.addClassCleanup(shutil.rmtree, cls.tmp, ignore_errors=True)
        cls.db = os.path.join(cls.tmp, "registry.db")
        build_registry(cls.db)
        cls.svc = service.CardService(
            cls.db, cache_dir=os.path.join(cls.tmp, "cache"),
            key_file=os.path.join(cls.tmp, "no-such-key"))
        fake = FakeLive()
        now = time.time()
        live, stale, bare, boom = (addr(t, 0) for t in
                                   ("Live", "Aged", "Bare", "Boom"))
        fake.meta[live] = (fresh_meta(live), now)
        fake.rows[live] = (hourly(NOW - 6 * HOUR, 6, 500.0), now)
        cls.stale_at = now - 3 * HOUR
        fake.meta[stale] = (fresh_meta(stale), now)
        fake.rows[stale] = (hourly(NOW - 7 * HOUR, 4, 500.0), cls.stale_at)
        fake.rows[bare] = (hourly(NOW - 8 * HOUR, 8, 500.0), now)
        fake.boom.add(boom)
        fake.meta[NEW_POOL] = (fresh_meta(NEW_POOL, "pump-fun",
                                          NOW - 6 * HOUR), now)
        fake.rows[NEW_POOL] = (hourly(NOW - 6 * HOUR, 6, 800.0), now)
        fake.unreachable.add(OFFLINE)
        start = (int(now) // 900) * 900 - 1000 * 900
        fake.rows[ANCIENT] = ([[start + i * 900, 1.0, 1.0, 1.0, 1.0, 1.0]
                               for i in range(1000)], now)
        cls.fake = fake
        cls.svc.live = fake
        cls.svc.build_featured()

        # keep the test output readable: no access lines, no expected traces
        for patch in (mock.patch.object(server.Handler, "log_request_line",
                                        lambda *a: None),
                      mock.patch.object(server, "traceback",
                                        types.SimpleNamespace(
                                            print_exc=lambda: None))):
            patch.start()
            cls.addClassCleanup(patch.stop)

        server.Handler.service = cls.svc
        server.Handler.book = server.RateBook(100000)
        cls.httpd = server.Server(("127.0.0.1", 0), server.Handler)
        cls.port = cls.httpd.server_address[1]
        threading.Thread(target=cls.httpd.serve_forever, daemon=True).start()
        cls.addClassCleanup(cls.httpd.server_close)
        cls.addClassCleanup(cls.httpd.shutdown)

    def get(self, path, method="GET"):
        return http_get(self.port, path, method)

    def get_json(self, path):
        status, headers, body = self.get(path)
        self.assertTrue(headers["content-type"].startswith("application/json"),
                        headers["content-type"])
        return status, json.loads(body)

    def post_json(self, path, obj):
        con = http.client.HTTPConnection("127.0.0.1", self.port, timeout=60)
        con.request("POST", path, body=json.dumps(obj),
                    headers={"Content-Type": "application/json"})
        r = con.getresponse()
        body = r.read()
        headers = {k.lower(): v for k, v in r.getheaders()}
        con.close()
        self.assertTrue(headers["content-type"].startswith("application/json"),
                        headers["content-type"])
        return r.status, headers, json.loads(body)

    def assert_card_shape(self, card):
        self.assertTrue(card["ok"])
        pool = card["pool"]
        for k in ("address", "name", "symbol", "launchpad", "created_at",
                  "age_hours", "price_usd", "fdv_usd", "vol_h24_usd",
                  "market_source", "market_as_of", "in_cohort", "data",
                  "as_of"):
            self.assertIn(k, pool)
        dead = card["score"]["odds"]["dead_next24h"]
        self.assertGreaterEqual(dead["n"], 300)
        lo, hi = dead["ci95"]
        self.assertLessEqual(lo, dead["p"])
        self.assertLessEqual(dead["p"], hi)
        path = card["path"]
        self.assertEqual(path["life"]["n_pools"], N_PUMP)
        self.assertTrue(path["life"]["points"])
        for q in path["life"]["points"]:
            self.assertEqual(set(q), {"h", "alive", "n_alive"})
        self.assertTrue(path["price"]["points"])
        for q in path["price"]["points"]:
            self.assertEqual(set(q), {"h", "p50", "p25", "p75", "n"})
            self.assertLessEqual(q["p25"], q["p50"])
            self.assertLessEqual(q["p50"], q["p75"])
            self.assertGreaterEqual(q["n"], 30)
        for k in ("n_entry", "entry_hour", "query_traded", "exit"):
            self.assertIn(k, path["exit"])
        prov = card["provenance"]
        self.assertEqual(prov["launchpad_cohort"], N_PUMP + 1)  # + blink fixture
        self.assertEqual(prov["model"], "lookalike-v1")


def _encode_compact_u16(n):
    out = bytearray()
    rem = int(n)
    while True:
        elem = rem & 0x7F
        rem >>= 7
        if rem == 0:
            out.append(elem)
            return bytes(out)
        out.append(elem | 0x80)


def _make_signed_checkout_tx(
    signing_key,
    intent,
    blockhash,
    *,
    include_compute_budget=False,
    extra_program=None,
    override_memo=None,
    amount_atomic=None,
    corrupt_sig=False,
    duplicate_transfer=False,
):
    wallet_bytes = bytes(signing_key.verify_key)
    wallet_b58 = server.keys.b58encode(wallet_bytes)
    treasury_b58 = intent["treasury"]
    mint_b58 = intent["usdc_mint"]
    treasury_ata = server.keys.find_associated_token_address(treasury_b58, mint_b58)
    sender_ata = server.keys.find_associated_token_address(wallet_b58, mint_b58)
    sys_prog = "11111111111111111111111111111111"
    memo_prog = "MemoSq4gqABAXKb96qnH8TysNcWxMyWCqXgDLGmfcHr"

    keys_list = [
        wallet_b58,
        sender_ata,
        treasury_ata,
        treasury_b58,
        mint_b58,
        sys_prog,
        server.keys.TOKEN_PROGRAM_ID,
        server.keys.ATOKEN_PROGRAM_ID,
        memo_prog,
    ]
    if include_compute_budget:
        keys_list.append(server.keys.COMPUTE_BUDGET_PROGRAM_ID)
    if extra_program:
        keys_list.append(extra_program)
    kidx = {k: i for i, k in enumerate(keys_list)}

    ixs = []
    if include_compute_budget:
        ixs.append((kidx[server.keys.COMPUTE_BUDGET_PROGRAM_ID], [], b"\x02\x40\x0d\x03\x00"))
    ixs.append((
        kidx[server.keys.ATOKEN_PROGRAM_ID],
        [kidx[wallet_b58], kidx[treasury_ata], kidx[treasury_b58],
         kidx[mint_b58], kidx[sys_prog], kidx[server.keys.TOKEN_PROGRAM_ID]],
        b"\x01",
    ))
    amt = int(intent["amount_atomic"] if amount_atomic is None else amount_atomic)
    tdata = bytes([12]) + amt.to_bytes(8, "little") + bytes([int(intent.get("decimals", 6))])
    transfer_ix = (
        kidx[server.keys.TOKEN_PROGRAM_ID],
        [kidx[sender_ata], kidx[mint_b58], kidx[treasury_ata], kidx[wallet_b58]],
        tdata,
    )
    ixs.append(transfer_ix)
    if duplicate_transfer:
        ixs.append(transfer_ix)
    memo_bytes = (override_memo if override_memo is not None else intent["memo"]).encode("utf-8")
    ixs.append((kidx[memo_prog], [kidx[wallet_b58]], memo_bytes))
    if extra_program:
        ixs.append((kidx[extra_program], [kidx[wallet_b58]], b"\x00"))

    msg = bytearray([1, 0, len(keys_list) - 3])
    msg.extend(_encode_compact_u16(len(keys_list)))
    for k in keys_list:
        msg.extend(server.keys.b58decode(k))
    msg.extend(server.keys.b58decode(blockhash))
    msg.extend(_encode_compact_u16(len(ixs)))
    for prog_idx, acct_indices, data in ixs:
        msg.append(prog_idx)
        msg.extend(_encode_compact_u16(len(acct_indices)))
        msg.extend(bytes(acct_indices))
        msg.extend(_encode_compact_u16(len(data)))
        msg.extend(data)
    sig = bytearray(signing_key.sign(bytes(msg)).signature)
    if corrupt_sig:
        sig[0] ^= 0xFF
    return bytes([1]) + bytes(sig) + bytes(msg)


def _chained_blocks_helper(chain, pre_parent=99):
    parents = {}
    prev = pre_parent
    for s in chain:
        parents[s] = prev
        prev = s
    return parents


class TestAPI(_TestAPIBase):
    """HTTP API behavior against the shared stub-backed server."""

    # ---- /api/featured --------------------------------------------------
    def test_featured_lists_only_live_cards_with_full_shape(self):
        status, d = self.get_json("/api/featured")
        self.assertEqual(status, 200)
        self.assertTrue(d["ok"])
        self.assertFalse(d["stale"])
        got = [it["pool"]["address"] for it in d["items"]]
        # stale candles, failed reads and exceptions never make the set
        self.assertEqual(got, [addr("Live", 0), addr("Bare", 0)])
        for it in d["items"]:
            self.assertEqual(it["pool"]["data"], "live")
            self.assert_card_shape(it)

    def test_featured_relabels_copies_older_than_the_ttl(self):
        items, _ = self.svc.featured()
        aged = dict(items[0], pool=dict(items[0]["pool"],
                                        as_of=iso(time.time() - 600),
                                        market_as_of=iso(time.time() - 600)))
        saved = self.svc._featured
        try:
            self.svc._featured = {"at": time.time() - 1000, "items": [aged]}
            got, stale = self.svc.featured()
            self.assertEqual(got[0]["pool"]["data"], "cached")
            self.assertEqual(got[0]["pool"]["market_source"], "cached")
            self.assertFalse(stale)                 # one refresh period is not stale
            self.assertEqual(aged["pool"]["data"], "live")  # stored copy untouched
            self.svc._featured = {"at": time.time() - 2000, "items": [aged]}
            self.assertTrue(self.svc.featured()[1])
        finally:
            self.svc._featured = saved

    def test_client_budget_bounds_paid_cards(self):
        a, new = addr("Live", 0), NEW_POOL
        saved = self.svc.budget
        self.fake.costly.update({a, new})
        try:
            self.svc.budget = service.ClientBudget(per_min=1, pools_per_day=10)
            self.assertEqual(self.svc.card(a, fresh=True, client="1.2.3.4")[1], 200)
            payload, status = self.svc.card(a, fresh=True, client="1.2.3.4")
            self.assertEqual((status, payload["error"]), (429, "rate_limited"))
            self.assertEqual(payload["retry_after_s"], 60)
            # outside the registry the same rule holds (charged before the
            # pool read, once per build)
            self.assertEqual(self.svc.card(new, fresh=True, client="9.9.9.9")[1], 200)
            self.assertEqual(self.svc.card(new, fresh=True, client="9.9.9.9")[1], 429)
            self.assertEqual(self.svc.card(a, fresh=True, client="5.6.7.8")[1], 200)
            self.assertEqual(self.svc.card(a, fresh=True)[1], 200)   # featured: free
            self.fake.costly.clear()                     # cached reads are free
            self.assertEqual(self.svc.card(a, fresh=True, client="1.2.3.4")[1], 200)
            self.assertEqual(self.svc.card(new, fresh=True, client="9.9.9.9")[1], 200)
            # per day: distinct pools, and paid builds of any pool
            day = service.ClientBudget(per_min=100, pools_per_day=2,
                                       builds_per_day=4)
            self.assertEqual([day.allow("k", p) for p in ("p1", "p2", "p1", "p3")],
                             [(True, True), (True, True), (True, False),
                              (False, "day")])
            self.assertEqual([day.allow("k", "p1") for _ in range(2)],
                             [(True, False), (False, "day")])   # 4 builds
            self.fake.costly.add(a)
            self.svc.budget = service.ClientBudget(per_min=100, pools_per_day=0)
            payload, status = self.svc.card(a, fresh=True, client="7.7.7.7")
            self.assertEqual(payload["error"], "daily_limit")
            self.svc.budget = service.ClientBudget(per_min=100, builds_per_day=0)
            payload, status = self.svc.card(a, fresh=True, client="7.7.7.7")
            self.assertEqual((status, payload["error"]), (429, "daily_limit"))
            self.assertGreater(payload["retry_after_s"], 0)
            self.assertLessEqual(payload["retry_after_s"], 86401)
        finally:
            self.fake.costly.clear()
            self.svc.budget = saved

    def test_client_budget_rolls_over_at_utc_midnight(self):
        day = service.ClientBudget(per_min=100, pools_per_day=1, builds_per_day=1)
        self.assertEqual(day.allow("k", "p1"), (True, True))
        self.assertEqual(day.allow("k", "p2"), (False, "day"))
        tomorrow = time.gmtime(time.time() + 86400)
        with mock.patch.object(service.time, "gmtime", lambda *a: tomorrow):
            self.assertEqual(day.allow("k", "p2"), (True, True))
        # a refused minute does not count against the day
        tight = service.ClientBudget(per_min=1, pools_per_day=5, builds_per_day=2)
        self.assertEqual(tight.allow("k", "p1"), (True, True))
        self.assertEqual(tight.allow("k", "p1"), (False, "minute"))
        self.assertEqual(tight._state["k"][3], 1)
        payload, _ = service._refusal("day")
        self.assertAlmostEqual(payload["retry_after_s"],
                               86400 - time.time() % 86400, delta=3)

    def test_cohort_fallback_drops_successes_on_hidden_odds(self):
        saved = self.svc.engine().by_dex["pump-fun"]
        try:
            # a fallback built on the rare launchpad's pools: hidden odds
            self.svc.engine().by_dex["pump-fun"] = self.svc.engine().by_dex["testpad"]
            items = self.svc._cohort_fallback(2)
        finally:
            self.svc.engine().by_dex["pump-fun"] = saved
        self.assertTrue(items)
        for it in items:
            for odd in it["score"]["odds"].values():
                if odd.get("odds_display_hidden"):
                    self.assertNotIn("successes", odd)

    def test_cached_card_is_relabelled_when_it_ages(self):
        a = addr("Live", 0)
        payload, _ = self.svc.card(a, age_hours=1.5)
        stored = next(v[1] for k, v in self.svc._cache.items()
                      if k[0] == a and v[1] is payload)
        stored["pool"]["as_of"] = iso(time.time() - 600)
        again, _ = self.svc.card(a, age_hours=1.5)
        self.assertEqual(again["pool"]["data"], "cached")
        self.assertEqual(stored["pool"]["data"], "live")   # store untouched

    def test_empty_live_candles_fall_back_to_the_cohort_pull(self):
        a = addr("Pump", 5)
        self.fake.rows[a] = ([], time.time())
        try:
            payload, status = self.svc.card(a)
        finally:
            del self.fake.rows[a]
        self.assertEqual(status, 200)
        self.assertEqual(payload["pool"]["data"], "cohort_snapshot")

    def test_exit_entry_hour_matches_the_query_hour(self):
        birth = NOW - 10 * HOUR
        candles = [tuple(c) for c in hourly(birth, 10, 50.0)]
        blk = self.svc._path("pump-fun", 6 * HOUR - 1, candles, birth)["exit"]
        self.assertEqual(blk["entry_hour"], 5)
        self.assertEqual(blk["age_hours"], 5.999)    # truncated, never 6.0
        self.assertTrue(blk["query_traded"])
        block = self.svc._pool_block(NEW_POOL, "A&amp;amp;B / SOL", "pump-fun",
                                     birth, HOUR, {}, "live", None, False,
                                     "live", iso(NOW))
        self.assertEqual(block["name"], "A&amp;B / SOL")    # unescaped once

    def test_featured_ranks_candidates_by_live_volume(self):
        live, bare = addr("Live", 0), addr("Bare", 0)
        busier = {bare: {"vol_h24_usd": 9e9}, live: {"vol_h24_usd": 1.0}}
        try:
            with mock.patch.object(self.fake, "multi_meta",
                                   lambda addresses: busier):
                items = self.svc.build_featured()
            self.assertEqual([it["pool"]["address"] for it in items],
                             [bare, live])
        finally:
            self.svc.build_featured()      # leave the default set behind

    # ---- /api/score -----------------------------------------------------
    def test_score_uses_fresh_market_data_not_the_birth_snapshot(self):
        status, d = self.get_json(f"/api/score?address={addr('Live', 0)}")
        self.assertEqual(status, 200)
        self.assert_card_shape(d)
        pool = d["pool"]
        self.assertEqual(pool["market_source"], "live")
        self.assertEqual(pool["fdv_usd"], 7500.0)       # not the registry's 2000
        self.assertEqual(pool["vol_h24_usd"], 123456.0)
        self.assertEqual(pool["name"], "LIVE / SOL")    # identity from the registry
        self.assertEqual(pool["launchpad"], "pump-fun")
        self.assertAlmostEqual(pool["age_hours"], 6.0, delta=0.1)
        self.assertEqual(d["score"]["odds"]["dead_7d"]["status"],
                         "insufficient_data")          # 7-day horizon censored

    def test_score_falls_back_to_the_birth_snapshot_flagged(self):
        status, d = self.get_json(f"/api/score?address={addr('Bare', 0)}")
        self.assertEqual(status, 200)
        pool = d["pool"]
        self.assertEqual(pool["market_source"], "birth_snapshot")
        self.assertEqual(pool["fdv_usd"], 2000.0)
        created = calendar.timegm(time.strptime(pool["created_at"], ISO))
        self.assertEqual(pool["market_as_of"], iso(created + 120))

    def test_stale_candles_score_at_the_age_they_cover(self):
        status, d = self.get_json(f"/api/score?address={addr('Aged', 0)}")
        self.assertEqual(status, 200)
        pool = d["pool"]
        self.assertEqual(pool["data"], "cached")
        self.assertEqual(pool["as_of"], iso(self.stale_at))
        self.assertAlmostEqual(pool["age_hours"], 4.0, delta=0.1)   # 7h old, read at 4h
        self.assertEqual(pool["scored_at"], pool["as_of"])
        status, d = self.get_json(f"/api/score?address={addr('Live', 0)}&age=2")
        created = calendar.timegm(time.strptime(d["pool"]["created_at"], ISO))
        self.assertEqual(d["pool"]["scored_at"], iso(created + 2 * HOUR))

    def test_cohort_pool_without_live_candles_uses_its_stored_pull(self):
        a = addr("Pump", 3)
        status, d = self.get_json(f"/api/score?address={a}")
        self.assertEqual(status, 200)
        pool = d["pool"]
        self.assertEqual(pool["data"], "cohort_snapshot")
        self.assertTrue(pool["in_cohort"])
        self.assertEqual(pool["age_hours"], OBS_HOURS)  # scored where its pull ends

    def test_pool_outside_the_registry_takes_coingeckos_launchpad(self):
        status, d = self.get_json(f"/api/score?address={NEW_POOL}")
        self.assertEqual(status, 200)
        self.assertEqual(d["pool"]["launchpad"], "pump-fun")
        self.assertFalse(d["pool"]["in_cohort"])
        self.assertEqual(d["pool"]["market_source"], "live")
        self.assert_card_shape(d)

    def test_odds_hidden_below_300(self):
        # 24 lookalikes on the rare launchpad have a 24h outcome at age 6h
        status, d = self.get_json(
            f"/api/score?address={addr('Rare', 1)}&age=6")
        self.assertEqual(status, 200)
        dead = d["score"]["odds"]["dead_next24h"]
        self.assertTrue(dead["odds_display_hidden"])
        self.assertLess(dead["n"], 300)
        self.assertNotIn("p", dead)
        self.assertNotIn("ci95", dead)
        self.assertNotIn("successes", dead)        # p would be successes / n

    def test_age_parameter_scores_an_earlier_age(self):
        status, d = self.get_json(
            f"/api/score?address={addr('Live', 0)}&age=3")
        self.assertEqual(status, 200)
        self.assertEqual(d["pool"]["age_hours"], 3.0)
        self.assertAlmostEqual(d["score"]["age_hours"], 3.0)

    def test_card_is_cached_and_fresh_rebuilds_it(self):
        # a fixed age keeps the cache key fixed (it is the age in minutes)
        a = addr("Live", 0)
        _, first = self.get_json(f"/api/score?address={a}&age=2")
        _, again = self.get_json(f"/api/score?address={a}&age=2")
        self.assertEqual(first["generated_at"], again["generated_at"])
        time.sleep(1.1)
        _, fresh = self.get_json(f"/api/score?address={a}&age=2&fresh=1")
        self.assertNotEqual(first["generated_at"], fresh["generated_at"])

    # ---- Solana Actions (blinks) ----------------------------------------
    def test_actions_manifest_has_cors_and_blink_rules(self):
        status, headers, body = self.get("/actions.json")
        self.assertEqual(status, 200)
        rules = json.loads(body)["rules"]
        self.assertIn({"pathPattern": "/blink", "apiPath": "/api/blink"},
                      rules)
        self.assertIn({"pathPattern": "/api/blink/**",
                       "apiPath": "/api/blink/**"}, rules)
        self.assertEqual(headers["access-control-allow-origin"], "*")
        self.assertEqual(headers["x-action-version"], "2.4")
        self.assertEqual(headers["x-blockchain-ids"],
                         "solana:5eykt4UsFv8P8NJdTREpY1vzqKqZKvdp")
        status, headers, body = self.get("/actions.json", method="OPTIONS")
        self.assertEqual((status, body), (204, b""))
        self.assertIn("POST", headers["access-control-allow-methods"])
        self.assertEqual(headers["allow"], "GET, HEAD, OPTIONS")

    def test_blink_links_default_to_https_behind_a_proxy(self):
        old_trust = server.Handler.trust_proxy
        server.Handler.trust_proxy = True
        try:
            cases = [
                ({}, "https"),
                ({"Forwarded": "for=203.0.113.1;proto=http"}, "http"),
                ({"Forwarded": "for=203.0.113.1;proto=http, "
                               "for=10.0.0.1;proto=https"}, "https"),
                ({"X-Forwarded-Proto": "http"}, "http"),
                ({"X-Forwarded-Ssl": "on"}, "https"),
            ]
            for extra, scheme in cases:
                with self.subTest(extra=extra, scheme=scheme):
                    con = http.client.HTTPConnection("127.0.0.1", self.port,
                                                     timeout=60)
                    headers = {"Host": "public.example"}
                    headers.update(extra)
                    con.request("GET", "/api/blink", headers=headers)
                    response = con.getresponse()
                    payload = json.loads(response.read())
                    con.close()
                    self.assertEqual(response.status, 200)
                    href = payload["links"]["actions"][0]["href"]
                    self.assertTrue(
                        href.startswith(f"{scheme}://public.example/"), href)
            def duplicate_header(name, values):
                con = http.client.HTTPConnection("127.0.0.1", self.port,
                                                 timeout=60)
                con.putrequest("GET", "/api/blink", skip_host=True,
                               skip_accept_encoding=True)
                con.putheader("Host", "public.example")
                for value in values:
                    con.putheader(name, value)
                con.endheaders()
                response = con.getresponse()
                payload = json.loads(response.read())
                con.close()
                return payload["links"]["actions"][0]["href"]

            href = duplicate_header(
                "Forwarded", ["for=203.0.113.1;proto=http",
                              "for=10.0.0.1;proto=https"])
            self.assertTrue(href.startswith("https://public.example/"), href)
            href = duplicate_header("X-Forwarded-Proto", ["http", "https"])
            self.assertTrue(href.startswith("https://public.example/"), href)
            con = http.client.HTTPConnection("127.0.0.1", self.port,
                                             timeout=60)
            con.putrequest("GET", "/api/blink", skip_host=True,
                           skip_accept_encoding=True)
            con.putheader("Host", "public.example")
            con.putheader("Forwarded", "for=203.0.113.1;proto=http")
            con.putheader("X-Forwarded-Proto", "https")
            con.endheaders()
            response = con.getresponse()
            payload = json.loads(response.read())
            con.close()
            href = payload["links"]["actions"][0]["href"]
            self.assertTrue(href.startswith("https://public.example/"), href)
        finally:
            server.Handler.trust_proxy = old_trust

    def test_blink_share_urls_are_browser_fallbacks(self):
        status, headers, _body = self.get("/blink")
        self.assertEqual(status, 302)
        self.assertEqual(headers["location"], "/")
        mint = addr("BmkMint", 0)
        pool = addr("BmkPond", 0)
        status, headers, _body = self.get(f"/blink/{mint}")
        self.assertEqual(status, 302)
        self.assertEqual(headers["location"], f"/?pool={pool}")
        status, headers, _body = self.get(f"/blink?mint={mint}")
        self.assertEqual(status, 302)
        self.assertEqual(headers["location"], f"/?pool={pool}")

    def test_blink_share_mint_lookup_is_rate_limited(self):
        mint = addr("BmkMint", 0)
        with mock.patch.object(server.Handler.book, "allow",
                               return_value=False):
            status, _headers, body = self.get(f"/blink/{mint}")
        self.assertEqual(status, 429)
        self.assertEqual(json.loads(body)["error"], "rate_limited")

    def test_blink_metadata_accepts_a_mint_input(self):
        status, headers, body = self.get("/api/blink")
        d = json.loads(body)
        self.assertEqual(status, 200)
        self.assertEqual(d["type"], "action")
        self.assertTrue(d["icon"].startswith("http://127.0.0.1:"))
        self.assertIn("Paste a Solana token mint", d["description"])
        self.assertIn("N=300", d["description"])
        actions = d["links"]["actions"]
        self.assertEqual(len(actions), 1)
        action = actions[0]
        self.assertEqual(action["type"], "post")
        self.assertIn("mint={mint}", action["href"])
        parameter = action["parameters"][0]
        self.assertEqual(parameter["name"], "mint")
        self.assertTrue(parameter["required"])
        self.assertEqual(headers["access-control-allow-origin"], "*")

    def test_blink_get_with_mint_shows_real_engine_odds(self):
        mint = addr("LiveMint", 0)
        status, d = self.get_json(f"/api/blink?mint={mint}")
        self.assertEqual(status, 200)
        self.assertIn("dead@24h: ", d["description"])
        self.assertIn("95% CI", d["description"])
        self.assertIn("N=", d["description"])
        self.assertIn("2x by 7d: hidden", d["description"])
        self.assertIn(addr("Live", 0), d["description"])
        actions = d["links"]["actions"]
        self.assertEqual(actions[0]["href"],
                         actions[0]["href"].split("?")[0] + f"?mint={mint}")

    def test_blink_post_returns_completed_odds_action(self):
        mint = addr("LiveMint", 0)
        status, headers, d = self.post_json(
            f"/api/blink?mint={mint}", {"account": NEW_POOL})
        self.assertEqual(status, 200)
        self.assertEqual(d["type"], "post")
        self.assertNotIn("transaction", d)
        self.assertIn("Base Rate:", d["message"])
        nxt = d["links"]["next"]
        self.assertEqual(nxt["type"], "inline")
        action = nxt["action"]
        self.assertEqual(action["type"], "completed")
        self.assertIn("dead@24h: ", action["description"])
        self.assertIn("95% CI", action["description"])
        self.assertIn("N=", action["description"])
        self.assertIn(addr("Live", 0), action["description"])
        self.assertEqual(headers["x-action-version"], "2.4")

    def test_blink_post_reads_mint_from_action_data_and_path(self):
        mint = addr("LiveMint", 0)
        status, _headers, d = self.post_json(
            "/api/blink", {"account": NEW_POOL, "data": {"mint": mint}})
        self.assertEqual(status, 200)
        self.assertEqual(d["type"], "post")
        status, _headers, d = self.post_json(
            f"/api/blink/{mint}", {"account": NEW_POOL})
        self.assertEqual(status, 200)
        self.assertIn("dead@24h",
                      d["links"]["next"]["action"]["description"])

    def test_blink_hides_every_number_below_300_lookalikes(self):
        mint = addr("RareMint", 1)
        status, _headers, d = self.post_json(
            f"/api/blink?mint={mint}", {"account": NEW_POOL})
        self.assertEqual(status, 200)
        description = d["links"]["next"]["action"]["description"]
        self.assertIn("dead@24h: hidden", description)
        self.assertIn("below 300", description)
        odds_lines = [line for line in description.splitlines()
                      if line.startswith(("dead@24h", "2x by 7d"))]
        self.assertTrue(odds_lines)
        self.assertFalse(any("%" in line for line in odds_lines), description)

    def test_blink_mint_resolution_prefers_migrated_then_liquid_base_pool(self):
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        db = os.path.join(tmp, "registry.db")
        build_registry(db)
        mint = addr("ChooseMint", 0)
        original, migrated, liquid = (addr(tag, 0) for tag in
                                      ("ChooseA", "ChooseB", "ChooseC"))
        con = sqlite3.connect(db)
        try:
            con.execute("ALTER TABLE pools ADD COLUMN migrated_pool_address TEXT")
            birth = NOW - 5 * HOUR
            for pool, reserve in ((original, 10.0), (migrated, 1.0),
                                  (liquid, 100.0)):
                add_pool_row(con, pool, "CHOICE / SOL", "pump-fun", birth,
                             base_token="solana_" + mint)
                con.execute("UPDATE pools SET reserve_usd=? WHERE address=?",
                            (reserve, pool))
            con.execute("UPDATE pools SET migrated_pool_address=? WHERE address=?",
                        (migrated, original))
            con.commit()
        finally:
            con.close()
        pool, count = blink.resolve_mint(db, mint)
        self.assertEqual((pool["address"], count), (migrated, 3))
        con = sqlite3.connect(db)
        try:
            con.execute("UPDATE pools SET migrated_pool_address=NULL")
            con.commit()
        finally:
            con.close()
        pool, _ = blink.resolve_mint(db, mint)
        self.assertEqual(pool["address"], liquid)

    def test_blink_quote_side_migration_does_not_override_a_base_pool(self):
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        db = os.path.join(tmp, "registry.db")
        build_registry(db)
        mint = addr("SideMint", 0)
        other = addr("PairedMint", 0)
        base, quote_src, quote_dest = (addr(tag, 0) for tag in
                                       ("SideBase", "SideQuote", "SideDest"))
        con = sqlite3.connect(db)
        try:
            con.execute("ALTER TABLE pools ADD COLUMN migrated_pool_address TEXT")
            birth = NOW - 5 * HOUR
            add_pool_row(con, base, "SIDE / SOL", "pump-fun", birth,
                         base_token="solana_" + mint)
            add_pool_row(con, quote_src, "PAIR / SIDE", "pump-fun", birth,
                         base_token="solana_" + other,
                         quote_token="solana_" + mint)
            add_pool_row(con, quote_dest, "PAIR / SIDE", "pump-fun", birth,
                         base_token="solana_" + other,
                         quote_token="solana_" + mint)
            for pool, reserve in ((base, 100.0), (quote_src, 1.0),
                                  (quote_dest, 999.0)):
                con.execute("UPDATE pools SET reserve_usd=? WHERE address=?",
                            (reserve, pool))
            con.execute("UPDATE pools SET migrated_pool_address=? WHERE address=?",
                        (quote_dest, quote_src))
            con.commit()
        finally:
            con.close()
        pool, count = blink.resolve_mint(db, mint)
        self.assertEqual((pool["address"], count), (base, 3))

    def test_blink_action_error_contract_for_rate_limit_and_failure(self):
        mint = addr("BmkMint", 0)
        with mock.patch.object(server.Handler.book, "allow",
                               return_value=False):
            status, headers, body = self.get(f"/api/blink?mint={mint}")
        self.assertEqual(status, 429)
        self.assertIn("message", json.loads(body))
        self.assertEqual(headers["x-action-version"], "2.4")
        with mock.patch.object(self.svc, "card",
                               side_effect=RuntimeError("boom")):
            status, headers, body = self.get(f"/api/blink?mint={mint}")
        self.assertEqual(status, 500)
        self.assertIn("message", json.loads(body))
        self.assertEqual(headers["x-action-version"], "2.4")

    def test_blink_preserves_card_retry_after(self):
        mint = addr("BmkMint", 0)
        refusal = ({"ok": False, "detail": "paid build limit",
                    "retry_after_s": 4321}, 429)
        with mock.patch.object(self.svc, "card", return_value=refusal):
            status, headers, d = self.post_json(
                f"/api/blink?mint={mint}", {"account": NEW_POOL})
        self.assertEqual(status, 429)
        self.assertEqual(headers["retry-after"], "4321")
        self.assertIn("retry-after",
                      headers["access-control-expose-headers"].lower())
        self.assertEqual(d["message"], "paid build limit")

    def test_blink_errors_are_action_errors(self):
        mint = addr("LiveMint", 0)
        bad_paths = [
            ("/api/blink?mint=not-a-mint", {"account": NEW_POOL}, 400),
            (f"/api/blink?mint={addr('Nobody', 0)}", {"account": NEW_POOL}, 404),
            (f"/api/blink?mint={mint}", {}, 400),
            (f"/api/blink?mint={mint}", {"account": ["bad"]}, 400),
        ]
        for path, body, want in bad_paths:
            with self.subTest(path=path, body=body):
                status, _, d = self.post_json(path, body)
                self.assertEqual(status, want)
                self.assertTrue(d["message"])
                self.assertNotIn("ok", d)
                self.assertNotIn("error", d)
        status, d = self.get_json("/api/blink?mint=not-a-mint")
        self.assertEqual(status, 400)
        self.assertTrue(d["message"])

    # ---- errors ---------------------------------------------------------
    def test_error_responses(self):
        cases = [
            ("/api/score?address=not-a-pool", 400, "bad_address"),
            ("/api/score", 400, "bad_address"),
            (f"/api/score?address={addr('Nobody', 0)}", 404, "unknown_pool"),
            (f"/api/score?address={addr('Unreach', 0)}", 503,
             "pool_unavailable"),
            (f"/api/score?address={addr('Ancient', 0)}&age=6", 409,
             "history_truncated"),
            (f"/api/score?address={addr('Gone', 0)}", 503,
             "candles_unavailable"),
            (f"/api/score?address={addr('Boom', 0)}", 500, "internal"),
            (f"/api/score?address={addr('Live', 0)}&age=abc", 400, "bad_age"),
            (f"/api/score?address={addr('Live', 0)}&age=nan", 400, "bad_age"),
            (f"/api/score?address={addr('Live', 0)}&age=inf", 400, "bad_age"),
            (f"/api/score?address={addr('Live', 0)}&age=-1", 400, "bad_age"),
            ("/api/nope", 404, "not_found"),
            ("/no-such-file.css", 404, "not_found"),
        ]
        for path, want_status, want_error in cases:
            with self.subTest(path=path):
                status, d = self.get_json(path)
                self.assertEqual(status, want_status)
                self.assertFalse(d["ok"])
                self.assertEqual(d["error"], want_error)
                self.assertTrue(d["detail"])
        for method in ("POST", "PUT", "DELETE"):
            with self.subTest(method=method):
                status, h, body = self.get("/api/score", method=method)
                self.assertEqual(status, 405)
                self.assertEqual(h["allow"], "GET, HEAD, OPTIONS")
                self.assertEqual(json.loads(body)["error"],
                                 "method_not_allowed")
        for opt_path in ("/api/score", "/api/pool", "/api/ask", "/api/featured"):
            with self.subTest(preflight=opt_path):
                con = http.client.HTTPConnection("127.0.0.1", self.port, timeout=15)
                con.request("OPTIONS", opt_path, headers={
                    "Origin": "https://app.example.test",
                    "Access-Control-Request-Method": "GET",
                    "Access-Control-Request-Headers": "X-API-Key",
                })
                r = con.getresponse()
                body = r.read()
                h = {k.lower(): v for k, v in r.getheaders()}
                con.close()
                self.assertEqual((r.status, body), (204, b""))
                self.assertIn(h.get("access-control-allow-origin"), ("*", "https://app.example.test"))
                self.assertIn("x-api-key", h["access-control-allow-headers"].lower())
                self.assertEqual(h["allow"], "GET, HEAD, OPTIONS")
        con_p = http.client.HTTPConnection("127.0.0.1", self.port, timeout=15)
        con_p.request("OPTIONS", "/api/billing/confirm", headers={
            "Origin": "https://baserate.sieralabs.com",
            "Access-Control-Request-Method": "POST",
        })
        rp = con_p.getresponse()
        rp.read()
        hp = {k.lower(): v for k, v in rp.getheaders()}
        con_p.close()
        self.assertEqual(rp.status, 204)
        self.assertEqual(hp["allow"], "POST, OPTIONS")
        self.assertEqual(hp["access-control-allow-methods"], "POST, OPTIONS")
        status, h, _ = self.get(f"/api/score?address={addr('Gone', 0)}")
        self.assertEqual((status, h["retry-after"]), (503, "60"))

    def test_static_root_cannot_be_escaped(self):
        for path in ("/../server.py", "/..%2fserver.py", "/fonts/../../server.py",
                     "/%2e%2e/service.py"):
            with self.subTest(path=path):
                status, _, body = self.get(path)
                self.assertIn(status, (403, 404))
                self.assertNotIn(b"import", body)
        # a NUL byte (http.client refuses to send one, so a raw socket)
        with socket.create_connection(("127.0.0.1", self.port), timeout=30) as sk:
            sk.sendall(b"GET /a\x00b HTTP/1.0\r\n\r\n")
            reply = b""
            while chunk := sk.recv(65536):
                reply += chunk
        self.assertTrue(reply.startswith(b"HTTP/1.0 404"), reply[:40])
        with socket.create_connection(("127.0.0.1", self.port), timeout=30) as sk:
            sk.sendall(b"GET http://[x HTTP/1.0\r\n\r\n")
            reply = b""
            while chunk := sk.recv(65536):
                reply += chunk
        self.assertTrue(reply.startswith(b"HTTP/1.0 404"), reply[:40])

    def test_daily_limit_sets_retry_after_to_midnight(self):
        a = addr("Live", 0)
        saved = self.svc.budget
        self.fake.costly.add(a)
        try:
            self.svc.budget = service.ClientBudget(per_min=100, pools_per_day=0)
            status, h, body = self.get(f"/api/score?address={a}&fresh=1")
        finally:
            self.fake.costly.discard(a)
            self.svc.budget = saved
        self.assertEqual((status, json.loads(body)["error"]), (429, "daily_limit"))
        self.assertGreater(int(h["retry-after"]), 0)
        self.assertEqual(int(h["retry-after"]), json.loads(body)["retry_after_s"])
        con = http.client.HTTPConnection("127.0.0.1", self.port, timeout=30)
        self.fake.costly.add(a)
        saved = self.svc.budget
        try:
            self.svc.budget = service.ClientBudget(per_min=100, pools_per_day=0)
            con.request("GET", f"/api/score?address={a}&fresh=1")
            r = con.getresponse()
            r.read()
        finally:
            self.fake.costly.discard(a)
            self.svc.budget = saved
            con.close()
        self.assertEqual(len([v for k, v in r.getheaders()
                              if k.lower() == "retry-after"]), 1)

    def test_trust_proxy_limits_by_forwarded_address(self):
        old_book, old_trust = server.Handler.book, server.Handler.trust_proxy
        server.Handler.book = server.RateBook(1)
        server.Handler.trust_proxy = True
        try:
            def get(xff):
                con = http.client.HTTPConnection("127.0.0.1", self.port, timeout=30)
                con.request("GET", "/api/health", headers={"X-Forwarded-For": xff})
                r = con.getresponse()
                r.read()
                con.close()
                return r.status
            codes = [get("10.0.0.1"), get("10.0.0.1"), get("spoof, 10.0.0.2")]

            def raw(lines):
                with socket.create_connection(("127.0.0.1", self.port),
                                              timeout=30) as sk:
                    sk.sendall(b"GET /api/health HTTP/1.0\r\n" + b"".join(
                        b"X-Forwarded-For: " + v + b"\r\n" for v in lines)
                        + b"\r\n")
                    reply = b""
                    while chunk := sk.recv(65536):
                        reply += chunk
                return int(reply.split()[1])
            # the client's own line first, the proxy's appended line last:
            # a fresh spoofed value every time must not buy a fresh bucket
            codes += [raw([b"rand-1", b"10.0.0.3"]), raw([b"rand-2", b"10.0.0.3"])]
        finally:
            server.Handler.book, server.Handler.trust_proxy = old_book, old_trust
        self.assertEqual(codes, [200, 429, 200, 200, 429])

    def test_trust_proxy_prefers_cloudflare_connecting_ip(self):
        old_book, old_trust = server.Handler.book, server.Handler.trust_proxy
        server.Handler.book = server.RateBook(1)
        server.Handler.trust_proxy = True
        try:
            def get(xff, cf=None):
                headers = {"X-Forwarded-For": xff}
                if cf is not None:
                    headers["CF-Connecting-IP"] = cf
                con = http.client.HTTPConnection("127.0.0.1", self.port,
                                                timeout=30)
                con.request("GET", "/api/health", headers=headers)
                r = con.getresponse()
                r.read()
                con.close()
                return r.status

            # the proxy's appended hop is a Cloudflare edge: every visitor
            # behind that edge shares it, so the bucket must follow
            # CF-Connecting-IP instead of the shared edge address
            edge = "104.16.1.1"     # inside 104.16.0.0/13
            codes = [get(edge, cf="203.0.113.9"),
                     get(edge, cf="203.0.113.9"),
                     get(edge, cf="198.51.100.7")]
            self.assertEqual(codes, [200, 429, 200])

            # without the Cloudflare hop in front, a client-sent
            # CF-Connecting-IP must not buy a fresh bucket
            codes = [get("10.0.0.9"), get("10.0.0.9", cf="203.0.113.9")]
            self.assertEqual(codes, [200, 429])
        finally:
            server.Handler.book, server.Handler.trust_proxy = old_book, old_trust

    def test_cloudflare_hop_matches_published_ranges(self):
        # Cloudflare's published list (https://www.cloudflare.com/ips/):
        # every range must be present, so removing one fails here.
        published = [
            "173.245.48.0/20", "103.21.244.0/22", "103.22.200.0/22",
            "103.31.4.0/22", "141.101.64.0/18", "108.162.192.0/18",
            "190.93.240.0/20", "188.114.96.0/20", "197.234.240.0/22",
            "198.41.128.0/17", "162.158.0.0/15", "104.16.0.0/13",
            "104.24.0.0/14", "172.64.0.0/13", "131.0.72.0/22",
            "2400:cb00::/32", "2606:4700::/32", "2803:f800::/32",
            "2405:b500::/32", "2405:8100::/32",
            "2a06:98c0::/29", "2c0f:f248::/32",
        ]
        self.assertEqual(sorted(str(n) for n in server.CLOUDFLARE_NETS),
                         sorted(published))
        for net in published:
            addr = ipaddress.ip_network(net).network_address + 1
            self.assertTrue(server._cloudflare_hop(str(addr)), net)
        outside = ["203.0.113.1", "10.0.0.1", "not-an-ip", "", "104.15.1.1", "240f:c000::1"]
        for addr in outside:
            self.assertFalse(server._cloudflare_hop(addr), addr)

    def test_rate_limit_answers_429(self):
        old = server.Handler.book
        server.Handler.book = server.RateBook(2)
        try:
            got = [self.get("/api/health") for _ in range(3)]
        finally:
            server.Handler.book = old
        self.assertEqual([g[0] for g in got], [200, 200, 429])
        self.assertEqual(got[2][1]["retry-after"], "60")

    def test_static_files_and_cache_headers(self):
        status, h, body = self.get("/")
        self.assertEqual(status, 200)
        self.assertEqual(h["cache-control"], "no-cache")
        self.assertIn(b'id="card"', body)
        for asset in ("/app.js", "/app.css", "/favicon.svg"):
            status, h, _ = self.get(asset)
            self.assertEqual(status, 200, asset)
            self.assertEqual(h["cache-control"], "no-cache", asset)
        status, h, _ = self.get("/fonts/inter.woff2")
        self.assertEqual(status, 200)
        self.assertEqual(h["content-type"], "font/woff2")
        self.assertIn("immutable", h["cache-control"])
        status, h, body = self.get("/", method="HEAD")
        self.assertEqual(status, 200)
        self.assertEqual(body, b"")


CHROME = shutil.which("google-chrome") or shutil.which("chromium")
try:
    from playwright.sync_api import sync_playwright
except ImportError:                      # the browser check is optional
    sync_playwright = None


@unittest.skipUnless(sync_playwright and CHROME,
                     "needs Playwright and Chrome for the browser check")
class TestBrowser(_TestAPIBase):
    """The card in a real browser at phone and desktop widths, against the
    stub-backed server: renders, no overflow, nothing under 11 px."""

    LAYOUT = """() => {
      const vw = document.documentElement.clientWidth, bad = [], tiny = [];
      for (const el of document.querySelectorAll('body *')) {
        const r = el.getBoundingClientRect();
        if (!r.width || !r.height || getComputedStyle(el).display === 'none') continue;
        if (r.right > vw + 0.5 && !el.closest('.chips, pre')) bad.push(el.id || el.tagName);
        const own = [...el.childNodes].some((n) => n.nodeType === 3 && n.textContent.trim());
        if (own && parseFloat(getComputedStyle(el).fontSize) < 11) tiny.push(el.id || el.tagName);
      }
      return {bad, tiny, scroll: document.documentElement.scrollWidth - vw};
    }"""

    def test_card_renders_at_phone_and_desktop_widths(self):
        url = f"http://127.0.0.1:{self.port}/?pool={addr('Live', 0)}"
        with sync_playwright() as pw:
            browser = pw.chromium.launch(executable_path=CHROME,
                                         args=["--no-sandbox"])
            try:
                for width, height in ((320, 640), (390, 844), (1440, 900)):
                    with self.subTest(width=width):
                        page = browser.new_page(
                            viewport={"width": width, "height": height})
                        errors = []
                        page.on("pageerror", lambda e: errors.append(str(e)))
                        page.goto(url, wait_until="networkidle")
                        page.wait_for_selector("#card[aria-busy='false']",
                                               timeout=30000)
                        self.assertEqual(errors, [])
                        self.assertRegex(page.text_content("#big"), r"^\d+%$")
                        self.assertIn("pools most like this one",
                                      page.text_content("#verdict"))
                        self.assertTrue(page.is_visible("#match"))
                        self.assertTrue(page.is_visible("#chart svg"))
                        self.assertFalse(page.is_disabled("#share"))
                        page.click("#apibtn")
                        self.assertIn("/api/score?address=",
                                      page.text_content("#apicode"))
                        layout = page.evaluate(self.LAYOUT)
                        self.assertEqual(layout["scroll"], 0, layout)
                        self.assertEqual(layout["bad"], [])
                        self.assertEqual(layout["tiny"], [])
                        page.close()
            finally:
                browser.close()

    def test_pitch_deck_renders_uniform_slides(self):
        url = f"http://127.0.0.1:{self.port}/pitch"
        with sync_playwright() as pw:
            browser = pw.chromium.launch(executable_path=CHROME,
                                         args=["--no-sandbox"])
            try:
                page = browser.new_page(viewport={"width": 1280, "height": 800})
                errors = []
                page.on("pageerror", lambda e: errors.append(str(e)))
                page.goto(url, wait_until="networkidle")
                page.wait_for_selector(".br-slide-frame.is-stage-active",
                                       timeout=30000)
                self.assertEqual(errors, [])
                heights = []
                for i in range(10):
                    act = page.locator(".br-slide-frame.is-stage-active")
                    heights.append(act.evaluate(
                        "el => Math.round(el.getBoundingClientRect().height)"
                    ))
                    if i < 9:
                        act.locator(".br-edge-arrow.is-next").click()
                self.assertEqual(heights, [620] * 10)
                for width, height in ((320, 640), (390, 844), (1280, 800)):
                    page.set_viewport_size({"width": width, "height": height})
                    layout = page.evaluate(self.LAYOUT)
                    self.assertEqual(layout["scroll"], 0, layout)
                    self.assertEqual(layout["bad"], [])
                    self.assertEqual(layout["tiny"], [])
                page.close()
            finally:
                browser.close()


class TestLivePools(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.key = os.path.join(self.tmp, "key")
        with open(self.key, "w") as f:
            f.write("test-key-not-real\n")

    def counting_get(self, lp, answers):
        """Replace the network under the real _get (key, meter, limiter
        still run): answers maps a path prefix to (doc, status)."""
        calls = []

        def fake_fetch(url, key):
            path = url[len(live.BASE):]
            calls.append(path)
            for prefix, answer in answers.items():
                if path.startswith(prefix):
                    return answer
            return None, 0
        lp._fetch = fake_fetch
        return calls

    def test_unknown_pool_is_remembered_not_asked_again(self):
        lp = LivePools(self.key, self.tmp)
        calls = self.counting_get(lp, {"/pools/": (None, 404)})
        self.assertEqual(lp.pool(NEW_POOL), (None, None))
        self.assertTrue(lp.pool_missing(NEW_POOL))
        self.assertEqual(lp.pool(NEW_POOL), (None, None))
        self.assertEqual(len(calls), 1)
        # a timeout is not a "not found"
        lp2 = LivePools(self.key, os.path.join(self.tmp, "b"))
        self.counting_get(lp2, {"/pools/": (None, 0)})
        lp2.pool(NEW_POOL)
        self.assertFalse(lp2.pool_missing(NEW_POOL))

    def test_fresh_rebuild_never_bypasses_the_coingecko_cache(self):
        db = os.path.join(self.tmp, "registry.db")
        build_registry(db)
        svc = service.CardService(db, cache_dir=os.path.join(self.tmp, "c"),
                                  key_file=self.key)
        a = addr("Live", 0)
        rows = hourly(NOW - 6 * HOUR, 6, 500.0)
        doc = {"data": {"attributes": {"pool_created_at": iso(NOW - 6 * HOUR),
                                       "name": "LIVE / SOL"},
                        "relationships": {"dex": {"data": {"id": "pump-fun"}}}}}
        calls = self.counting_get(svc.live, {
            f"/pools/{a}/ohlcv": ({"data": {"attributes": {"ohlcv_list": rows}}},
                                  200),
            f"/pools/{a}": (doc, 200)})
        for _ in range(3):
            payload, status = svc.card(a, fresh=True)
            self.assertEqual(status, 200)
            self.assertEqual(payload["pool"]["data"], "live")
        self.assertEqual(len(calls), 2)             # one pool read, one candle read

    def test_budget_fails_fast_and_caps_the_day(self):
        from live import RateLimiter
        day = RateLimiter(per_minute=6000, per_day=3)
        self.assertEqual([day.acquire() for _ in range(4)],
                         [True, True, True, False])
        burst = RateLimiter(per_minute=1, per_day=100, burst=5)
        t0 = time.monotonic()
        self.assertEqual([burst.acquire() for _ in range(5)], [True] * 5)
        self.assertLess(time.monotonic() - t0, 0.5)    # a burst does not wait
        self.assertFalse(burst.acquire(max_wait=0.1))
        slow = RateLimiter(per_minute=1, per_day=100, burst=1)
        self.assertTrue(slow.acquire())
        t0 = time.monotonic()
        self.assertFalse(slow.acquire(max_wait=0.1))   # next slot is 60s away
        self.assertLess(time.monotonic() - t0, 0.5)    # refused, not queued

    def test_malformed_candles_never_replace_a_good_copy(self):
        from live import _rows
        good = [1, 2, 3, 4, 5, 6]
        self.assertEqual(_rows({"data": {"attributes": {
            "ohlcv_list": [good, {"x": 1}, [1, 2], "junk"]}}}), [good])
        self.assertIsNone(_rows({"data": {"attributes": {"ohlcv_list": {}}}}))
        self.assertIsNone(_rows({"data": []}))
        self.assertEqual(_rows({"data": {"attributes": {"ohlcv_list": []}}}), [])
        self.assertIsNone(_rows({"data": {"attributes": {"ohlcv_list": [
            ["a", "b", "c", "d", "e", "f"], [1, 2, 3, 4, 5, float("nan")],
            [1, 2, 3, 4, 5, 10 ** 400]]}}}))
        self.assertIsNone(live._num(10 ** 400))
        self.assertIsNone(LivePools._parse_pool({"data": {"attributes": []}}))
        lp = LivePools(self.key, self.tmp, ttl=60)
        then = time.time() - 600
        lp._update(NEW_POOL, candles=[good], candles_at=then)
        self.counting_get(lp, {"/pools/": (
            {"data": {"attributes": {"ohlcv_list": [{"t": 1}]}}}, 200)})
        self.assertEqual(lp.candles(NEW_POOL), ([good], then))
        # an empty list never replaces a copy that had trades ...
        lp2 = LivePools(self.key, os.path.join(self.tmp, "e"), ttl=60)
        lp2._update(NEW_POOL, candles=[good], candles_at=then)
        self.counting_get(lp2, {"/pools/": (
            {"data": {"attributes": {"ohlcv_list": []}}}, 200)})
        self.assertEqual(lp2.candles(NEW_POOL), ([good], then))
        # ... but is the truth for a pool never read before
        self.assertEqual(lp2.candles(OFFLINE)[0], [])

    def test_failed_reads_back_off_and_concurrent_reads_share_one_call(self):
        lp = LivePools(self.key, self.tmp)
        calls = self.counting_get(lp, {"/pools/": (None, 500)})
        lp.candles(NEW_POOL)
        lp.candles(NEW_POOL)
        lp.pool(NEW_POOL)
        lp.pool(NEW_POOL)
        self.assertEqual(len(calls), 2)             # one each, then the back-off
        self.assertFalse(lp.pool_missing(NEW_POOL))  # a 500 is not "unknown"

        lp2 = LivePools(self.key, os.path.join(self.tmp, "b"))
        rows = [[1, 2, 3, 4, 5, 6]]
        seen = []

        def slow_fetch(url, key):
            seen.append(url)
            time.sleep(0.3 if NEW_POOL in url else 0)
            return {"data": {"attributes": {"ohlcv_list": rows}}}, 200
        lp2._fetch = slow_fetch
        threads = [threading.Thread(target=lp2.candles, args=(NEW_POOL,))
                   for _ in range(5)]
        for t in threads:
            t.start()
        time.sleep(0.05)
        t0 = time.monotonic()
        self.assertEqual(lp2.candles(OFFLINE)[0], rows)   # uncached, own call
        self.assertLess(time.monotonic() - t0, 0.2)       # not behind the slow one
        for t in threads:
            t.join()
        self.assertEqual(len([u for u in seen if NEW_POOL in u]), 1)
        self.assertEqual(lp2._flights, {})                # lock table drains

        lp3 = LivePools(self.key, os.path.join(self.tmp, "c"))

        def broken_fetch(url, key):
            raise RuntimeError("boom")
        lp3._fetch = broken_fetch
        with self.assertRaises(RuntimeError):
            lp3.candles(NEW_POOL)
        self.assertEqual(lp3._flights, {})                # even after an exception

    def test_document_without_birth_is_remembered(self):
        lp = LivePools(self.key, self.tmp)
        calls = self.counting_get(lp, {"/pools/": (
            {"data": {"attributes": {"name": "X"}}}, 200)})
        self.assertEqual(lp.pool(NEW_POOL), (None, None))
        self.assertTrue(lp.pool_missing(NEW_POOL))
        lp.pool(NEW_POOL)
        self.assertEqual(len(calls), 1)

    def test_404_on_a_known_pool_backs_off_and_keeps_the_copy(self):
        lp = LivePools(self.key, self.tmp, ttl=60)
        then = time.time() - 600
        meta = {"name": "X / SOL", "created_at": "2026-12-04T00:00:00Z"}
        lp._update(NEW_POOL, pool=meta, pool_at=then)
        calls = self.counting_get(lp, {"/pools/": (None, 404)})
        for _ in range(4):
            self.assertEqual(lp.pool(NEW_POOL), (meta, then))
        self.assertEqual(len(calls), 1)
        self.assertFalse(lp.pool_missing(NEW_POOL))

    def test_redirects_are_refused_and_never_carry_the_key(self):
        from http.server import BaseHTTPRequestHandler, HTTPServer
        seen = []

        class Hop(BaseHTTPRequestHandler):
            def do_GET(self):
                seen.append((self.path, self.headers.get("x-cg-pro-api-key")))
                if self.path == "/start":
                    self.send_response(302)
                    self.send_header("Location", "/elsewhere")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                else:
                    body = b"{}"
                    self.send_response(200)
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)

            def log_message(self, *a):
                pass

        hop = HTTPServer(("127.0.0.1", 0), Hop)
        threading.Thread(target=hop.serve_forever, daemon=True).start()
        self.addCleanup(hop.server_close)
        self.addCleanup(hop.shutdown)
        lp = LivePools(self.key, self.tmp)
        doc, status = lp._fetch(f"http://127.0.0.1:{hop.server_address[1]}/start",
                                "test-key-not-real")
        self.assertEqual((doc, status), (None, 302))
        self.assertEqual([p for p, _ in seen], ["/start"])   # never followed

    def test_meter_is_charged_only_for_calls_that_go_out(self):
        class Meter:
            def __init__(self, ok=True):
                self.ok, self.log = ok, []

            def before_call(self):
                self.log.append("charge")
                if not self.ok:
                    raise SpendRefused("minute")

            def call_skipped(self):
                self.log.append("refund")

            def call_sent(self):
                self.log.append("sent")

        lp = LivePools(self.key, self.tmp)
        rows = [[1, 2, 3, 4, 5, 6]]
        self.counting_get(lp, {"/pools/": (
            {"data": {"attributes": {"ohlcv_list": rows}}}, 200)})
        m = Meter()
        lp.candles(NEW_POOL, m)
        lp.candles(NEW_POOL, m)                  # cached: no second charge
        self.assertEqual(m.log, ["charge", "sent"])
        m2 = Meter()
        lp.limiter = live.RateLimiter(per_minute=1, per_day=0)   # every call skipped
        lp.candles(OFFLINE, m2)
        self.assertEqual(m2.log, ["charge", "refund"])
        self.assertFalse(lp._load(OFFLINE).get("candles_failed_at"))  # not held against it
        m3 = Meter()
        lp.pool(OFFLINE, m3)                     # pool(): same rule
        self.assertEqual(m3.log, ["charge", "refund"])
        self.assertFalse(lp._load(OFFLINE).get("pool_failed_at"))
        lp.limiter = live.RateLimiter()
        with self.assertRaises(SpendRefused):
            lp.candles(ANCIENT, Meter(ok=False))

    def test_skipped_call_refunds_the_client_in_full(self):
        budget = service.ClientBudget(per_min=1, pools_per_day=1,
                                      builds_per_day=1)
        lp = LivePools(self.key, self.tmp)
        lp.limiter = live.RateLimiter(per_minute=1, per_day=0)   # all skipped
        meter = service._Meter(budget, "1.2.3.4", NEW_POOL)
        lp.candles(NEW_POOL, meter)
        self.assertFalse(meter.charged)
        # token, build and pool slot all came back: the next pool is allowed
        self.assertEqual(budget.allow("1.2.3.4", OFFLINE), (True, True))
        lp.limiter = live.RateLimiter()
        calls = self.counting_get(lp, {"/pools/": (
            {"data": {"attributes": {"ohlcv_list": [[1, 2, 3, 4, 5, 6]]}}}, 200)})
        sent = service._Meter(service.ClientBudget(per_min=5), "5.6.7.8", ANCIENT)
        lp.candles(ANCIENT, sent)
        sent.call_skipped()                      # a call went out: no refund
        self.assertTrue(sent.charged)
        self.assertEqual(len(calls), 1)

    def test_prune_drops_only_old_cache_files(self):
        lp = LivePools(self.key, self.tmp)
        lp._update(NEW_POOL, candles=[], candles_at=time.time())
        lp._update(OFFLINE, candles=[], candles_at=time.time())
        old = lp._cache_path(OFFLINE)
        os.utime(old, (time.time() - 2 * 86400,) * 2)
        self.assertEqual(lp.prune(), 1)
        self.assertFalse(os.path.exists(old))
        self.assertTrue(os.path.exists(lp._cache_path(NEW_POOL)))

    def test_no_key_means_no_live_reads(self):
        lp = LivePools(os.path.join(self.tmp, "missing"), self.tmp)
        self.assertEqual(lp.pool(NEW_POOL), (None, None))
        self.assertEqual(lp.candles(NEW_POOL), (None, None))
        self.assertEqual(lp.multi_meta([NEW_POOL]), {})

    def test_failed_refresh_returns_last_copy_with_its_time(self):
        lp = LivePools(os.path.join(self.tmp, "missing"), self.tmp, ttl=60)
        then = time.time() - 600
        lp._update(NEW_POOL, candles=[[1, 2, 3, 4, 5, 6]], candles_at=then)
        rows, at = lp.candles(NEW_POOL)
        self.assertEqual(rows, [[1, 2, 3, 4, 5, 6]])
        self.assertEqual(at, then)

    def test_parse_pool_reads_the_dex_from_relationships(self):
        doc = {"data": {
            "attributes": {"address": NEW_POOL, "name": "X / SOL",
                           "pool_created_at": "2026-12-04T00:00:00Z",
                           "base_token_price_usd": "0.5", "fdv_usd": "10",
                           "market_cap_usd": None,
                           "volume_usd": {"h24": "42.5"}},
            "relationships": {"dex": {"data": {"id": "pump-fun"}}}}}
        p = LivePools._parse_pool(doc)
        self.assertEqual(p["name"], "X / SOL")
        doc["data"]["attributes"]["name"] = "A&amp;B / SOL"
        self.assertEqual(LivePools._parse_pool(doc)["name"], "A&amp;B / SOL")
        self.assertEqual(p["launchpad"], "pump-fun")
        self.assertEqual(p["price_usd"], 0.5)
        self.assertEqual(p["vol_h24_usd"], 42.5)
        self.assertIsNone(p["mcap_usd"])
        self.assertIsNone(LivePools._parse_pool({"data": []}))
        self.assertIsNone(LivePools._parse_pool(None))


class TestKeysAndBilling(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.ks = server.keys.KeyStore(os.path.join(self.tmp, "api_keys.db"))
        self.wallet = "7xKXtg2CW87d97TXJSDpbD5jBkheTqA83TZRuJosgAsU"

    def test_pro_trial_once_per_wallet(self):
        first, err = self.ks.create(label="Trial 1", wallet=self.wallet,
                                    tier="pro_trial", enforce_limit=False)
        self.assertIsNone(err)
        self.assertEqual(first["record"]["daily_limit"], 50000)
        self.assertEqual(first["record"]["rpm_limit"], 300)
        self.assertTrue(first["record"]["expires_at"])

        dup, err2 = self.ks.create(label="Trial 2", wallet=self.wallet,
                                   tier="pro_trial", enforce_limit=False)
        self.assertIsNone(dup)
        self.assertEqual(err2, "trial_used")

    def test_atomic_billing_confirm_and_lost_response_recovery(self):
        intent, ierr = self.ks.create_billing_intent(self.wallet, "pro", "Agent Bot")
        self.assertIsNone(ierr)
        sig = "5" * 88
        with mock.patch.object(server.keys, "verify_usdc_transfer",
                               return_value=(True, None, {"slot": 123})):
            res1, cerr1 = self.ks.confirm_billing_intent(self.wallet, intent["intent_id"], sig)
            self.assertIsNone(cerr1)
            k1 = res1["api_key"]
            rec_id = res1["record"]["id"]
            self.assertEqual(res1["record"]["daily_limit"], 50000)

            # Concurrent/duplicate confirm without rotate=True must NOT rotate the winning secret
            res_dup, cerr_dup = self.ks.confirm_billing_intent(self.wallet, intent["intent_id"], sig)
            self.assertIsNone(res_dup)
            self.assertEqual(cerr_dup, "already_confirmed")
            self.assertEqual(self.ks.check_access(k1)[0], "ok")

            # Explicit recovery (rotate=True) rotates cleanly without creating a second key
            res2, cerr2 = self.ks.confirm_billing_intent(
                self.wallet, intent["intent_id"], sig, rotate=True)
            self.assertIsNone(cerr2)
            self.assertTrue(res2.get("recovered"))
            self.assertEqual(res2["record"]["id"], rec_id)
            self.assertNotEqual(res2["api_key"], k1)
            self.assertEqual(self.ks.check_access(k1)[0], "invalid")
            self.assertEqual(self.ks.check_access(res2["api_key"])[0], "ok")
            self.assertEqual(len(self.ks.list_for_wallet(self.wallet)), 1)

            # A different intent reusing the same signature is rejected
            intent2, _ = self.ks.create_billing_intent(self.wallet, "pro", "Second")
            res3, cerr3 = self.ks.confirm_billing_intent(self.wallet, intent2["intent_id"], sig)
            self.assertIsNone(res3)
            self.assertEqual(cerr3, "signature_already_used")

    def test_rpm_rejection_does_not_spend_daily_quota(self):
        created, _ = self.ks.create(label="Free Key", wallet=self.wallet,
                                    tier="free", enforce_limit=False)
        raw = created["api_key"]
        rb = server.RateBook(120)
        # Exhaust custom 2-per-minute allowance on check_access -> allow -> record_use
        for _ in range(2):
            st, rec = self.ks.check_access(raw)
            self.assertEqual(st, "ok")
            self.assertTrue(rb.allow(rec["id"], per_min=2))
            st2, rec = self.ks.record_use(raw, "/api/ask")
            self.assertEqual(st2, "ok")
        self.assertEqual(rec["remaining_today"], 498)
        # Next burst request rejected by RPM bucket must NOT decrement remaining_today
        st, rec = self.ks.check_access(raw)
        self.assertEqual(st, "ok")
        self.assertFalse(rb.allow(rec["id"], per_min=2))
        self.assertEqual(self.ks.lookup(raw)["remaining_today"], 498)

    def test_pro_trial_recovery_preserves_expiry_and_prevents_second_trial(self):
        first, err = self.ks.create(label="Trial A", wallet=self.wallet,
                                    tier="pro_trial", enforce_limit=False)
        self.assertIsNone(err)
        k1 = first["api_key"]
        rec_id = first["record"]["id"]
        exp = first["record"]["expires_at"]

        recov, rerr = self.ks.create(label="Trial A", wallet=self.wallet,
                                     tier="pro_trial", enforce_limit=False, recover=True)
        self.assertIsNone(rerr)
        self.assertTrue(recov.get("recovered"))
        self.assertEqual(recov["record"]["id"], rec_id)
        self.assertEqual(recov["record"]["expires_at"], exp)
        self.assertNotEqual(recov["api_key"], k1)
        self.assertEqual(self.ks.check_access(k1)[0], "invalid")
        self.assertEqual(self.ks.check_access(recov["api_key"])[0], "ok")
        self.assertEqual(len(self.ks.list_for_wallet(self.wallet)), 1)

        # Once revoked, recover=True still must not issue a second trial
        self.assertIsNotNone(self.ks.revoke_by_id(self.wallet, rec_id))
        denied, derr = self.ks.create(label="Trial B", wallet=self.wallet,
                                      tier="pro_trial", enforce_limit=False, recover=True)
        self.assertIsNone(denied)
        self.assertEqual(derr, "trial_used")

    def test_rotate_key_and_revoked_rejected(self):
        created, _ = self.ks.create(label="My Key", wallet=self.wallet,
                                    tier="free", enforce_limit=False)
        k1 = created["api_key"]
        rec_id = created["record"]["id"]

        rot, rerr = self.ks.rotate_key(self.wallet, rec_id)
        self.assertIsNone(rerr)
        self.assertTrue(rot.get("recovered"))
        self.assertNotEqual(rot["api_key"], k1)
        self.assertEqual(self.ks.check_access(k1)[0], "invalid")
        self.assertEqual(self.ks.check_access(rot["api_key"])[0], "ok")

        other, oerr = self.ks.rotate_key("8xKXtg2CW87d97TXJSDpbD5jBkheTqA83TZRuJosgAsV", rec_id)
        self.assertIsNone(other)
        self.assertEqual(oerr, "not_found")

        self.assertIsNotNone(self.ks.revoke_by_id(self.wallet, rec_id))
        rev, rverr = self.ks.rotate_key(self.wallet, rec_id)
        self.assertIsNone(rev)
        self.assertEqual(rverr, "key_revoked")

    def test_verify_usdc_transfer_expired_unlanded(self):
        bh = "11111111111111111111111111111111"
        chain = list(range(100, 341, 32)) + [340]
        parents = _chained_blocks_helper(chain, 99)

        def fake_rpc(_url, method, params, timeout=12):
            if method == "getFirstAvailableBlock":
                return 50
            if method == "getSlot":
                return 340
            if method == "getBlocks":
                return [b for b in chain if params[0] <= b <= params[1]]
            if method == "getSignatureStatuses":
                sigs = params[0] if params else []
                if sigs and all(s == "p" * 88 for s in sigs):
                    return {"context": {"slot": 360}, "value": [{"slot": 100} for _ in sigs]}
                return {"context": {"slot": 360}, "value": [None]}
            if method == "getBlock":
                s = int(params[0])
                opts = params[1] if len(params) > 1 and isinstance(params[1], dict) else {}
                if opts.get("transactionDetails") == "signatures":
                    return {"signatures": ["p" * 88], "parentSlot": parents.get(s, 99)}
                return {"blockHeight": 250, "parentSlot": parents.get(s, 99)}
            return None

        with mock.patch.object(server.keys, "rpc_call", side_effect=fake_rpc), \
             mock.patch.object(server.keys.time, "sleep", return_value=None):
            ok, err, info = server.keys.verify_usdc_transfer(
                "https://rpc.example", "5" * 88, self.wallet,
                server.keys.USDC_MINT_MAINNET, 10_000_000,
                retries=2, delay_s=0.0, tx_blockhash=bh,
                blockhash_valid_height=200, issued_slot=100,
            )
        self.assertFalse(ok)
        self.assertEqual(err, "transaction_expired_unlanded")
        self.assertIsNone(info)

        # Incomplete RPC history (firstAvailableBlock > issued_slot) retains recovery as history_pruned_unverified
        def incomplete_history(_url, method, params, timeout=12):
            if method == "getFirstAvailableBlock":
                return 150
            if method == "getSlot":
                return 340
            if method == "getBlocks":
                return [100]
            if method == "getSignatureStatuses":
                return {"context": {"slot": 360}, "value": [None]}
            if method == "getBlock":
                return {"blockHeight": 250}
            return None

        with mock.patch.object(server.keys, "rpc_call", side_effect=incomplete_history), \
             mock.patch.object(server.keys.time, "sleep", return_value=None):
            ok2, err2, _ = server.keys.verify_usdc_transfer(
                "https://rpc.example", "5" * 88, self.wallet,
                server.keys.USDC_MINT_MAINNET, 10_000_000,
                retries=1, delay_s=0.0, tx_blockhash=bh,
                blockhash_valid_height=200, issued_slot=100,
            )
        self.assertFalse(ok2)
        self.assertEqual(err2, "history_pruned_unverified")
        self.assertNotEqual(err2, "transaction_expired_unlanded")
        self.assertFalse(server.keys._is_terminal_non_payment(err2))

        # Status snapshot lagging behind finalized slot (status_slot < fin_slot) retains recovery
        def lagging_status_node(_url, method, params, timeout=12):
            if method == "getFirstAvailableBlock":
                return 50
            if method == "getSlot":
                return 340
            if method == "getSignatureStatuses":
                return {"context": {"slot": 290}, "value": [None]}
            if method == "getBlock":
                return {"blockHeight": 250}
            return None

        with mock.patch.object(server.keys, "rpc_call", side_effect=lagging_status_node), \
             mock.patch.object(server.keys.time, "sleep", return_value=None):
            ok3, err3, _ = server.keys.verify_usdc_transfer(
                "https://rpc.example", "5" * 88, self.wallet,
                server.keys.USDC_MINT_MAINNET, 10_000_000,
                retries=1, delay_s=0.0, tx_blockhash=bh,
                blockhash_valid_height=200, issued_slot=100,
            )
        self.assertFalse(ok3)
        self.assertNotEqual(err3, "transaction_expired_unlanded")
        self.assertFalse(server.keys._is_terminal_non_payment(err3))

        # Ledger blocks present but signature history unindexed (probe returns None) retains recovery
        def unindexed_sig_history(_url, method, params, timeout=12):
            if method == "getFirstAvailableBlock":
                return 50
            if method == "getSlot":
                return 340
            if method == "getBlocks":
                return [b for b in chain if params[0] <= b <= params[1]]
            if method == "getBlock":
                s = int(params[0])
                opts = params[1] if len(params) > 1 and isinstance(params[1], dict) else {}
                if opts.get("transactionDetails") == "signatures":
                    return {"signatures": ["p" * 88], "parentSlot": parents.get(s, 99)}
                return {"blockHeight": 250, "parentSlot": parents.get(s, 99)}
            if method == "getSignatureStatuses":
                return {"context": {"slot": 360}, "value": [None]}
            return None

        with mock.patch.object(server.keys, "rpc_call", side_effect=unindexed_sig_history), \
             mock.patch.object(server.keys.time, "sleep", return_value=None):
            ok4, err4, _ = server.keys.verify_usdc_transfer(
                "https://rpc.example", "5" * 88, self.wallet,
                server.keys.USDC_MINT_MAINNET, 10_000_000,
                retries=1, delay_s=0.0, tx_blockhash=bh,
                blockhash_valid_height=200, issued_slot=100,
            )
        self.assertFalse(ok4)
        self.assertNotEqual(err4, "transaction_expired_unlanded")
        self.assertFalse(server.keys._is_terminal_non_payment(err4))

    def test_terminal_failed_payment_cleared_and_second_sig_rejected(self):
        intent, _ = self.ks.create_billing_intent(self.wallet, "pro", "FailTest")
        bh = "11111111111111111111111111111111"
        sig1 = "4" * 88
        sig2 = "7" * 88
        self.ks.record_blockhash_height(bh, 300, 100)
        rec, err = self.ks.record_pending_tx(self.wallet, intent["intent_id"], sig1, bh)
        self.assertIsNone(err)
        self.assertEqual(len(self.ks.list_pending_intents(self.wallet)), 1)

        # Resubmitting identical signature is idempotent; a second distinct sig is rejected
        same, serr = self.ks.record_pending_tx(self.wallet, intent["intent_id"], sig1, bh)
        self.assertIsNone(serr)
        self.assertTrue(same.get("resubmitted"))
        dup, derr = self.ks.record_pending_tx(self.wallet, intent["intent_id"], sig2, bh)
        self.assertIsNone(dup)
        self.assertEqual(derr, "pending_signature_exists")

        # On-chain terminal error removes sig1 from pending list & permanently rejects sig1
        with mock.patch.object(server.keys, "rpc_call",
                               return_value={"meta": {"err": {"InstructionError": [1, "Custom"]}}}):
            res, cerr = self.ks.confirm_billing_intent(self.wallet, intent["intent_id"], sig1)
        self.assertIsNone(res)
        self.assertIn("on-chain transaction failed", cerr)
        self.assertEqual(self.ks.list_pending_intents(self.wallet), [])

        res_retry, cerr_retry = self.ks.confirm_billing_intent(self.wallet, intent["intent_id"], sig1)
        self.assertIsNone(res_retry)
        self.assertEqual(cerr_retry, "signature_failed_on_chain")

        # Failed intent is released (status='failed'), so rebinding old intent fails while a new checkout succeeds cleanly
        rec_old, err_old = self.ks.record_pending_tx(self.wallet, intent["intent_id"], sig2, bh)
        self.assertIsNone(rec_old)
        self.assertTrue(err_old)
        intent_retry, err_new = self.ks.create_billing_intent(self.wallet, "pro", "RetryAfterFail")
        self.assertIsNone(err_new)
        rec2, err2 = self.ks.record_pending_tx(self.wallet, intent_retry["intent_id"], sig2, bh)
        self.assertIsNone(err2)
        self.assertEqual(rec2["tx_signature"], sig2)

    def test_verify_usdc_transfer_checks_memo_before_claiming_signature(self):
        pro_intent, _ = self.ks.create_billing_intent(self.wallet, "pro", "Pro")
        sig = "6" * 88
        target_memo = "baserate:ord_enterprise_other"

        def fake_tx(_url, method, _params, timeout=12):
            if method == "getTransaction":
                return {
                    "slot": 999,
                    "transaction": {"message": {
                        "accountKeys": [{"pubkey": self.wallet, "signer": True}],
                        "instructions": [{"program": "spl-memo", "parsed": target_memo}],
                    }},
                    "meta": {
                        "err": None,
                        "preTokenBalances": [],
                        "postTokenBalances": [{
                            "accountIndex": 1,
                            "mint": server.keys.USDC_MINT_MAINNET,
                            "owner": self.ks.treasury,
                            "uiTokenAmount": {"amount": str(50_000_000)},
                        }],
                    },
                }
            return None

        with mock.patch.object(server.keys, "rpc_call", side_effect=fake_tx):
            # Pro intent MUST reject Enterprise memo without claiming sig
            res_pro, err_pro = self.ks.confirm_billing_intent(self.wallet, pro_intent["intent_id"], sig)
            self.assertIsNone(res_pro)
            self.assertIn("memo", err_pro)

            # Release Pro reservation, open Enterprise intent, and confirm cleanly with exact matching memo & same sig
            self.assertTrue(self.ks.cancel_billing_intent(self.wallet, pro_intent["intent_id"]))
            ent_intent2, _ = self.ks.create_billing_intent(self.wallet, "enterprise", "Ent")
            target_memo = f"baserate:{ent_intent2['intent_id']}"
            res_ent, err_ent = self.ks.confirm_billing_intent(self.wallet, ent_intent2["intent_id"], sig)
            self.assertIsNone(err_ent)
            self.assertEqual(res_ent["record"]["tier"], "enterprise")

    def test_validate_rpc_url_rejects_cleartext_credentialed_http(self):
        self.assertEqual(
            server.keys.validate_rpc_url("https://mainnet.helius-rpc.com/?api-key=abc"),
            "https://mainnet.helius-rpc.com/?api-key=abc",
        )
        self.assertEqual(
            server.keys.validate_rpc_url("http://127.0.0.1:8899"),
            "http://127.0.0.1:8899",
        )
        for bad in (
            "http://mainnet.helius-rpc.com/?api-key=abc",
            "http://user:pass@rpc.example.com",
            "http://127.0.0.1:8899/?api-key=secret",
            "http://rpc.example.com",
        ):
            with self.assertRaises(ValueError):
                server.keys.validate_rpc_url(bad)

    def test_treasury_balance_subtracts_disappeared_account_and_missing_owner_retries(self):
        # 1) Disappearing pre-state treasury balance cancels out a matching post-state credit (net 0)
        tx_disappear = {
            "slot": 500,
            "transaction": {"message": {"accountKeys": [{"pubkey": self.wallet, "signer": True}]}},
            "meta": {
                "err": None,
                "preTokenBalances": [{
                    "accountIndex": 1,
                    "mint": server.keys.USDC_MINT_MAINNET,
                    "owner": self.ks.treasury,
                    "uiTokenAmount": {"amount": "10000000"},
                }],
                "postTokenBalances": [{
                    "accountIndex": 2,
                    "mint": server.keys.USDC_MINT_MAINNET,
                    "owner": self.ks.treasury,
                    "uiTokenAmount": {"amount": "10000000"},
                }],
            },
        }
        with mock.patch.object(server.keys, "rpc_call", return_value=tx_disappear):
            ok, err, _ = server.keys.verify_usdc_transfer(
                "https://rpc.example", "8" * 88, self.ks.treasury,
                server.keys.USDC_MINT_MAINNET, 10_000_000,
                expected_sender=self.wallet, retries=1, delay_s=0.0,
            )
        self.assertFalse(ok)
        self.assertTrue(err.startswith("insufficient_payment:"))
        self.assertIn("received 0.00 USDC", err)

        # 2) Token balance entries missing `owner` metadata must retry & stay non-terminal
        tx_gap = {
            "slot": 501,
            "transaction": {"message": {"accountKeys": [{"pubkey": self.wallet, "signer": True}, "SomeUnknownAta111111111111111111111111111111"]}},
            "meta": {
                "err": None,
                "preTokenBalances": [],
                "postTokenBalances": [{
                    "accountIndex": 1,
                    "mint": server.keys.USDC_MINT_MAINNET,
                    "uiTokenAmount": {"amount": "10000000"},
                }],
            },
        }
        with mock.patch.object(server.keys, "rpc_call", return_value=tx_gap):
            ok2, err2, _ = server.keys.verify_usdc_transfer(
                "https://rpc.example", "8" * 88, self.ks.treasury,
                server.keys.USDC_MINT_MAINNET, 10_000_000,
                retries=1, delay_s=0.0,
            )
        self.assertFalse(ok2)
        self.assertIn("incomplete", err2)
        self.assertFalse(server.keys._is_terminal_non_payment(err2))

    def test_cross_tab_checkout_reservation_and_atomic_pending_sig(self):
        intent1, err1 = self.ks.create_billing_intent(self.wallet, "pro", "Tab 1")
        self.assertIsNone(err1)
        conflict, err2 = self.ks.create_billing_intent(self.wallet, "enterprise", "Tab 2")
        self.assertEqual(err2, "checkout_in_progress")
        self.assertEqual(conflict["active_intent"]["intent_id"], intent1["intent_id"])

        # Canceling unpaid reservation frees checkout; once pending_sig is bound, cancel is refused
        self.assertTrue(self.ks.cancel_billing_intent(self.wallet, intent1["intent_id"]))
        intent2, err3 = self.ks.create_billing_intent(self.wallet, "pro", "Tab 2")
        self.assertIsNone(err3)
        bh = "11111111111111111111111111111111"
        sig1 = "3" * 88
        sig2 = "9" * 88
        # Untracked blockhash must be rejected before binding
        untracked, uerr = self.ks.record_pending_tx(self.wallet, intent2["intent_id"], sig1, bh)
        self.assertIsNone(untracked)
        self.assertEqual(uerr, "unknown_blockhash")

        self.ks.record_blockhash_height(bh, 300, 100)
        rec, berr = self.ks.record_pending_tx(self.wallet, intent2["intent_id"], sig1, bh)
        self.assertIsNone(berr)
        self.assertEqual(rec["tx_signature"], sig1)
        self.assertFalse(self.ks.cancel_billing_intent(self.wallet, intent2["intent_id"]))

        # Confirming intent2 with a different signature sig2 must fail with pending_signature_exists
        res, cerr = self.ks.confirm_billing_intent(self.wallet, intent2["intent_id"], sig2)
        self.assertIsNone(res)
        self.assertEqual(cerr, "pending_signature_exists")

        # Expired unlanded intent releases the checkout reservation cleanly
        chain_exp = list(range(100, 341, 32)) + [340]
        parents_exp = _chained_blocks_helper(chain_exp, 99)

        def expired_rpc(_url, method, params, timeout=12):
            if method == "getFirstAvailableBlock":
                return 50
            if method == "getSlot":
                return 340
            if method == "getBlocks":
                return [b for b in chain_exp if params[0] <= b <= params[1]]
            if method == "getSignatureStatuses":
                sigs = params[0] if params else []
                if sigs and all(s == "p" * 88 for s in sigs):
                    return {"context": {"slot": 360}, "value": [{"slot": 100} for _ in sigs]}
                return {"context": {"slot": 360}, "value": [None]}
            if method == "getBlock":
                s = int(params[0])
                opts = params[1] if len(params) > 1 and isinstance(params[1], dict) else {}
                if opts.get("transactionDetails") == "signatures":
                    return {"signatures": ["p" * 88], "parentSlot": parents_exp.get(s, 99)}
                return {"blockHeight": 350, "parentSlot": parents_exp.get(s, 99)}
            return None

        with mock.patch.object(server.keys, "rpc_call", side_effect=expired_rpc), \
             mock.patch.object(server.keys.time, "sleep", return_value=None):
            rexp, cexp = self.ks.confirm_billing_intent(self.wallet, intent2["intent_id"], sig1)
        self.assertIsNone(rexp)
        self.assertEqual(cexp, "transaction_expired_unlanded")
        # Retrying confirmation with matching expired sig replays expiry without RPC; distinct sig does not
        rexp2, cexp2 = self.ks.confirm_billing_intent(self.wallet, intent2["intent_id"], sig1)
        self.assertIsNone(rexp2)
        self.assertEqual(cexp2, "transaction_expired_unlanded")
        rexp_other, cexp_other = self.ks.confirm_billing_intent(self.wallet, intent2["intent_id"], sig2)
        self.assertIsNone(rexp_other)
        self.assertEqual(cexp_other, "checkout_expired_or_cancelled")
        # Subsequent intent creation succeeds instead of returning checkout_in_progress
        intent3, err4 = self.ks.create_billing_intent(self.wallet, "enterprise", "Tab 3")
        self.assertIsNone(err4)
        self.assertEqual(intent3["tier"], "enterprise")

    def test_find_associated_token_address_torsion_regression(self):
        # Owner whose nonce=255 candidate decompresses to an Ed25519 torsion point outside
        # libsodium's main subgroup; Solana findProgramAddressSync selects bump 253 instead.
        self.assertEqual(
            server.keys.find_associated_token_address(
                "Dpqsy7y1d5AyzkuaGvM1WY5kZ7h8N1t3WxCxSbzrf73u",
                server.keys.USDC_MINT_MAINNET,
            ),
            "38TaJenxfvnMDTmBybrsW7QEM3rqpiRHfr6HE1RvwAK7",
        )

    def test_load_dotenv_respects_existing_env(self):
        env_path = os.path.join(self.tmp, ".env")
        with open(env_path, "w") as f:
            f.write("# comment line\nBASE_RATE_TEST_A=from_dotenv\n"
                    "export BASE_RATE_TEST_B=\"quoted value\"\n")
        with mock.patch.dict(os.environ, {"BASE_RATE_TEST_A": "from_process"}, clear=False):
            os.environ.pop("BASE_RATE_TEST_B", None)
            server._load_dotenv(env_path)
            self.assertEqual(os.environ.get("BASE_RATE_TEST_A"), "from_process")
            self.assertEqual(os.environ.get("BASE_RATE_TEST_B"), "quoted value")
            os.environ.pop("BASE_RATE_TEST_B", None)

    def test_keystore_state_migrates_outside_cache_and_survives_prune(self):
        cache_dir = os.path.join(self.tmp, "cache")
        state_dir = os.path.join(self.tmp, "state")
        os.makedirs(cache_dir)
        legacy_db = os.path.join(cache_dir, "api_keys.db")
        legacy = server.keys.KeyStore(legacy_db)
        created, cerr = legacy.create(label="Cache Key", wallet=self.wallet,
                                      tier="free", enforce_limit=False)
        self.assertIsNone(cerr)
        intent, ierr = legacy.create_billing_intent(self.wallet, "pro", "Migrate Me")
        self.assertIsNone(ierr)

        with self.assertRaises(ValueError):
            server.keystore_db_path(cache_dir, os.path.join(cache_dir, "state"))
        db_path = server.keystore_db_path(cache_dir, state_dir)
        self.assertEqual(db_path, os.path.join(state_dir, "api_keys.db"))
        migrated = server.keys.KeyStore(db_path)
        self.assertIsNotNone(migrated.lookup(created["api_key"]))
        self.assertIsNotNone(migrated.get_billing_intent(self.wallet, intent["intent_id"]))

        live_cache_dir = os.path.join(cache_dir, "live")
        os.makedirs(live_cache_dir)
        pool_cache = os.path.join(live_cache_dir, addr("Live", 0) + ".json")
        with open(pool_cache, "w") as f:
            json.dump({"pool": {"address": addr("Live", 0)}}, f)
        old = time.time() - 90000
        os.utime(pool_cache, (old, old))
        os.utime(legacy_db, (old, old))
        pruned = LivePools(os.path.join(self.tmp, "missing-key"), cache_dir, ttl=60).prune()
        self.assertGreaterEqual(pruned, 1)
        self.assertFalse(os.path.exists(pool_cache))
        self.assertTrue(os.path.isfile(db_path))
        self.assertIsNotNone(migrated.lookup(created["api_key"]))

        # The authoritative copy also survives an operator clearing the whole cache directory.
        shutil.rmtree(cache_dir)
        self.assertIsNotNone(migrated.lookup(created["api_key"]))
        self.assertIsNotNone(migrated.get_billing_intent(self.wallet, intent["intent_id"]))

        # Publishing a migration copy never replaces a destination another process created first.
        race_src_db = os.path.join(self.tmp, "race-src.db")
        race_src = server.keys.KeyStore(race_src_db)
        src_key, _ = race_src.create(label="Race Source", wallet=self.wallet, tier="free", enforce_limit=False)
        race_dst_db = os.path.join(self.tmp, "race-dst.db")
        race_dst = server.keys.KeyStore(race_dst_db)
        dst_key, _ = race_dst.create(label="Race Destination", wallet=self.wallet, tier="free", enforce_limit=False)
        self.assertFalse(server._copy_sqlite_db(race_src_db, race_dst_db))
        self.assertIsNotNone(race_dst.lookup(dst_key["api_key"]))
        self.assertIsNone(race_dst.lookup(src_key["api_key"]))

    def test_expiry_probe_recovers_landed_slot_when_transaction_index_times_out(self):
        sig = "4" * 88

        def fake_rpc(_url, method, _params, timeout=12):
            if method == "getFirstAvailableBlock":
                return 0
            if method == "getSlot":
                return 150
            if method == "getBlock":
                return {"blockHeight": 250}
            if method == "getTransaction":
                raise TimeoutError("index timeout")
            if method == "getSignatureStatuses":
                return {"context": {"slot": 150}, "value": [{"slot": 120, "err": None}]}
            return None

        with mock.patch.object(server.keys, "rpc_call", side_effect=fake_rpc):
            complete, expired, landed = server.keys._probe_rpc_unlanded_expiry(
                "http://rpc.test", sig, 200, 100, deadline_mono=time.monotonic() + 5)
        self.assertEqual((complete, expired, landed), (True, False, 120))

    def test_blockhash_lease_keeps_earliest_issued_slot(self):
        bh = "11111111111111111111111111111111"
        with self.ks._connect() as conn:
            conn.execute(
                "INSERT INTO blockhash_leases (blockhash, last_valid_block_height, issued_slot, recorded_at) VALUES (?, ?, NULL, ?)",
                ("legacy" + bh[:27], 250, server.keys._utc_iso()),
            )
            conn.commit()
        self.ks.record_blockhash_height("legacy" + bh[:27], 300, 120)
        with self.ks._connect() as conn:
            migrated_slot = conn.execute(
                "SELECT issued_slot FROM blockhash_leases WHERE blockhash = ?",
                ("legacy" + bh[:27],),
            ).fetchone()["issued_slot"]
        self.assertEqual(migrated_slot, 120)
        self.ks.record_blockhash_height(bh, 300, 110)
        self.ks.record_blockhash_height(bh, 320, 100)
        intent, ierr = self.ks.create_billing_intent(self.wallet, "pro", "Earliest Slot")
        self.assertIsNone(ierr)
        rec, rerr = self.ks.record_pending_tx(self.wallet, intent["intent_id"], "3" * 88, bh)
        self.assertIsNone(rerr)
        stored = self.ks.get_billing_intent(self.wallet, intent["intent_id"])
        self.assertEqual(stored["issued_slot"], 100)

    def test_bounded_timeout_never_extends_remaining_budget(self):
        timeout = server.keys._bounded_timeout(8, time.monotonic() + 0.04)
        self.assertLessEqual(timeout, 0.04)

    def test_confirm_unsigned_released_reservation_before_first_request(self):
        for release in ("cancelled", "expired"):
            with self.subTest(release=release):
                intent, ierr = self.ks.create_billing_intent(self.wallet, "pro", f"Released {release}")
                self.assertIsNone(ierr)
                if release == "cancelled":
                    self.assertTrue(self.ks.cancel_billing_intent(self.wallet, intent["intent_id"]))
                else:
                    with self.ks._connect() as conn:
                        conn.execute(
                            "UPDATE billing_intents SET status = 'expired' WHERE id = ? AND wallet = ?",
                            (intent["intent_id"], self.wallet),
                        )
                sig = ("6" if release == "cancelled" else "7") * 88
                with mock.patch.object(server.keys, "verify_usdc_transfer",
                                       return_value=(True, None, {"slot": 900})):
                    res, cerr = self.ks.confirm_billing_intent(self.wallet, intent["intent_id"], sig)
                self.assertIsNone(cerr)
                self.assertTrue(res["api_key"].startswith("br_live_"))

        # An unrelated earlier failed signature must not poison a later valid payment.
        failed_intent, _ = self.ks.create_billing_intent(self.wallet, "pro", "Unrelated Failed")
        self.assertTrue(self.ks.cancel_billing_intent(self.wallet, failed_intent["intent_id"]))
        with self.ks._connect() as conn:
            conn.execute(
                "UPDATE billing_intents SET failed_sig = ? WHERE id = ? AND wallet = ?",
                ("9" * 88, failed_intent["intent_id"], self.wallet),
            )
        with mock.patch.object(server.keys, "verify_usdc_transfer",
                               return_value=(True, None, {"slot": 901})):
            res, cerr = self.ks.confirm_billing_intent(
                self.wallet, failed_intent["intent_id"], "5" * 88)
        self.assertIsNone(cerr)
        self.assertTrue(res["api_key"].startswith("br_live_"))

        # A signature already proven expired/unlanded must still short-circuit before verification.
        expired_intent, _ = self.ks.create_billing_intent(self.wallet, "pro", "Already Expired")
        expired_sig = "8" * 88
        with self.ks._connect() as conn:
            conn.execute(
                "UPDATE billing_intents SET status = 'expired', expired_sig = ? WHERE id = ? AND wallet = ?",
                (expired_sig, expired_intent["intent_id"], self.wallet),
            )
        with mock.patch.object(server.keys, "verify_usdc_transfer",
                               side_effect=AssertionError("verification must not run")):
            res, cerr = self.ks.confirm_billing_intent(
                self.wallet, expired_intent["intent_id"], expired_sig)
        self.assertIsNone(res)
        self.assertEqual(cerr, "transaction_expired_unlanded")


class TestKeysHTTP(_TestAPIBase):
    def test_stats_returns_last_good_snapshot_on_refresh_failure(self):
        first = self.svc.stats()
        self.assertIn("registry_pools", first)
        self.assertFalse(first["stats_stale"])
        self.assertTrue(first["stats_collected_at"])
        # Force refresh failure on next 30s expiration and confirm cached snapshot persists with stale flag
        self.svc._stats_snap = (first, -1000.0, first["stats_collected_at"], False)
        with mock.patch.object(service.sqlite3, "connect", side_effect=RuntimeError("db busy")):
            fallback = self.svc.stats()
            self.assertEqual(fallback["registry_pools"], first["registry_pools"])
            self.assertEqual(fallback["stats_collected_at"], first["stats_collected_at"])
            self.assertTrue(fallback["stats_stale"])
        # Recovery clears stale flag on next successful refresh
        self.svc._stats_snap = (fallback, -1000.0, fallback["stats_collected_at"], True)
        recovered = self.svc.stats()
        self.assertFalse(recovered["stats_stale"])
        # Cold start with no snapshot must still propagate error
        fresh_svc = service.CardService(self.db, cache_dir=self.tmp, key_file=os.path.join(self.tmp, "missing"))
        with mock.patch.object(service.sqlite3, "connect", side_effect=RuntimeError("db busy")):
            with self.assertRaises(RuntimeError):
                fresh_svc.stats()

    def test_keys_rotate_authenticated_context_cache_and_no_url_keys(self):
        from nacl.signing import SigningKey
        tmp_db = os.path.join(self.tmp, "http_keys.db")
        ks = server.keys.KeyStore(tmp_db)
        sk = SigningKey(b"\x12" * 32)
        wallet = server.keys.b58encode(bytes(sk.verify_key))
        ata = server.keys.find_associated_token_address(wallet, server.keys.USDC_MINT_MAINNET)
        other_ata = "5xKXtg2CW87d97TXJSDpbD5jBkheTqA83TZRuJosgAsP"
        created, _ = ks.create(label="HTTP Key", wallet=wallet, tier="free", enforce_limit=False)
        token = "br_sess_testtok"
        rpc_calls = []

        intent, _ = ks.create_billing_intent(wallet, "pro", "Relay Test")
        bh = "11111111111111111111111111111111"
        raw_tx = _make_signed_checkout_tx(sk, intent, bh, include_compute_budget=True)
        expected_send_sig, _ = server.keys.parse_signed_tx(base64.b64encode(raw_tx).decode())
        rpc_mode = {"send_ok": True}

        def fake_rpc(_url, method, _params, timeout=12):
            rpc_calls.append(method)
            if method == "getBalance":
                return {"value": 2_000_000}
            if method == "getTokenAccountsByOwner":
                return {"value": [
                    {"pubkey": other_ata, "account": {"data": {"parsed": {"info": {"tokenAmount": {"amount": "15000000"}}}}}},
                    {"pubkey": ata, "account": {"data": {"parsed": {"info": {"tokenAmount": {"amount": "5000000"}}}}}},
                ]}
            if method == "getLatestBlockhash":
                return {
                    "context": {"slot": 100},
                    "value": {"blockhash": bh, "lastValidBlockHeight": 999},
                }
            if method == "getAccountInfo":
                return {"value": {"lamports": 2039280}}
            if method == "sendTransaction":
                return expected_send_sig if rpc_mode["send_ok"] else None
            return None

        # Clear class-level caches before testing
        server.Handler._rpc_ctx_cache.clear()
        server.Handler._treasury_ata_cache.clear()
        with mock.patch.object(server.Handler, "_keystore", return_value=(ks, server.RateBook(120))), \
             mock.patch.object(ks, "authenticate_session", return_value=wallet), \
             mock.patch.object(server.keys, "rpc_call", side_effect=fake_rpc):
            con = http.client.HTTPConnection("127.0.0.1", self.port, timeout=30)

            # Query-parameter API key lookup/revocation MUST be refused (CWE-598)
            con.request("GET", f"/api/keys?key={created['api_key']}")
            r_url = con.getresponse()
            r_url.read()
            self.assertEqual(r_url.status, 401)
            con.request("DELETE", f"/api/keys?key={created['api_key']}")
            r_del_url = con.getresponse()
            r_del_url.read()
            self.assertEqual(r_del_url.status, 401)

            # Unauthenticated /api/solana/context?wallet=... serves static context with 0 RPC calls
            con.request("GET", f"/api/solana/context?wallet={wallet}&ata={ata}")
            r_pub = con.getresponse()
            pub_data = json.loads(r_pub.read())
            self.assertEqual(r_pub.status, 200)
            self.assertNotIn("sol_lamports", pub_data)
            self.assertEqual(len(rpc_calls), 0)

            # Authenticated /api/solana/context populates ATA balance & caches repeat reads
            con.request("GET", f"/api/solana/context?wallet={wallet}&ata={ata}",
                        headers={"Authorization": f"Bearer {token}"})
            r2 = con.getresponse()
            ctx_data = json.loads(r2.read())
            self.assertEqual(r2.status, 200)
            self.assertEqual(ctx_data["usdc_atomic"], 20_000_000)
            self.assertEqual(ctx_data["usdc_ata_atomic"], 5_000_000)
            self.assertTrue(ctx_data["treasury_ata_exists"])
            first_calls = len(rpc_calls)
            con.request("GET", f"/api/solana/context?wallet={wallet}&ata={ata}",
                        headers={"Authorization": f"Bearer {token}"})
            r2b = con.getresponse()
            r2b.read()
            self.assertEqual(r2b.status, 200)
            self.assertEqual(len(rpc_calls), first_calls)

            # Pre-broadcast durable persistence via /api/solana/send + /api/keys pending_intents
            rpc_mode["send_ok"] = False
            con.request("POST", "/api/solana/send",
                        body=json.dumps({"tx_base64": base64.b64encode(raw_tx).decode(),
                                         "intent_id": intent["intent_id"]}),
                        headers={"Content-Type": "application/json",
                                 "Authorization": f"Bearer {token}"})
            rs_amb = con.getresponse()
            rs_amb.read()
            self.assertEqual(rs_amb.status, 502)
            # Signature must already be bound durably after ambiguous 502 before resend
            self.assertEqual([p["intent_id"] for p in ks.list_pending_intents(wallet)],
                             [intent["intent_id"]])

            rpc_mode["send_ok"] = True
            con.request("POST", "/api/solana/send",
                        body=json.dumps({"tx_base64": base64.b64encode(raw_tx).decode(),
                                         "intent_id": intent["intent_id"]}),
                        headers={"Content-Type": "application/json",
                                 "Authorization": f"Bearer {token}"})
            rs = con.getresponse()
            rs_data = json.loads(rs.read())
            self.assertEqual(rs.status, 200)
            self.assertEqual(rs_data["signature"], expected_send_sig)

            # Check key rotation works via POST /api/keys/rotate & pending_intents surfaced on GET /api/keys
            con.request("GET", "/api/keys", headers={"Authorization": f"Bearer {token}"})
            rk = con.getresponse()
            kdata = json.loads(rk.read())
            self.assertEqual(len(kdata["pending_intents"]), 1)
            self.assertEqual(kdata["pending_intents"][0]["intent_id"], intent["intent_id"])

            con.request("POST", "/api/keys/rotate",
                        body=json.dumps({"id": created["record"]["id"]}),
                        headers={"Content-Type": "application/json",
                                 "Authorization": f"Bearer {token}"})
            r = con.getresponse()
            rot_data = json.loads(r.read())
            self.assertEqual(r.status, 200)
            self.assertTrue(rot_data["ok"])
            self.assertTrue(rot_data["recovered"])
            self.assertNotEqual(rot_data["api_key"], created["api_key"])
            self.assertEqual(ks.check_access(created["api_key"])[0], "invalid")
            self.assertEqual(ks.check_access(rot_data["api_key"])[0], "ok")

            # Cross-tab reservation returns 409 & billing error emits single Access-Control-Allow-Origin header
            con.request("POST", "/api/billing/intent",
                        body=json.dumps({"tier": "enterprise", "label": "Tab 2"}),
                        headers={"Content-Type": "application/json",
                                 "Authorization": f"Bearer {token}"})
            r_conf = con.getresponse()
            conf_data = json.loads(r_conf.read())
            self.assertEqual(r_conf.status, 409)
            self.assertEqual(conf_data["error"], "pending_payment_exists")

            con.request("POST", "/api/billing/confirm",
                        body=json.dumps({"intent_id": intent["intent_id"], "tx_signature": "bad"}),
                        headers={"Content-Type": "application/json",
                                 "Authorization": f"Bearer {token}"})
            r_err = con.getresponse()
            r_err.read()
            self.assertEqual(r_err.status, 400)
            self.assertEqual(len(r_err.headers.get_all("access-control-allow-origin") or []), 1)

            # Metered validation error on /api/score?age=-1 MUST return updated X-RateLimit-Remaining header
            rem_before = ks.lookup(rot_data["api_key"])["remaining_today"]
            con.request("GET", "/api/score?age=-1",
                        headers={"X-API-Key": rot_data["api_key"]})
            r_bad = con.getresponse()
            r_bad.read()
            con.close()
            self.assertEqual(r_bad.status, 400)
            self.assertEqual(int(r_bad.getheader("X-RateLimit-Remaining")), rem_before - 1)
            self.assertEqual(r_bad.getheader("X-RateLimit-Limit"), "500")

    def test_proof_missing_skill_is_none_while_zero_is_preserved(self):
        with mock.patch("builtins.open", mock.mock_open(read_data='{"brier": 0.08}')):
            svc1 = service.CardService(self.db, cache_dir=self.tmp, key_file=os.path.join(self.tmp, "missing"))
            p1 = svc1._load_proof()
            self.assertEqual(p1["heldout_brier"], 0.08)
            self.assertIsNone(p1["heldout_skill_pct"])
        with mock.patch("builtins.open", mock.mock_open(
            read_data='{"brier": 0.08, "brier_skill_vs_launchpad_rate": 0.0}'
        )):
            svc2 = service.CardService(self.db, cache_dir=self.tmp, key_file=os.path.join(self.tmp, "missing"))
            p2 = svc2._load_proof()
            self.assertEqual(p2["heldout_skill_pct"], 0.0)
        with mock.patch("builtins.open", mock.mock_open(
            read_data='{"brier": "NaN", "brier_skill_vs_launchpad_rate": "Infinity", "n_test_scored": true}'
        )):
            svc3 = service.CardService(self.db, cache_dir=self.tmp, key_file=os.path.join(self.tmp, "missing"))
            p3 = svc3._load_proof()
            self.assertIsNone(p3["heldout_brier"])
            self.assertIsNone(p3["heldout_skill_pct"])
            self.assertIsNone(p3["heldout_n"])
            # Must serialize strictly as valid JSON without NaN
            json.dumps(p3, allow_nan=False)
        with mock.patch("builtins.open", mock.mock_open(
            read_data='{"brier": ' + ("9" * 400) + ', "brier_skill_vs_launchpad_rate": -0.05}'
        )):
            svc4 = service.CardService(self.db, cache_dir=self.tmp, key_file=os.path.join(self.tmp, "missing"))
            p4 = svc4._load_proof()
            self.assertIsNone(p4["heldout_brier"])
            self.assertEqual(p4["heldout_skill_pct"], -5.0)
        with mock.patch("builtins.open", mock.mock_open(
            read_data='{"brier": 0.08, "brier_skill_vs_launchpad_rate": 1e307}'
        )):
            svc5 = service.CardService(self.db, cache_dir=self.tmp, key_file=os.path.join(self.tmp, "missing"))
            p5 = svc5._load_proof()
            self.assertEqual(p5["heldout_brier"], 0.08)
            self.assertIsNone(p5["heldout_skill_pct"])
            json.dumps(p5, allow_nan=False)

    def test_billing_confirm_coalesces_concurrent_requests_and_unknown_ata_is_null(self):
        wallet = "7xKXtg2CW87d97TXJSDpbD5jBkheTqA83TZRuJosgAsU"
        ata = "2xKXtg2CW87d97TXJSDpbD5jBkheTqA83TZRuJosgAsU"
        ks = server.keys.KeyStore(os.path.join(self.tmp, "coalesce.db"))
        token = "br_sess_coalesce_test"
        intent, _ = ks.create_billing_intent(wallet, "pro", "Coalesce")
        sig = "5" * 88

        # 1) RPC getAccountInfo error sets treasury_ata_exists=None (unknown, not False) without caching
        def rpc_err(_url, method, _params, timeout=12):
            if method == "getBalance":
                return {"value": 5_000_000}
            if method == "getTokenAccountsByOwner":
                return {"value": [{"pubkey": ata, "account": {"data": {"parsed": {"info": {"tokenAmount": {"amount": "20000000"}}}}}}]}
            if method == "getTokenAccountBalance":
                return {"value": {"amount": "20000000"}}
            if method == "getAccountInfo":
                raise OSError("rpc timeout")
            if method == "getLatestBlockhash":
                return {"context": {"slot": 100}, "value": {"blockhash": "11111111111111111111111111111111", "lastValidBlockHeight": 200}}
            return None

        server.Handler._rpc_ctx_cache.clear()
        server.Handler._treasury_ata_cache.clear()
        server.Handler._confirm_inflight.clear()
        with mock.patch.object(server.Handler, "_keystore", return_value=(ks, server.RateBook(120))), \
             mock.patch.object(ks, "authenticate_session", return_value=wallet), \
             mock.patch.object(server.keys, "rpc_call", side_effect=rpc_err):
            con = http.client.HTTPConnection("127.0.0.1", self.port, timeout=15)
            con.request("GET", f"/api/solana/context?wallet={wallet}&ata={ata}",
                        headers={"Authorization": f"Bearer {token}"})
            r = con.getresponse()
            ctx_data = json.loads(r.read())
            con.close()
            self.assertEqual(r.status, 200)
            self.assertIsNone(ctx_data["treasury_ata_exists"])
            self.assertEqual(len(server.Handler._treasury_ata_cache), 0)
            self.assertEqual(len(server.Handler._rpc_ctx_cache), 0)

        # 2) Concurrent overlapping confirms share a single semaphore slot & single confirm_billing_intent call
        import threading
        confirm_calls = 0
        entered = threading.Event()
        release = threading.Event()

        def fake_confirm(w, iid, s, rotate=False):
            nonlocal confirm_calls
            confirm_calls += 1
            entered.set()
            release.wait()
            return ({
                "api_key": "br_live_coalesced_secret",
                "record": {"id": "key_coal", "label": "Coalesce", "tier": "pro", "tier_name": "Pro Agent"},
                "recovered": False,
            }, None)

        results = []

        def worker():
            c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=15)
            c.request("POST", "/api/billing/confirm",
                      body=json.dumps({"intent_id": intent["intent_id"], "tx_signature": sig}),
                      headers={"Content-Type": "application/json", "Authorization": f"Bearer {token}"})
            resp = c.getresponse()
            results.append((resp.status, json.loads(resp.read())))
            c.close()

        with mock.patch.object(server.Handler, "_keystore", return_value=(ks, server.RateBook(120))), \
             mock.patch.object(ks, "authenticate_session", return_value=wallet), \
             mock.patch.object(server.Handler, "_billing_confirm_sem", threading.BoundedSemaphore(1)), \
             mock.patch.object(ks, "confirm_billing_intent", side_effect=fake_confirm):
            t1 = threading.Thread(target=worker)
            t2 = threading.Thread(target=worker)
            started = []
            try:
                t1.start()
                started.append(t1)
                self.assertTrue(entered.wait(timeout=5.0))
                with server.Handler._confirm_inflight_lock:
                    inflight1 = next(iter(server.Handler._confirm_inflight.values()))
                t2.start()
                started.append(t2)
                self.assertTrue(inflight1["joined"].wait(timeout=5.0))
            finally:
                release.set()
                for th in started:
                    th.join(timeout=5.0)

        self.assertEqual(confirm_calls, 1)
        self.assertEqual(len(results), 2)
        self.assertTrue(all(st == 200 and body["api_key"] == "br_live_coalesced_secret" for st, body in results))

        # 3) Concurrent rotate=True waiter after non-rotating leader returns already_confirmed retries rotation
        rot_entered = threading.Event()
        rot_release = threading.Event()
        rot_results = []

        def fake_rot_confirm(w, iid, s, rotate=False):
            if not rotate:
                rot_entered.set()
                rot_release.wait()
                return None, "already_confirmed"
            return ({
                "api_key": "br_live_rotated_secret",
                "record": {"id": "key_coal", "label": "Coalesce", "tier": "pro", "tier_name": "Pro Agent"},
                "recovered": True,
            }, None)

        def worker_rot(rotate_flag):
            c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=15)
            c.request("POST", "/api/billing/confirm",
                      body=json.dumps({"intent_id": intent["intent_id"], "tx_signature": sig, "rotate": rotate_flag}),
                      headers={"Content-Type": "application/json", "Authorization": f"Bearer {token}"})
            resp = c.getresponse()
            rot_results.append((rotate_flag, resp.status, json.loads(resp.read())))
            c.close()

        server.Handler._confirm_inflight.clear()
        with mock.patch.object(server.Handler, "_keystore", return_value=(ks, server.RateBook(120))), \
             mock.patch.object(ks, "authenticate_session", return_value=wallet), \
             mock.patch.object(server.Handler, "_billing_confirm_sem", threading.BoundedSemaphore(1)), \
             mock.patch.object(ks, "confirm_billing_intent", side_effect=fake_rot_confirm):
            tr1 = threading.Thread(target=worker_rot, args=(False,))
            tr2 = threading.Thread(target=worker_rot, args=(True,))
            started_rot = []
            try:
                tr1.start()
                started_rot.append(tr1)
                self.assertTrue(rot_entered.wait(timeout=5.0))
                with server.Handler._confirm_inflight_lock:
                    inflight_rot = next(iter(server.Handler._confirm_inflight.values()))
                tr2.start()
                started_rot.append(tr2)
                self.assertTrue(inflight_rot["joined"].wait(timeout=5.0))
            finally:
                rot_release.set()
                for th in started_rot:
                    th.join(timeout=5.0)

        rot_map = {flag: (st, body) for flag, st, body in rot_results}
        self.assertEqual(rot_map[False][0], 400)
        self.assertEqual(rot_map[False][1]["detail"], "already_confirmed")
        self.assertEqual(rot_map[True][0], 200)
        self.assertEqual(rot_map[True][1]["api_key"], "br_live_rotated_secret")

        # 4) Concurrent first-issuance success (rotate=False leader) MUST share same secret with rotate=True waiter
        first_entered = threading.Event()
        first_release = threading.Event()
        first_results = []
        first_calls = 0

        def fake_first_confirm(w, iid, s, rotate=False):
            nonlocal first_calls
            first_calls += 1
            first_entered.set()
            first_release.wait()
            return ({
                "api_key": "br_live_first_issued_secret",
                "record": {"id": "key_first", "label": "First", "tier": "pro", "tier_name": "Pro Agent"},
                "recovered": False,
            }, None)

        def worker_first(rotate_flag):
            c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=15)
            c.request("POST", "/api/billing/confirm",
                      body=json.dumps({"intent_id": intent["intent_id"], "tx_signature": sig, "rotate": rotate_flag}),
                      headers={"Content-Type": "application/json", "Authorization": f"Bearer {token}"})
            resp = c.getresponse()
            first_results.append((rotate_flag, resp.status, json.loads(resp.read())))
            c.close()

        server.Handler._confirm_inflight.clear()
        with mock.patch.object(server.Handler, "_keystore", return_value=(ks, server.RateBook(120))), \
             mock.patch.object(ks, "authenticate_session", return_value=wallet), \
             mock.patch.object(server.Handler, "_billing_confirm_sem", threading.BoundedSemaphore(1)), \
             mock.patch.object(ks, "confirm_billing_intent", side_effect=fake_first_confirm):
            tf1 = threading.Thread(target=worker_first, args=(False,))
            tf2 = threading.Thread(target=worker_first, args=(True,))
            started_first = []
            try:
                tf1.start()
                started_first.append(tf1)
                self.assertTrue(first_entered.wait(timeout=5.0))
                with server.Handler._confirm_inflight_lock:
                    inflight_first = next(iter(server.Handler._confirm_inflight.values()))
                tf2.start()
                started_first.append(tf2)
                self.assertTrue(inflight_first["joined"].wait(timeout=5.0))
            finally:
                first_release.set()
                for th in started_first:
                    th.join(timeout=5.0)

        self.assertEqual(first_calls, 1)
        fmap = {flag: (st, body) for flag, st, body in first_results}
        self.assertEqual(fmap[False][1]["api_key"], "br_live_first_issued_secret")
        self.assertEqual(fmap[True][1]["api_key"], "br_live_first_issued_secret")

    def test_verify_usdc_transfer_missing_meta_is_retryable(self):
        tx_no_meta = {"slot": 502, "meta": None, "transaction": {}}
        with mock.patch.object(server.keys, "rpc_call", return_value=tx_no_meta), \
             mock.patch.object(server.keys.time, "sleep", return_value=None):
            ok, err, _ = server.keys.verify_usdc_transfer(
                "https://rpc.example", "8" * 88, server.keys.DEFAULT_TREASURY,
                server.keys.USDC_MINT_MAINNET, 10_000_000,
                retries=2, delay_s=0.0,
            )
        self.assertFalse(ok)
        self.assertIn("metadata unavailable", err)
        self.assertFalse(server.keys._is_terminal_non_payment(err))

    def test_solana_send_respects_shared_rpc_sem_limit(self):
        from nacl.signing import SigningKey
        sk = SigningKey(b"\x13" * 32)
        wallet = server.keys.b58encode(bytes(sk.verify_key))
        ks = server.keys.KeyStore(os.path.join(self.tmp, "sendsem.db"))
        intent, _ = ks.create_billing_intent(wallet, "pro", "SendSem")
        bh = "11111111111111111111111111111111"
        ks.record_blockhash_height(bh, 300, 100)
        raw_tx = _make_signed_checkout_tx(sk, intent, bh)
        import threading
        sem = threading.BoundedSemaphore(1)
        sem.acquire()  # Exhaust shared slot before request arrives
        try:
            with mock.patch.object(server.Handler, "_keystore", return_value=(ks, server.RateBook(120))), \
                 mock.patch.object(ks, "authenticate_session", return_value=wallet), \
                 mock.patch.object(server.Handler, "_rpc_send_sem", sem):
                c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=15)
                c.request("POST", "/api/solana/send",
                          body=json.dumps({"tx_base64": base64.b64encode(raw_tx).decode(),
                                           "intent_id": intent["intent_id"]}),
                          headers={"Content-Type": "application/json",
                                   "Authorization": "Bearer br_sess_sendsem"})
                resp = c.getresponse()
                body = json.loads(resp.read())
                c.close()
            self.assertEqual(resp.status, 503)
            self.assertEqual(body["error"], "rpc_busy")
            # Pending signature MUST NOT be bound when relay slot could not be acquired
            self.assertEqual(ks.list_pending_intents(wallet), [])
        finally:
            sem.release()

    def test_siws_challenge_binds_and_verifies_configured_domain(self):
        from nacl.signing import SigningKey
        sk = SigningKey.generate()
        wallet = server.keys.b58encode(bytes(sk.verify_key))
        ks_dom = server.keys.KeyStore(
            os.path.join(self.tmp, "siws.db"),
            domain="app.example.test",
        )
        ch, err = ks_dom.create_challenge(wallet)
        self.assertIsNone(err)
        self.assertEqual(ch["domain"], "app.example.test")
        self.assertIn("Domain: app.example.test", ch["message"])
        sig_b58 = server.keys.b58encode(sk.sign(ch["message"].encode("utf-8")).signature)

        ks_other = server.keys.KeyStore(
            os.path.join(self.tmp, "siws.db"),
            domain="other.example.test",
        )
        bad_res, bad_err = ks_other.verify_challenge(wallet, ch["nonce"], sig_b58)
        self.assertIsNone(bad_res)
        self.assertEqual(bad_err, "invalid_challenge")

        ok_res, ok_err = ks_dom.verify_challenge(wallet, ch["nonce"], sig_b58)
        self.assertIsNone(ok_err)
        self.assertEqual(ok_res["wallet"], wallet)

    def test_record_blockhash_height_prunes_expired_leases(self):
        ks = server.keys.KeyStore(os.path.join(self.tmp, "prune.db"))
        with ks._connect() as conn:
            conn.execute(
                "INSERT INTO blockhash_leases (blockhash, last_valid_block_height, issued_slot, recorded_at) "
                "VALUES (?, ?, ?, ?)",
                ("oldhash1111111111111111111111111111", 50, 10, "2020-01-01T00:00:00Z"),
            )
        ks.record_blockhash_height("newhash1111111111111111111111111111", 400, 300)
        with ks._connect() as conn:
            rows = conn.execute("SELECT blockhash FROM blockhash_leases").fetchall()
        hashes = [r["blockhash"] for r in rows]
        self.assertNotIn("oldhash1111111111111111111111111111", hashes)
        self.assertIn("newhash1111111111111111111111111111", hashes)

    def test_revoked_key_rejected_by_lookup_and_http_get_keys(self):
        wallet = "7xKXtg2CW87d97TXJSDpbD5jBkheTqA83TZRuJosgAsU"
        ks = server.keys.KeyStore(os.path.join(self.tmp, "revoked_lookup.db"))
        created, _ = ks.create(label="RevLookup", wallet=wallet, tier="free", enforce_limit=False)
        raw_key = created["api_key"]
        rec_id = created["record"]["id"]
        self.assertIsNotNone(ks.lookup(raw_key))
        ks.revoke_by_id(wallet, rec_id)
        self.assertIsNone(ks.lookup(raw_key))
        wallet_rows = ks.list_for_wallet(wallet)
        self.assertEqual(len(wallet_rows), 1)
        self.assertTrue(wallet_rows[0]["revoked"])
        with mock.patch.object(server.Handler, "_keystore", return_value=(ks, server.RateBook(120))):
            c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=15)
            c.request("GET", "/api/keys", headers={"X-API-Key": raw_key})
            r = c.getresponse()
            r.read()
            c.close()
        self.assertEqual(r.status, 401)

    def test_verify_usdc_transfer_archive_reconciliation(self):
        wallet = "7xKXtg2CW87d97TXJSDpbD5jBkheTqA83TZRuJosgAsU"
        bh = "11111111111111111111111111111111"

        def rpc_reconcile(url, method, params, timeout=12):
            if url == "https://primary.example":
                if method == "getFirstAvailableBlock":
                    return 500  # Primary pruned issued_slot=100
                if method == "getSlot":
                    return 600
                return None
            if url == "https://archive.example":
                if method == "getTransaction":
                    return {
                        "slot": 120,
                        "transaction": {"message": {
                            "accountKeys": [{"pubkey": wallet, "signer": True}],
                            "instructions": [{"program": "spl-memo", "parsed": "baserate:ord_arch"}],
                        }},
                        "meta": {
                            "err": None,
                            "preTokenBalances": [],
                            "postTokenBalances": [{
                                "accountIndex": 1,
                                "mint": server.keys.USDC_MINT_MAINNET,
                                "owner": server.keys.DEFAULT_TREASURY,
                                "uiTokenAmount": {"amount": "10000000"},
                            }],
                        },
                    }
            return None

        with mock.patch.object(server.keys, "rpc_call", side_effect=rpc_reconcile), \
             mock.patch.object(server.keys.time, "sleep", return_value=None):
            ok, err, info = server.keys.verify_usdc_transfer(
                "https://primary.example", "8" * 88, server.keys.DEFAULT_TREASURY,
                server.keys.USDC_MINT_MAINNET, 10_000_000,
                expected_sender=wallet, expected_memo="baserate:ord_arch",
                retries=1, delay_s=0.0, tx_blockhash=bh,
                blockhash_valid_height=200, issued_slot=100,
                archive_rpc_url="https://archive.example",
            )
        self.assertTrue(ok)
        self.assertIsNone(err)
        self.assertEqual(info["slot"], 120)

    def test_verify_usdc_transfer_null_meta_primary_recovers_via_archive(self):
        wallet = "7xKXtg2CW87d97TXJSDpbD5jBkheTqA83TZRuJosgAsU"
        bh = "11111111111111111111111111111111"

        def rpc_null_meta(url, method, params, timeout=12):
            if url == "https://primary.example":
                if method == "getTransaction":
                    return {"slot": 120, "meta": None, "transaction": {}}
                if method == "getFirstAvailableBlock":
                    return 50  # Primary claims history coverage
            if url == "https://archive.example":
                if method == "getTransaction":
                    return {
                        "slot": 120,
                        "transaction": {"message": {
                            "accountKeys": [{"pubkey": wallet, "signer": True}],
                            "instructions": [{"program": "spl-memo", "parsed": "baserate:ord_meta"}],
                        }},
                        "meta": {
                            "err": None,
                            "preTokenBalances": [],
                            "postTokenBalances": [{
                                "accountIndex": 1,
                                "mint": server.keys.USDC_MINT_MAINNET,
                                "owner": server.keys.DEFAULT_TREASURY,
                                "uiTokenAmount": {"amount": "10000000"},
                            }],
                        },
                    }
            return None

        with mock.patch.object(server.keys, "rpc_call", side_effect=rpc_null_meta), \
             mock.patch.object(server.keys.time, "sleep", return_value=None):
            ok, err, info = server.keys.verify_usdc_transfer(
                "https://primary.example", "8" * 88, server.keys.DEFAULT_TREASURY,
                server.keys.USDC_MINT_MAINNET, 10_000_000,
                expected_sender=wallet, expected_memo="baserate:ord_meta",
                retries=1, delay_s=0.0, tx_blockhash=bh,
                blockhash_valid_height=200, issued_slot=100,
                archive_rpc_url="https://archive.example",
            )
        self.assertTrue(ok)
        self.assertIsNone(err)
        self.assertEqual(info["slot"], 120)

    def test_budget_refused_score_build_does_not_debit_key_quota(self):
        wallet = "7xKXtg2CW87d97TXJSDpbD5jBkheTqA83TZRuJosgAsU"
        ks = server.keys.KeyStore(os.path.join(self.tmp, "budget_quota.db"))
        created, _ = ks.create(label="QuotaKey", wallet=wallet, tier="pro", enforce_limit=False)
        raw_key = created["api_key"]
        before = ks.lookup(raw_key)["remaining_today"]
        with mock.patch.object(server.Handler, "_keystore", return_value=(ks, server.RateBook(120))), \
             mock.patch.object(self.svc, "card", return_value=({"ok": False, "error": "rate_limited", "detail": "burst"}, 429)):
            c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=15)
            c.request("GET", f"/api/score?address={addr('Live', 0)}",
                      headers={"X-API-Key": raw_key})
            r = c.getresponse()
            r.read()
            c.close()
        self.assertEqual(r.status, 429)
        self.assertEqual(ks.lookup(raw_key)["remaining_today"], before)

    def test_middle_window_unindexed_signature_retains_recovery(self):
        bh = "11111111111111111111111111111111"
        chain = [100, 132, 164, 196, 220]
        parents = _chained_blocks_helper(chain, 99)

        def rpc_middle_gap(_url, method, params, timeout=12):
            if method == "getFirstAvailableBlock":
                return 50
            if method == "getSlot":
                return 220
            if method == "getBlocks":
                return [b for b in chain if params[0] <= b <= params[1]]
            if method == "getBlock":
                s = int(params[0])
                opts = params[1] if len(params) > 1 and isinstance(params[1], dict) else {}
                if opts.get("transactionDetails") == "signatures":
                    return {"signatures": [f"sig_slot_{s}"], "parentSlot": parents[s]}
                return {"blockHeight": 250, "parentSlot": parents[s]}
            if method == "getSignatureStatuses":
                sigs = params[0] if params else []
                if sigs == ["5" * 88]:
                    return {"context": {"slot": 230}, "value": [None]}
                # Middle window slot 132 unindexed (None) while boundary windows are indexed
                return {
                    "context": {"slot": 230},
                    "value": [None if s == "sig_slot_132" else {"slot": 100} for s in sigs],
                }
            return None

        with mock.patch.object(server.keys, "rpc_call", side_effect=rpc_middle_gap), \
             mock.patch.object(server.keys.time, "sleep", return_value=None):
            ok, err, _ = server.keys.verify_usdc_transfer(
                "https://rpc.example", "5" * 88, server.keys.DEFAULT_TREASURY,
                server.keys.USDC_MINT_MAINNET, 10_000_000,
                retries=1, delay_s=0.0, tx_blockhash=bh,
                blockhash_valid_height=200, issued_slot=100,
            )
        self.assertFalse(ok)
        self.assertNotEqual(err, "transaction_expired_unlanded")
        self.assertFalse(server.keys._is_terminal_non_payment(err))

    def test_archive_unavailable_falls_back_to_primary_and_loopback_bypasses_proxy(self):
        bh = "11111111111111111111111111111111"
        chain = [100, 132, 160]
        parents = _chained_blocks_helper(chain, 99)

        def rpc_arch_down(url, method, params, timeout=12):
            if url == "https://archive.example":
                raise OSError("archive offline")
            if method == "getFirstAvailableBlock":
                return 50
            if method == "getSlot":
                return 160
            if method == "getBlocks":
                return [b for b in chain if params[0] <= b <= params[1]]
            if method == "getBlock":
                s = int(params[0])
                opts = params[1] if len(params) > 1 and isinstance(params[1], dict) else {}
                if opts.get("transactionDetails") == "signatures":
                    return {"signatures": [f"p_{s}"], "parentSlot": parents[s]}
                return {"blockHeight": 250, "parentSlot": parents[s]}
            if method == "getSignatureStatuses":
                sigs = params[0] if params else []
                if sigs == ["5" * 88]:
                    return {"context": {"slot": 170}, "value": [None]}
                return {"context": {"slot": 170}, "value": [{"slot": 100} for _ in sigs]}
            return None

        with mock.patch.object(server.keys, "rpc_call", side_effect=rpc_arch_down), \
             mock.patch.object(server.keys.time, "sleep", return_value=None):
            ok, err, _ = server.keys.verify_usdc_transfer(
                "https://primary.example", "5" * 88, server.keys.DEFAULT_TREASURY,
                server.keys.USDC_MINT_MAINNET, 10_000_000,
                retries=1, delay_s=0.0, tx_blockhash=bh,
                blockhash_valid_height=200, issued_slot=100,
                archive_rpc_url="https://archive.example",
            )
        self.assertFalse(ok)
        self.assertEqual(err, "transaction_expired_unlanded")

        # Loopback HTTP RPC must bypass http_proxy via empty ProxyHandler({})
        class FakeResp:
            def __enter__(self): return self
            def __exit__(self, *a): pass
            def read(self): return b'{"result": 123}'

        seen_handlers = []

        def fake_build_opener(*handlers):
            seen_handlers.append(handlers)
            opener = mock.MagicMock()
            opener.open.return_value = FakeResp()
            return opener

        with mock.patch.dict(os.environ, {"http_proxy": "http://proxy.invalid:3128"}), \
             mock.patch.object(server.keys.urllib.request, "build_opener", side_effect=fake_build_opener):
            val = server.keys.rpc_call("http://127.0.0.1:8899", "getSlot", [])
        self.assertEqual(val, 123)
        self.assertTrue(any(isinstance(h, server.keys.urllib.request.ProxyHandler) and h.proxies == {}
                            for h in seen_handlers[0]))

    def test_verify_usdc_transfer_null_token_balances_are_retryable(self):
        tx_null_bals = {
            "slot": 502,
            "meta": {"err": None, "preTokenBalances": None, "postTokenBalances": []},
            "transaction": {"message": {"accountKeys": []}},
        }
        with mock.patch.object(server.keys, "rpc_call", return_value=tx_null_bals), \
             mock.patch.object(server.keys.time, "sleep", return_value=None):
            ok, err, _ = server.keys.verify_usdc_transfer(
                "https://rpc.example", "8" * 88, server.keys.DEFAULT_TREASURY,
                server.keys.USDC_MINT_MAINNET, 10_000_000,
                retries=2, delay_s=0.0,
            )
        self.assertFalse(ok)
        self.assertIn("token balance metadata unavailable", err)
        self.assertFalse(server.keys._is_terminal_non_payment(err))

    def test_probe_expiry_narrowed_past_512_slots(self):
        bh = "11111111111111111111111111111111"
        chain = list(range(100, 5001, 32)) + [5000]
        parents = _chained_blocks_helper(chain, 99)

        def rpc_long_elapsed(_url, method, params, timeout=12):
            if method == "getFirstAvailableBlock":
                return 50
            if method == "getSlot":
                return 5000
            if method == "getBlocks":
                return [b for b in chain if params[0] <= b <= params[1]]
            if method == "getBlock":
                slot = int(params[0])
                opts = params[1] if len(params) > 1 and isinstance(params[1], dict) else {}
                if opts.get("transactionDetails") == "signatures":
                    return {"signatures": [f"sig_{slot}"], "parentSlot": parents.get(slot, 99)}
                return {"blockHeight": slot + 50, "parentSlot": parents.get(slot, 99)}
            if method == "getSignatureStatuses":
                sigs = params[0] if params else []
                if sigs == ["5" * 88]:
                    return {"context": {"slot": 5010}, "value": [None]}
                return {"context": {"slot": 5010}, "value": [{"slot": 100} for _ in sigs]}
            return None

        with mock.patch.object(server.keys, "rpc_call", side_effect=rpc_long_elapsed), \
             mock.patch.object(server.keys.time, "sleep", return_value=None):
            ok, err, _ = server.keys.verify_usdc_transfer(
                "https://rpc.example", "5" * 88, server.keys.DEFAULT_TREASURY,
                server.keys.USDC_MINT_MAINNET, 10_000_000,
                retries=1, delay_s=0.0, tx_blockhash=bh,
                blockhash_valid_height=200, issued_slot=100,
            )
        self.assertFalse(ok)
        self.assertEqual(err, "transaction_expired_unlanded")

    def test_billing_confirm_deadline_releases_permit_and_returns_202(self):
        wallet1 = "7xKXtg2CW87d97TXJSDpbD5jBkheTqA83TZRuJosgAsU"
        wallet2 = "8xKXtg2CW87d97TXJSDpbD5jBkheTqA83TZRuJosgAsV"
        ks = server.keys.KeyStore(os.path.join(self.tmp, "deadline.db"))
        intent_slow, _ = ks.create_billing_intent(wallet1, "pro", "Slow")
        intent_fast, _ = ks.create_billing_intent(wallet2, "enterprise", "Fast")
        sig_slow = "1" * 88
        sig_fast = "2" * 88
        release = threading.Event()
        entered = threading.Event()
        slow_calls = 0

        def fake_confirm(w, iid, sig, rotate=False):
            nonlocal slow_calls
            if sig == sig_slow:
                slow_calls += 1
                entered.set()
                release.wait(timeout=5.0)
                return None, "transaction not found on Solana Mainnet yet"
            return ({
                "api_key": "br_live_fast_after_release",
                "record": {"id": "key_fast", "label": "Fast", "tier": "enterprise", "tier_name": "Enterprise & Quant"},
                "recovered": False,
            }, None)

        def fake_auth(tok):
            return wallet2 if tok == "br_sess_fast" else wallet1

        server.Handler._confirm_inflight.clear()
        try:
            with mock.patch.object(server.Handler, "_keystore", return_value=(ks, server.RateBook(120))), \
                 mock.patch.object(ks, "authenticate_session", side_effect=fake_auth), \
                 mock.patch.object(server.Handler, "_billing_confirm_sem", threading.BoundedSemaphore(1)), \
                 mock.patch.object(server.Handler, "_confirm_worker_sem", threading.BoundedSemaphore(4)), \
                 mock.patch.object(server.Handler, "BILLING_CONFIRM_BUDGET_S", 0.05), \
                 mock.patch.object(ks, "confirm_billing_intent", side_effect=fake_confirm):
                c1 = http.client.HTTPConnection("127.0.0.1", self.port, timeout=15)
                c1.request("POST", "/api/billing/confirm",
                           body=json.dumps({"intent_id": intent_slow["intent_id"], "tx_signature": sig_slow}),
                           headers={"Content-Type": "application/json", "Authorization": "Bearer br_sess_slow"})
                r1 = c1.getresponse()
                body1 = json.loads(r1.read())
                c1.close()
                self.assertTrue(entered.wait(timeout=2.0))
                self.assertEqual(r1.status, 202)
                self.assertTrue(body1.get("pending"))
                self.assertEqual(body1.get("error"), "confirmation_pending")

                # Retry for the same payment while background worker runs must return 202 without spawning a 2nd worker
                c1b = http.client.HTTPConnection("127.0.0.1", self.port, timeout=15)
                c1b.request("POST", "/api/billing/confirm",
                            body=json.dumps({"intent_id": intent_slow["intent_id"], "tx_signature": sig_slow}),
                            headers={"Content-Type": "application/json", "Authorization": "Bearer br_sess_slow"})
                r1b = c1b.getresponse()
                body1b = json.loads(r1b.read())
                c1b.close()
                self.assertEqual(r1b.status, 202)
                self.assertEqual(body1b.get("error"), "confirmation_pending")
                self.assertEqual(slow_calls, 1)

                # Permit must already be released despite sig_slow worker still blocked on `release`; give fast request a generous budget
                with mock.patch.object(server.Handler, "BILLING_CONFIRM_BUDGET_S", 5.0):
                    c2 = http.client.HTTPConnection("127.0.0.1", self.port, timeout=15)
                    c2.request("POST", "/api/billing/confirm",
                               body=json.dumps({"intent_id": intent_fast["intent_id"], "tx_signature": sig_fast}),
                               headers={"Content-Type": "application/json", "Authorization": "Bearer br_sess_fast"})
                    r2 = c2.getresponse()
                    body2 = json.loads(r2.read())
                    c2.close()
                    self.assertEqual(r2.status, 200)
                    self.assertEqual(body2["api_key"], "br_live_fast_after_release")

                # Worker pool exhaustion must fail closed with 503 rpc_busy before spawning a thread
                worker_full = threading.BoundedSemaphore(1)
                worker_full.acquire()
                with mock.patch.object(server.Handler, "_confirm_worker_sem", worker_full):
                    c3 = http.client.HTTPConnection("127.0.0.1", self.port, timeout=15)
                    c3.request("POST", "/api/billing/confirm",
                               body=json.dumps({"intent_id": intent_fast["intent_id"], "tx_signature": "3" * 88}),
                               headers={"Content-Type": "application/json", "Authorization": "Bearer br_sess_fast"})
                    r3 = c3.getresponse()
                    body3 = json.loads(r3.read())
                    c3.close()
                    self.assertEqual(r3.status, 503)
                    self.assertEqual(body3.get("error"), "rpc_busy")
        finally:
            release.set()

    def test_skipped_slot_window_and_landed_block_recovery(self):
        wallet = "7xKXtg2CW87d97TXJSDpbD5jBkheTqA83TZRuJosgAsU"
        bh = "11111111111111111111111111111111"
        tx_sig = "5" * 88

        # 1) Verified skipped 32-slot window (blocks=[] in [100,131] followed by parentSlot=99 at 132) expires cleanly
        skip_chain = [132, 160]
        skip_parents = {132: 99, 160: 132}

        def rpc_skipped(_url, method, params, timeout=12):
            if method == "getFirstAvailableBlock":
                return 50
            if method == "getSlot":
                return 160
            if method == "getBlocks":
                return [b for b in skip_chain if params[0] <= b <= params[1]]
            if method == "getBlock":
                slot = int(params[0])
                opts = params[1] if len(params) > 1 and isinstance(params[1], dict) else {}
                if opts.get("transactionDetails") == "signatures":
                    return {"signatures": [f"s_{slot}"], "parentSlot": skip_parents[slot]}
                return {"blockHeight": 250, "parentSlot": skip_parents.get(slot, 132)}
            if method == "getSignatureStatuses":
                sigs = params[0] if params else []
                if sigs == [tx_sig]:
                    return {"context": {"slot": 170}, "value": [None]}
                return {"context": {"slot": 170}, "value": [{"slot": 132} for _ in sigs]}
            return None

        with mock.patch.object(server.keys, "rpc_call", side_effect=rpc_skipped), \
             mock.patch.object(server.keys.time, "sleep", return_value=None):
            ok_s, err_s, _ = server.keys.verify_usdc_transfer(
                "https://rpc.example", tx_sig, server.keys.DEFAULT_TREASURY,
                server.keys.USDC_MINT_MAINNET, 10_000_000,
                retries=1, delay_s=0.0, tx_blockhash=bh,
                blockhash_valid_height=200, issued_slot=100,
            )
        self.assertFalse(ok_s)
        self.assertEqual(err_s, "transaction_expired_unlanded")

        # 2) Signature missed by getTransaction yet found in finalized block contents verifies payment instead of expiring
        intent, _ = server.keys.KeyStore(os.path.join(self.tmp, "blkrec.db")).create_billing_intent(wallet, "pro", "Blk")
        memo_str = f"baserate:{intent['intent_id']}"
        ata = server.keys.find_associated_token_address(intent["treasury"], server.keys.USDC_MINT_MAINNET)
        good_tx = {
            "meta": {
                "err": None,
                "preTokenBalances": [{"accountIndex": 1, "mint": server.keys.USDC_MINT_MAINNET, "owner": intent["treasury"], "uiTokenAmount": {"amount": "0"}}],
                "postTokenBalances": [{"accountIndex": 1, "mint": server.keys.USDC_MINT_MAINNET, "owner": intent["treasury"], "uiTokenAmount": {"amount": "10000000"}}],
                "logMessages": [f'Program log: Memo (len {len(memo_str)}): "{memo_str}"'],
            },
            "transaction": {
                "signatures": [tx_sig],
                "message": {
                    "accountKeys": [{"pubkey": wallet, "signer": True}, {"pubkey": ata, "signer": False}],
                    "instructions": [{"program": "spl-memo", "parsed": memo_str}],
                },
            },
        }
        land_chain = [100, 132, 160]
        land_parents = _chained_blocks_helper(land_chain, 99)

        def rpc_found_in_block(_url, method, params, timeout=12):
            if method == "getFirstAvailableBlock":
                return 50
            if method == "getSlot":
                return 160
            if method == "getBlocks":
                return [b for b in land_chain if params[0] <= b <= params[1]]
            if method == "getBlock":
                slot = int(params[0])
                opts = params[1] if len(params) > 1 and isinstance(params[1], dict) else {}
                if opts.get("transactionDetails") == "signatures":
                    return {
                        "signatures": [tx_sig] if slot == 132 else [f"other_{slot}"],
                        "parentSlot": land_parents[slot],
                    }
                if opts.get("transactionDetails") == "full":
                    return {"transactions": [good_tx]}
                return {"blockHeight": 250, "parentSlot": land_parents.get(slot, 132)}
            if method == "getSignatureStatuses":
                return {"context": {"slot": 170}, "value": [None]}
            return None

        with mock.patch.object(server.keys, "rpc_call", side_effect=rpc_found_in_block), \
             mock.patch.object(server.keys.time, "sleep", return_value=None):
            ok_f, err_f, info_f = server.keys.verify_usdc_transfer(
                "https://rpc.example", tx_sig, server.keys.DEFAULT_TREASURY,
                server.keys.USDC_MINT_MAINNET, 10_000_000,
                expected_sender=wallet, expected_memo=memo_str,
                retries=1, delay_s=0.0, tx_blockhash=bh,
                blockhash_valid_height=200, issued_slot=100,
            )
        self.assertTrue(ok_f)
        self.assertIsNone(err_f)
        self.assertEqual(info_f["slot"], 132)

    def test_direct_tls_listen_scheme_for_blink_action_urls(self):
        srv = self.httpd
        old_trust = server.Handler.trust_proxy
        old_scheme = getattr(srv, "listen_scheme", "http")
        server.Handler.trust_proxy = False
        srv.listen_scheme = "https"
        try:
            st, _, body = self.get("/api/blink")
            self.assertEqual(st, 200)
            data = json.loads(body)
            self.assertTrue(data["icon"].startswith("https://"))
            self.assertTrue(data["links"]["actions"][0]["href"].startswith("https://"))
        finally:
            server.Handler.trust_proxy = old_trust
            srv.listen_scheme = old_scheme

        # Worker-thread TLS handshake applies timeout before wrap_socket and cleans up on error
        mock_sock = mock.MagicMock()
        mock_ctx = mock.MagicMock()
        events = []
        mock_sock.settimeout.side_effect = lambda t: events.append(("timeout", t))

        def fail_wrap(sock, server_side=True):
            events.append(("wrap", server_side))
            raise OSError("handshake stalled")

        mock_ctx.wrap_socket.side_effect = fail_wrap
        old_ctx = srv.tls_context
        srv.tls_context = mock_ctx
        try:
            with mock.patch.object(srv, "shutdown_request") as sd:
                srv.process_request_thread(mock_sock, ("127.0.0.1", 12345))
                sd.assert_called_once_with(mock_sock)
        finally:
            srv.tls_context = old_ctx
        self.assertEqual(events, [("timeout", server.Handler.timeout), ("wrap", True)])

    def test_resumable_expiry_scan_persists_progress_and_status_slot_fallback(self):
        wallet = "7xKXtg2CW87d97TXJSDpbD5jBkheTqA83TZRuJosgAsU"
        bh = "11111111111111111111111111111111"
        tx_sig = "6" * 88
        ks = server.keys.KeyStore(os.path.join(self.tmp, "resume.db"))
        intent, _ = ks.create_billing_intent(wallet, "pro", "Resume")
        memo_str = f"baserate:{intent['intent_id']}"
        ata = server.keys.find_associated_token_address(server.keys.DEFAULT_TREASURY, server.keys.USDC_MINT_MAINNET)
        good_tx = {
            "meta": {
                "err": None,
                "preTokenBalances": [{"accountIndex": 1, "mint": server.keys.USDC_MINT_MAINNET, "owner": server.keys.DEFAULT_TREASURY, "uiTokenAmount": {"amount": "0"}}],
                "postTokenBalances": [{"accountIndex": 1, "mint": server.keys.USDC_MINT_MAINNET, "owner": server.keys.DEFAULT_TREASURY, "uiTokenAmount": {"amount": "10000000"}}],
            },
            "transaction": {
                "signatures": [tx_sig],
                "message": {
                    "accountKeys": [{"pubkey": wallet, "signer": True}, {"pubkey": ata, "signer": False}],
                    "instructions": [{"program": "spl-memo", "parsed": memo_str}],
                },
            },
        }

        # 1) Non-null status with slot + null getTransaction recovers landed block payload
        def rpc_status_slot_only(_url, method, params, timeout=12):
            if method == "getFirstAvailableBlock":
                return 50
            if method == "getSlot":
                return 160
            if method == "getBlock":
                opts = params[1] if len(params) > 1 and isinstance(params[1], dict) else {}
                if opts.get("transactionDetails") == "full":
                    return {"transactions": [good_tx]}
                return {"blockHeight": 250}
            if method == "getSignatureStatuses":
                return {"context": {"slot": 170}, "value": [{"slot": 132, "err": None}]}
            return None

        with mock.patch.object(server.keys, "rpc_call", side_effect=rpc_status_slot_only), \
             mock.patch.object(server.keys.time, "sleep", return_value=None):
            ok_r, err_r, info_r = server.keys.verify_usdc_transfer(
                "https://rpc.example", tx_sig, server.keys.DEFAULT_TREASURY,
                server.keys.USDC_MINT_MAINNET, 10_000_000,
                expected_sender=wallet, expected_memo=memo_str,
                retries=1, delay_s=0.0, tx_blockhash=bh,
                blockhash_valid_height=200, issued_slot=100, scan_store=ks,
            )
        self.assertTrue(ok_r)
        self.assertIsNone(err_r)
        self.assertEqual(info_r["slot"], 132)

        # 2) Expiry scan interrupted by budget persists progress and resumes strictly past verified_through
        scanned_windows = []
        clock = {"t": 100.0}
        res_chain = [100, 132, 160]
        res_parents = _chained_blocks_helper(res_chain, 99)

        def rpc_resumable(_url, method, params, timeout=12):
            if method == "getFirstAvailableBlock":
                return 50
            if method == "getSlot":
                return 160
            if method == "getBlocks":
                scanned_windows.append((params[0], params[1]))
                if params[0] >= 132 and clock["t"] < 150.0:
                    clock["t"] = 200.0  # Simulate deadline expiring after first 32-slot window
                return [b for b in res_chain if params[0] <= b <= params[1]]
            if method == "getBlock":
                s = int(params[0])
                opts = params[1] if len(params) > 1 and isinstance(params[1], dict) else {}
                if opts.get("transactionDetails") == "signatures":
                    return {"signatures": [f"p_{s}"], "parentSlot": res_parents[s]}
                return {"blockHeight": 250, "parentSlot": res_parents.get(s, 132)}
            if method == "getSignatureStatuses":
                sigs = params[0] if params else []
                if sigs == ["7" * 88]:
                    return {"context": {"slot": 170}, "value": [None]}
                return {"context": {"slot": 170}, "value": [{"slot": 100} for _ in sigs]}
            return None

        with mock.patch.object(server.keys, "rpc_call", side_effect=rpc_resumable), \
             mock.patch.object(server.keys.time, "sleep", return_value=None), \
             mock.patch.object(server.keys.time, "monotonic", side_effect=lambda: clock["t"]):
            ok1, err1, _ = server.keys.verify_usdc_transfer(
                "https://rpc.example/?api-key=secret-key-123", "7" * 88, server.keys.DEFAULT_TREASURY,
                server.keys.USDC_MINT_MAINNET, 10_000_000,
                retries=1, delay_s=0.0, tx_blockhash=bh,
                blockhash_valid_height=200, issued_slot=100,
                deadline_mono=150.0, scan_store=ks,
            )
        self.assertFalse(ok1)
        self.assertEqual(err1, "verification_timed_out")
        saved = ks.get_expiry_scan_progress("7" * 88, "https://rpc.example/?api-key=secret-key-123", 100)
        self.assertEqual(saved, (100, ["p_100"], 100))
        with ks._connect() as conn:
            stored_urls = [r[0] for r in conn.execute("SELECT rpc_url FROM expiry_scan_progress").fetchall()]
        self.assertEqual(len(stored_urls), 1)
        self.assertNotIn("secret-key-123", stored_urls[0])

        scanned_windows.clear()
        with mock.patch.object(server.keys, "rpc_call", side_effect=rpc_resumable), \
             mock.patch.object(server.keys.time, "sleep", return_value=None):
            ok2, err2, _ = server.keys.verify_usdc_transfer(
                "https://rpc.example/?api-key=secret-key-123", "7" * 88, server.keys.DEFAULT_TREASURY,
                server.keys.USDC_MINT_MAINNET, 10_000_000,
                retries=1, delay_s=0.0, tx_blockhash=bh,
                blockhash_valid_height=200, issued_slot=100, scan_store=ks,
            )
        self.assertFalse(ok2)
        self.assertEqual(err2, "transaction_expired_unlanded")
        self.assertEqual(scanned_windows, [(101, 132), (133, 160)])
        self.assertIsNone(ks.get_expiry_scan_progress("7" * 88, "https://rpc.example/?api-key=secret-key-123", 100))

        # 3) Inconclusive _probe_rpc_unlanded_expiry returns documented 3-tuple, and null-meta getTransaction falls back to getBlock
        with mock.patch.object(server.keys, "rpc_call", side_effect=[500, 600]):
            res_inc = server.keys._probe_rpc_unlanded_expiry("https://rpc.example", tx_sig, 200, 100)
        self.assertEqual(res_inc, (False, False, None))

        def rpc_null_meta_fallback(_url, method, params, timeout=12):
            if method == "getTransaction":
                return {"slot": 132, "meta": None, "transaction": {}}
            if method == "getBlock":
                opts = params[1] if len(params) > 1 and isinstance(params[1], dict) else {}
                if opts.get("transactionDetails") == "full":
                    return {"transactions": [good_tx]}
            return None

        with mock.patch.object(server.keys, "rpc_call", side_effect=rpc_null_meta_fallback), \
             mock.patch.object(server.keys.time, "sleep", return_value=None):
            ok_nm, err_nm, info_nm = server.keys.verify_usdc_transfer(
                "https://rpc.example", tx_sig, server.keys.DEFAULT_TREASURY,
                server.keys.USDC_MINT_MAINNET, 10_000_000,
                expected_sender=wallet, expected_memo=memo_str,
                retries=1, delay_s=0.0,
            )
        self.assertTrue(ok_nm)
        self.assertIsNone(err_nm)
        self.assertEqual(info_nm["slot"], 132)

    # ---- PR #4 Review Regression Tests -----------------------------------

    def test_expiry_probe_rejects_nonempty_window_parent_slot_gap(self):
        bh = "11111111111111111111111111111111"

        def rpc_omitted_mid_block(_url, method, params, timeout=12):
            if method == "getFirstAvailableBlock":
                return 50
            if method == "getSlot":
                return 103
            if method == "getBlocks":
                return [s for s in (100, 102, 103) if params[0] <= s <= params[1]]
            if method == "getBlock":
                slot = int(params[0])
                opts = params[1] if len(params) > 1 and isinstance(params[1], dict) else {}
                # Slot 102 points to omitted slot 101 as its parent
                parent = {100: 99, 102: 101, 103: 102}[slot]
                if opts.get("transactionDetails") == "signatures":
                    return {"signatures": [f"p_{slot}"], "parentSlot": parent}
                return {"blockHeight": 250, "parentSlot": parent}
            if method == "getSignatureStatuses":
                sigs = params[0] if params else []
                if sigs == ["5" * 88]:
                    return {"context": {"slot": 110}, "value": [None]}
                return {"context": {"slot": 110}, "value": [{"slot": 100} for _ in sigs]}
            return None

        with mock.patch.object(server.keys, "rpc_call", side_effect=rpc_omitted_mid_block), \
             mock.patch.object(server.keys.time, "sleep", return_value=None):
            ok, err, _ = server.keys.verify_usdc_transfer(
                "https://rpc.example", "5" * 88, server.keys.DEFAULT_TREASURY,
                server.keys.USDC_MINT_MAINNET, 10_000_000,
                retries=1, delay_s=0.0, tx_blockhash=bh,
                blockhash_valid_height=200, issued_slot=100,
            )
        self.assertFalse(ok)
        self.assertNotEqual(err, "transaction_expired_unlanded")
        self.assertFalse(server.keys._is_terminal_non_payment(err))

    def test_verify_recovers_from_partial_meta_via_finalized_block(self):
        wallet = "7xKXtg2CW87d97TXJSDpbD5jBkheTqA83TZRuJosgAsU"
        tx_sig = "9" * 88
        ata = server.keys.find_associated_token_address(server.keys.DEFAULT_TREASURY, server.keys.USDC_MINT_MAINNET)
        memo_str = "baserate:ord_partialmeta"
        good_tx = {
            "meta": {
                "err": None,
                "preTokenBalances": [{"accountIndex": 1, "mint": server.keys.USDC_MINT_MAINNET, "owner": server.keys.DEFAULT_TREASURY, "uiTokenAmount": {"amount": "0"}}],
                "postTokenBalances": [{"accountIndex": 1, "mint": server.keys.USDC_MINT_MAINNET, "owner": server.keys.DEFAULT_TREASURY, "uiTokenAmount": {"amount": "10000000"}}],
            },
            "transaction": {
                "signatures": [tx_sig],
                "message": {
                    "accountKeys": [{"pubkey": wallet, "signer": True}, {"pubkey": ata, "signer": False}],
                    "instructions": [{"program": "spl-memo", "parsed": memo_str}],
                },
            },
        }
        seen_commitments = []

        def rpc_partial_meta(_url, method, params, timeout=12):
            if method == "getTransaction":
                opts = params[1] if len(params) > 1 and isinstance(params[1], dict) else {}
                seen_commitments.append(opts.get("commitment"))
                # Partial dict meta with preTokenBalances=None must still trigger finalized getBlock recovery
                return {
                    "slot": 500,
                    "transaction": {"message": {"accountKeys": [{"pubkey": wallet, "signer": True}],
                                                "instructions": [{"program": "spl-memo", "parsed": memo_str}]}},
                    "meta": {"err": None, "preTokenBalances": None, "postTokenBalances": None},
                }
            if method == "getBlock":
                opts = params[1] if len(params) > 1 and isinstance(params[1], dict) else {}
                if opts.get("transactionDetails") == "full":
                    return {"transactions": [good_tx]}
            return None

        with mock.patch.object(server.keys, "rpc_call", side_effect=rpc_partial_meta), \
             mock.patch.object(server.keys.time, "sleep", return_value=None):
            ok, err, info = server.keys.verify_usdc_transfer(
                "https://rpc.example", tx_sig, server.keys.DEFAULT_TREASURY,
                server.keys.USDC_MINT_MAINNET, 10_000_000,
                expected_sender=wallet, expected_memo=memo_str,
                retries=1, delay_s=0.0,
            )
        self.assertTrue(ok)
        self.assertIsNone(err)
        self.assertEqual(info["slot"], 500)
        self.assertTrue(seen_commitments)
        self.assertTrue(all(c == "finalized" for c in seen_commitments))

    def test_solana_send_rejects_non_checkout_and_missing_intent(self):
        from nacl.signing import SigningKey
        sk_user = SigningKey(b"\x31" * 32)
        sk_other = SigningKey(b"\x32" * 32)
        wallet = server.keys.b58encode(bytes(sk_user.verify_key))
        ks = server.keys.KeyStore(os.path.join(self.tmp, "relay_authz.db"))
        intent, _ = ks.create_billing_intent(wallet, "pro", "Authz")
        bh = "11111111111111111111111111111111"
        ks.record_blockhash_height(bh, 400, 100)
        rpc_sent = []

        def fake_rpc(_url, method, _params, timeout=12):
            rpc_sent.append(method)
            if method == "sendTransaction":
                return server.keys.parse_signed_tx(_params[0])[0]
            return None

        with mock.patch.object(server.Handler, "_keystore", return_value=(ks, server.RateBook(120))), \
             mock.patch.object(ks, "authenticate_session", return_value=wallet), \
             mock.patch.object(server.keys, "rpc_call", side_effect=fake_rpc):
            con = http.client.HTTPConnection("127.0.0.1", self.port, timeout=15)

            valid_tx = _make_signed_checkout_tx(sk_user, intent, bh, include_compute_budget=True)
            wrong_signer_tx = _make_signed_checkout_tx(sk_other, intent, bh)
            extra_ix_tx = _make_signed_checkout_tx(
                sk_user, intent, bh, extra_program="11111111111111111111111111111111",
            )
            bad_sig_tx = _make_signed_checkout_tx(sk_user, intent, bh, corrupt_sig=True)
            duplicate_pay_tx = _make_signed_checkout_tx(sk_user, intent, bh, duplicate_transfer=True)

            # 1) Missing intent_id rejected without calling RPC
            con.request("POST", "/api/solana/send",
                        body=json.dumps({"tx_base64": base64.b64encode(valid_tx).decode()}),
                        headers={"Content-Type": "application/json", "Authorization": "Bearer br_sess_authz"})
            r_no_id = con.getresponse()
            r_no_id.read()
            self.assertEqual(r_no_id.status, 400)

            # 2) Wrong signer, arbitrary extra program instruction, and invalid Ed25519 signature rejected
            for tx_bytes in (wrong_signer_tx, extra_ix_tx, bad_sig_tx, duplicate_pay_tx):
                con.request("POST", "/api/solana/send",
                            body=json.dumps({"tx_base64": base64.b64encode(tx_bytes).decode(),
                                             "intent_id": intent["intent_id"]}),
                            headers={"Content-Type": "application/json", "Authorization": "Bearer br_sess_authz"})
                r_bad = con.getresponse()
                r_bad.read()
                self.assertEqual(r_bad.status, 400)
            self.assertEqual(rpc_sent, [])

            # 3) Valid signed checkout tx (with ComputeBudget instruction) relays cleanly
            con.request("POST", "/api/solana/send",
                        body=json.dumps({"tx_base64": base64.b64encode(valid_tx).decode(),
                                         "intent_id": intent["intent_id"]}),
                        headers={"Content-Type": "application/json", "Authorization": "Bearer br_sess_authz"})
            r_ok = con.getresponse()
            ok_body = json.loads(r_ok.read())
            con.close()
            self.assertEqual(r_ok.status, 200)
            self.assertTrue(ok_body["ok"])
            self.assertEqual(rpc_sent, ["sendTransaction"])

    def test_archive_expiry_timeout_falls_back_to_primary_while_budget_remains(self):
        bh = "11111111111111111111111111111111"
        chain = [100, 132, 160]
        parents = _chained_blocks_helper(chain, 99)

        def rpc_arch_timeout(url, method, params, timeout=12):
            if url == "https://archive.example":
                if method == "getFirstAvailableBlock":
                    raise TimeoutError("archive read timed out")
                return None
            if method == "getFirstAvailableBlock":
                return 50
            if method == "getSlot":
                return 160
            if method == "getBlocks":
                return [b for b in chain if params[0] <= b <= params[1]]
            if method == "getBlock":
                s = int(params[0])
                opts = params[1] if len(params) > 1 and isinstance(params[1], dict) else {}
                if opts.get("transactionDetails") == "signatures":
                    return {"signatures": [f"p_{s}"], "parentSlot": parents[s]}
                return {"blockHeight": 250, "parentSlot": parents[s]}
            if method == "getSignatureStatuses":
                sigs = params[0] if params else []
                if sigs == ["5" * 88]:
                    return {"context": {"slot": 170}, "value": [None]}
                return {"context": {"slot": 170}, "value": [{"slot": 100} for _ in sigs]}
            return None

        deadline = time.monotonic() + 30.0
        with mock.patch.object(server.keys, "rpc_call", side_effect=rpc_arch_timeout), \
             mock.patch.object(server.keys.time, "sleep", return_value=None):
            ok, err, _ = server.keys.verify_usdc_transfer(
                "https://primary.example", "5" * 88, server.keys.DEFAULT_TREASURY,
                server.keys.USDC_MINT_MAINNET, 10_000_000,
                retries=1, delay_s=0.0, tx_blockhash=bh,
                blockhash_valid_height=200, issued_slot=100,
                archive_rpc_url="https://archive.example", deadline_mono=deadline,
            )
        self.assertFalse(ok)
        self.assertEqual(err, "transaction_expired_unlanded")

    def test_rpc_call_enforces_wall_clock_deadline_on_trickle_response(self):
        import socket
        srv_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv_sock.bind(("127.0.0.1", 0))
        srv_sock.listen(1)
        port = srv_sock.getsockname()[1]

        def trickle_server():
            conn, _ = srv_sock.accept()
            try:
                conn.recv(4096)
                payload = b'{"jsonrpc":"2.0","id":1,"result":123}'
                hdr = f"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: {len(payload)}\r\nConnection: close\r\n\r\n".encode()
                conn.sendall(hdr)
                for i in range(len(payload)):
                    time.sleep(0.03)
                    conn.sendall(payload[i:i + 1])
            except OSError:
                pass
            finally:
                try:
                    conn.close()
                except OSError:
                    pass

        th = threading.Thread(target=trickle_server, daemon=True)
        th.start()
        try:
            t0 = time.monotonic()
            with self.assertRaises(TimeoutError):
                server.keys.rpc_call(f"http://127.0.0.1:{port}", "getSlot", [], timeout=0.15)
            elapsed = time.monotonic() - t0
            self.assertLess(elapsed, 0.6)
        finally:
            srv_sock.close()
            th.join(timeout=2.0)

    def test_expiry_scan_checkpoints_per_block_before_window_end(self):
        bh = "11111111111111111111111111111111"
        ks = server.keys.KeyStore(os.path.join(self.tmp, "midwin_resume.db"))
        clock = {"t": 100.0}
        chain = [100, 101, 102, 103]
        parents = _chained_blocks_helper(chain, 99)
        fetched_blocks = []

        def rpc_mid_timeout(_url, method, params, timeout=12):
            if method == "getFirstAvailableBlock":
                return 50
            if method == "getSlot":
                return 103
            if method == "getBlocks":
                return [b for b in chain if params[0] <= b <= params[1]]
            if method == "getBlock":
                s = int(params[0])
                opts = params[1] if len(params) > 1 and isinstance(params[1], dict) else {}
                if opts.get("transactionDetails") == "signatures":
                    fetched_blocks.append(s)
                    if s == 101 and clock["t"] < 150.0:
                        clock["t"] = 200.0  # Timeout hits immediately after block 101 inside single window
                    return {"signatures": [f"sig_{s}"], "parentSlot": parents[s]}
                return {"blockHeight": 250, "parentSlot": parents.get(s, 99)}
            if method == "getSignatureStatuses":
                sigs = params[0] if params else []
                if sigs == ["4" * 88]:
                    return {"context": {"slot": 120}, "value": [None]}
                return {"context": {"slot": 120}, "value": [{"slot": 100} for _ in sigs]}
            return None

        with mock.patch.object(server.keys, "rpc_call", side_effect=rpc_mid_timeout), \
             mock.patch.object(server.keys.time, "sleep", return_value=None), \
             mock.patch.object(server.keys.time, "monotonic", side_effect=lambda: clock["t"]):
            ok1, err1, _ = server.keys.verify_usdc_transfer(
                "https://rpc.example", "4" * 88, server.keys.DEFAULT_TREASURY,
                server.keys.USDC_MINT_MAINNET, 10_000_000,
                retries=1, delay_s=0.0, tx_blockhash=bh,
                blockhash_valid_height=200, issued_slot=100,
                deadline_mono=150.0, scan_store=ks,
            )
        self.assertFalse(ok1)
        self.assertEqual(err1, "verification_timed_out")
        self.assertEqual(fetched_blocks, [100, 101])
        self.assertEqual(ks.get_expiry_scan_progress("4" * 88, "https://rpc.example", 100), (101, ["sig_100"], 101))

        fetched_blocks.clear()
        with mock.patch.object(server.keys, "rpc_call", side_effect=rpc_mid_timeout), \
             mock.patch.object(server.keys.time, "sleep", return_value=None):
            ok2, err2, _ = server.keys.verify_usdc_transfer(
                "https://rpc.example", "4" * 88, server.keys.DEFAULT_TREASURY,
                server.keys.USDC_MINT_MAINNET, 10_000_000,
                retries=1, delay_s=0.0, tx_blockhash=bh,
                blockhash_valid_height=200, issued_slot=100, scan_store=ks,
            )
        self.assertFalse(ok2)
        self.assertEqual(err2, "transaction_expired_unlanded")
        self.assertEqual(fetched_blocks, [102, 103])

    def test_session_delete_revokes_server_token(self):
        from nacl.signing import SigningKey
        sk = SigningKey.generate()
        wallet = server.keys.b58encode(bytes(sk.verify_key))
        ks = server.keys.KeyStore(os.path.join(self.tmp, "sess_revoke.db"))
        ch, _ = ks.create_challenge(wallet)
        sig_b58 = server.keys.b58encode(sk.sign(ch["message"].encode("utf-8")).signature)
        sess, _ = ks.verify_challenge(wallet, ch["nonce"], sig_b58)
        tok = sess["token"]

        with mock.patch.object(server.Handler, "_keystore", return_value=(ks, server.RateBook(120))):
            c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=15)
            c.request("GET", "/api/auth/session", headers={"Authorization": f"Bearer {tok}"})
            r1 = c.getresponse()
            r1.read()
            self.assertEqual(r1.status, 200)

            c.request("DELETE", "/api/auth/session", headers={"X-Session-Token": tok})
            r_del = c.getresponse()
            del_body = json.loads(r_del.read())
            self.assertEqual(r_del.status, 200)
            self.assertTrue(del_body["revoked"])

            c.request("GET", "/api/keys", headers={"Authorization": f"Bearer {tok}"})
            r2 = c.getresponse()
            r2.read()
            c.close()
            self.assertEqual(r2.status, 401)

    def test_create_billing_intent_recovers_with_client_op_id(self):
        wallet = "7xKXtg2CW87d97TXJSDpbD5jBkheTqA83TZRuJosgAsU"
        ks = server.keys.KeyStore(os.path.join(self.tmp, "opid.db"))
        token = "br_sess_opid"
        with mock.patch.object(server.Handler, "_keystore", return_value=(ks, server.RateBook(120))), \
             mock.patch.object(ks, "authenticate_session", return_value=wallet):
            c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=15)
            c.request("POST", "/api/billing/intent",
                      body=json.dumps({"tier": "pro", "label": "Tab1", "client_op_id": "op-abc-1"}),
                      headers={"Content-Type": "application/json", "Authorization": f"Bearer {token}"})
            r1 = c.getresponse()
            b1 = json.loads(r1.read())
            self.assertEqual(r1.status, 201)

            # Same client_op_id retry recovers the same unsigned reservation cleanly
            c.request("POST", "/api/billing/intent",
                      body=json.dumps({"tier": "pro", "label": "Tab1", "client_op_id": "op-abc-1"}),
                      headers={"Content-Type": "application/json", "Authorization": f"Bearer {token}"})
            r_rec = c.getresponse()
            b_rec = json.loads(r_rec.read())
            self.assertEqual(r_rec.status, 200)
            self.assertEqual(b_rec["intent_id"], b1["intent_id"])

            # Distinct client_op_id (another tab) still gets 409 checkout_in_progress
            c.request("POST", "/api/billing/intent",
                      body=json.dumps({"tier": "pro", "label": "Tab2", "client_op_id": "op-other-2"}),
                      headers={"Content-Type": "application/json", "Authorization": f"Bearer {token}"})
            r_conf = c.getresponse()
            b_conf = json.loads(r_conf.read())
            c.close()
            self.assertEqual(r_conf.status, 409)
            self.assertEqual(b_conf["error"], "checkout_in_progress")

    def test_abandon_pruned_intent_unblocks_wallet_and_preserves_recovery(self):
        wallet = "7xKXtg2CW87d97TXJSDpbD5jBkheTqA83TZRuJosgAsU"
        ks = server.keys.KeyStore(os.path.join(self.tmp, "abandon_pruned.db"))
        intent, _ = ks.create_billing_intent(wallet, "pro", "Pruned")
        bh = "11111111111111111111111111111111"
        sig = "7" * 88
        ks.record_blockhash_height(bh, 200, 100)
        ks.record_pending_tx(wallet, intent["intent_id"], sig, bh)
        token = "br_sess_pruned"

        def rpc_still_has_history(_url, method, params, timeout=12):
            if method == "getFirstAvailableBlock":
                return 50
            if method == "getSlot":
                return 300
            return None

        def rpc_pruned_expired(_url, method, params, timeout=12):
            if method == "getFirstAvailableBlock":
                return 250
            if method == "getSlot":
                return 340
            if method == "getBlock":
                return {"blockHeight": 260}
            if method == "getSignatureStatuses":
                return {"context": {"slot": 350}, "value": [None]}
            return None

        with mock.patch.object(server.Handler, "_keystore", return_value=(ks, server.RateBook(120))), \
             mock.patch.object(ks, "authenticate_session", return_value=wallet), \
             mock.patch.object(server.keys.time, "sleep", return_value=None):
            c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=15)

            # 1) Refuses abandon_pruned if RPC still covers issued_slot
            with mock.patch.object(server.keys, "rpc_call", side_effect=rpc_still_has_history):
                c.request("POST", "/api/billing/cancel",
                          body=json.dumps({"intent_id": intent["intent_id"], "tx_signature": sig, "abandon_pruned": True}),
                          headers={"Content-Type": "application/json", "Authorization": f"Bearer {token}"})
                r_ref = c.getresponse()
                r_ref.read()
                self.assertEqual(r_ref.status, 400)

            # 2) Pruned expired blockhash returns history_pruned_unverified on confirm and succeeds on abandon_pruned
            with mock.patch.object(server.keys, "rpc_call", side_effect=rpc_pruned_expired):
                res_p, err_p = ks.confirm_billing_intent(wallet, intent["intent_id"], sig)
                self.assertIsNone(res_p)
                self.assertEqual(err_p, "history_pruned_unverified")

                c.request("POST", "/api/billing/cancel",
                          body=json.dumps({"intent_id": intent["intent_id"], "tx_signature": sig, "abandon_pruned": True}),
                          headers={"Content-Type": "application/json", "Authorization": f"Bearer {token}"})
                r_ab = c.getresponse()
                ab_body = json.loads(r_ab.read())
                self.assertEqual(r_ab.status, 200)
                self.assertTrue(ab_body["released"])
            c.close()

        # Wallet is now unblocked for a fresh checkout
        next_intent, next_err = ks.create_billing_intent(wallet, "enterprise", "Unblocked")
        self.assertIsNone(next_err)
        self.assertEqual(next_intent["tier"], "enterprise")

        # If the old abandoned tx later recovers from an archive node, confirm_billing_intent still mints key
        def rpc_late_archive(_url, method, params, timeout=12):
            if method == "getTransaction":
                return {
                    "slot": 120,
                    "transaction": {"message": {
                        "accountKeys": [{"pubkey": wallet, "signer": True}],
                        "instructions": [{"program": "spl-memo", "parsed": f"baserate:{intent['intent_id']}"}],
                    }},
                    "meta": {
                        "err": None,
                        "preTokenBalances": [],
                        "postTokenBalances": [{
                            "accountIndex": 1,
                            "mint": server.keys.USDC_MINT_MAINNET,
                            "owner": ks.treasury,
                            "uiTokenAmount": {"amount": str(10_000_000)},
                        }],
                    },
                }
            return None

        with mock.patch.object(server.keys, "rpc_call", side_effect=rpc_late_archive):
            rec_res, rec_err = ks.confirm_billing_intent(wallet, intent["intent_id"], sig)
        self.assertIsNone(rec_err)
        self.assertTrue(rec_res["api_key"].startswith("br_live_"))

    def test_actions_json_allow_header_excludes_post(self):
        st_opt, hdr_opt, _ = self.get("/actions.json", method="OPTIONS")
        self.assertEqual(st_opt, 204)
        self.assertEqual(hdr_opt["allow"], "GET, HEAD, OPTIONS")

        st_post, hdr_post, _ = self.post_json("/actions.json", {})
        self.assertEqual(st_post, 405)
        self.assertEqual(hdr_post["allow"], "GET, HEAD, OPTIONS")

        st_bopt, hdr_bopt, _ = self.get("/api/blink", method="OPTIONS")
        self.assertEqual(st_bopt, 204)
        self.assertEqual(hdr_bopt["allow"], "GET, HEAD, POST, OPTIONS")

        st_bdel, hdr_bdel, body_bdel = self.get("/api/blink", method="DELETE")
        self.assertEqual(st_bdel, 405)
        self.assertEqual(hdr_bdel["allow"], "GET, HEAD, POST, OPTIONS")
        self.assertEqual(json.loads(body_bdel), {"message": "blinks use GET, HEAD, POST and OPTIONS"})

    def test_default_mainnet_rpc_ignores_devnet_file(self):
        with mock.patch.dict(os.environ, {}, clear=False), \
             mock.patch.object(os.path, "isfile", return_value=True):
            os.environ.pop("BASERATE_MAINNET_RPC", None)
            self.assertEqual(
                server.keys.default_mainnet_rpc(),
                "https://api.mainnet-beta.solana.com",
            )

    def test_rpc_call_rejects_short_read_before_content_length(self):
        srv_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv_sock.bind(("127.0.0.1", 0))
        srv_sock.listen(1)
        port = srv_sock.getsockname()[1]

        def short_server():
            conn, _ = srv_sock.accept()
            try:
                conn.settimeout(0.5)
                buf = b""
                while b"\r\n\r\n" not in buf:
                    chunk = conn.recv(4096)
                    if not chunk:
                        break
                    buf += chunk
                # Drain POST body before closing so kernel sends FIN rather than RST
                hdr_end = buf.find(b"\r\n\r\n") + 4
                body_len = 0
                for line in buf[:hdr_end].decode("latin1").splitlines():
                    if line.lower().startswith("content-length:"):
                        body_len = int(line.split(":", 1)[1].strip())
                while len(buf) - hdr_end < body_len:
                    chunk = conn.recv(4096)
                    if not chunk:
                        break
                    buf += chunk
                part = b'{"jsonrpc":"2.0","id":1}'
                hdr = (
                    "HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
                    "Content-Length: 200\r\nConnection: close\r\n\r\n"
                ).encode()
                conn.sendall(hdr + part)
                try:
                    conn.shutdown(socket.SHUT_WR)
                except OSError:
                    pass
                time.sleep(0.05)
            finally:
                conn.close()

        th = threading.Thread(target=short_server, daemon=True)
        th.start()
        try:
            with self.assertRaises(EOFError):
                server.keys.rpc_call(f"http://127.0.0.1:{port}", "getSlot", [], timeout=2.0)
        finally:
            srv_sock.close()
            th.join(timeout=2.0)

    def test_expiry_scan_migration_invalidates_legacy_rows_and_respects_check_slot(self):
        db_path = os.path.join(self.tmp, "legacy_ckpt.db")
        import sqlite3
        con = sqlite3.connect(db_path)
        con.execute("""
            CREATE TABLE expiry_scan_progress (
                tx_sig TEXT NOT NULL,
                rpc_url TEXT NOT NULL,
                issued_slot INTEGER NOT NULL,
                verified_through INTEGER NOT NULL,
                probe_sigs_json TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                PRIMARY KEY (tx_sig, rpc_url, issued_slot)
            )
        """)
        con.execute(
            "INSERT INTO expiry_scan_progress VALUES (?, ?, ?, ?, ?, ?)",
            ("8" * 88, server.keys.KeyStore._rpc_checkpoint_id("https://rpc.example"),
             100, 115, '["old_sig"]', "2026-12-01T00:00:00Z"),
        )
        con.commit()
        con.close()

        ks = server.keys.KeyStore(db_path)
        self.assertIsNone(ks.get_expiry_scan_progress("8" * 88, "https://rpc.example", 100))

        # New v2 checkpoint saved at verified_through >= check_slot must not skip scanning to check_slot
        ks.save_expiry_scan_progress("8" * 88, "https://rpc.example", 100, 120, ["bad_probe"], last_block_slot=120)
        chain = [100, 101, 102, 103]
        parents = _chained_blocks_helper(chain, 99)
        seen_blocks = []

        def rpc_rescan(_url, method, params, timeout=12):
            if method == "getFirstAvailableBlock":
                return 50
            if method == "getSlot":
                return 103
            if method == "getBlocks":
                return [b for b in chain if params[0] <= b <= params[1]]
            if method == "getBlock":
                s = int(params[0])
                opts = params[1] if len(params) > 1 and isinstance(params[1], dict) else {}
                if opts.get("transactionDetails") == "signatures":
                    seen_blocks.append(s)
                    return {"signatures": [f"s_{s}"], "parentSlot": parents[s]}
                return {"blockHeight": 250, "parentSlot": parents.get(s, 99)}
            if method == "getSignatureStatuses":
                sigs = params[0] if params else []
                if sigs == ["8" * 88]:
                    return {"context": {"slot": 120}, "value": [None]}
                return {"context": {"slot": 120}, "value": [{"slot": 100} for _ in sigs]}
            return None

        with mock.patch.object(server.keys, "rpc_call", side_effect=rpc_rescan):
            cov, exp, landed = server.keys._probe_rpc_unlanded_expiry(
                "https://rpc.example", "8" * 88, 200, 100, scan_store=ks,
            )
        self.assertEqual((cov, exp, landed), (True, True, None))
        self.assertEqual(seen_blocks, [100, 101, 102, 103])

    def test_expiry_scan_nonempty_window_holds_checkpoint_at_last_checked_block(self):
        ks = server.keys.KeyStore(os.path.join(self.tmp, "nonempty_hold.db"))
        clock = {"t": 100.0}
        first_pass_blocks = [100, 125]
        retry_chain = [100, 125, 130, 135]
        retry_parents = _chained_blocks_helper(retry_chain, 99)
        pass_mode = {"retry": False}

        def rpc_partial(_url, method, params, timeout=12):
            if method == "getFirstAvailableBlock":
                return 50
            if method == "getSlot":
                return 135
            if method == "getBlocks":
                src = retry_chain if pass_mode["retry"] else first_pass_blocks
                return [b for b in src if params[0] <= b <= params[1]]
            if method == "getBlock":
                s = int(params[0])
                opts = params[1] if len(params) > 1 and isinstance(params[1], dict) else {}
                if opts.get("transactionDetails") == "signatures":
                    if s == 125 and not pass_mode["retry"]:
                        clock["t"] = 200.0
                    return {"signatures": [f"s_{s}"], "parentSlot": retry_parents[s]}
                return {"blockHeight": 250, "parentSlot": retry_parents.get(s, 99)}
            if method == "getSignatureStatuses":
                sigs = params[0] if params else []
                if sigs == ["6" * 88]:
                    return {"context": {"slot": 140}, "value": [None]}
                return {"context": {"slot": 140}, "value": [{"slot": 100} for _ in sigs]}
            return None

        with mock.patch.object(server.keys, "rpc_call", side_effect=rpc_partial), \
             mock.patch.object(server.keys.time, "monotonic", side_effect=lambda: clock["t"]):
            with self.assertRaises(TimeoutError):
                server.keys._probe_rpc_unlanded_expiry(
                    "https://rpc.example", "6" * 88, 200, 100,
                    deadline_mono=150.0, scan_store=ks,
                )
        # Checkpoint stopped at 125 (last checked block), not 131 (unverified window end)
        self.assertEqual(ks.get_expiry_scan_progress("6" * 88, "https://rpc.example", 100), (125, ["s_100"], 125))

        pass_mode["retry"] = True
        with mock.patch.object(server.keys, "rpc_call", side_effect=rpc_partial):
            cov, exp, landed = server.keys._probe_rpc_unlanded_expiry(
                "https://rpc.example", "6" * 88, 200, 100, scan_store=ks,
            )
        self.assertEqual((cov, exp, landed), (True, True, None))

    def test_fetch_landed_from_slot_falls_back_on_get_tx_timeout_while_budget_remains(self):
        sig = "3" * 88
        wallet = "7xKXtg2CW87d97TXJSDpbD5jBkheTqA83TZRuJosgAsU"

        def rpc_tx_timeout(_url, method, params, timeout=12):
            if method == "getTransaction":
                raise TimeoutError("tx index hung")
            if method == "getBlock":
                self.assertEqual(params[1]["maxSupportedTransactionVersion"], 1)
                return {
                    "transactions": [{
                        "version": 1,
                        "transaction": {"signatures": ["6" * 88], "message": {"accountKeys": [], "instructions": []}},
                        "meta": {"err": None},
                    }, {
                        "transaction": {
                            "signatures": [sig],
                            "message": {
                                "accountKeys": [{"pubkey": wallet, "signer": True}],
                                "instructions": [{"program": "spl-memo", "parsed": "baserate:ord_1"}],
                            },
                        },
                        "meta": {
                            "err": None,
                            "preTokenBalances": [],
                            "postTokenBalances": [{
                                "accountIndex": 1,
                                "mint": server.keys.USDC_MINT_MAINNET,
                                "owner": server.keys.DEFAULT_TREASURY,
                                "uiTokenAmount": {"amount": "10000000"},
                            }],
                        },
                    }],
                }
            return None

        with mock.patch.object(server.keys, "rpc_call", side_effect=rpc_tx_timeout):
            ok, err, info = server.keys._fetch_landed_from_slot(
                "https://rpc.example", sig, 123, server.keys.DEFAULT_TREASURY,
                server.keys.USDC_MINT_MAINNET, 10_000_000,
                expected_sender=wallet, expected_memo="baserate:ord_1",
                deadline_mono=time.monotonic() + 20.0,
            )
            self.assertTrue(ok, err)
            self.assertIsNotNone(info)
            with self.assertRaises(TimeoutError):
                server.keys._fetch_landed_from_slot(
                    "https://rpc.example", sig, 123, server.keys.DEFAULT_TREASURY,
                    server.keys.USDC_MINT_MAINNET, 10_000_000,
                    deadline_mono=time.monotonic() - 1.0,
                )

    def test_abandon_pruned_intent_retry_idempotency_and_busy_isolation(self):
        wallet = "7xKXtg2CW87d97TXJSDpbD5jBkheTqA83TZRuJosgAsU"
        ks = server.keys.KeyStore(os.path.join(self.tmp, "abandon_retry.db"))
        intent1, _ = ks.create_billing_intent(wallet, "pro", "Pruned1")
        bh = "11111111111111111111111111111111"
        sig1 = "2" * 88
        ks.record_blockhash_height(bh, 200, 100)
        ks.record_pending_tx(wallet, intent1["intent_id"], sig1, bh)

        rpc_calls = {"n": 0}

        def rpc_pruned(_url, method, params, timeout=12):
            rpc_calls["n"] += 1
            if method == "getFirstAvailableBlock":
                return 250
            if method == "getSlot":
                return 340
            if method == "getBlock":
                return {"blockHeight": 260}
            if method == "getSignatureStatuses":
                return {"context": {"slot": 350}, "value": [None]}
            return None

        with mock.patch.object(server.Handler, "_keystore", return_value=(ks, server.RateBook(120))), \
             mock.patch.object(ks, "authenticate_session", return_value=wallet):
            c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=15)
            tok = "br_sess_abandon_retry"
            with mock.patch.object(server.keys, "rpc_call", side_effect=rpc_pruned):
                c.request("POST", "/api/billing/cancel",
                          body=json.dumps({"intent_id": intent1["intent_id"], "tx_signature": sig1, "abandon_pruned": True}),
                          headers={"Content-Type": "application/json", "Authorization": f"Bearer {tok}"})
                r1 = c.getresponse()
                self.assertEqual(r1.status, 200)
                r1.read()
                first_rpc_count = rpc_calls["n"]
                self.assertGreater(first_rpc_count, 0)

                # Retry after lost response succeeds idempotently without re-probing RPC
                c.request("POST", "/api/billing/cancel",
                          body=json.dumps({"intent_id": intent1["intent_id"], "tx_signature": sig1, "abandon_pruned": True}),
                          headers={"Content-Type": "application/json", "Authorization": f"Bearer {tok}"})
                r2 = c.getresponse()
                b2 = json.loads(r2.read())
                self.assertEqual((r2.status, b2.get("released")), (200, True))
                self.assertEqual(rpc_calls["n"], first_rpc_count)

                # Mismatched signature is still rejected
                c.request("POST", "/api/billing/cancel",
                          body=json.dumps({"intent_id": intent1["intent_id"], "tx_signature": "9" * 88, "abandon_pruned": True}),
                          headers={"Content-Type": "application/json", "Authorization": f"Bearer {tok}"})
                r_diff = c.getresponse()
                r_diff.read()
                self.assertEqual(r_diff.status, 400)

            # Bounded admission returns 503 rpc_busy while unsigned cancel remains independent
            intent2, _ = ks.create_billing_intent(wallet, "pro", "Unsigned2")
            saved_sem = server.Handler._abandon_probe_sem
            server.Handler._abandon_probe_sem = threading.BoundedSemaphore(1)
            server.Handler._abandon_probe_sem.acquire()
            try:
                c.request("POST", "/api/billing/cancel",
                          body=json.dumps({"intent_id": intent2["intent_id"], "tx_signature": sig1, "abandon_pruned": True}),
                          headers={"Content-Type": "application/json", "Authorization": f"Bearer {tok}"})
                r_busy = c.getresponse()
                r_busy.read()
                self.assertEqual(r_busy.status, 503)

                c.request("POST", "/api/billing/cancel",
                          body=json.dumps({"intent_id": intent2["intent_id"]}),
                          headers={"Content-Type": "application/json", "Authorization": f"Bearer {tok}"})
                r_unsign = c.getresponse()
                b_unsign = json.loads(r_unsign.read())
                self.assertEqual((r_unsign.status, b_unsign.get("released")), (200, True))
            finally:
                server.Handler._abandon_probe_sem.release()
                server.Handler._abandon_probe_sem = saved_sem
            c.close()

    def test_rpc_call_enforces_deadline_during_slow_headers(self):
        srv_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv_sock.bind(("127.0.0.1", 0))
        srv_sock.listen(1)
        port = srv_sock.getsockname()[1]

        def slow_hdr_server():
            conn, _ = srv_sock.accept()
            try:
                conn.settimeout(0.5)
                conn.recv(4096)
                conn.sendall(b"HTTP/1.1 200 OK\r\n")
                for i in range(15):
                    time.sleep(0.03)
                    conn.sendall(f"X-Drip-{i}: abc\r\n".encode())
                conn.sendall(b"Content-Length: 2\r\n\r\n{}")
            except OSError:
                pass
            finally:
                conn.close()

        th = threading.Thread(target=slow_hdr_server, daemon=True)
        th.start()
        try:
            t0 = time.monotonic()
            with self.assertRaises(TimeoutError):
                server.keys.rpc_call(f"http://127.0.0.1:{port}", "getSlot", [], timeout=0.15)
            self.assertLess(time.monotonic() - t0, 0.7)
        finally:
            srv_sock.close()
            th.join(timeout=2.0)

    def test_solana_send_ambiguous_on_transport_timeout_and_busy_retry_copy(self):
        from nacl.signing import SigningKey
        sk = SigningKey.generate()
        wallet = server.keys.b58encode(bytes(sk.verify_key))
        ks = server.keys.KeyStore(os.path.join(self.tmp, "send_ambig.db"))
        intent, _ = ks.create_billing_intent(wallet, "pro", "AmbigTest")
        bh = "11111111111111111111111111111111"
        ks.record_blockhash_height(bh, 200, 100)
        valid_tx = _make_signed_checkout_tx(sk, intent, bh)
        tx_b64 = base64.b64encode(valid_tx).decode()

        with mock.patch.object(server.Handler, "_keystore", return_value=(ks, server.RateBook(120))), \
             mock.patch.object(ks, "authenticate_session", return_value=wallet):
            c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=15)

            # 1) Busy relay before recording tx directs caller to retry /api/solana/send, not confirmation
            saved_sem = server.Handler._rpc_send_sem
            server.Handler._rpc_send_sem = threading.BoundedSemaphore(1)
            server.Handler._rpc_send_sem.acquire()
            try:
                c.request("POST", "/api/solana/send",
                          body=json.dumps({"tx_base64": tx_b64, "intent_id": intent["intent_id"]}),
                          headers={"Content-Type": "application/json", "Authorization": "Bearer br_sess_amb"})
                r_busy = c.getresponse()
                b_busy = json.loads(r_busy.read())
                self.assertEqual(r_busy.status, 503)
                self.assertIn("submitting this signed transaction", b_busy["detail"])
                self.assertNotIn("retry confirmation", b_busy["detail"].lower())
            finally:
                server.Handler._rpc_send_sem.release()
                server.Handler._rpc_send_sem = saved_sem

            # 2) Timeout on sendTransaction returns 502 rpc_send_ambiguous and leaves pending_sig bound
            with mock.patch.object(server.keys, "rpc_call", side_effect=TimeoutError("rpc timeout")):
                c.request("POST", "/api/solana/send",
                          body=json.dumps({"tx_base64": tx_b64, "intent_id": intent["intent_id"]}),
                          headers={"Content-Type": "application/json", "Authorization": "Bearer br_sess_amb"})
                r_amb = c.getresponse()
                b_amb = json.loads(r_amb.read())
                self.assertEqual((r_amb.status, b_amb["error"]), (502, "rpc_send_ambiguous"))
            c.close()
        stored = ks.get_billing_intent(wallet, intent["intent_id"])
        self.assertIsNotNone(stored["pending_sig"])

    def test_billing_confirm_rejects_non_boolean_rotate(self):
        wallet = "7xKXtg2CW87d97TXJSDpbD5jBkheTqA83TZRuJosgAsU"
        ks = server.keys.KeyStore(os.path.join(self.tmp, "rotate_type.db"))
        intent, _ = ks.create_billing_intent(wallet, "pro", "Rotate Type")
        with mock.patch.object(server.Handler, "_keystore", return_value=(ks, server.RateBook(120))), \
             mock.patch.object(ks, "authenticate_session", return_value=wallet), \
             mock.patch.object(ks, "confirm_billing_intent") as confirm_mock:
            for bad in ("false", 1, "true"):
                with self.subTest(rotate=bad):
                    c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=15)
                    c.request("POST", "/api/billing/confirm",
                              body=json.dumps({"intent_id": intent["intent_id"], "tx_signature": "4" * 88, "rotate": bad}),
                              headers={"Content-Type": "application/json", "Authorization": "Bearer br_sess_rotate_type"})
                    resp = c.getresponse()
                    body = json.loads(resp.read())
                    c.close()
                    self.assertEqual((resp.status, body.get("error")), (400, "bad_rotate"))
            self.assertEqual(confirm_mock.call_count, 0)

    def test_billing_confirm_reconciliation_delivers_key_on_retry_and_missing_keys_recovers(self):
        wallet = "7xKXtg2CW87d97TXJSDpbD5jBkheTqA83TZRuJosgAsU"
        ks = server.keys.KeyStore(os.path.join(self.tmp, "reconcile_key.db"))
        intent, _ = ks.create_billing_intent(wallet, "pro", "Reconcile")
        sig = "4" * 88
        reconciled = threading.Event()
        calls = {"n": 0}
        issued = {}

        def slow_then_reconcile(w, iid, s, rotate=False):
            calls["n"] += 1
            if calls["n"] == 1:
                return None, "verification_timed_out"
            created, create_err = ks.create(label="Reconcile", wallet=w, tier="pro", enforce_limit=False)
            if create_err:
                raise RuntimeError(create_err)
            issued.update(created)
            reconciled.set()
            return ({
                "api_key": created["api_key"],
                "record": created["record"],
                "tx_signature": s,
            }, None)

        server.Handler._confirm_inflight.clear()
        server.Handler._reconciled_keys.clear()
        with mock.patch.object(server.Handler, "_keystore", return_value=(ks, server.RateBook(120))), \
             mock.patch.object(ks, "authenticate_session", return_value=wallet), \
             mock.patch.object(server.Handler, "BILLING_CONFIRM_BUDGET_S", 0.2), \
             mock.patch.object(ks, "confirm_billing_intent", side_effect=slow_then_reconcile):
            c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=15)
            c.request("POST", "/api/billing/confirm",
                      body=json.dumps({"intent_id": intent["intent_id"], "tx_signature": sig}),
                      headers={"Content-Type": "application/json", "Authorization": "Bearer br_sess_rec"})
            r1 = c.getresponse()
            b1 = json.loads(r1.read())
            self.assertEqual((r1.status, b1.get("recovery_rotate")), (202, True))
            self.assertTrue(reconciled.wait(timeout=2.0))
            publish_deadline = time.monotonic() + 2.0
            published = False
            while time.monotonic() < publish_deadline:
                with server.Handler._confirm_inflight_lock:
                    published = any(
                        cached[0].get("api_key") == issued.get("api_key")
                        for cached in server.Handler._reconciled_keys.values()
                    )
                if published:
                    break
                time.sleep(0.01)
            self.assertTrue(published, "reconciled key was not published before retry")

            # Standard retry (rotate=False) retrieves the reconciled secret cleanly
            c.request("POST", "/api/billing/confirm",
                      body=json.dumps({"intent_id": intent["intent_id"], "tx_signature": sig}),
                      headers={"Content-Type": "application/json", "Authorization": "Bearer br_sess_rec"})
            r2 = c.getresponse()
            b2 = json.loads(r2.read())
            c.close()
            self.assertEqual((r2.status, b2.get("api_key")), (200, issued.get("api_key")))
            self.assertEqual(calls["n"], 2)

            # If that retry response is lost, the same cached recovery remains available
            # until its normal expiry instead of forcing a rotation.
            c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=15)
            c.request("POST", "/api/billing/confirm",
                      body=json.dumps({"intent_id": intent["intent_id"], "tx_signature": sig}),
                      headers={"Content-Type": "application/json", "Authorization": "Bearer br_sess_rec"})
            r3 = c.getresponse()
            b3 = json.loads(r3.read())
            c.close()
            self.assertEqual((r3.status, b3.get("api_key")), (200, issued.get("api_key")))
            self.assertEqual(calls["n"], 2)

        # Empty accountKeys from getTransaction triggers finalized getBlock recovery + unsigned reservation cancel race
        ks2 = server.keys.KeyStore(os.path.join(self.tmp, "missing_keys_race.db"))
        intent2, _ = ks2.create_billing_intent(wallet, "pro", "RaceCancel")
        sig2 = "5" * 88
        ata = server.keys.find_associated_token_address(server.keys.DEFAULT_TREASURY, server.keys.USDC_MINT_MAINNET)
        race_fired = {"done": False}

        def rpc_missing_keys_and_cancel(_url, method, params, timeout=12):
            if method == "getTransaction":
                if not race_fired["done"]:
                    race_fired["done"] = True
                    ks2.cancel_billing_intent(wallet, intent2["intent_id"])
                return {
                    "slot": 555,
                    "transaction": {},
                    "meta": {"err": None, "preTokenBalances": [], "postTokenBalances": []},
                }
            if method == "getBlock":
                return {
                    "transactions": [{
                        "transaction": {
                            "signatures": [sig2],
                            "message": {
                                "accountKeys": [{"pubkey": wallet, "signer": True}, {"pubkey": ata, "signer": False}],
                                "instructions": [{"program": "spl-memo", "parsed": f"baserate:{intent2['intent_id']}"}],
                            },
                        },
                        "meta": {
                            "err": None,
                            "preTokenBalances": [{"accountIndex": 1, "mint": server.keys.USDC_MINT_MAINNET, "owner": intent2["treasury"], "uiTokenAmount": {"amount": "0"}}],
                            "postTokenBalances": [{"accountIndex": 1, "mint": server.keys.USDC_MINT_MAINNET, "owner": intent2["treasury"], "uiTokenAmount": {"amount": "10000000"}}],
                        },
                    }],
                }
            return None

        with mock.patch.object(server.keys, "rpc_call", side_effect=rpc_missing_keys_and_cancel):
            rec2, err2 = ks2.confirm_billing_intent(wallet, intent2["intent_id"], sig2)
        self.assertIsNone(err2)
        self.assertTrue(rec2["api_key"].startswith("br_live_"))

    def test_rpc_call_enforces_deadline_during_partial_header_line(self):
        srv_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv_sock.bind(("127.0.0.1", 0))
        srv_sock.listen(1)
        port = srv_sock.getsockname()[1]

        def partial_hdr_server():
            conn, _ = srv_sock.accept()
            try:
                conn.settimeout(0.5)
                conn.recv(4096)
                conn.sendall(b"HTTP/1.1 200 OK\r\nX-Partial: ")
                for _ in range(80):
                    time.sleep(0.03)
                    conn.sendall(b"a")
                conn.sendall(b"\r\nContent-Length: 2\r\n\r\n{}")
            except OSError:
                pass
            finally:
                conn.close()

        th = threading.Thread(target=partial_hdr_server, daemon=True)
        th.start()
        try:
            t0 = time.monotonic()
            with self.assertRaises(TimeoutError):
                server.keys.rpc_call(f"http://127.0.0.1:{port}", "getSlot", [], timeout=0.15)
            self.assertLess(time.monotonic() - t0, 0.7)
        finally:
            srv_sock.close()
            th.join(timeout=2.0)

    def test_solana_context_null_balances_are_unknown_and_uncached(self):
        wallet_sol = "7xKXtg2CW87d97TXJSDpbD5jBkheTqA83TZRuJosgAsU"
        wallet_tok = "8xKXtg2CW87d97TXJSDpbD5jBkheTqA83TZRuJosgAsV"
        ks = server.keys.KeyStore(os.path.join(self.tmp, "ctx_null_balance.db"))
        current = {"wallet": wallet_sol}
        mode = {"sol": "null", "tok": "empty", "bh": "ok"}
        calls = {"n": 0}

        def fake_rpc(_url, method, _params, timeout=12):
            calls["n"] += 1
            if method == "getBalance":
                if mode["sol"] == "null":
                    return {"value": None}
                return {"value": 0}
            if method == "getTokenAccountsByOwner":
                if mode["tok"] == "null":
                    return None
                return {"value": []}
            if method == "getLatestBlockhash":
                if mode["bh"] == "fail":
                    raise TimeoutError("blockhash unavailable")
                return {"context": {"slot": 100}, "value": {"blockhash": "11111111111111111111111111111111", "lastValidBlockHeight": 200}}
            return None

        server.Handler._rpc_ctx_cache.clear()
        with mock.patch.object(server.Handler, "_keystore", return_value=(ks, server.RateBook(120))), \
             mock.patch.object(ks, "authenticate_session", side_effect=lambda _tok: current["wallet"]), \
             mock.patch.object(server.keys, "rpc_call", side_effect=fake_rpc):
            c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=15)

            def get_ctx(wallet):
                c.request("GET", f"/api/solana/context?wallet={wallet}",
                          headers={"Authorization": "Bearer br_sess_ctxnull"})
                resp = c.getresponse()
                body = json.loads(resp.read())
                self.assertEqual(resp.status, 200)
                return body

            first = get_ctx(wallet_sol)
            self.assertIsNone(first["sol_lamports"])
            self.assertEqual(first["usdc_atomic"], 0)
            count_after_null = calls["n"]
            get_ctx(wallet_sol)
            self.assertGreater(calls["n"], count_after_null)

            mode["sol"] = "zero"
            zero = get_ctx(wallet_sol)
            self.assertEqual(zero["sol_lamports"], 0)
            count_after_zero = calls["n"]
            get_ctx(wallet_sol)
            self.assertEqual(calls["n"], count_after_zero)

            current["wallet"] = wallet_tok
            mode["tok"] = "null"
            unknown_tok = get_ctx(wallet_tok)
            self.assertEqual(unknown_tok["sol_lamports"], 0)
            self.assertIsNone(unknown_tok["usdc_atomic"])
            self.assertIsNone(unknown_tok["usdc_balance"])
            count_after_tok_null = calls["n"]
            get_ctx(wallet_tok)
            self.assertGreater(calls["n"], count_after_tok_null)

            wallet_no_bh = "9xKXtg2CW87d97TXJSDpbD5jBkheTqA83TZRuJosgAsW"
            current["wallet"] = wallet_no_bh
            mode["sol"] = "zero"
            mode["tok"] = "empty"
            mode["bh"] = "fail"
            no_bh = get_ctx(wallet_no_bh)
            self.assertNotIn("blockhash", no_bh)
            count_after_no_bh = calls["n"]
            get_ctx(wallet_no_bh)
            self.assertGreater(calls["n"], count_after_no_bh)
            c.close()
        server.Handler._rpc_ctx_cache.clear()

    def test_reconciled_cache_rejects_rotated_or_revoked_secret(self):
        wallet = "7xKXtg2CW87d97TXJSDpbD5jBkheTqA83TZRuJosgAsU"
        ks = server.keys.KeyStore(os.path.join(self.tmp, "reconciled_generation.db"))
        intent, _ = ks.create_billing_intent(wallet, "pro", "Reconciled Gen")
        sig = "4" * 88
        ckey = (id(ks), wallet, intent["intent_id"], sig)
        token = "br_sess_reconciled_gen"
        self.addCleanup(server.Handler._reconciled_keys.clear)
        server.Handler._reconciled_keys.clear()
        server.Handler._confirm_inflight.clear()

        def seed(raw_key, key_id):
            server.Handler._reconciled_keys[ckey] = ({
                "api_key": raw_key,
                "record": {"id": key_id, "label": "Reconciled Gen", "tier": "pro"},
                "tx_signature": sig,
            }, time.monotonic() + 300.0)

        def post_confirm():
            c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=15)
            c.request("POST", "/api/billing/confirm",
                      body=json.dumps({"intent_id": intent["intent_id"], "tx_signature": sig}),
                      headers={"Content-Type": "application/json", "Authorization": f"Bearer {token}"})
            resp = c.getresponse()
            body = json.loads(resp.read())
            c.close()
            return resp.status, body

        created1, _ = ks.create(label="Cache Gen 1", wallet=wallet, tier="free", enforce_limit=False)
        with mock.patch.object(server.Handler, "_keystore", return_value=(ks, server.RateBook(120))), \
             mock.patch.object(ks, "authenticate_session", return_value=wallet), \
             mock.patch.object(ks, "confirm_billing_intent", return_value=(None, "already_confirmed")) as confirm_mock:
            seed(created1["api_key"], created1["record"]["id"])
            st, body = post_confirm()
            self.assertEqual((st, body.get("api_key")), (200, created1["api_key"]))
            self.assertEqual(confirm_mock.call_count, 0)

            seed(created1["api_key"], created1["record"]["id"])
            rotated, rerr = ks.rotate_key(wallet, created1["record"]["id"])
            self.assertIsNone(rerr)
            st_rot, body_rot = post_confirm()
            self.assertEqual(st_rot, 400)
            self.assertNotEqual(body_rot.get("api_key"), created1["api_key"])

            created2, _ = ks.create(label="Cache Gen 2", wallet=wallet, tier="free", enforce_limit=False)
            seed(created2["api_key"], created2["record"]["id"])
            self.assertIsNotNone(ks.revoke_by_id(wallet, created2["record"]["id"]))
            st_rev, body_rev = post_confirm()
            self.assertEqual(st_rev, 400)
            self.assertNotIn("api_key", body_rev)
            self.assertGreaterEqual(confirm_mock.call_count, 2)

    def test_solana_send_overlapping_retries_share_one_rpc_result(self):
        from nacl.signing import SigningKey
        sk = SigningKey.generate()
        wallet = server.keys.b58encode(bytes(sk.verify_key))
        ks = server.keys.KeyStore(os.path.join(self.tmp, "send_shared.db"))
        intent, _ = ks.create_billing_intent(wallet, "pro", "SharedSend")
        bh = "11111111111111111111111111111111"
        ks.record_blockhash_height(bh, 200, 100)
        tx_b64 = base64.b64encode(_make_signed_checkout_tx(sk, intent, bh)).decode()
        sig, _ = server.keys.parse_signed_tx(tx_b64)
        calls = {"n": 0}
        barrier = threading.Barrier(3)
        results = []

        release_rpc = threading.Event()

        def slow_send(*_args, **_kwargs):
            calls["n"] += 1
            release_rpc.wait()
            return sig

        def post_send():
            barrier.wait(timeout=3)
            c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=15)
            c.request("POST", "/api/solana/send",
                      body=json.dumps({"tx_base64": tx_b64, "intent_id": intent["intent_id"]}),
                      headers={"Content-Type": "application/json", "Authorization": "Bearer br_sess_shared"})
            resp = c.getresponse()
            body = json.loads(resp.read())
            c.close()
            results.append((resp.status, body))

        with mock.patch.object(server.Handler, "_keystore", return_value=(ks, server.RateBook(120))), \
             mock.patch.object(ks, "authenticate_session", return_value=wallet), \
             mock.patch.object(server.keys, "rpc_call", side_effect=slow_send):
            threads = [threading.Thread(target=post_send) for _ in range(2)]
            for th in threads:
                th.start()
            barrier.wait(timeout=3)
            joined = False
            deadline = time.monotonic() + 2.0
            try:
                while time.monotonic() < deadline:
                    with server.Handler._send_tx_lock:
                        joined = any(entry.get("count") == 2 for entry in server.Handler._send_tx_entries.values())
                    if joined:
                        break
                    time.sleep(0.01)
                self.assertTrue(joined, "second retry did not join the shared relay entry")
            finally:
                release_rpc.set()
                for th in threads:
                    th.join(timeout=5)
        self.assertEqual(len(results), 2)
        self.assertEqual(calls["n"], 1)
        for status, body in results:
            self.assertEqual((status, body.get("signature")), (200, sig))

    def test_solana_send_definitive_preflight_releases_only_first_attempt(self):
        from nacl.signing import SigningKey
        ks = server.keys.KeyStore(os.path.join(self.tmp, "preflight_release.db"))
        bh = "11111111111111111111111111111111"
        ks.record_blockhash_height(bh, 300, 100)
        current = {"wallet": None}

        def make_case(label):
            sk = SigningKey.generate()
            wallet = server.keys.b58encode(bytes(sk.verify_key))
            intent, ierr = ks.create_billing_intent(wallet, "pro", label)
            self.assertIsNone(ierr)
            raw_tx = _make_signed_checkout_tx(sk, intent, bh)
            tx_b64 = base64.b64encode(raw_tx).decode()
            sig, _ = server.keys.parse_signed_tx(tx_b64)
            return {"wallet": wallet, "intent": intent, "tx_b64": tx_b64, "sig": sig}

        def post_send(case, rpc_error):
            current["wallet"] = case["wallet"]
            with mock.patch.object(server.keys, "rpc_call", side_effect=rpc_error):
                c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=15)
                c.request("POST", "/api/solana/send",
                          body=json.dumps({"tx_base64": case["tx_b64"], "intent_id": case["intent"]["intent_id"]}),
                          headers={"Content-Type": "application/json", "Authorization": "Bearer br_sess_preflight"})
                resp = c.getresponse()
                body = json.loads(resp.read())
                c.close()
            return resp.status, body

        preflight_error = server.keys.RPCError("sendTransaction", {
            "code": -32002,
            "message": "Transaction simulation failed: Error processing Instruction 0: custom program error: 0x1",
            "data": {"err": {"InstructionError": [0, {"Custom": 1}]}, "logs": []},
        })
        with mock.patch.object(server.Handler, "_keystore", return_value=(ks, server.RateBook(120))), \
             mock.patch.object(ks, "authenticate_session", side_effect=lambda _tok: current["wallet"]):
            fresh = make_case("Fresh Preflight")
            st, body = post_send(fresh, preflight_error)
            self.assertEqual((st, body["error"]), (400, "rpc_send_failed"))
            self.assertIn("released for a corrected replacement", body["detail"])
            stored = ks.get_billing_intent(fresh["wallet"], fresh["intent"]["intent_id"])
            self.assertIsNone(stored["pending_sig"])
            self.assertTrue(ks.cancel_billing_intent(fresh["wallet"], fresh["intent"]["intent_id"]))

            retried = make_case("Retried Preflight")
            rec, rerr = ks.record_pending_tx(
                retried["wallet"], retried["intent"]["intent_id"], retried["sig"], bh)
            self.assertIsNone(rerr)
            st2, body2 = post_send(retried, preflight_error)
            self.assertEqual((st2, body2["error"]), (400, "rpc_send_failed"))
            stored2 = ks.get_billing_intent(retried["wallet"], retried["intent"]["intent_id"])
            self.assertEqual(stored2["pending_sig"], retried["sig"])

            presend = make_case("Known Pre-send")
            connect_error = server.keys.RPCConnectTimeoutError("verification_timed_out")
            stp, bodyp = post_send(presend, connect_error)
            self.assertEqual((stp, bodyp["error"]), (502, "rpc_send_not_submitted"))
            storedp = ks.get_billing_intent(presend["wallet"], presend["intent"]["intent_id"])
            self.assertIsNone(storedp["pending_sig"])
            stp2, bodyp2 = post_send(presend, preflight_error)
            self.assertEqual((stp2, bodyp2["error"]), (400, "rpc_send_failed"))
            self.assertIn("released for a corrected replacement", bodyp2["detail"])
            storedp2 = ks.get_billing_intent(presend["wallet"], presend["intent"]["intent_id"])
            self.assertIsNone(storedp2["pending_sig"])

            earlier_ambiguous = make_case("Earlier Ambiguous")
            rec, rerr = ks.record_pending_tx(
                earlier_ambiguous["wallet"], earlier_ambiguous["intent"]["intent_id"], earlier_ambiguous["sig"], bh)
            self.assertIsNone(rerr)
            sta, bodya = post_send(earlier_ambiguous, connect_error)
            self.assertEqual((sta, bodya["error"]), (502, "rpc_send_not_submitted"))
            stored_amb = ks.get_billing_intent(earlier_ambiguous["wallet"], earlier_ambiguous["intent"]["intent_id"])
            self.assertEqual(stored_amb["pending_sig"], earlier_ambiguous["sig"])

            already = make_case("Already Processed")
            already_error = server.keys.RPCError("sendTransaction", {
                "code": -32002,
                "message": "Transaction simulation failed",
                "data": {"err": "AlreadyProcessed", "logs": []},
            })
            st3, body3 = post_send(already, already_error)
            self.assertEqual((st3, body3["error"]), (400, "rpc_send_failed"))
            stored3 = ks.get_billing_intent(already["wallet"], already["intent"]["intent_id"])
            self.assertEqual(stored3["pending_sig"], already["sig"])

    def test_strict_json_booleans_and_post_only_get_405(self):
        def post(path, payload):
            c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=15)
            c.request("POST", path, body=json.dumps(payload),
                      headers={"Content-Type": "application/json", "Authorization": "Bearer br_sess_bool"})
            r = c.getresponse()
            body = json.loads(r.read())
            c.close()
            return r.status, body

        ks_bool = server.keys.KeyStore(os.path.join(self.tmp, "strict_bool.db"))
        wallet_bool = "7xKXtg2CW87d97TXJSDpbD5jBkheTqA83TZRuJosgAsU"
        with mock.patch.object(server.Handler, "_keystore", return_value=(ks_bool, server.RateBook(120))), \
             mock.patch.object(ks_bool, "authenticate_session", return_value=wallet_bool):
            st, body = post("/api/keys", {"tier": "pro_trial", "recover": "yes"})
            self.assertEqual((st, body["error"]), (400, "bad_recover"))
            st, body = post("/api/billing/cancel", {"intent_id": "ord_x", "abandon_pruned": "yes"})
            self.assertEqual((st, body["error"]), (400, "bad_abandon_pruned"))

        for method in ("GET", "HEAD"):
            c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=15)
            c.request(method, "/api/billing/confirm")
            r = c.getresponse()
            r.read()
            c.close()
            self.assertEqual(r.status, 405)
            self.assertEqual(r.getheader("Allow"), "POST, OPTIONS")

    def test_record_use_daily_quota_atomic_across_keystore_instances(self):
        db = os.path.join(self.tmp, "quota_atomic_multi.db")
        wallet = "7xKXtg2CW87d97TXJSDpbD5jBkheTqA83TZRuJosgAsU"
        ks1 = server.keys.KeyStore(db)
        created, _ = ks1.create(label="AtomicQuota", wallet=wallet, tier="pro", enforce_limit=False)
        raw_key = created["api_key"]
        with ks1._connect() as conn:
            conn.execute("UPDATE api_keys SET daily_limit = 10 WHERE id = ?", (created["record"]["id"],))
            conn.commit()
        stores = [ks1, server.keys.KeyStore(db)]
        results = []

        def charge(idx):
            results.append(stores[idx % 2].record_use(raw_key, "/api/score")[0])

        threads = [threading.Thread(target=charge, args=(i,)) for i in range(24)]
        for th in threads:
            th.start()
        for th in threads:
            th.join(timeout=10)
        self.assertEqual(len(results), 24)
        self.assertEqual(results.count("ok"), 10)
        self.assertEqual(results.count("quota"), 14)

    def test_key_daily_quota_retry_after_and_challenge_atomic_used(self):
        from nacl.signing import SigningKey
        sk = SigningKey.generate()
        wallet = server.keys.b58encode(bytes(sk.verify_key))
        ks = server.keys.KeyStore(os.path.join(self.tmp, "quota_atomic.db"))
        ch, _ = ks.create_challenge(wallet)
        sig_b58 = server.keys.b58encode(sk.sign(ch["message"].encode("utf-8")).signature)
        sess1, e1 = ks.verify_challenge(wallet, ch["nonce"], sig_b58)
        self.assertIsNone(e1)
        self.assertTrue(sess1["token"].startswith("br_sess_"))
        sess2, e2 = ks.verify_challenge(wallet, ch["nonce"], sig_b58)
        self.assertEqual((sess2, e2), (None, "invalid_challenge"))

        created, _ = ks.create(label="QuotaCheck", wallet=wallet, tier="free")
        raw_key = created["api_key"]
        key_id = created["record"]["id"]
        with ks._connect() as conn:
            conn.execute(
                "INSERT INTO api_usage_daily (key_id, day, requests, score_calls, ask_calls) "
                "VALUES (?, ?, ?, 0, ?)",
                (key_id, "2026-01-15", 500, 500),
            )
            conn.commit()
        fixed_now = server.datetime(2026, 1, 15, 12, 0, tzinfo=server.timezone.utc)
        with mock.patch.object(server.keys, "_utc_now", return_value=fixed_now), \
             mock.patch.object(server.Handler, "_keystore", return_value=(ks, server.RateBook(120))), \
             mock.patch.object(server.Handler, "_utc_midnight_retry_s", return_value=43200):
            c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=15)
            c.request("GET", "/api/featured", headers={"X-API-Key": raw_key})
            r = c.getresponse()
            body = json.loads(r.read())
            c.close()
            self.assertEqual((r.status, body["error"]), (429, "key_quota_exceeded"))
            self.assertEqual(r.getheader("Retry-After"), "43200")

        yesterday = (server.datetime.now(server.timezone.utc) - server.timedelta(days=1)).strftime("%Y-%m-%d")
        self.assertEqual(server.Handler._utc_midnight_retry_s(yesterday), 1)

        pv = self.svc._provenance("pump-fun")
        self.assertIsNotNone(pv.get("engine_loaded_at"))
        self.assertIn("registry_cohort_unbiased", pv)

    def test_pitch_route_and_header_footer_links(self):
        for route in ("/pitch", "/pitch/"):
            status, headers, raw = self.get(route)
            self.assertEqual(status, 200)
            self.assertIn("text/html", headers.get("content-type", ""))
            html = raw.decode("utf-8")
            self.assertIn("br-pitch-root", html)
            self.assertIn('href="/pitch"', html)
        for page_path in ("/", "/dashboard"):
            status, _, raw = self.get(page_path)
            self.assertEqual(status, 200)
            html = raw.decode("utf-8")
            self.assertGreaterEqual(html.count('href="/pitch"'), 2)

    def test_docs_and_openapi_routes(self):
        for route in ("/docs", "/docs/"):
            status, headers, raw = self.get(route)
            self.assertEqual(status, 200)
            self.assertIn("text/html", headers.get("content-type", ""))
            html = raw.decode("utf-8")
            self.assertIn("Base Rate Documentation", html)
            self.assertIn('href="/api/docs"', html)
            self.assertIn('class="mobile-dock"', html)

        status, headers, raw = self.get("/api/docs")
        self.assertEqual(status, 200)
        self.assertIn("text/html", headers.get("content-type", ""))
        swagger_html = raw.decode("utf-8")
        self.assertIn("SwaggerUIBundle", swagger_html)
        self.assertIn('url: "/api/docs/json"', swagger_html)

        status, headers, raw = self.get("/api/docs/json")
        self.assertEqual(status, 200)
        self.assertIn("application/json", headers.get("content-type", ""))
        spec = json.loads(raw)
        self.assertEqual(spec["openapi"], "3.0.3")
        for expected_path in (
            "/api/health",
            "/api/featured",
            "/api/score",
            "/api/pool",
            "/api/ask",
            "/actions.json",
            "/api/blink",
            "/api/keys",
            "/api/billing/intent",
            "/api/billing/confirm",
            "/api/docs",
            "/api/docs/json",
        ):
            self.assertIn(expected_path, spec["paths"])
        rotate_schema = spec["paths"]["/api/keys/rotate"]["post"]["requestBody"]["content"]["application/json"]["schema"]
        self.assertIn({"required": ["key_id"]}, rotate_schema.get("anyOf", []))
        self.assertIn({"required": ["id"]}, rotate_schema.get("anyOf", []))


if __name__ == "__main__":
    unittest.main(verbosity=2)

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

        status, _, body = http_get(port, "/api/health")
        self.assertEqual(status, 200)
        health = json.loads(body)
        self.assertTrue(health["ok"])
        self.assertEqual(health["registry_pools"],
                         N_PUMP + N_RARE + len(LIVE_POOLS) + 2)   # + blink fixture + ANCIENT
        self.assertEqual(health["cohort_unbiased"], N_PUMP + N_RARE + 1)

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


class TestAPI(unittest.TestCase):
    """In-process server with a stub CoinGecko layer."""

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
        for method in ("POST", "PUT", "DELETE", "OPTIONS"):
            with self.subTest(method=method):
                status, h, body = self.get("/api/score", method=method)
                self.assertEqual(status, 405)
                self.assertEqual(h["allow"], "GET, HEAD")
                self.assertEqual(json.loads(body)["error"],
                                 "method_not_allowed")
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
            "240f:c000::/32", "2405:b500::/32", "2405:8100::/32",
            "2a06:98c0::/29", "2c0f:f248::/32",
        ]
        self.assertEqual(sorted(str(n) for n in server.CLOUDFLARE_NETS),
                         sorted(published))
        for net in published:
            addr = ipaddress.ip_network(net).network_address + 1
            self.assertTrue(server._cloudflare_hop(str(addr)), net)
        outside = ["203.0.113.1", "10.0.0.1", "not-an-ip", "", "104.15.1.1"]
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
class TestBrowser(TestAPI):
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


for _name in [n for n in dir(TestAPI) if n.startswith("test_")]:
    setattr(TestBrowser, _name, None)    # inherit the server, not the API tests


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


if __name__ == "__main__":
    unittest.main(verbosity=2)

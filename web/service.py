#!/usr/bin/env python3
"""The product card: one pool in, calibrated odds + path + provenance out.

Thin glue only, no statistics of its own:
  * odds come from the lookalike engine (engine/lookalike.py),
  * the path comes from web/pathstats.py over the engine's cohort,
  * live candles and market data come from web/live.py (CoinGecko,
    cached).

A card is always a live read when CoinGecko answers: candles are
refreshed and the engine scores the pool at the age its candles cover.
When a refresh fails the card falls back to the last good copy, or to the
cohort's stored pull for cohort pools, scores at the age that data
covers, and says so in pool.data and pool.as_of. Price, market cap and
volume come from CoinGecko; when it is unreachable they fall back to the
registry's first-sighting snapshot, flagged as such in
pool.market_source. Nothing is invented.
"""

import calendar
from datetime import datetime, timezone
import html
import json
import math
import os
import sqlite3
import sys
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "engine"))
sys.path.insert(0, os.path.join(ROOT, "features"))
sys.path.insert(0, HERE)

import ask               # noqa: E402
import features          # noqa: E402
import lookalike         # noqa: E402
import pathstats         # noqa: E402
from live import ADDRESS_RE, LivePools, SpendRefused   # noqa: E402

HOUR = 3600
ISO = "%Y-%m-%dT%H:%M:%SZ"
EXIT_HORIZON = 24
CARD_TTL = 60
FEATURED_REFRESH_S = 900
FEATURED_STALE_S = 2 * FEATURED_REFRESH_S   # stale = a refresh was missed
OHLCV_LIMIT = 1000                          # CoinGecko returns the latest 1,000 buckets
MARKET_FIELDS = ("price_usd", "mcap_usd", "fdv_usd", "vol_h24_usd")


def iso(ts):
    return time.strftime(ISO, time.gmtime(ts))


def parse_iso(s):
    try:
        return calendar.timegm(time.strptime(s, ISO))
    except (TypeError, ValueError):
        return None


class ClientBudget:
    """Per-client allowance for card builds that cost CoinGecko calls: a
    token bucket of paid builds per minute, and per UTC day at most
    pools_per_day distinct pools and builds_per_day paid builds, so no
    single client can spend the server's daily budget. A build the
    server's limiter then skips is refunded in full, pool slot included.
    allow() returns (True, new_pool) or (False, "minute" | "day")."""

    MAX_KEYS = 20000

    def __init__(self, per_min=10, pools_per_day=300, builds_per_day=600):
        self.rate = per_min / 60.0
        self.cap = float(per_min)
        self.pools_per_day = pools_per_day
        self.builds_per_day = builds_per_day
        self._lock = threading.Lock()
        self._state = {}
        self._day = None

    def allow(self, key, address):
        now = time.monotonic()
        with self._lock:
            day = time.strftime("%Y-%m-%d", time.gmtime())
            if day != self._day or len(self._state) > self.MAX_KEYS:
                self._day, self._state = day, {}
            tokens, at, pools, builds = self._state.get(
                key, (self.cap, now, set(), 0))
            tokens = min(self.cap, tokens + (now - at) * self.rate)
            new_pool = address not in pools
            if (builds >= self.builds_per_day
                    or (new_pool and len(pools) >= self.pools_per_day)):
                self._state[key] = (tokens, now, pools, builds)
                return False, "day"
            if tokens < 1:
                self._state[key] = (tokens, now, pools, builds)
                return False, "minute"
            if new_pool:
                pools.add(address)
            self._state[key] = (tokens - 1, now, pools, builds + 1)
            return True, new_pool

    def refund(self, key, address, new_pool):
        """Give back one paid build that made no call."""
        with self._lock:
            st = self._state.get(key)
            if not st:
                return
            tokens, at, pools, builds = st
            if new_pool:
                pools.discard(address)
            self._state[key] = (min(self.cap, tokens + 1), at, pools,
                                max(0, builds - 1))


class _Meter:
    """Charges one card build to its client at its first paid call (the
    live layer calls before_call just before a call goes out), and gives
    the charge back when the server's own limiter then skips the call."""

    def __init__(self, budget, client, address):
        self.budget, self.client, self.address = budget, client, address
        self.charged = False
        self.sent = False
        self.new_pool = False

    def before_call(self):
        if self.client is None or self.charged:
            return
        ok, info = self.budget.allow(self.client, self.address)
        if not ok:
            raise SpendRefused(info)
        self.charged, self.new_pool = True, info

    def call_skipped(self):
        if self.charged and not self.sent:
            self.budget.refund(self.client, self.address, self.new_pool)
            self.charged = False

    def call_sent(self):
        self.sent = True


def _seconds_to_utc_midnight():
    return int(86400 - time.time() % 86400) + 1


def _refusal(why):
    if why == "day":
        return {"ok": False, "error": "daily_limit",
                "detail": "this connection has used today's allowance of "
                          "fresh cards; it resets at 00:00 UTC",
                "retry_after_s": _seconds_to_utc_midnight()}, 429
    return {"ok": False, "error": "rate_limited",
            "detail": "too many fresh cards from this connection; try "
                      "again in a minute", "retry_after_s": 60}, 429


def _public(res):
    """The engine result as the API shows it: a hidden odd (N < 300)
    carries no successes, since p would be successes / n."""
    for odd in (res.get("odds") or {}).values():
        if odd.get("odds_display_hidden"):
            odd.pop("successes", None)
    return res


def symbol_of(name):
    """'MUSK / WBTC' -> 'MUSK'; keeps odd but real symbols intact."""
    if not name:
        return None
    head = name.split(" / ")[0].strip()
    return head or None


class CardService:
    def __init__(self, registry="/root/long-tail/data/registry.db",
                 cache_dir=None, key_file="/root/long-tail/coingecko-api-key",
                 ttl=120, calls_per_day=5000):
        self.registry = registry
        self.cache_dir = cache_dir or os.path.join(HERE, "cache")
        os.makedirs(self.cache_dir, exist_ok=True)
        self.live = LivePools(key_file, self.cache_dir, ttl=ttl,
                              per_day=calls_per_day)
        self._engine = None
        self._engine_loaded_at = None
        self._engine_lock = threading.Lock()
        self._pop = {}
        self._pop_lock = threading.Lock()
        self._cache = {}
        self._cache_lock = threading.Lock()
        self._featured = {"at": 0, "items": []}
        self._featured_lock = threading.Lock()
        self._stats_snap = None
        self._stats_lock = threading.Lock()
        self._proof = None
        self.budget = ClientBudget()

    # ---- engine + cohort ---------------------------------------------
    def engine(self):
        with self._engine_lock:
            if self._engine is None:
                self._engine = lookalike.LookalikeEngine(self.registry)
                self._engine_loaded_at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            return self._engine

    def population(self, launchpad):
        with self._pop_lock:
            if launchpad not in self._pop:
                self._pop[launchpad] = pathstats.population(
                    self.engine(), launchpad)
            return self._pop[launchpad]

    @staticmethod
    def _finite_float(val):
        if val is None or isinstance(val, bool):
            return None
        try:
            f = float(val)
        except (TypeError, ValueError, OverflowError):
            return None
        return f if math.isfinite(f) else None

    def _load_proof(self):
        if self._proof is not None:
            return self._proof
        out = {}
        proof_path = os.path.join(ROOT, "docs", "heldout-24h.json")
        try:
            with open(proof_path, "r", encoding="utf-8") as f:
                raw = json.load(f)
            if isinstance(raw, dict):
                brier = self._finite_float(raw.get("brier"))
                base = self._finite_float(raw.get("brier_baseline_launchpad_rate"))
                skill = self._finite_float(raw.get("brier_skill_vs_launchpad_rate"))
                n_raw = raw.get("n_test_scored")
                n_ok = isinstance(n_raw, int) and not isinstance(n_raw, bool) and n_raw >= 0
                scaled_skill = None
                if skill is not None:
                    try:
                        cand = round(skill * 100, 1)
                        if math.isfinite(cand):
                            scaled_skill = cand
                    except (TypeError, ValueError, OverflowError):
                        scaled_skill = None
                out = {
                    "heldout_brier": brier,
                    "heldout_baseline_brier": base,
                    "heldout_skill_pct": scaled_skill,
                    "heldout_n": n_raw if n_ok else None,
                }
        except (OSError, ValueError, TypeError, RecursionError):
            out = {}
        self._proof = out
        return out

    def stats(self):
        now_mono = time.monotonic()
        snap = self._stats_snap
        if snap is not None and (now_mono - snap[1]) < 30.0:
            return dict(snap[0])
        with self._stats_lock:
            now_mono = time.monotonic()
            snap = self._stats_snap
            if snap is not None and (now_mono - snap[1]) < 30.0:
                return dict(snap[0])
            try:
                con = sqlite3.connect(f"file:{self.registry}?mode=ro", uri=True)
                try:
                    con.execute("BEGIN")
                    pools = con.execute(
                        "SELECT COUNT(*) FROM pools").fetchone()[0]
                    cohort = con.execute(
                        "SELECT COUNT(*), SUM(unbiased) FROM pool_cohort "
                        "WHERE candle_count > 0").fetchone()
                finally:
                    con.close()
                collected_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
                st = {
                    "registry_pools": pools,
                    "cohort_pools": cohort[0],
                    "cohort_unbiased": cohort[1] or 0,
                    "stats_stale": False,
                    "stats_collected_at": collected_iso,
                }
                st.update(self._load_proof())
                self._stats_snap = (st, time.monotonic(), collected_iso, False)
                return dict(st)
            except Exception:
                if snap is None:
                    raise
                collected_iso = (
                    snap[2] if len(snap) >= 3 and snap[2]
                    else snap[0].get("stats_collected_at")
                )
                stale_st = dict(snap[0])
                stale_st["stats_stale"] = True
                if collected_iso is not None:
                    stale_st["stats_collected_at"] = collected_iso
                self._stats_snap = (stale_st, time.monotonic() - 25.0, collected_iso, True)
                return dict(stale_st)

    def ask_head(self, question):
        """Validate an ask question for HEAD without scanning the cohort."""
        try:
            ask.parse_question(question)
            con = sqlite3.connect(f"file:{self.registry}?mode=ro", uri=True)
            try:
                con.execute("SELECT 1 FROM pool_cohort LIMIT 1").fetchone()
            finally:
                con.close()
            return {"ok": True}, 200
        except ask.UnsupportedQuestion as e:
            return {"ok": False, "error": "unsupported_question",
                    "detail": str(e),
                    "supported_patterns": "docs/ask.md"}, 400
        except sqlite3.Error:
            return {"ok": False, "error": "cohort_unavailable",
                    "detail": "the cohort registry is unavailable or incomplete; "
                              "no answer is computed"}, 503

    def ask(self, question):
        """Answer a cohort question, or return an API-shaped error."""
        try:
            payload = ask.answer_question(self.registry, question)
            payload["provenance"] = self.stats()
            return payload, 200
        except ask.UnsupportedQuestion as e:
            return {"ok": False, "error": "unsupported_question",
                    "detail": str(e),
                    "supported_patterns": "docs/ask.md"}, 400
        except sqlite3.Error:
            return {"ok": False, "error": "cohort_unavailable",
                    "detail": "the cohort registry is unavailable or incomplete; "
                              "no answer is computed"}, 503
        except ask.DataUnavailable:
            return {"ok": False, "error": "cohort_unavailable",
                    "detail": "the cohort registry is unavailable or incomplete; "
                              "no answer is computed"}, 503

    def _provenance(self, launchpad):
        eng = self.engine()
        by_dex = eng.by_dex
        snap = dict(self.stats())
        reg_cohort_unbiased = snap.get("cohort_unbiased")
        snap.update({
            "cohort_unbiased": len(eng.pools),
            "cohort_snapshot_source": "engine",
            "engine_loaded_at": self._engine_loaded_at,
            "registry_cohort_unbiased": reg_cohort_unbiased,
            "model": "lookalike-v1",
            "engine_doc": "docs/lookalike-v1.md",
            "launchpad_cohort": len(by_dex.get(launchpad, [])),
            "launchpad_known": launchpad in by_dex,
        })
        return snap

    def _path(self, launchpad, age_s, candles, birth):
        pop = self.population(launchpad)
        # unrounded: the entry hour must be the floor query_traded uses
        exit_block = pathstats.exit_check(pop, age_s / HOUR, EXIT_HORIZON)
        # the entry set is pools that traded in the hour before this age:
        # a comparison only for a pool that did too
        exit_block["query_traded"] = pathstats.query_traded_in_hour(
            candles, birth, age_s)
        return {
            "life": pathstats.cohort_life(pop),
            "price": pathstats.median_price_path(pop),
            "exit": exit_block,
        }

    # ---- registry ------------------------------------------------------
    def registry_row(self, address):
        con = sqlite3.connect(f"file:{self.registry}?mode=ro", uri=True)
        try:
            row = con.execute(
                "SELECT address, name, created_at, dex, price_usd, mcap_usd,"
                " fdv_usd, vol_h24_usd, first_seen FROM pools"
                " WHERE address = ?", (address,)).fetchone()
        finally:
            con.close()
        if not row:
            return None
        cols = ("address", "name", "created_at", "launchpad", "price_usd",
                "mcap_usd", "fdv_usd", "vol_h24_usd", "first_seen")
        return dict(zip(cols, row))

    def _pool_block(self, address, name, launchpad, birth, age_s, market,
                    market_source, market_as_of, in_cohort, data, as_of):
        """as_of: when the candles were read; scored_at: the instant the
        card describes (birth + the age it was scored at)."""
        if isinstance(name, str):
            name = html.unescape(name)      # names arrive HTML-escaped (once)
        block = {
            "address": address,
            "name": name,
            "symbol": symbol_of(name),
            "launchpad": launchpad,
            "created_at": iso(birth),
            "age_hours": round(age_s / HOUR, 2),
        }
        for k in MARKET_FIELDS:
            block[k] = (market or {}).get(k)
        block.update({
            "market_source": market_source,
            "market_as_of": market_as_of,
            "in_cohort": in_cohort,
            "data": data,
            "as_of": as_of,
            "scored_at": iso(birth + age_s),
        })
        return block

    def _as_served(self, payload, now):
        """A stored card as it is now: a live read older than the TTL is
        a cached copy. Never mutates the stored payload."""
        pool = payload["pool"]
        relabel = {}
        if (pool["data"] == "live"
                and now - (parse_iso(pool["as_of"]) or 0) > self.live.ttl):
            relabel["data"] = "cached"
        if (pool["market_source"] == "live"
                and now - (parse_iso(pool["market_as_of"]) or 0)
                > self.live.ttl):
            relabel["market_source"] = "cached"
        return dict(payload, pool=dict(pool, **relabel)) if relabel else payload

    # ---- card ----------------------------------------------------------
    def card(self, address, age_hours=None, fresh=False, client=None):
        """Build the card payload. Returns (payload, http_status).

        client (the caller's address) is charged once per build, right
        before its first CoinGecko call; cached builds are free and None
        (the featured set) is never charged."""
        address = (address or "").strip()
        if not ADDRESS_RE.match(address):
            return {"ok": False, "error": "bad_address",
                    "detail": "a Solana pool address is 32-44 base58 chars"}, 400
        try:
            return self._card(address, age_hours, fresh,
                              _Meter(self.budget, client, address))
        except SpendRefused as refused:
            return _refusal(refused.args[0])

    def _card(self, address, age_hours, fresh, meter):
        reg = self.registry_row(address)
        live_meta, live_at = None, None
        if reg is None:
            live_meta, live_at = self.live.pool(address, meter)
            if live_meta is None and self.live.pool_missing(address):
                return {"ok": False, "error": "unknown_pool",
                        "detail": "not in the local registry and CoinGecko "
                                  "does not know this pool address"}, 404
            if live_meta is None:
                return {"ok": False, "error": "pool_unavailable",
                        "detail": "not in the local registry and CoinGecko "
                                  "did not answer for it; retry in a "
                                  "minute"}, 503
        ident = reg or live_meta
        launchpad = ident.get("launchpad") or "unknown"
        birth = parse_iso(ident.get("created_at"))
        if birth is None:
            return {"ok": False, "error": "no_birth",
                    "detail": "pool creation time unknown"}, 409
        now = time.time()
        age_s = max(0.0, now - birth)
        if age_hours is not None and math.isfinite(age_hours):
            age_s = min(age_s, max(0.0, age_hours) * HOUR)

        key = (address, int(age_s // 60))
        with self._cache_lock:
            hit = self._cache.get(key)
            if hit and hit[0] > now and not fresh:
                return self._as_served(hit[1], now), 200

        if reg is not None:
            live_meta, live_at = self.live.pool(address, meter)
        cohort_pool = next((p for p in self.engine().pools
                            if p["address"] == address), None)
        raw, candles_at = self.live.candles(address, meter)
        if not raw and cohort_pool is not None:
            raw = None              # no live trades read: the stored pull knows more
        if raw is not None:
            candles = features.parse_candles(raw)
            stale = now - candles_at > self.live.ttl
            data_source = "cached" if stale else "live"
            data_at = candles_at
            # the latest 1,000 buckets only: replaying an earlier age of a
            # pool whose first buckets fell off would read wrong features
            bs = features.bucket_sec(candles)
            if (age_hours is not None and len(raw) >= OHLCV_LIMIT
                    and candles and candles[0][0] > birth + bs):
                return {"ok": False, "error": "history_truncated",
                        "detail": "CoinGecko returns this pool's latest "
                                  "1,000 candles, which start after its "
                                  "birth, so an earlier age cannot be "
                                  "read"}, 409
        elif cohort_pool is not None:
            candles = cohort_pool["candles"]
            data_source = "cohort_snapshot"
            data_at = birth + cohort_pool["obs_age"]
        else:
            return {"ok": False, "error": "candles_unavailable",
                    "detail": "CoinGecko did not return candles for this "
                              "pool; retry in a minute"}, 503
        # Score at the age the candles cover: a copy read earlier knows
        # nothing about the time since, and an in-progress bucket at read
        # time must not pass for a complete one later.
        age_s = min(age_s, max(0.0, data_at - birth))

        res = _public(self.engine().score(launchpad, age_s, candles, birth,
                                          query_address=address))
        path = (None if "reason" in res
                else self._path(launchpad, age_s, candles, birth))

        if live_meta is not None:
            market = live_meta
            market_source = ("cached" if now - live_at > self.live.ttl
                             else "live")
            market_as_of = iso(live_at)
        else:
            market = reg
            market_source = "birth_snapshot"
            market_as_of = reg.get("first_seen")
        name = (reg or {}).get("name") or (live_meta or {}).get("name")
        payload = {
            "ok": True,
            "generated_at": iso(now),
            "pool": self._pool_block(
                address, name, launchpad, birth, age_s, market,
                market_source, market_as_of, cohort_pool is not None,
                data_source, iso(data_at)),
            "score": res,
            "path": path,
            "provenance": self._provenance(launchpad),
        }
        with self._cache_lock:
            if len(self._cache) > 500:
                self._cache.clear()
            self._cache[key] = (now + CARD_TTL, payload)
        return payload, 200

    # ---- featured pools -------------------------------------------------
    def _candidates(self, limit=40):
        """Registry Pump.fun pools aged 3-14h, the `limit` with the most
        volume at first sighting (re-ranked on live volume by the caller)."""
        cutoff_new = iso(time.time() - 14 * HOUR)
        cutoff_old = iso(time.time() - 3 * HOUR)
        con = sqlite3.connect(f"file:{self.registry}?mode=ro", uri=True)
        try:
            rows = con.execute(
                "SELECT address FROM pools WHERE dex = 'pump-fun' "
                "AND created_at BETWEEN ? AND ? "
                "ORDER BY COALESCE(vol_h24_usd, 0) DESC LIMIT ?",
                (cutoff_new, cutoff_old, limit)).fetchall()
        finally:
            con.close()
        return [r[0] for r in rows]

    def build_featured(self, n=6):
        items = []
        candidates = self._candidates()
        # one pools/multi credit primes the market data of every card below
        try:
            fresh = self.live.multi_meta(candidates)
        except Exception as e:  # cards then read pool data one by one
            sys.stderr.write(f"featured: pools/multi failed: {e!r}\n")
            fresh = {}
        # busiest now first (stable: pools without live data keep their order)
        candidates.sort(
            key=lambda a: -((fresh.get(a) or {}).get("vol_h24_usd") or 0))
        for address in candidates:
            try:
                payload, status = self.card(address)
            except Exception as e:  # one bad pool never sinks the set
                sys.stderr.write(f"featured: skipped {address}: {e!r}\n")
                continue
            if status != 200 or not payload.get("ok"):
                continue
            if payload["pool"]["data"] != "live":
                continue
            odds = payload["score"].get("odds") or {}
            dead = odds.get("dead_next24h") or {}
            if dead.get("p") is None:
                continue
            items.append(payload)
            if len(items) >= n:
                break
        if not items:
            items = self._cohort_fallback(n)
        with self._featured_lock:
            self._featured = {"at": time.time(), "items": items}
        return items

    def _cohort_fallback(self, n=6, age_h=6):
        """Offline snapshot: cohort pools scored at age 6h on stored
        candles, with the registry's first-sighting market data."""
        items = []
        age_s = age_h * HOUR
        for p in self.engine().by_dex.get("pump-fun", [])[:400]:
            meta = self.registry_row(p["address"])
            if not meta or not meta.get("name"):
                continue
            if p["obs_age"] < age_s:
                continue
            res = _public(self.engine().score(p["dex"], age_s, p["candles"],
                                              p["birth"],
                                              query_address=p["address"]))
            if "reason" in res:
                continue
            items.append({
                "ok": True,
                "generated_at": iso(time.time()),
                "pool": self._pool_block(
                    p["address"], meta["name"], p["dex"], p["birth"], age_s,
                    meta, "birth_snapshot", meta.get("first_seen"), True,
                    "cohort_snapshot", iso(p["birth"] + p["obs_age"])),
                "score": res,
                "path": self._path(p["dex"], age_s, p["candles"],
                                   p["birth"]),
                "provenance": self._provenance(p["dex"]),
            })
            if len(items) >= n:
                break
        return items

    def featured(self):
        """The featured cards. A card older than the live TTL is served
        as what it now is - a cached copy - never as a live read."""
        with self._featured_lock:
            built, items = self._featured["at"], list(self._featured["items"])
        now = time.time()
        return ([self._as_served(item, now) for item in items],
                now - built > FEATURED_STALE_S)

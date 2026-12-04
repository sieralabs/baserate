#!/usr/bin/env python3
"""Live Base Rate card server (cache-first, JSON over HTTP).

    GET /card?address=<pool address>
    GET /health

Serves the product card for any Solana pool: live attributes from the
CoinGecko Pro pools/multi endpoint (one call, up to 50 addresses batched),
odds from the lookalike engine scored on the pool's candles at its exact
current age. Candle source is cache-first: registry candles for pools in
the labelled cohort, otherwise a live pull; both paths go through a
60-second TTL cache so a burst of requests for the same pool costs at
most one set of calls per minute.

Response contract (public): every odds number carries its N and a Wilson
95% interval; odds with N < 300 are returned with odds_display_hidden
and no number - the caller must hide them.

Runs under systemd (baserate-card.service) on 127.0.0.1:8870; the public
site proxies it. The CoinGecko key is read from a file and never logged.
"""

import argparse
import calendar
import json
import os
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

BASE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(BASE)
sys.path.insert(0, os.path.join(ROOT, "capture"))
sys.path.insert(0, os.path.join(ROOT, "engine"))
sys.path.insert(0, os.path.join(ROOT, "features"))
sys.path.insert(0, os.path.join(ROOT, "ohlcv"))
sys.path.insert(0, BASE)
import cgapi
import features
import lookalike
from pull_ohlcv import KeyRing, fetch_ohlcv
from sweep_e2b import RateLimiter

TTL_SEC = 60.0


class CardServer:
    def __init__(self, registry_db, key, engine):
        self.registry_db = registry_db
        self.key = key
        self.engine = engine
        self.multi_limiter = RateLimiter(200)
        self.ohlcv_ring = KeyRing(200)
        self.cache = {}
        self.lock = threading.Lock()
        self.con_lock = threading.Lock()

    def _registry_connect(self):
        import sqlite3
        return sqlite3.connect(f"file:{self.registry_db}?mode=ro", uri=True)

    def registry_pool(self, address):
        with self.con_lock:
            con = self._registry_connect()
            try:
                return con.execute(
                    "SELECT address, name, dex, base_token, created_at "
                    "FROM pools WHERE address=?", (address,)).fetchone()
            finally:
                con.close()

    def cohort_candles(self, address):
        with self.con_lock:
            con = self._registry_connect()
            try:
                n = con.execute(
                    "SELECT candle_count FROM pool_cohort "
                    "WHERE address=?", (address,)).fetchone()
                if not n or not n[0]:
                    return None
                return con.execute(
                    "SELECT ts, open, high, low, close, volume "
                    "FROM ohlcv_candles WHERE pool_address=? ORDER BY ts",
                    (address,)).fetchall()
            finally:
                con.close()

    def multi(self, address):
        attrs, code = cgapi.pools_multi(
            "solana", [address], self.key, self.multi_limiter)
        return attrs.get(address), code

    def card(self, address):
        now = time.time()
        with self.lock:
            hit = self.cache.get(address)
            if hit and now - hit[0] < TTL_SEC:
                return hit[1], True
        out = self._build_card(address)
        with self.lock:
            self.cache[address] = (now, out)
        # opportunistic cache trim
        with self.lock:
            if len(self.cache) > 4096:
                cutoff = now - TTL_SEC
                self.cache = {k: v for k, v in self.cache.items()
                              if v[0] >= cutoff}
        return out, False

    def _build_card(self, address):
        try:
            a_mult, code = self.multi(address)
        except Exception:
            a_mult, code = None, 0
        reg = self.registry_pool(address)
        if a_mult is None and reg is None:
            return {"error": "pool_not_found", "address": address}
        created_at = (a_mult or {}).get("pool_created_at") or (
            reg[4] if reg else None)
        dex = (reg[2] if reg else None) or self._dex_from_multi(a_mult)
        if not created_at:
            return {"error": "pool_created_at_unknown", "address": address}
        birth = calendar.timegm(
            time.strptime(created_at, "%Y-%m-%dT%H:%M:%SZ"))
        age_s = time.time() - birth

        candles = self.cohort_candles(address)
        candle_source = "registry_cohort"
        if not candles:
            raw, code = fetch_ohlcv(address, self.key, self.ohlcv_ring)
            if raw:
                candles = features.parse_candles(raw)
                candle_source = "live_ohlcv_15m"
        res = self.engine.score(
            dex or "unknown", age_s, candles or [], birth,
            query_address=address, k=lookalike.K_DEFAULT)
        card = {
            "address": address,
            "name": (a_mult or {}).get("name") or (reg[1] if reg else None),
            "launchpad": dex,
            "created_at": created_at,
            "age_hours": round(age_s / 3600.0, 2),
            "price_usd": _f((a_mult or {}).get("base_token_price_usd")),
            "fdv_usd": _f((a_mult or {}).get("fdv_usd")),
            "volume_usd_h24": _f(((a_mult or {}).get("volume_usd") or {})
                                 .get("h24")),
            "reserve_usd": _f((a_mult or {}).get("reserve_in_usd")),
            "launchpad_details": (a_mult or {}).get("launchpad_details"),
            "candle_source": candle_source,
            "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ",
                                          time.gmtime()),
        }
        if "reason" in res:
            card["odds"] = None
            card["odds_reason"] = res["reason"]
        else:
            card["odds"] = {name: {
                "p": o.get("p"),
                "ci95": o.get("ci95"),
                "n": o.get("n"),
                "odds_display_hidden": o.get("odds_display_hidden", True),
                "status": o.get("status", "ok"),
            } for name, o in res["odds"].items()}
            card["n_neighbors"] = res.get("n_neighbors")
        return card

    def _dex_from_multi(self, attrs):
        return None  # dex arrives from the registry; multi rows carry no dex


def _f(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def make_handler(server: CardServer):
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            u = urlparse(self.path)
            if u.path == "/health":
                body = {"status": "ok",
                        "engine_pools": len(server.engine.pools),
                        "cache_entries": len(server.cache)}
                self._json(200, body)
                return
            if u.path == "/card":
                address = (parse_qs(u.query).get("address") or [None])[0]
                if not address or len(address) > 64:
                    self._json(400, {"error": "address query param required"})
                    return
                try:
                    card, cached = server.card(address)
                except Exception as e:
                    self._json(500, {"error": f"card_error: {str(e)[:120]}"})
                    return
                out = dict(card)  # never mutate the shared cached object
                out["cache"] = "hit" if cached else "miss"
                self._json(200, out)
                return
            self._json(404, {"error": "not found"})

        def _json(self, code, obj):
            body = json.dumps(obj, default=str).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, fmt, *args):
            pass

    return Handler


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--registry", default="/root/long-tail/data/registry.db")
    ap.add_argument("--key-file", default="/root/long-tail/coingecko-api-key")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8870)
    args = ap.parse_args()

    with open(args.key_file) as f:
        key = f.read().strip()
    engine = lookalike.LookalikeEngine(args.registry)
    print(f"card server: engine loaded ({len(engine.pools)} labelled pools, "
          f"{len(engine.by_dex)} launchpads)", flush=True)
    server = CardServer(args.registry, key, engine)
    httpd = ThreadingHTTPServer((args.host, args.port), make_handler(server))
    print(f"card server listening on {args.host}:{args.port}", flush=True)
    httpd.serve_forever()


if __name__ == "__main__":
    main()

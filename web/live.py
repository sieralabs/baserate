#!/usr/bin/env python3
"""CoinGecko onchain reads for live pools, cached on disk with a short TTL.

One pool = one OHLCV call and one pool-info call per TTL. Responses are
cached per address, so a busy card costs at most one call of each kind
per TTL, and a failed refresh serves the last good copy instead of an
error. Every read returns its fetch time with the data, so the caller
can say how old a fallback copy is. A pool CoinGecko does not know (404,
or a document without a creation time) is remembered for MISSING_TTL, a
failed read is not retried for RETRY_S, and concurrent reads of one pool
share a single call. The featured set primes the pool-info cache from
one pools/multi call.

Candles come from the same endpoint and parameters as the forward
logger (15-minute buckets, empty intervals included), so a card scores
a pool exactly the way the pre-registered forward test does.

Spend is bounded no matter what clients send: outbound calls come from a
token bucket (bursts of BURST, 120 a minute on average); a call that
would wait longer than MAX_WAIT_S is skipped instead of queued, and at
most per_day calls are made per UTC day. A skipped call behaves like a
failed one: the caller falls back.

The API key is read from a file, never logged, echoed or written
anywhere, and never sent to a redirect target (redirects are refused).
Without a readable key file there are no live reads: every call returns
nothing and the card falls back to what the registry holds.
"""

import http.client
import json
import os
import re
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

BASE = "https://pro-api.coingecko.com/api/v3/onchain/networks/solana"
OHLCV = "/pools/%s/ohlcv/minute?" + urllib.parse.urlencode(
    {"aggregate": 15, "limit": 1000, "currency": "usd",
     "include_empty_intervals": "true"})
ADDRESS_RE = re.compile(r"^[1-9A-HJ-NP-Za-km-z]{32,44}$")
NET_ERRORS = (urllib.error.URLError, http.client.HTTPException, OSError,
              ValueError)
MAX_WAIT_S = 2.0
BURST = 10
MISSING_TTL = 600
RETRY_S = 60
STRIPES = 64


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """A redirect would carry the API key to another URL: refuse it."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_OPENER = urllib.request.build_opener(_NoRedirect)


class RateLimiter:
    """Outbound budget: a token bucket (burst `burst`, refilled at
    per_minute) and at most per_day calls per UTC day. acquire() never
    sleeps while holding the lock and refuses a call that would wait more
    than max_wait seconds, so a flood of requests fails fast instead of
    queueing minutes of paid calls."""

    def __init__(self, per_minute=120, per_day=5000, burst=BURST):
        self.rate = per_minute / 60.0
        self.burst = float(burst)
        self.per_day = per_day
        self._lock = threading.Lock()
        self._tokens = float(burst)
        self._at = time.monotonic()
        self._day = None
        self._day_calls = 0
        self._warned = None

    def acquire(self, max_wait=MAX_WAIT_S):
        with self._lock:
            day = time.strftime("%Y-%m-%d", time.gmtime())
            if day != self._day:
                self._day, self._day_calls = day, 0
            if self._day_calls >= self.per_day:
                if self._warned != day:
                    self._warned = day
                    sys.stderr.write(f"live: daily budget of {self.per_day} "
                                     "CoinGecko calls used, serving "
                                     "fallbacks until 00:00 UTC\n")
                return False
            now = time.monotonic()
            self._tokens = min(self.burst,
                               self._tokens + (now - self._at) * self.rate)
            self._at = now
            wait = 0.0 if self._tokens >= 1 else (1 - self._tokens) / self.rate
            if wait > max_wait:
                return False
            self._tokens -= 1          # may go negative: later callers wait
            self._day_calls += 1
        if wait > 0:
            time.sleep(wait)
        return True


def _num(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _rows(doc):
    """OHLCV rows from a CoinGecko document with malformed rows dropped;
    None when the document carries no usable list (no list at all, or a
    non-empty list in which no row is well formed)."""
    try:
        raw = doc["data"]["attributes"]["ohlcv_list"]
    except (TypeError, KeyError):
        return None
    if not isinstance(raw, list):
        return None
    rows = [r for r in raw if isinstance(r, (list, tuple)) and len(r) >= 6]
    if raw and not rows:
        return None
    return rows


class LivePools:
    def __init__(self, key_file, cache_dir, ttl=120, per_minute=120,
                 per_day=5000):
        self.key_file = key_file
        self.cache_dir = os.path.join(cache_dir, "live")
        os.makedirs(self.cache_dir, exist_ok=True)
        self.ttl = ttl
        self.limiter = RateLimiter(per_minute, per_day)
        self._key = None
        self._lock = threading.Lock()
        self._store_lock = threading.Lock()
        self._stripes = [threading.Lock() for _ in range(STRIPES)]

    def _api_key(self):
        """The CoinGecko key, or None while the key file is unreadable."""
        with self._lock:
            if self._key is None:
                try:
                    with open(self.key_file) as f:
                        self._key = f.read().strip() or None
                except OSError:
                    return None
            return self._key

    def _headers(self, key):
        return {"x-cg-pro-api-key": key, "accept": "application/json",
                "user-agent": "baserate/1.0"}

    def _fetch(self, url, key):
        req = urllib.request.Request(url, headers=self._headers(key))
        try:
            with _OPENER.open(req, timeout=20) as r:
                return json.loads(r.read().decode()), r.status
        except urllib.error.HTTPError as e:
            return None, e.code
        except NET_ERRORS:
            return None, 0

    def _get(self, path):
        """(document, HTTP status); status 0 when no answer was had
        (no key, budget spent, network error)."""
        key = self._api_key()
        if not key or not self.limiter.acquire():
            return None, 0
        return self._fetch(BASE + path, key)

    def _flight(self, address, kind):
        """One lock per (pool, kind) stripe: concurrent reads of one pool
        wait for the first and then find it cached."""
        return self._stripes[hash((address, kind)) % STRIPES]

    # ---- on-disk cache: one JSON file per address -----------------------
    def _cache_path(self, address):
        return os.path.join(self.cache_dir, address + ".json")

    def _load(self, address):
        try:
            with open(self._cache_path(address)) as f:
                entry = json.load(f)
        except (OSError, ValueError):
            return {}
        return entry if isinstance(entry, dict) else {}

    def _update(self, address, **fields):
        """Merge fields into the address's cache file. A failed write only
        costs a later cache miss, never a card."""
        with self._store_lock:
            entry = self._load(address)
            entry.update(fields)
            tmp = self._cache_path(address) + ".tmp"
            try:
                with open(tmp, "w") as f:
                    json.dump(entry, f)
                os.replace(tmp, self._cache_path(address))
            except OSError:
                pass

    def prune(self, max_age_s=86400):
        """Delete cache files untouched for max_age_s. Returns the count."""
        cutoff = time.time() - max_age_s
        gone = 0
        try:
            names = os.listdir(self.cache_dir)
        except OSError:
            return 0
        for name in names:
            path = os.path.join(self.cache_dir, name)
            try:
                if os.path.getmtime(path) < cutoff:
                    os.remove(path)
                    gone += 1
            except OSError:
                continue
        return gone

    # ---- what a read would cost -----------------------------------------
    def _pool_settled(self, entry, now):
        """No pool-info call would be made now."""
        return bool(
            (entry.get("pool") and now - entry.get("pool_at", 0) < self.ttl)
            or (not entry.get("pool")
                and now - entry.get("missing_at", 0) < MISSING_TTL)
            or now - entry.get("pool_failed_at", 0) < RETRY_S)

    def _candles_settled(self, entry, now):
        """No OHLCV call would be made now."""
        return bool(
            (entry.get("candles") is not None
             and now - entry.get("candles_at", 0) < self.ttl)
            or now - entry.get("candles_failed_at", 0) < RETRY_S)

    def is_cached(self, address, in_registry=True):
        """True when building this pool's card now would cost no call.
        A registry pool always reads candles; a pool outside it stops at
        "unknown" when CoinGecko said so."""
        entry = self._load(address)
        now = time.time()
        missing = (not entry.get("pool")
                   and now - entry.get("missing_at", 0) < MISSING_TTL)
        if not self._pool_settled(entry, now):
            return False
        return (missing and not in_registry) or self._candles_settled(entry, now)

    # ---- reads ----------------------------------------------------------
    @staticmethod
    def _parse_pool(doc):
        """Pool metadata from a JSON:API pool document, or None."""
        data = doc.get("data") if isinstance(doc, dict) else None
        if not isinstance(data, dict):
            return None
        a = data.get("attributes")
        if not isinstance(a, dict) or not a.get("pool_created_at"):
            return None
        try:
            dex = data["relationships"]["dex"]["data"]["id"]
        except (KeyError, TypeError):
            dex = None          # pools/multi rows carry no relationships
        vol = a.get("volume_usd")
        name = a.get("name") or a.get("pool_name")
        return {
            "address": a.get("address"),
            "name": name if isinstance(name, str) else None,
            "launchpad": dex if isinstance(dex, str) else None,
            "created_at": a.get("pool_created_at"),
            "price_usd": _num(a.get("base_token_price_usd")),
            "fdv_usd": _num(a.get("fdv_usd")),
            "mcap_usd": _num(a.get("market_cap_usd")),
            "vol_h24_usd": _num(vol.get("h24") if isinstance(vol, dict)
                                else None),
        }

    @staticmethod
    def _last_pool(entry):
        if entry.get("pool") and entry.get("pool_at"):
            return entry["pool"], entry["pool_at"]
        return None, None

    def pool(self, address):
        """(metadata, fetched_at) from CoinGecko, cached for the TTL.

        A failed refresh returns the last good copy with its original
        fetch time; (None, None) when there is none, either because
        CoinGecko does not know the pool (see pool_missing) or because it
        could not be asked."""
        with self._flight(address, "pool"):
            entry = self._load(address)
            now = time.time()
            if self._pool_settled(entry, now):
                if entry.get("pool") and now - entry.get("pool_at", 0) < self.ttl:
                    return entry["pool"], entry["pool_at"]
                return self._last_pool(entry)
            doc, status = self._get(f"/pools/{address}")
            pool = self._parse_pool(doc)
            now = time.time()
            if pool:
                self._update(address, pool=pool, pool_at=now)
                return pool, now
            if status == 404 or (status == 200 and not entry.get("pool")):
                # unknown, or a document without a creation time: either
                # way not a pool we can score, and asking again won't help
                self._update(address, missing_at=now)
            else:
                self._update(address, pool_failed_at=now)
            return self._last_pool(entry)

    def pool_missing(self, address):
        """True when CoinGecko recently said it has no usable pool here."""
        entry = self._load(address)
        return (not entry.get("pool")
                and time.time() - entry.get("missing_at", 0) < MISSING_TTL)

    def candles(self, address):
        """(raw OHLCV rows [[ts,o,h,l,c,v],...], fetched_at), cached for
        the TTL. A failed refresh returns the last good copy with its
        original fetch time; (None, None) when there is none."""
        with self._flight(address, "candles"):
            entry = self._load(address)
            last = ((entry["candles"], entry["candles_at"])
                    if entry.get("candles") is not None
                    and entry.get("candles_at") else (None, None))
            now = time.time()
            if self._candles_settled(entry, now):
                return last
            doc, _status = self._get(OHLCV % address)
            rows = _rows(doc)
            now = time.time()
            if rows is not None:
                self._update(address, candles=rows, candles_at=now)
                return rows, now
            self._update(address, candles_failed_at=now)
            return last

    def multi_meta(self, addresses):
        """Up to 50 pools in one credit via capture.cgapi.pools_multi.

        Every pool parsed here primes the pool() cache, so the cards built
        right after it (the featured set) cost no extra call."""
        key = self._api_key()
        if not addresses or not key:
            return {}
        try:
            from capture.cgapi import pools_multi
        except ImportError:
            return {}

        def transport(url, key, limiter):
            """cgapi.pools_multi's transport contract: (url, key, limiter)."""
            if not limiter.acquire():
                return None, 0
            return self._fetch(url, key)

        attrs, code = pools_multi("solana", addresses, key, self.limiter,
                                  http_get_json=transport)
        if code != 200:
            return {}
        out = {}
        now = time.time()
        for address, attributes in attrs.items():
            pool = self._parse_pool({"data": {"attributes": attributes}})
            if not pool:
                continue
            if not pool["launchpad"]:
                known = self._load(address).get("pool") or {}
                pool["launchpad"] = known.get("launchpad")
            self._update(address, pool=pool, pool_at=now)
            out[address] = pool
        return out

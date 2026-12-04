#!/usr/bin/env python3
"""CoinGecko onchain reads for live pools, cached on disk with a short TTL.

One pool = one OHLCV call and one pool-info call per TTL. Responses are
cached per address, so a busy card costs at most one call of each kind
per TTL, and a failed refresh serves the last good copy instead of an
error. Every read returns its fetch time with the data, so the caller
can say how old a fallback copy is. A pool CoinGecko answers 404 for is
remembered as unknown for MISSING_TTL. The featured set primes the
pool-info cache from one pools/multi call.

Candles come from the same endpoint and parameters as the forward
logger (15-minute buckets, empty intervals included), so a card scores
a pool exactly the way the pre-registered forward test does.

Spend is bounded no matter what clients send: outbound calls are spaced
to per_minute, a call that would wait longer than MAX_WAIT_S is skipped
instead of queued, and at most per_day calls are made per UTC day. A
skipped call behaves like a failed one: the caller falls back.

The API key is read from a file, never logged, echoed or written
anywhere. Without a readable key file there are no live reads: every
call returns nothing and the card falls back to what the registry holds.
"""

import html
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
MISSING_TTL = 600


class RateLimiter:
    """Outbound budget: calls spaced to per_minute, at most per_day per
    UTC day. acquire() never sleeps while holding the lock and refuses a
    call that would wait more than max_wait seconds, so a flood of
    requests fails fast instead of queueing minutes of paid calls."""

    def __init__(self, per_minute=120, per_day=5000):
        self.interval = 60.0 / per_minute
        self.per_day = per_day
        self._lock = threading.Lock()
        self._next = 0.0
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
            slot = max(now, self._next)
            if slot - now > max_wait:
                return False
            self._next = slot + self.interval
            self._day_calls += 1
        if slot > now:
            time.sleep(slot - now)
        return True


def _num(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _rows(doc):
    """OHLCV rows from a CoinGecko document, malformed rows dropped;
    None when the document carries no list at all."""
    try:
        rows = doc["data"]["attributes"]["ohlcv_list"]
    except (TypeError, KeyError):
        return None
    if not isinstance(rows, list):
        return None
    return [r for r in rows if isinstance(r, (list, tuple)) and len(r) >= 6]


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

    def _get(self, path):
        """(document, HTTP status); status 0 when no answer was had
        (no key, budget spent, network error)."""
        key = self._api_key()
        if not key or not self.limiter.acquire():
            return None, 0
        req = urllib.request.Request(BASE + path, headers=self._headers(key))
        try:
            with urllib.request.urlopen(req, timeout=20) as r:
                return json.loads(r.read().decode()), r.status
        except urllib.error.HTTPError as e:
            return None, e.code
        except NET_ERRORS:
            return None, 0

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
            "name": html.unescape(name) if isinstance(name, str) else None,
            "launchpad": dex if isinstance(dex, str) else None,
            "created_at": a.get("pool_created_at"),
            "price_usd": _num(a.get("base_token_price_usd")),
            "fdv_usd": _num(a.get("fdv_usd")),
            "mcap_usd": _num(a.get("market_cap_usd")),
            "vol_h24_usd": _num(vol.get("h24") if isinstance(vol, dict)
                                else None),
        }

    def pool(self, address):
        """(metadata, fetched_at) from CoinGecko, cached for the TTL.

        A failed refresh returns the last good copy with its original
        fetch time; (None, None) when there is none, either because
        CoinGecko does not know the pool (see pool_missing) or because it
        could not be asked."""
        entry = self._load(address)
        now = time.time()
        if entry.get("pool") and now - entry.get("pool_at", 0) < self.ttl:
            return entry["pool"], entry["pool_at"]
        if (not entry.get("pool")
                and now - entry.get("missing_at", 0) < MISSING_TTL):
            return None, None
        doc, status = self._get(f"/pools/{address}")
        pool = self._parse_pool(doc)
        if pool:
            now = time.time()
            self._update(address, pool=pool, pool_at=now)
            return pool, now
        if status == 404 and not entry.get("pool"):
            self._update(address, missing_at=time.time())
        if entry.get("pool") and entry.get("pool_at"):
            return entry["pool"], entry["pool_at"]
        return None, None

    def pool_missing(self, address):
        """True when CoinGecko answered 404 for this pool recently."""
        entry = self._load(address)
        return (not entry.get("pool")
                and time.time() - entry.get("missing_at", 0) < MISSING_TTL)

    def candles(self, address):
        """(raw OHLCV rows [[ts,o,h,l,c,v],...], fetched_at), cached for
        the TTL. A failed refresh returns the last good copy with its
        original fetch time; (None, None) when there is none."""
        entry = self._load(address)
        if (entry.get("candles") is not None
                and time.time() - entry.get("candles_at", 0) < self.ttl):
            return entry["candles"], entry["candles_at"]
        doc, _status = self._get(OHLCV % address)
        rows = _rows(doc)
        if rows is not None:
            now = time.time()
            self._update(address, candles=rows, candles_at=now)
            return rows, now
        if entry.get("candles") is not None and entry.get("candles_at"):
            return entry["candles"], entry["candles_at"]
        return None, None

    def _http_get_json(self, url, key, limiter):
        """cgapi.pools_multi's transport contract: (url, key, limiter)."""
        if not limiter.acquire():
            return None, 0
        req = urllib.request.Request(url, headers=self._headers(key))
        try:
            with urllib.request.urlopen(req, timeout=20) as r:
                return json.loads(r.read().decode()), r.status
        except urllib.error.HTTPError as e:
            return None, e.code
        except NET_ERRORS:
            return None, 0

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
        attrs, code = pools_multi("solana", addresses, key, self.limiter,
                                  http_get_json=self._http_get_json)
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

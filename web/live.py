#!/usr/bin/env python3
"""CoinGecko onchain reads for live pools, cached on disk with a short TTL.

One pool = one OHLCV call and one pool-info call per TTL. Responses are
cached per address, so a busy card costs at most one call of each kind
per TTL, and a failed refresh serves the last good copy instead of an
error. Every read returns its fetch time with the data, so the caller
can say how old a fallback copy is. The featured set primes the
pool-info cache from one pools/multi call per 50 pools.

The API key is read from a file, never logged, echoed or written
anywhere. Without a readable key file there are no live reads: every
call returns nothing and the card falls back to what the registry holds.
"""

import http.client
import json
import os
import re
import threading
import time
import urllib.error
import urllib.request

BASE = "https://pro-api.coingecko.com/api/v3/onchain/networks/solana"
ADDRESS_RE = re.compile(r"^[1-9A-HJ-NP-Za-km-z]{32,44}$")
NET_ERRORS = (urllib.error.URLError, http.client.HTTPException, OSError,
              ValueError)


class RateLimiter:
    """At most `per_minute` outbound calls, spaced evenly."""

    def __init__(self, per_minute=120):
        self.interval = 60.0 / per_minute
        self._lock = threading.Lock()
        self._last = 0.0

    def wait(self):
        with self._lock:
            now = time.time()
            delay = self._last + self.interval - now
            if delay > 0:
                time.sleep(delay)
            self._last = time.time()


def _num(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


class LivePools:
    def __init__(self, key_file, cache_dir, ttl=120, per_minute=120):
        self.key_file = key_file
        self.cache_dir = os.path.join(cache_dir, "live")
        os.makedirs(self.cache_dir, exist_ok=True)
        self.ttl = ttl
        self.limiter = RateLimiter(per_minute)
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
        key = self._api_key()
        if not key:
            return None
        self.limiter.wait()
        req = urllib.request.Request(BASE + path, headers=self._headers(key))
        try:
            with urllib.request.urlopen(req, timeout=20) as r:
                return json.loads(r.read().decode())
        except NET_ERRORS:
            return None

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

    @staticmethod
    def _parse_pool(doc):
        """Pool metadata from a JSON:API pool document, or None."""
        data = doc.get("data") if isinstance(doc, dict) else None
        if not isinstance(data, dict):
            return None
        a = data.get("attributes") or {}
        if not a.get("pool_created_at"):
            return None
        try:
            dex = data["relationships"]["dex"]["data"]["id"]
        except (KeyError, TypeError):
            dex = None          # pools/multi rows carry no relationships
        vol = a.get("volume_usd")
        return {
            "address": a.get("address"),
            "name": a.get("name") or a.get("pool_name"),
            "launchpad": dex,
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
        fetch time; (None, None) when CoinGecko never answered for it."""
        entry = self._load(address)
        if (entry.get("pool")
                and time.time() - entry.get("pool_at", 0) < self.ttl):
            return entry["pool"], entry["pool_at"]
        pool = self._parse_pool(self._get(f"/pools/{address}"))
        if pool:
            now = time.time()
            self._update(address, pool=pool, pool_at=now)
            return pool, now
        if entry.get("pool") and entry.get("pool_at"):
            return entry["pool"], entry["pool_at"]
        return None, None

    def candles(self, address):
        """(raw OHLCV rows [[ts,o,h,l,c,v],...], fetched_at), cached for
        the TTL. A failed refresh returns the last good copy with its
        original fetch time; (None, None) when there is none."""
        entry = self._load(address)
        if (entry.get("candles") is not None
                and time.time() - entry.get("candles_at", 0) < self.ttl):
            return entry["candles"], entry["candles_at"]
        doc = self._get(f"/pools/{address}/ohlcv/hour?aggregate=1&limit=1000")
        try:
            rows = doc["data"]["attributes"]["ohlcv_list"]
        except (TypeError, KeyError):
            rows = None
        if isinstance(rows, list):
            now = time.time()
            self._update(address, candles=rows, candles_at=now)
            return rows, now
        if entry.get("candles") is not None and entry.get("candles_at"):
            return entry["candles"], entry["candles_at"]
        return None, None

    def _http_get_json(self, url, key, limiter):
        """cgapi.pools_multi's transport contract: (url, key, limiter)."""
        limiter.wait()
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

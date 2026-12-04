#!/usr/bin/env python3
"""Birth registry sweep for Solana pools (runs inside an E2B sandbox).

Sweeps the CoinGecko Pro megafilter for every Solana pool created in the last
7 days, in 5-minute creation windows (with a small overlap on each side to
absorb pagination drift), oldest windows first. Writes one NDJSON batch file
per completed window, atomically (tmp + rename), plus a progress.json the
driver polls. Uses only the Python standard library.

The CoinGecko API key arrives via the CG_API_KEY environment variable and is
never printed, logged, or written to batch files.
"""

import argparse
import calendar
import json
import os
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor

API_BASE = "https://pro-api.coingecko.com/api/v3"
MEGAFILTER = API_BASE + "/onchain/pools/megafilter"

# Registry definition: every pool the megafilter lists while younger than
# MAX_AGE_HOURS. CoinGecko drops pools that stopped trading soon after day 7.
MAX_AGE_HOURS = 168.0


class RateLimiter:
    """Global token bucket: at most `per_minute` calls per 60s window."""

    def __init__(self, per_minute: int):
        self.interval = 60.0 / per_minute
        self.lock = threading.Lock()
        self.next_ok = 0.0

    def wait(self):
        with self.lock:
            now = time.monotonic()
            if now < self.next_ok:
                delay = self.next_ok - now
                self.next_ok += self.interval
            else:
                delay = 0.0
                self.next_ok = now + self.interval
        if delay > 0:
            time.sleep(delay)


def http_get_json(url: str, key: str, limiter: RateLimiter, retries: int = 5):
    for attempt in range(retries):
        limiter.wait()
        req = urllib.request.Request(url, headers={"X-Cg-Pro-Api-Key": key,
                                                   "User-Agent": "baserate-capture/1.0"})
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                return json.loads(resp.read().decode("utf-8")), 200
        except urllib.error.HTTPError as e:
            body = b""
            try:
                body = e.read()
            except Exception:
                pass
            if e.code in (429, 500, 502, 503, 504) and attempt < retries - 1:
                time.sleep(min(2 ** attempt * 5, 60))
                continue
            return {"_http_error": e.code, "_body": body[:300].decode("utf-8", "replace")}, e.code
        except Exception as e:
            if attempt < retries - 1:
                time.sleep(min(2 ** attempt * 5, 60))
                continue
            return {"_exception": str(e)[:200]}, 0
    return {"_exception": "retries exhausted"}, 0


def megafilter_url(params: dict) -> str:
    return MEGAFILTER + "?" + urllib.parse.urlencode(params)


def extract_record(p: dict, seen_at: str) -> dict | None:
    """Compress a JSON:API megafilter pool row into a registry record."""
    a = p.get("attributes") or {}
    addr = a.get("address")
    created = a.get("pool_created_at")
    if not addr or not created:
        return None
    rel = p.get("relationships") or {}

    def rel_id(name):
        try:
            return rel[name]["data"]["id"]
        except Exception:
            return None

    def fnum(v):
        try:
            return float(v)
        except (TypeError, ValueError):
            return None

    def inum(v):
        try:
            return int(v)
        except (TypeError, ValueError):
            return None

    vol = a.get("volume_usd") or {}
    tx = a.get("transactions") or {}
    h24 = tx.get("h24") or {}
    return {
        "address": addr,
        "name": a.get("name"),
        "created_at": created,
        "dex": rel_id("dex"),
        "base_token": rel_id("base_token"),
        "quote_token": rel_id("quote_token"),
        "fdv_usd": fnum(a.get("fdv_usd")),
        "mcap_usd": fnum(a.get("market_cap_usd")),
        "price_usd": fnum(a.get("base_token_price_usd")),
        "reserve_usd": fnum(a.get("reserve_in_usd")),
        "vol_h24_usd": fnum(vol.get("h24")),
        "tx_h24": (inum(h24.get("buys")) or 0) + (inum(h24.get("sells")) or 0),
        "buys_h24": inum(h24.get("buys")),
        "sells_h24": inum(h24.get("sells")),
        # The whole attributes row (all fields: price changes, volume and
        # transactions at every horizon, buyers/sellers/unique traders),
        # stored verbatim so no field is thrown away at capture time.
        "raw_megafilter": json.dumps(a, separators=(",", ":")),
        "seen_at": seen_at,
    }


def sweep_window(ws: int, we: int, overlap_s: int, key: str, limiter: RateLimiter,
                 max_pages: int = 200) -> tuple[list, int, int]:
    """Sweep one creation-time window [ws, we) with overlap on both sides.

    Age bounds are computed from the current time at first call; the effective
    window drifts slightly while paging, so records are verified against
    [ws - overlap, we + overlap) client-side and deduped globally downstream.
    Returns (records, pages, http_errors).
    """
    now = time.time()
    age_max = (now - (ws - overlap_s)) / 3600.0
    age_min = (now - (we + overlap_s)) / 3600.0
    if age_min < 0:
        age_min = 0.0
    if age_max <= 0:
        return [], 0, 0

    records = []
    seen_in_window = set()
    errors = 0
    seen_at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now))
    for page in range(1, max_pages + 1):
        params = {
            "networks": "solana",
            "sort": "pool_created_at_desc",
            "pool_created_hour_min": round(age_min, 6),
            "pool_created_hour_max": round(age_max, 6),
            "page": page,
        }
        d, code = http_get_json(megafilter_url(params), key, limiter)
        if code != 200 or "data" not in d:
            errors += 1
            break
        rows = d["data"]
        fresh = 0
        for p in rows:
            rec = extract_record(p, seen_at)
            if not rec:
                continue
            ct = rec["created_at"]
            try:
                ct_ts = calendar.timegm(time.strptime(ct, "%Y-%m-%dT%H:%M:%SZ"))
            except ValueError:
                continue
            if ws - overlap_s <= ct_ts < we + overlap_s:
                if rec["address"] not in seen_in_window:
                    seen_in_window.add(rec["address"])
                    records.append(rec)
                    fresh += 1
        if not rows:
            break
        if fresh == 0 and page > 1:
            # Page returned only pools we already have: pagination looped.
            break
        if len(rows) < 20:
            break
    return records, page, errors


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--start-ts", type=int, required=True, help="unix seconds, first window start")
    ap.add_argument("--end-ts", type=int, required=True, help="unix seconds, sweep up to here")
    ap.add_argument("--window-sec", type=int, default=300)
    ap.add_argument("--overlap-sec", type=int, default=60)
    ap.add_argument("--out-dir", default="/data/batches")
    ap.add_argument("--rate-per-min", type=int, default=450)
    args = ap.parse_args()

    key = os.environ.get("CG_API_KEY", "").strip()
    if not key:
        print("CG_API_KEY not set", file=sys.stderr)
        sys.exit(2)
    os.makedirs(args.out_dir, exist_ok=True)

    # Windows are 5-minute grid cells, oldest first (oldest pools are closest
    # to the 7-day drop-off, so they are the most urgent).
    windows = []
    ws = args.start_ts
    while ws < args.end_ts:
        we = min(ws + args.window_sec, args.end_ts)
        windows.append((ws, we))
        ws = we

    limiter = RateLimiter(args.rate_per_min)
    progress_path = os.path.join(os.path.dirname(args.out_dir.rstrip("/")), "progress.json")

    def write_progress(status, extra=None):
        p = {
            "status": status,
            "windows_total": len(windows),
            "windows_done": progress["windows_done"],
            "windows_failed": progress["windows_failed"],
            "records": progress["records"],
            "calls": progress["calls"],
            "http_errors": progress["http_errors"],
            "updated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        }
        if extra:
            p.update(extra)
        tmp = progress_path + ".tmp"
        with open(tmp, "w") as f:
            json.dump(p, f)
        os.rename(tmp, progress_path)

    progress = {"windows_done": 0, "windows_failed": 0, "records": 0,
                "calls": 0, "http_errors": 0}
    write_progress("starting")

    t0 = time.time()
    for ws, we in windows:
        recs, pages, errs = sweep_window(ws, we, args.overlap_sec, key, limiter)
        progress["calls"] += pages
        progress["http_errors"] += errs
        if errs:
            progress["windows_failed"] += 1
        else:
            batch = os.path.join(args.out_dir, "w%d.ndjson" % ws)
            tmp = batch + ".tmp"
            with open(tmp, "w") as f:
                for r in recs:
                    f.write(json.dumps(r, separators=(",", ":")) + "\n")
            os.rename(tmp, batch)
            progress["windows_done"] += 1
            progress["records"] += len(recs)
        write_progress("running", {"window": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ws)),
                                   "elapsed_s": int(time.time() - t0)})

    write_progress("done", {"elapsed_s": int(time.time() - t0)})
    print("SWEEP-DONE windows=%d failed=%d records=%d calls=%d errors=%d"
          % (progress["windows_done"], progress["windows_failed"],
             progress["records"], progress["calls"], progress["http_errors"]))


if __name__ == "__main__":
    main()

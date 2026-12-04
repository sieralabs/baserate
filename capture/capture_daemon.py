#!/usr/bin/env python3
"""Persistent birth-registry capture daemon (runs on the droplet via systemd).

Every 5 minutes, aligned to the wall clock, it sweeps the CoinGecko Pro
megafilter for the 5-minute creation window that just closed, so every Solana
pool is recorded at birth, before CoinGecko drops pools that stopped trading
soon after day 7. It also re-checks the previous window's first pages to pick
up stragglers, and on startup it catches up any windows missed while it was
down (within the last 24 hours).

CoinGecko key is read from the key file (default /root/long-tail/coingecko-api-key),
never printed. Call budget is logged to the registry's api_calls table.
"""

import argparse
import json
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import registry
import cgapi
from sweep_e2b import RateLimiter, extract_record, http_get_json, megafilter_url
import calendar

WINDOW_SEC = 300
OVERLAP_SEC = 60
MAX_AGE_HOURS = 168.0


def enrich_new(con, new_addresses, key, limiter, network="solana"):
    """Birth enrichment: one pools/multi call per 50 new pools. The megafilter
    row does not carry launchpad_details / fees / lock / net buy volume; the
    multi response does, so every birth snapshot keeps them."""
    applied = 0
    for i in range(0, len(new_addresses), cgapi.MULTI_BATCH):
        batch = new_addresses[i:i + cgapi.MULTI_BATCH]
        attrs, code = cgapi.pools_multi(network, batch, key, limiter,
                                       http_get_json=http_get_json)
        registry.log_calls(con, "daemon-multi", 1)
        if code == 200:
            applied += registry.enrich_launchpad(con, attrs)
        else:
            log_line(f"multi enrich failed code={code} for {len(batch)} pools")
    return applied


def log_line(msg):
    print(time.strftime("%Y-%m-%dT%H:%M:%SZ") + " " + msg, flush=True)


MAX_PAGES = 200  # 200 pages x 20 pools: a 5-minute window with more than
                 # 4,000 births is flagged truncated instead of dropped


def sweep_window(ws: int, we: int, key: str, limiter: RateLimiter,
                 max_pages: int = MAX_PAGES) -> tuple[list, int, int, bool]:
    """Same window sweep as the one-off sweep, but rate-limited softly.
    Returns (records, pages, http_errors, truncated)."""
    now = time.time()
    age_max = (now - (ws - OVERLAP_SEC)) / 3600.0
    age_min = (now - (we + OVERLAP_SEC)) / 3600.0
    if age_min < 0:
        age_min = 0.0
    if age_max <= 0:
        return [], 0, 0, False
    if age_max > MAX_AGE_HOURS + 2:
        return [], 0, 0, False

    records = []
    seen_in_window = set()
    errors = 0
    truncated = False
    seen_at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now))
    pages = 0
    for page in range(1, max_pages + 1):
        params = {
            "networks": "solana",
            "sort": "pool_created_at_desc",
            "pool_created_hour_min": round(age_min, 6),
            "pool_created_hour_max": round(age_max, 6),
            "page": page,
        }
        d, code = http_get_json(megafilter_url(params), key, limiter)
        pages = page
        if code != 200 or "data" not in d:
            errors += 1
            break
        rows = d["data"]
        fresh = 0
        for p in rows:
            rec = extract_record(p, seen_at)
            if not rec:
                continue
            try:
                ct_ts = calendar.timegm(time.strptime(rec["created_at"],
                                                       "%Y-%m-%dT%H:%M:%SZ"))
            except ValueError:
                continue
            if ws - OVERLAP_SEC <= ct_ts < we + OVERLAP_SEC:
                if rec["address"] not in seen_in_window:
                    seen_in_window.add(rec["address"])
                    records.append(rec)
                    fresh += 1
        if not rows:
            break
        if fresh == 0 and page > 1:
            break
        if len(rows) < 20:
            break
        if page == max_pages and len(rows) == 20:
            # the window had more births than the page cap covers: the
            # oldest ones are missing - flag it, never drop silently
            truncated = True
    return records, pages, errors, truncated


def do_window(con, ws, we, key, limiter, source="daemon") -> dict:
    recs, pages, errors, truncated = sweep_window(ws, we, key, limiter)
    new_addrs = registry.import_records(con, recs)
    status = "ok"
    if errors:
        status = f"error:{errors}"
    if truncated:
        status = "truncated"
    registry.log_window(con, ws, len(recs), len(new_addrs), source, pages,
                        status)
    registry.log_calls(con, source, pages)
    enriched = 0
    if new_addrs:
        enriched = enrich_new(con, new_addrs, key, limiter)
    return {"window": ws, "records": len(recs), "new": len(new_addrs),
            "pages": pages, "errors": errors, "enriched": enriched,
            "truncated": truncated}


# Births from this instant get pools/multi enrichment; earlier pools
# (365k+) were captured without it and are not retried.
ENRICH_SINCE = "2026-12-04T11:13:00Z"
ENRICH_RETRY_PER_WINDOW = 100


def enrich_retry(con, key, limiter):
    """Re-enrich pools whose birth pools/multi call failed (transient
    429/500): bounded to pools born after enrichment went live."""
    addrs = [r[0] for r in con.execute(
        "SELECT address FROM pools WHERE raw_multi IS NULL "
        "AND first_seen >= ? ORDER BY first_seen LIMIT ?",
        (ENRICH_SINCE, ENRICH_RETRY_PER_WINDOW))]
    if not addrs:
        return 0
    applied = 0
    for i in range(0, len(addrs), cgapi.MULTI_BATCH):
        batch = addrs[i:i + cgapi.MULTI_BATCH]
        attrs, code = cgapi.pools_multi("solana", batch, key, limiter,
                                       http_get_json=http_get_json)
        registry.log_calls(con, "daemon-multi", 1)
        if code == 200:
            applied += registry.enrich_launchpad(con, attrs)
    return applied


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--key-file", default="/root/long-tail/coingecko-api-key")
    ap.add_argument("--registry", default="/root/long-tail/data/registry.db")
    ap.add_argument("--rate-per-min", type=int, default=200,
                    help="local limiter; leaves headroom for other jobs")
    ap.add_argument("--catchup-hours", type=int, default=24)
    ap.add_argument("--once", action="store_true",
                    help="sweep only the latest closed window, then exit")
    args = ap.parse_args()

    with open(args.key_file) as f:
        key = f.read().strip()
    con = registry.connect(args.registry)
    limiter = RateLimiter(args.rate_per_min)

    def log(msg):
        print(time.strftime("%Y-%m-%dT%H:%M:%SZ") + " " + msg, flush=True)

    log(f"capture daemon starting registry={args.registry}")

    # Catch-up: windows of the last --catchup-hours with no successful sweep.
    now = int(time.time())
    grid = (now // WINDOW_SEC) * WINDOW_SEC
    if not args.once:
        for ws in range(grid - args.catchup_hours * 3600, grid, WINDOW_SEC):
            done = con.execute(
                "SELECT COUNT(*) FROM windows WHERE window_start=? AND status='ok'",
                (ws,)).fetchone()[0]
            if not done and (now - ws) / 3600.0 <= MAX_AGE_HOURS:
                r = do_window(con, ws, ws + WINDOW_SEC, key, limiter)
                log(f"catchup window {ws}: records={r['records']} "
                    f"new={r['new']} pages={r['pages']} errors={r['errors']}")

    while True:
        now = int(time.time())
        next_window = (now // WINDOW_SEC + 1) * WINDOW_SEC
        time.sleep(max(1, next_window - now + 5))
        # The window that just closed.
        ws = next_window - WINDOW_SEC
        r = do_window(con, ws, ws + WINDOW_SEC, key, limiter)
        log(f"window {ws}: records={r['records']} new={r['new']} "
             f"pages={r['pages']} errors={r['errors']}")
        # Light re-check of the previous window (first 2 pages) for pools that
        # were indexed late; global dedupe makes repeats harmless.
        ws2 = ws - WINDOW_SEC
        now2 = time.time()
        seen_at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now2))
        extra = 0
        recheck_new = []
        for page in (1, 2):
            params = {
                "networks": "solana",
                "sort": "pool_created_at_desc",
                "pool_created_hour_min": round(max(0.0, (now2 - (ws2 + WINDOW_SEC + OVERLAP_SEC)) / 3600.0), 6),
                "pool_created_hour_max": round((now2 - (ws2 - OVERLAP_SEC)) / 3600.0, 6),
                "page": page,
            }
            d, code = http_get_json(megafilter_url(params), key, limiter)
            if code != 200:
                break
            for p in d.get("data", []):
                rec = extract_record(p, seen_at)
                if rec and rec["address"]:
                    extra += 1
                    recheck_new.extend(registry.import_records(con, [rec]))
        if extra:
            registry.log_calls(con, "daemon-recheck", 2)
        if recheck_new:
            enrich_new(con, recheck_new, key, limiter)
        if args.once:
            break


if __name__ == "__main__":
    main()

#!/usr/bin/env python3
"""Forward logger: pre-register Base Rate predictions on Solana devnet.

Every 6 hours (systemd timer), this script:
  1. takes the 50 most-traded Solana pools aged 1 hour to 7 days
     (CoinGecko megafilter, sorted by 24h volume, descending),
  2. scores each with the current odds model:
       v1 (default): the lookalike engine - the 500 nearest labelled
       pools in the same launchpad, cohort odds with N and a Wilson 95%
       CI (engine/lookalike.py, docs/lookalike-v1.md);
  3. writes the prediction JSON locally, and
  4. commits the SHA-256 of the canonical JSON to the Solana devnet Memo
     program, so every prediction is verifiable as pre-registered.

Each pool's hourly candles are pulled live (one CoinGecko call per
pool) and featurized at its current age with the same point-in-time
builder the labelled cohort was featurized with - training and live
inputs match.

Never fabricates: pools whose launchpad has fewer than 300 comparable
labelled pools are still pre-registered, flagged
odds_display_hidden=true (so the model can be graded on every scored
pool), and the product card hides the number.
"""

import argparse
import calendar
import hashlib
import json
import os
import sqlite3
import sys
import time

BASE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, BASE)
sys.path.insert(0, os.path.join(BASE, "..", "capture"))
sys.path.insert(0, os.path.join(BASE, "..", "ohlcv"))
sys.path.insert(0, os.path.join(BASE, "..", "engine"))
sys.path.insert(0, os.path.join(BASE, "..", "features"))
import memo
import features
import lookalike
import registry
from pull_ohlcv import KeyRing, fetch_ohlcv
from sweep_e2b import RateLimiter, extract_record, http_get_json, megafilter_url


def top_pools(key, n=50, max_pages=3):
    """Most-traded pools aged 1h..7d by current 24h volume."""
    now = time.time()
    limiter = RateLimiter(60)
    seen_at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now))
    out = []
    for page in range(1, max_pages + 1):
        params = {
            "networks": "solana",
            "sort": "h24_volume_usd_desc",
            "pool_created_hour_min": 1,
            "pool_created_hour_max": 168,
            "page": page,
        }
        d, code = http_get_json(megafilter_url(params), key, limiter)
        if code != 200 or "data" not in d:
            break
        for p in d["data"]:
            rec = extract_record(p, seen_at)
            if rec:
                out.append(rec)
        if len(d["data"]) < 20:
            break
    # dedupe by address, keep the first (highest volume) occurrence
    deduped = {}
    for r in out:
        deduped.setdefault(r["address"], r)
    return list(deduped.values())[:n]


def score_pool(engine, key, ring, p, now, registry_con):
    """Score one pool with the lookalike engine (v1)."""
    try:
        created = calendar.timegm(time.strptime(p["created_at"],
                                                "%Y-%m-%dT%H:%M:%SZ"))
    except ValueError:
        return None
    age_s = now - created
    if age_s < 3600 or age_s > 168 * 3600:
        return None
    dex = p.get("dex") or "unknown"
    candles_raw, code = fetch_ohlcv(p["address"], key, ring)
    registry.log_calls(registry_con, "forward-ohlcv", 1)
    if candles_raw is None:
        return {
            "address": p["address"], "name": p.get("name"),
            "launchpad": dex, "created_at": p["created_at"],
            "age_hours": round(age_s / 3600.0, 2),
            "age_band": lookalike.age_band(age_s / 3600.0),
            "p_dead_next24h": None, "reason": "ohlcv_unavailable",
        }
    candles = features.parse_candles(candles_raw)
    res = engine.score(dex, age_s, candles, created,
                       query_address=p["address"], k=lookalike.K_DEFAULT,
                       include_hidden_rates=True)
    pred = {
        "address": p["address"], "name": p.get("name"),
        "launchpad": dex, "created_at": p["created_at"],
        "age_hours": round(age_s / 3600.0, 2),
        "age_band": res.get("age_band") or lookalike.age_band(age_s / 3600.0),
    }
    if "reason" in res:
        pred["p_dead_next24h"] = None
        pred["reason"] = "no_cohort_bin" if res["reason"] == "no_candidates" \
            else res["reason"]
        return pred
    o = res["odds"]["dead_next24h"]
    if o.get("p") is not None:
        pred["p_dead_next24h"] = o["p"]
        pred["ci95"] = o.get("ci95")
        pred["n"] = o["n"]
        pred["estimate_source"] = res["estimate_source"]
        pred["odds_display_hidden"] = o.get("odds_display_hidden", True)
    else:
        pred["p_dead_next24h"] = None
        pred["reason"] = "no_observable_outcome"
    return pred


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--key-file", default="/root/long-tail/coingecko-api-key")
    ap.add_argument("--registry", default="/root/long-tail/data/registry.db")
    ap.add_argument("--keypair", default="/root/long-tail/devnet-memo-keypair.json")
    ap.add_argument("--fund-from", default="/root/solana-nonstop/builder-wallet.json",
                    help="local devnet wallet used only if the logger keypair is unfunded")
    ap.add_argument("--runs-dir", default="/root/long-tail/data/forward/runs")
    ap.add_argument("--db", default="/root/long-tail/data/forward.db")
    ap.add_argument("--model-version", default="v1")
    ap.add_argument("--pools", type=int, default=50)
    args = ap.parse_args()

    with open(args.key_file) as f:
        key = f.read().strip()

    engine = lookalike.LookalikeEngine(args.registry)
    print(f"engine v1 loaded: {len(engine.pools)} labelled pools "
          f"({len(engine.by_dex)} launchpads)", flush=True)

    pools = top_pools(key, n=args.pools)
    print(f"scored {len(pools)} candidate pools", flush=True)

    registry_con = sqlite3.connect(args.registry, timeout=60)
    ring = KeyRing(300)
    now = time.time()
    now_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now))
    predictions = []
    for p in pools:
        try:
            pred = score_pool(engine, key, ring, p, now, registry_con)
        except Exception as e:  # never let one pool break the pre-registration
            pred = {
                "address": p["address"], "name": p.get("name"),
                "launchpad": p.get("dex") or "unknown",
                "created_at": p["created_at"],
                "p_dead_next24h": None,
                "reason": f"scoring_error:{str(e)[:80]}",
            }
        if pred is not None:
            predictions.append(pred)

    doc = {
        "model": "base-rate",
        "model_version": args.model_version,
        "issued_at": now_iso,
        "prediction": "p_dead_next24h: probability the pool is dead at the "
                      "check 24 hours after issue time (no trade volume in "
                      "the 24h before the check, or price <= 10% of peak)",
        "estimator": "lookalike-v1: 500 nearest labelled pools in the same "
                     "launchpad, cohort odds with Wilson 95% CI "
                     "(docs/lookalike-v1.md); odds with N < 300 are flagged "
                     "odds_display_hidden and hidden on the product card",
        "cohort": "survivorship-free birth-registry stratum "
                  "(27 Nov 2026 births from 18:00 UTC)",
        "pool_count": len(predictions),
        "scored_with_odds": sum(1 for x in predictions
                                if x.get("p_dead_next24h") is not None),
        "predictions": predictions,
    }
    canonical = json.dumps(doc, sort_keys=True, separators=(",", ":"))
    sha = hashlib.sha256(canonical.encode()).hexdigest()

    os.makedirs(args.runs_dir, exist_ok=True)
    run_path = os.path.join(args.runs_dir, f"run-{now_iso.replace(':','')}.json")
    with open(run_path, "w") as f:
        f.write(canonical)

    con = sqlite3.connect(args.db)
    con.execute("""CREATE TABLE IF NOT EXISTS runs(
        run_id INTEGER PRIMARY KEY AUTOINCREMENT,
        issued_at TEXT, sha256 TEXT, signature TEXT,
        model_version TEXT, pool_count INTEGER, json_path TEXT)""")
    kp = memo.load_keypair(args.keypair)
    bal = memo.fund_if_needed(kp, min_lamports=100000,
                              from_keypair_path=args.fund_from)
    memo_text = f"baserate:{args.model_version}:{sha}"
    sig = memo.send_memo(kp, memo_text)
    ok = memo.confirm(sig)
    if not ok:
        raise RuntimeError(f"memo {sig} did not confirm")
    with con:
        con.execute("INSERT INTO runs(issued_at, sha256, signature, model_version, pool_count, json_path) VALUES(?,?,?,?,?,?)",
                    (now_iso, sha, sig, args.model_version, len(predictions), run_path))
    verified = None
    try:
        verified = memo.memo_content_from_tx(sig)
    except Exception as e:
        print(f"verification read failed (will retry later): {str(e)[:120]}", flush=True)
    print(f"RUN-COMPLETE issued_at={now_iso} pools={len(predictions)} "
          f"scored_with_odds={doc['scored_with_odds']} "
          f"sha256={sha} signature={sig} memo_on_chain={verified}")


if __name__ == "__main__":
    main()

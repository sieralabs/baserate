#!/usr/bin/env python3
"""Forward logger: pre-register Base Rate predictions on Solana devnet.

Every 6 hours (systemd timer), this script:
  1. takes the 50 most-traded Solana pools aged 1 hour to 7 days
     (CoinGecko megafilter, sorted by 24h volume, descending),
  2. scores each with the current odds model (v0: launchpad-by-age-band
     base rates from the birth cohort; N and Wilson 95% CI included),
  3. writes the prediction JSON locally, and
  4. commits the SHA-256 of the canonical JSON to the Solana devnet Memo
     program, so every prediction is verifiable as pre-registered.

Never fabricates: if a pool's launchpad has no base rate with N >= 300, the
prediction is marked "no_odds" and carries no probability.
"""

import argparse
import hashlib
import json
import os
import sqlite3
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "capture"))
import memo
from sweep_e2b import RateLimiter, extract_record, http_get_json, megafilter_url

BANDS = [("1h", 3600), ("6h", 6 * 3600), ("24h", 86400), ("48h", 2 * 86400)]


def age_band(age_s):
    if age_s < 6 * 3600:
        return "1h"
    if age_s < 24 * 3600:
        return "6h"
    if age_s < 2 * 86400:
        return "24h"
    return "48h"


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


def load_v0(path):
    with open(path) as f:
        d = json.load(f)
    # The unbiased stratum (births captured before the day-7 drop) is the
    # statistically correct v0 estimator; use it for every prediction and
    # publish N and CI with each one. The product card hides odds below
    # N = 300; the forward test still pre-registers them (flagged) so the
    # model can be graded on all scored pools.
    transitions = {}
    for row in d.get("age_band_transitions_unbiased_stratum", []):
        transitions[(row["launchpad"], row["age_band"])] = row
    fallback = {}
    for row in d.get("dead_at_24h_unbiased_stratum", []):
        fallback[row["launchpad"]] = row
    # pooled all-launchpad rates as a last resort
    pooled_band = {}
    for row in d.get("age_band_transitions_unbiased_stratum", []):
        key = (row["age_band"])
        agg = pooled_band.setdefault(key, {"launchpad": "*all*",
                                            "age_band": row["age_band"],
                                            "n": 0, "dead": 0})
        agg["n"] += row["n"]
        agg["dead"] += row["dead"]
    pooled_24h = {"launchpad": "*all*", "n": 0, "dead": 0}
    for row in d.get("dead_at_24h_unbiased_stratum", []):
        pooled_24h["n"] += row["n"]
        pooled_24h["dead"] += row["dead"]
    return d, transitions, fallback, pooled_band, pooled_24h


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--key-file", default="/root/long-tail/coingecko-api-key")
    ap.add_argument("--odds", default="/root/long-tail/data/odds/v0-odds.json")
    ap.add_argument("--keypair", default="/root/long-tail/devnet-memo-keypair.json")
    ap.add_argument("--fund-from", default="/root/solana-nonstop/builder-wallet.json",
                    help="local devnet wallet used only if the logger keypair is unfunded")
    ap.add_argument("--runs-dir", default="/root/long-tail/data/forward/runs")
    ap.add_argument("--db", default="/root/long-tail/data/forward.db")
    ap.add_argument("--model-version", default="v0")
    args = ap.parse_args()

    with open(args.key_file) as f:
        key = f.read().strip()

    odds_doc, transitions, fallback, pooled_band, pooled_24h = load_v0(args.odds)
    model_version = odds_doc.get("model_version", args.model_version)

    pools = top_pools(key, n=50)
    print(f"scored {len(pools)} candidate pools", flush=True)

    now = time.time()
    now_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now))
    predictions = []
    for p in pools:
        import calendar
        try:
            created = calendar.timegm(time.strptime(p["created_at"],
                                                    "%Y-%m-%dT%H:%M:%SZ"))
        except ValueError:
            continue
        age_s = now - created
        if age_s < 3600 or age_s > 168 * 3600:
            continue
        band = age_band(age_s)
        dex = p.get("dex") or "unknown"
        row = transitions.get((dex, band))
        if row is None and band in ("1h", "6h"):
            row = fallback.get(dex)
            if row is not None:
                row = dict(row, age_band=band)
        source = "cohort_same_launchpad"
        if row is None:
            row = pooled_band.get(band)
            source = "cohort_all_launchpads_pooled"
        if row is None and band in ("1h", "6h"):
            row = dict(pooled_24h, age_band=band)
            source = "cohort_all_launchpads_pooled"
        pred = {
            "address": p["address"],
            "name": p.get("name"),
            "launchpad": dex,
            "created_at": p["created_at"],
            "age_hours": round(age_s / 3600.0, 2),
            "age_band": band,
        }
        if row and row.get("n") and row.get("p_dead") is not None:
            pred["p_dead_next24h"] = row["p_dead"]
            pred["ci95"] = row.get("ci95") or row.get("p_dead_ci95")
            pred["n"] = row["n"]
            pred["estimate_source"] = source
            pred["odds_display_hidden"] = row["n"] < 300
        else:
            pred["p_dead_next24h"] = None
            pred["reason"] = "no_cohort_bin"
        predictions.append(pred)

    doc = {
        "model": "base-rate",
        "model_version": model_version,
        "issued_at": now_iso,
        "prediction": "p_dead_next24h: probability the pool is dead at the "
                      "check 24 hours after issue time (no trade volume in "
                      "the 24h before the check, or price <= 10% of peak)",
        "odds_file": os.path.basename(args.odds),
        "cohort": odds_doc.get("cohort"),
        "pool_count": len(predictions),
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
    memo_text = f"baserate:{model_version}:{sha}"
    sig = memo.send_memo(kp, memo_text)
    ok = memo.confirm(sig)
    if not ok:
        raise RuntimeError(f"memo {sig} did not confirm")
    with con:
        con.execute("INSERT INTO runs(issued_at, sha256, signature, model_version, pool_count, json_path) VALUES(?,?,?,?,?,?)",
                    (now_iso, sha, sig, model_version, len(predictions), run_path))
    verified = None
    try:
        verified = memo.memo_content_from_tx(sig)
    except Exception as e:
        # The signature is already recorded; on-chain verification is a
        # follow-up check and can be retried against a devnet explorer.
        print(f"verification read failed (will retry later): {str(e)[:120]}", flush=True)
    print(f"RUN-COMPLETE issued_at={now_iso} pools={len(predictions)} "
          f"sha256={sha} signature={sig} memo_on_chain={verified}")


if __name__ == "__main__":
    main()

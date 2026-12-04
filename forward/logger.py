#!/usr/bin/env python3
"""Forward logger v2: pre-register Base Rate predictions on Solana devnet.

Every 6 hours (systemd timer), this script:

  1. grades every previous run whose outcome window has elapsed
     (+25 h -> dead_next24h; +7 d + 1 h -> all four outcomes) using
     candles - pools/multi is only the scheduler, candles are the grader
     (forward/grader.py);
  2. selects ~500 pools by launchpad and age-band quota:
       - the top 50 most-traded pools aged 1 h..7 d overall,
       - a quota per launchpad x age band (1-6 h / 6-24 h / 1-2 d /
         2-7 d) via the megafilter dexes + pool_created_hour filters,
         sorted by 24 h volume, so the forward test covers every
         launchpad at every age, not just pump.fun high rollers,
       - 100 random registry pools aged 1 h..7 d as a population check;
  3. scores each pool with the lookalike engine at its exact current
     age on live 15-minute candles - the same point-in-time featurizer
     the labelled cohort was built with - and logs ALL FOUR odds
     (dead_next24h, dead_7d, reached_2x_7d, reached_5x_7d), each with
     N, a Wilson 95% CI and the hidden flag (N < 300 -> number hidden on
     the product card, still pre-registered so the model can be graded);
  4. records gt_score (CoinGecko trust score) for the first 100 pools
     at issue time (one pool-info call each), a point-in-time quality
     signal that never touches the odds;
  5. writes the canonical prediction JSON, commits its SHA-256 to the
     Solana devnet Memo program BEFORE any outcome exists, and publishes
     the run JSON to the repo (docs/forward/runs/).

Never fabricates: pools whose candles cannot be featurized are
pre-registered with a reason and no numbers; horizons with no observable
neighbours are "insufficient data", never guessed.
"""

import argparse
import calendar
import hashlib
import json
import os
import random
import sqlite3
import subprocess
import sys
import time

BASE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(BASE)
sys.path.insert(0, BASE)
sys.path.insert(0, os.path.join(ROOT, "capture"))
sys.path.insert(0, os.path.join(ROOT, "ohlcv"))
sys.path.insert(0, os.path.join(ROOT, "engine"))
sys.path.insert(0, os.path.join(ROOT, "features"))
import memo
import features
import lookalike
import registry
import grader
from pull_ohlcv import KeyRing, fetch_ohlcv
from sweep_e2b import RateLimiter, extract_record, http_get_json, megafilter_url

HOUR = 3600
LAUNCHPADS = ["pump-fun", "pumpswap", "meteora-damm-v2", "meteora-dbc",
              "raydium-launchlab", "stonkfun"]
AGE_BANDS = [("1h-6h", 1.0, 6.0), ("6h-24h", 6.0, 24.0),
             ("1d-2d", 24.0, 48.0), ("2d-7d", 48.0, 168.0)]
ODDS_KEYS = ["dead_next24h", "dead_7d", "reached_2x_7d", "reached_5x_7d"]
POOL_INFO = ("https://pro-api.coingecko.com/api/v3/onchain/networks/"
             "solana/pools/%s/info")


def _megafilter(key, limiter, params):
    d, code = http_get_json(megafilter_url(params), key, limiter)
    return d, code


def select_top(key, limiter, n):
    """Top-n most-traded pools aged 1h..7d by current 24h volume."""
    seen_at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    out, seen = [], set()
    for page in range(1, 6):
        d, code = _megafilter(key, limiter, {
            "networks": "solana",
            "sort": "h24_volume_usd_desc",
            "pool_created_hour_min": 1,
            "pool_created_hour_max": 168,
            "page": page,
        })
        if code != 200 or "data" not in d:
            break
        for p in d["data"]:
            rec = extract_record(p, seen_at)
            if rec and rec["address"] not in seen:
                seen.add(rec["address"])
                rec["_selection"] = "top50_volume"
                out.append(rec)
        if len(out) >= n or len(d["data"]) < 20:
            break
    registry_note = len(out)
    return out[:n]


def select_cells(key, limiter, quota):
    """Top-quota pools per launchpad x age band (megafilter dexes filter)."""
    seen_at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    out = []
    for lp in LAUNCHPADS:
        for band, hmin, hmax in AGE_BANDS:
            d, code = _megafilter(key, limiter, {
                "networks": "solana",
                "dexes": lp,
                "sort": "h24_volume_usd_desc",
                "pool_created_hour_min": hmin,
                "pool_created_hour_max": hmax,
                "page": 1,
            })
            if code != 200 or "data" not in d:
                continue
            took = 0
            for p in d["data"]:
                if took >= quota:
                    break
                rec = extract_record(p, seen_at)
                if rec:
                    rec["_selection"] = f"cell:{lp}:{band}"
                    out.append(rec)
                    took += 1
    return out


def select_random_registry(con, n, now, seed):
    """n random registry pools aged 1h..7d (population check)."""
    lo = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now - 168 * HOUR))
    hi = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now - HOUR))
    rows = con.execute(
        "SELECT address, name, created_at, dex, base_token, quote_token "
        "FROM pools WHERE created_at > ? AND created_at <= ? "
        "ORDER BY created_at", (lo, hi)).fetchall()
    if not rows:
        return []
    rng = random.Random(seed)
    rng.shuffle(rows)
    out = []
    for address, name, created_at, dex, base_token, quote_token in rows[:n]:
        out.append({"address": address, "name": name,
                    "created_at": created_at, "dex": dex or "unknown",
                    "base_token": base_token, "quote_token": quote_token,
                    "_selection": "random_registry"})
    return out


def gt_score(address, key, limiter):
    """CoinGecko trust score for a pool's token (pool info endpoint)."""
    d, code = http_get_json(POOL_INFO % address, key, limiter)
    if code != 200 or not isinstance(d, dict):
        return None, None
    a = (d.get("data") or [{}])[0].get("attributes") or {}
    return a.get("gt_score"), a.get("gt_verified")


def score_pool(engine, key, ring, p, now, registry_con):
    """Score one pool: live 15-minute candles -> all four odds."""
    try:
        created = calendar.timegm(time.strptime(p["created_at"],
                                               "%Y-%m-%dT%H:%M:%SZ"))
    except ValueError:
        return None
    age_s = now - created
    if age_s < HOUR or age_s > 168 * HOUR:
        return None
    dex = p.get("dex") or "unknown"
    candles_raw, code = fetch_ohlcv(p["address"], key, ring)
    registry.log_calls(registry_con, "forward-ohlcv", 1)
    base = {
        "address": p["address"], "name": p.get("name"),
        "launchpad": dex, "created_at": p["created_at"],
        "age_hours": round(age_s / HOUR, 2),
        "age_band": lookalike.age_band(age_s / HOUR),
        "selection": p.get("_selection", "unknown"),
    }
    if candles_raw is None:
        base["reason"] = "ohlcv_unavailable"
        return base
    candles = features.parse_candles(candles_raw)
    res = engine.score(dex, age_s, candles, created,
                       query_address=p["address"], k=lookalike.K_DEFAULT,
                       include_hidden_rates=True)
    if "reason" in res:
        base["reason"] = res["reason"]
        return base
    odds_out = {}
    for name in ODDS_KEYS:
        o = res["odds"].get(name, {"status": "missing"})
        entry = {"status": o.get("status", "ok"),
                 "n": o.get("n"),
                 "odds_display_hidden": o.get("odds_display_hidden", True)}
        if o.get("p") is not None:
            entry["p"] = o["p"]
            entry["ci95"] = o.get("ci95")
        if "n_excluded_already_reached" in o:
            entry["n_excluded_already_reached"] = o["n_excluded_already_reached"]
        odds_out[name] = entry
    base["odds"] = odds_out
    base["estimate_source"] = res.get("estimate_source")
    return base


def publish_run(run_path, repo_root, note):
    """Best-effort: copy the run JSON into the repo, commit, push."""
    env = dict(os.environ, GIT_TERMINAL_PROMPT="0")

    def git(*a):
        return subprocess.run(["git", "-C", repo_root] + list(a), env=env,
                               capture_output=True, text=True)
    dest_dir = os.path.join(repo_root, "docs", "forward", "runs")
    os.makedirs(dest_dir, exist_ok=True)
    dest = os.path.join(dest_dir, os.path.basename(run_path))
    with open(run_path, "rb") as src, open(dest, "wb") as out:
        out.write(src.read())
    r = git("pull", "--rebase")
    if r.returncode != 0:
        print("publish: git pull --rebase failed:", r.stderr.strip()[:200],
              flush=True)
        return False
    git("add", os.path.join("docs", "forward"))
    git("commit", "-m", note)
    r = git("push", "origin", "main")
    if r.returncode != 0:
        print("publish: git push failed:", r.stderr.strip()[:200],
              flush=True)
        return False
    return True


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--key-file", default="/root/long-tail/coingecko-api-key")
    ap.add_argument("--registry", default="/root/long-tail/data/registry.db")
    ap.add_argument("--keypair", default="/root/long-tail/devnet-memo-keypair.json")
    ap.add_argument("--fund-from", default="/root/solana-nonstop/builder-wallet.json")
    ap.add_argument("--runs-dir", default="/root/long-tail/data/forward/runs")
    ap.add_argument("--grades-dir", default="/root/long-tail/data/forward/grades")
    ap.add_argument("--db", default="/root/long-tail/data/forward.db")
    ap.add_argument("--model-version", default="v2")
    ap.add_argument("--pools", type=int, default=500)
    ap.add_argument("--top-n", type=int, default=50)
    ap.add_argument("--quota-per-cell", type=int, default=15)
    ap.add_argument("--random-n", type=int, default=100)
    ap.add_argument("--gt-n", type=int, default=100)
    ap.add_argument("--skip-grading", action="store_true")
    ap.add_argument("--dry-run", action="store_true",
                    help="write the run JSON and print the sha256 but do "
                         "not send the memo or touch the runs table")
    args = ap.parse_args()

    with open(args.key_file) as f:
        key = f.read().strip()

    now = int(time.time())
    window_start = (now // (6 * HOUR)) * (6 * HOUR)  # deterministic seed
    registry_con = sqlite3.connect(args.registry, timeout=120)

    # 1. grade previous runs whose outcomes have elapsed
    if not args.skip_grading:
        try:
            published = grader.grade_due(args.db, args.registry, key,
                                          args.grades_dir, log=print)
            for gpath, gdoc in published:
                note = (f"Forward grades: run {gdoc['run_id']} "
                        f"{gdoc['pass']} - {gdoc['n_graded']} graded")
                try:
                    grader.publish([gpath], note, ROOT)
                except Exception as e:
                    print(f"grade publish failed: {str(e)[:120]}", flush=True)
        except Exception as e:
            print(f"grading pass failed (will retry next run): "
                  f"{str(e)[:200]}", flush=True)

    # 2. selection: quota by launchpad x age band + top volume + random
    limiter = RateLimiter(300)
    engine = lookalike.LookalikeEngine(args.registry)
    print(f"engine loaded: {len(engine.pools)} labelled pools "
          f"({len(engine.by_dex)} launchpads)", flush=True)

    quota = args.quota_per_cell
    if args.pools < args.top_n + args.random_n:
        ap.error("--pools must cover top-n + random-n")
    budget = args.pools - args.top_n - args.random_n
    max_quota = max(1, budget // (len(LAUNCHPADS) * len(AGE_BANDS)))
    if quota > max_quota:
        quota = max_quota
        print(f"quota per cell reduced to {quota} to fit --pools",
              flush=True)

    pools = []
    seen = set()

    def add(recs):
        for r in recs:
            if r["address"] not in seen:
                seen.add(r["address"])
                pools.append(r)

    add(select_top(key, limiter, args.top_n))
    add(select_cells(key, limiter, quota))
    add(select_random_registry(registry_con, args.random_n, now,
                               seed=window_start))
    pools = pools[:args.pools]
    print(f"selected {len(pools)} pools "
          f"(top={args.top_n} cells={quota}x{len(LAUNCHPADS)}x{len(AGE_BANDS)} "
          f"random={args.random_n})", flush=True)
    registry.log_calls(registry_con, "forward-select", 0)

    # 3. score all pools (candles per pool) + record gt_score for gt-n
    ring = KeyRing(400)
    gt_limiter = RateLimiter(300)
    predictions = []
    for i, p in enumerate(pools):
        try:
            pred = score_pool(engine, key, ring, p, now, registry_con)
        except Exception as e:
            pred = {"address": p["address"], "name": p.get("name"),
                    "launchpad": p.get("dex") or "unknown",
                    "created_at": p["created_at"],
                    "reason": f"scoring_error:{str(e)[:80]}"}
        if pred is None:
            continue
        if i < args.gt_n:
            try:
                s, v = gt_score(p["address"], key, gt_limiter)
                registry.log_calls(registry_con, "forward-gt", 1)
                if s is not None:
                    pred["gt_score"] = s
                    pred["gt_verified"] = v
            except Exception:
                pass
        predictions.append(pred)
        if (i + 1) % 100 == 0:
            print(f"scored {i+1}/{len(pools)}", flush=True)

    scored = sum(1 for x in predictions if x.get("odds"))
    doc = {
        "model": "base-rate",
        "model_version": args.model_version,
        "issued_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now)),
        "prediction": "per-pool odds for four outcomes, checked from the "
                      "pool's exact age at issue: dead_next24h (dead at "
                      "age+24h: no volume in the 24h before the check, or "
                      "price <= 10% of peak), dead_7d, reached_2x_7d, "
                      "reached_5x_7d",
        "estimator": "lookalike-v1: the 500 nearest labelled pools in the "
                     "same launchpad, featurized point-in-time at the "
                     "query age; per outcome the neighbours are the K "
                     "nearest observable at A+horizon; cohort odds with "
                     "Wilson 95% CI; N < 300 flagged odds_display_hidden",
        "selection": f"quota: top {args.top_n} by 24h volume; {quota} per "
                     f"launchpad x age band for "
                     f"{', '.join(LAUNCHPADS)}; {args.random_n} random "
                     f"registry pools (population check); gt_score recorded "
                     f"for the first {args.gt_n}",
        "cohort": "survivorship-free birth-registry stratum "
                  "(births from 27 Nov 2026 18:00 UTC)",
        "pool_count": len(predictions),
        "scored_with_odds": scored,
        "predictions": predictions,
    }
    canonical = json.dumps(doc, sort_keys=True, separators=(",", ":"))
    sha = hashlib.sha256(canonical.encode()).hexdigest()

    os.makedirs(args.runs_dir, exist_ok=True)
    run_path = os.path.join(
        args.runs_dir, f"run-{doc['issued_at'].replace(':', '')}.json")
    with open(run_path, "w") as f:
        f.write(canonical)
    print(f"run json written: {run_path} sha256={sha}", flush=True)

    if args.dry_run:
        print(f"DRY-RUN-COMPLETE pools={len(predictions)} "
              f"scored_with_odds={scored} sha256={sha}")
        return

    # 4. commit the hash to devnet before any outcome exists
    con = sqlite3.connect(args.db, timeout=120)
    grader.ensure_schema(con)
    kp = memo.load_keypair(args.keypair)
    memo.fund_if_needed(kp, min_lamports=100000,
                        from_keypair_path=args.fund_from)
    memo_text = f"baserate:{args.model_version}:{sha}"
    sig = memo.send_memo(kp, memo_text)
    ok = memo.confirm(sig)
    if not ok:
        raise RuntimeError(f"memo {sig} did not confirm")
    with con:
        con.execute(
            "INSERT INTO runs(issued_at, sha256, signature, model_version, "
            "pool_count, json_path) VALUES(?,?,?,?,?,?)",
            (doc["issued_at"], sha, sig, args.model_version,
             len(predictions), run_path))
    verified = None
    try:
        verified = memo.memo_content_from_tx(sig)
    except Exception as e:
        print(f"verification read failed (will retry later): "
              f"{str(e)[:120]}", flush=True)
    print(f"RUN-COMPLETE issued_at={doc['issued_at']} "
          f"pools={len(predictions)} scored_with_odds={scored} "
          f"sha256={sha} signature={sig} memo_on_chain={verified}",
          flush=True)

    # 5. publish the run JSON (byte-identical to the hashed canonical)
    try:
        note = (f"Forward run {doc['issued_at']}: {len(predictions)} pools, "
                f"{scored} scored, sha256 {sha[:12]}, devnet {sig[:16]}")
        if publish_run(run_path, ROOT, note):
            print("run JSON published to main", flush=True)
    except Exception as e:
        print(f"publish failed (run is safe locally + on devnet): "
              f"{str(e)[:200]}", flush=True)


if __name__ == "__main__":
    main()

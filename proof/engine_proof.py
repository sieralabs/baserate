#!/usr/bin/env python3
"""Pre-register the scored engine configuration on Solana devnet.

Before any held-out scoring run, the exact engine configuration is hashed
and committed on-chain, so a later calibration table cannot silently come
from a different model. The hash covers: K, the hiding threshold, the
feature list and their transforms, the distance definition, the candidate
population and outcome definitions, the feature age grid, and the held-out
test-day definition.

The memo is  baserate:engine:v1:<sha256>  where <sha256> is SHA-256 over
the bytes of the committed proofs/engine-config-v1.json (the file is
written deterministically: sort_keys=True, indent=1, LF endings - anyone
can sha256sum the committed file and match it against the memo).
"""

import argparse
import hashlib
import json
import os
import sys
import time

BASE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(BASE)
sys.path.insert(0, os.path.join(BASE, "..", "engine"))
sys.path.insert(0, os.path.join(BASE, "..", "features"))
sys.path.insert(0, os.path.join(BASE, "..", "forward"))
sys.path.insert(0, os.path.join(BASE, "..", "capture"))
import memo
import lookalike
from builder import GRID_HOURS

CONFIG_PATH = os.path.join(REPO, "proofs", "engine-config-v1.json")
INDEX_PATH = os.path.join(REPO, "proofs", "engine-config-index.json")


def build_config() -> dict:
    transforms = {}
    for key, tf in lookalike.TRANSFORMS:
        name = getattr(tf, "__name__", repr(tf))
        transforms[key] = name
    return {
        "engine": "lookalike-v1",
        "k_nearest": lookalike.K_DEFAULT,
        "odds_hidden_below_n": lookalike.ODDS_HIDDEN_BELOW_N,
        "candidate_population": "labelled pools from the birth cohort, same "
            "launchpad as the query, survivorship-free stratum only "
            "(births from 2026-11-27T18:00:00Z, younger than 7 days at "
            "capture time), with at least one candle complete by the query "
            "age A; for each outcome the neighbors are the K nearest among "
            "pools observable at A + horizon (outcomes are never graded on "
            "censored neighbors)",
        "features_at_query_age": transforms,
        "feature_scaling": "each transformed feature converted to its "
            "within-population percentile rank (fraction of candidates "
            "strictly below); zero-variance features dropped from the "
            "distance",
        "distance": "euclidean norm over percentile vectors; ties broken "
            "by pool address (deterministic); the query pool itself is "
            "excluded",
        "outcomes": {
            "dead_next24h": "dead at age A+24h: no candle volume in the 24h "
                "before the check, or close at the check <= 10% of the max "
                "high to date",
            "dead_7d": "same, at age A+7d",
            "reached_2x_7d": "max high between A and A+7d >= 2x the first "
                "candle open; neighbors that already reached 2x by A are "
                "excluded from this outcome's denominator",
            "reached_5x_7d": "same, 5x",
        },
        "candles": "CoinGecko onchain OHLCV, USD; since 2026-12-04 pulled "
            "from the 15-minute endpoint (aggregate=15, limit=1000, "
            "include_empty_intervals=true); the legacy labelled cohort is "
            "hourly; bucket length is inferred per candle list; only "
            "buckets complete by the query age are used (no look-ahead)",
        "feature_age_grid_hours": GRID_HOURS,
        "heldout_test_definition": {
            "fit": "labelled pools born 2026-11-27 (from 18:00 UTC) and "
                   "2026-11-28",
            "test": "sampled births of 2026-11-29 (out of sample)",
            "query_age_hours": 6,
            "check_age_hours": 30,
            "bins": "5-point bins of predicted probability; bins with "
                    "N >= 100 should sit within 3 points of prediction",
        },
        "cohorts": {
            "unbiased_from": "2026-11-27T18:00:00Z",
        },
    }


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--keypair", default="/root/long-tail/devnet-memo-keypair.json")
    ap.add_argument("--fund-from", default="/root/solana-nonstop/builder-wallet.json")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    os.makedirs(os.path.dirname(CONFIG_PATH), exist_ok=True)
    content = json.dumps(build_config(), sort_keys=True, indent=1) + "\n"
    sha = hashlib.sha256(content.encode()).hexdigest()

    if args.dry_run:
        print(content)
        print("sha256:", sha)
        return

    with open(CONFIG_PATH, "w", newline="\n") as f:
        f.write(content)
    print(f"engine config written, sha256 {sha}")

    kp = memo.load_keypair(args.keypair)
    memo.fund_if_needed(kp, min_lamports=100000,
                        from_keypair_path=args.fund_from)
    memo_text = f"baserate:engine:v1:{sha}"
    sig = memo.send_memo(kp, memo_text)
    ok = memo.confirm(sig)
    if not ok:
        raise RuntimeError(f"memo {sig} did not confirm")
    verified = memo.memo_content_from_tx(sig)
    if verified != memo_text:
        raise RuntimeError("memo read back from devnet does not match: "
                           f"{verified!r}")

    index = []
    if os.path.exists(INDEX_PATH):
        with open(INDEX_PATH) as f:
            index = json.load(f)
    index.append({
        "config": os.path.relpath(CONFIG_PATH, REPO),
        "sha256": sha,
        "memo": memo_text,
        "signature": sig,
        "committed_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    })
    tmp = INDEX_PATH + ".tmp"
    with open(tmp, "w") as f:
        json.dump(index, f, indent=1)
    os.rename(tmp, INDEX_PATH)
    print(f"memo on devnet, signature {sig}, verified read-back")
    print(json.dumps(index[-1]))


if __name__ == "__main__":
    main()

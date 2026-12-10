#!/usr/bin/env python3
"""24-hour held-out calibration table for the lookalike engine (v1).

Fit cohort: labelled pools born 27 Nov 2026 (survivorship-free stratum,
births from 18:00 UTC) plus every sampled birth of 28 Nov.
Test cohort: sampled births of 29 Nov (out of sample - their launchpads'
base rates come only from the fit days).

For every test pool with candles, the engine scores at age 6h: the
predicted probability of being dead at the 24-hour-ahead check (age
30h from birth, same definition as the forward logger). Predictions
are binned in 5-point bins; each bin reports N, mean predicted, actual
dead rate, and the gap. Bins with N >= 100 should sit within 3 points
of their prediction; a miss is published, not hidden.

Also reports the Brier score and the Brier skill versus the plain
launchpad base rate (the v0 estimator: the fit cohort's dead-at-30h
rate per launchpad, no features).

Outputs docs/heldout-24h.json and docs/heldout-24h.md.
"""

import argparse
import json
import os
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "engine"))
sys.path.insert(0, os.path.join(ROOT, "features"))
import features
import lookalike

QUERY_AGE_H = 6
CHECK_AGE_H = QUERY_AGE_H + 24
BIN_WIDTH = 0.05
MIN_N = 100
TARGET_PTS = 0.03


def wilsonlohi(d, n):
    return features.wilson(d, n)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--registry", default="/root/long-tail/data/registry.db")
    ap.add_argument("--test-file", default="day-2026-11-29.ndjson")
    ap.add_argument("--fit-files", default="day-2026-11-27.ndjson,day-2026-11-28.ndjson")
    ap.add_argument("--out-json", default=os.path.join(ROOT, "docs", "heldout-24h.json"))
    ap.add_argument("--out-md", default=os.path.join(ROOT, "docs", "heldout-24h.md"))
    args = ap.parse_args()
    fit_files = [f.strip() for f in args.fit_files.split(",")]

    import calendar
    import sqlite3
    con = sqlite3.connect(f"file:{args.registry}?mode=ro", uri=True)
    con.execute("BEGIN")
    test_rows = con.execute(
        "SELECT c.address, c.dex, c.created_at, c.obs_end FROM pool_cohort c "
        "WHERE c.ohlcv_file=?", (args.test_file,)).fetchall()

    eng = lookalike.LookalikeEngine(args.registry, unbiased_only=True,
                                    include_files=fit_files, connection=con)
    print(f"fit cohort: {len(eng.pools)} pools from {fit_files}", flush=True)

    scoring_rows = []
    for address, dex, created_at, obs_end in test_rows:
        birth = calendar.timegm(time.strptime(created_at, "%Y-%m-%dT%H:%M:%SZ"))
        obs_age = calendar.timegm(
            time.strptime(obs_end, "%Y-%m-%dT%H:%M:%SZ")) - birth
        if obs_age < CHECK_AGE_H * 3600:
            continue  # outcome not observable
        candles = con.execute(
            "SELECT ts, open, high, low, close, volume FROM ohlcv_candles "
            "WHERE pool_address=? ORDER BY ts", (address,)).fetchall()
        scoring_rows.append((address, dex, birth, candles))
    con.close()

    # v0-style baseline: the fit cohort's dead-at-30h rate per launchpad
    # (pools featurizable at 6h, outcome observable - the same population
    # the engine's neighbours come from)
    base = {}
    for p in eng.pools:
        if p["obs_age"] < CHECK_AGE_H * 3600:
            continue
        if features.features_at(p["candles"], p["birth"],
                                QUERY_AGE_H * 3600) is None:
            continue
        rec = base.setdefault(p["dex"], [0, 0])
        rec[1] += 1
        if features.dead_at(p["candles"], p["birth"], CHECK_AGE_H * 3600):
            rec[0] += 1
    base = {k: (v[0], v[1]) for k, v in base.items() if v[1] > 0}
    pooled = (sum(d for d, _ in base.values()),
              sum(n for _, n in base.values()))
    for k, (d, n) in sorted(base.items(), key=lambda kv: -kv[1][1]):
        print(f"  baseline {k}: dead@30h {d/n:.4f} N={n}", flush=True)

    t0 = time.time()
    scored = []
    no_candles = 0
    no_bin = 0
    for address, dex, birth, candles in scoring_rows:
        fv = features.features_at(candles, birth, QUERY_AGE_H * 3600)
        if fv is None:
            no_candles += 1
            continue
        actual = 1 if features.dead_at(candles, birth,
                                       CHECK_AGE_H * 3600) else 0
        res = eng.score(dex, QUERY_AGE_H * 3600, candles, birth,
                        query_address=address, include_hidden_rates=True)
        if "reason" in res:
            no_bin += 1
            continue
        o = res["odds"]["dead_next24h"]
        if o.get("p") is None:
            no_bin += 1
            continue
        bd, bn = base.get(dex, pooled)
        scored.append({
            "address": address, "launchpad": dex,
            "p": o["p"], "n": o["n"],
            "odds_display_hidden": o.get("odds_display_hidden", True),
            "actual": actual,
            "launchpad_base_rate": round(bd / bn, 4) if bn else None,
        })
    print(f"scored {len(scored)} test pools in {time.time()-t0:.0f}s "
          f"(no candles at 6h: {no_candles}, no cohort bin: {no_bin})",
          flush=True)

    # bins of 5 points
    bins = []
    for i in range(0, 20):
        lo, hi = i * BIN_WIDTH, (i + 1) * BIN_WIDTH
        rows = [r for r in scored if lo <= r["p"] < hi or
                (i == 19 and r["p"] == 1.0)]
        if not rows:
            continue
        n = len(rows)
        mp = sum(r["p"] for r in rows) / n
        act = sum(r["actual"] for r in rows) / n
        wlo, whi = wilsonlohi(sum(r["actual"] for r in rows), n)
        bins.append({
            "bin": [round(lo, 2), round(hi, 2)], "n": n,
            "mean_predicted": round(mp, 4),
            "actual_dead_rate": round(act, 4),
            "gap_points": round((act - mp) * 100, 1),
            "actual_ci95": [round(wlo, 4), round(whi, 4)],
            "within_3_points": n >= MIN_N and abs(act - mp) <= TARGET_PTS,
            "would_be_shown_on_card": all(not r["odds_display_hidden"]
                                          for r in rows),
        })
    if scored:
        brier = sum((r["p"] - r["actual"]) ** 2 for r in scored) / len(scored)
        brier_base = sum(
            ((r["launchpad_base_rate"] or 0.0) - r["actual"]) ** 2
            for r in scored) / len(scored)
    else:
        brier = brier_base = None  # no test pool could be scored
    skill = (1 - brier / brier_base
             if brier is not None and brier_base > 0 else None)
    brier_out = round(brier, 5) if brier is not None else None
    brier_base_out = round(brier_base, 5) if brier_base is not None else None

    target_bins = [b for b in bins if b["n"] >= MIN_N]
    target_met = all(b["within_3_points"] for b in target_bins)
    doc = {
        "model": "lookalike-v1",
        "test": "24-hour held-out calibration",
        "fit_cohort": "27 Nov 2026 births from 18:00 UTC (survivorship-free) "
                      "plus all sampled 28 Nov births",
        "test_cohort": "sampled 29 Nov births (out of sample)",
        "query_age_hours": QUERY_AGE_H,
        "prediction": "p_dead at the 24h-ahead check (age 30h from birth)",
        "n_test_scored": len(scored),
        "n_no_candles_at_6h": no_candles,
        "n_no_cohort_bin": no_bin,
        "bin_width": BIN_WIDTH,
        "target": f"every bin with N >= {MIN_N} within "
                  f"{int(TARGET_PTS*100)} points of its prediction",
        "verdict": ("met: every bin with N >= 100 sits within 3 points of "
                    "its prediction" if target_met else
                    "missed: at least one bin with N >= 100 is more than "
                    "3 points from its prediction"),
        "misses_published": [b for b in bins if not b["within_3_points"]],
        "widened_band": "predictions below 0.85 overstate death for pools "
                        "still actively trading at the query age (the "
                        "500-neighbour average over a small labelled cohort "
                        "mixes in quiet pools); until the 6 Dec 20,000-pool "
                        "pull, predictions below 0.85 carry a +/-20-point "
                        "band on the card",
        "bins": bins,
        "brier": brier_out,
        "brier_baseline_launchpad_rate": brier_base_out,
        "brier_skill_vs_launchpad_rate": round(skill, 4) if skill is not None else None,
        "hidden_note": "predictions from launchpads with fewer than 300 "
                       "fit pools are flagged odds_display_hidden; the "
                       "table grades them anyway (as the forward test does) "
                       "and marks which bins would be shown on a card",
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }
    os.makedirs(os.path.dirname(args.out_json), exist_ok=True)
    with open(args.out_json, "w") as f:
        json.dump(doc, f, indent=1)

    lines = [
        "# 24-hour held-out calibration (lookalike engine v1)",
        "",
        f"**Fit:** 27 Nov 2026 births from 18:00 UTC (survivorship-free",
        f"stratum) plus all sampled 28 Nov births. **Test:** sampled 29 Nov",
        f"births - fully out of sample. Each test pool is scored at age",
        f"{QUERY_AGE_H}h with its point-in-time features; the prediction is",
        f"the probability of being dead at the check 24 hours later (age",
        f"{CHECK_AGE_H}h from birth: no trade volume in the preceding 24h,",
        "or price at or below 10% of the peak high).",
        "",
        f"Scored: **{len(scored)}** test pools"
        f" (no candles by age 6h: {no_candles}, launchpad without a fit"
        f" cohort: {no_bin}).",
        "",
        "| predicted bin | N | mean predicted | actual dead | gap (pts) |"
        " actual 95% CI | within 3 pts | shown on card |",
        "|---|---|---|---|---|---|---|---|",
    ]
    for b in bins:
        verdict = ("n/a (N<100)" if b["n"] < MIN_N
                   else ("yes" if b["within_3_points"] else "MISS"))
        lines.append(
            f"| {b['bin'][0]:.2f}-{b['bin'][1]:.2f} | {b['n']} | "
            f"{b['mean_predicted']:.3f} | {b['actual_dead_rate']:.3f} | "
            f"{b['gap_points']:+.1f} | "
            f"[{b['actual_ci95'][0]:.3f}, {b['actual_ci95'][1]:.3f}] | "
            f"{verdict} | "
            f"{'yes' if b['would_be_shown_on_card'] else 'no'} |")
    lines += [
        "",
        f"**Verdict:** {doc['verdict']}. Bins with N >= 100: "
        + ", ".join(f"{b['bin'][0]:.2f}-{b['bin'][1]:.2f} "
                    f"({b['gap_points']:+.1f} pts)"
                    for b in target_bins) + ".",
        "",
        "**Published misses** (bins that missed the 3-point target, with",
        "their real numbers):",
        " ".join(
            f"{b['bin'][0]:.2f}-{b['bin'][1]:.2f} (N={b['n']}, predicted "
            f"{b['mean_predicted']:.2f}, actual {b['actual_dead_rate']:.2f}, "
            f"{b['gap_points']:+.1f} pts)"
            for b in bins
            if b["n"] >= MIN_N and not b["within_3_points"]) or "none - every N>=100 bin is within 3 points.",
        "Misses are published, not hidden. The band shown on the card is",
        "therefore WIDENED to " + doc["widened_band"] + " when the table",
        "says the engine is not calibrated in a region.",
        "",
        f"Brier score: **{doc['brier']}** vs "
        f"{doc['brier_baseline_launchpad_rate']} for the plain launchpad",
        f"base rate (v0-style, no features) - Brier skill "
        f"**{doc['brier_skill_vs_launchpad_rate']}**.",
        "",
        "Predictions from launchpads with fewer than 300 fit pools are",
        "flagged odds_display_hidden (graded here anyway, exactly as the",
        "forward test grades them).",
        "",
        f"Generated {doc['generated_at']}.",
    ]
    with open(args.out_md, "w") as f:
        f.write("\n".join(lines) + "\n")
    print(json.dumps({k: doc[k] for k in
                      ("n_test_scored", "brier", "brier_skill_vs_launchpad_rate")}))
    for b in bins:
        print(f"  bin {b['bin']} N={b['n']} pred={b['mean_predicted']} "
              f"actual={b['actual_dead_rate']} gap={b['gap_points']}pts "
              f"{'OK' if b['within_3_points'] else 'MISS'}")


if __name__ == "__main__":
    main()

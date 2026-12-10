#!/usr/bin/env python3
"""7-day held-out calibration table for the lookalike engine (v1).

Same discipline as the 24-hour held-out check (odds/heldout_24h.py),
applied to the 7-day horizon (dead@7d):

Fit cohort: labelled survivorship-free pools born 27 Nov 2026 from
18:00 UTC through 28 Nov (their launchpads' base rates and neighbour
pools come only from the fit days).
Test cohort: pools born 29 Nov 2026 - fully out of sample; none of them
is in the fit cohort.

For every test pool with candles, the engine scores at age 6h: the
predicted probability of being dead at the 7-day-ahead check (age 6h +
7d = 174h from birth, the same dead definition as everywhere else: no
candle volume in the preceding 24h, or the last complete close at or
below 10% of the peak high). The outcome is only graded when the test
pool's own candles extend past the check (observable outcome).

Because the 7-day outcome needs candles that reach 174h after birth,
the fit and test pools are read from the registry's re-pull files
(day-*-r2026120*.ndjson), which re-captured the 27-29 Nov births while
their full 7-day windows had elapsed. Everything is read from the local
registry SQLite in read-only mode - no live CoinGecko/Helius calls.

Also reports the Brier score and the Brier skill versus the plain
launchpad base rate (the v0 estimator: the fit cohort's dead-at-174h
rate per launchpad, no features).

Outputs docs/heldout-7d.json and docs/heldout-7d.md.

Reproduce with:
  python3 odds/heldout_7d.py            # defaults reproduce the committed
                                        # docs/heldout-7d.{json,md}
"""

import argparse
import calendar
import json
import os
import re
import shlex
import shutil
import sys
import tempfile
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "engine"))
sys.path.insert(0, os.path.join(ROOT, "features"))
import features
import lookalike

QUERY_AGE_H = 6
CHECK_AGE_H = QUERY_AGE_H + 7 * 24
BIN_WIDTH = 0.05
MIN_N = 100
TARGET_BP = 300
TARGET_PTS = TARGET_BP / 10000


def install_pure_function_caches(keepalive):
    """Memoize the pure point-in-time functions the engine calls per
    query (features_at over every candidate, dead_at/reached_multiple
    over every neighbour).

    These functions are pure: their result depends only on (candles,
    birth, ages), so caching returns byte-identical answers - the
    scored odds are exactly what a cold engine would produce, just in
    minutes instead of days. The engine holds each candidate's candle
    list for its lifetime, so ids are stable; candle lists created
    outside the engine (the test pools) must stay referenced for the
    whole run, which is what `keepalive` is for.
    """
    feat_cache = {}
    real_features_at = features.features_at

    def features_at(candles, birth, age_s):
        key = (id(candles), birth, age_s)
        if key not in feat_cache:
            feat_cache[key] = real_features_at(candles, birth, age_s)
        return feat_cache[key]

    dead_cache = {}
    real_dead_at = features.dead_at

    def dead_at(candles, birth, age_s):
        key = (id(candles), birth, age_s)
        if key not in dead_cache:
            dead_cache[key] = real_dead_at(candles, birth, age_s)
        return dead_cache[key]

    reach_cache = {}
    real_reached = features.reached_multiple

    def reached_multiple(candles, birth, from_s, mult, until_s):
        key = (id(candles), birth, from_s, mult, until_s)
        if key not in reach_cache:
            reach_cache[key] = real_reached(candles, birth, from_s,
                                            mult, until_s)
        return reach_cache[key]

    features.features_at = features_at
    features.dead_at = dead_at
    features.reached_multiple = reached_multiple
    return keepalive.append


def wilsonlohi(d, n):
    return features.wilson(d, n)


def parse_window_ts(value, name):
    try:
        ts = calendar.timegm(time.strptime(value, "%Y-%m-%dT%H:%M:%SZ"))
    except ValueError as exc:
        raise ValueError(f"{name} must be an ISO Z timestamp "
                         '(e.g. 2026-11-29T00:00:00Z)') from exc
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts)), ts


def summarize_bins(scored):
    bins = []
    for i in range(0, 20):
        lo_bp, hi_bp = i * 500, (i + 1) * 500
        lo, hi = lo_bp / 10000.0, hi_bp / 10000.0
        rows = [
            r for r in scored
            if lo_bp <= round(r["p"] * 10000) < hi_bp
            or (i == 19 and round(r["p"] * 10000) == 10000)
        ]
        if not rows:
            continue
        n = len(rows)
        mp = sum(r["p"] for r in rows) / n
        dead_cnt = sum(r["actual"] for r in rows)
        pred_bp = sum(round(r["p"] * 10000) for r in rows)
        act = dead_cnt / n
        wlo, whi = wilsonlohi(dead_cnt, n)
        bins.append({
            "bin": [round(lo, 2), round(hi, 2)], "n": n,
            "mean_predicted": round(mp, 4),
            "actual_dead_rate": round(act, 4),
            "gap_points": round((act - mp) * 100, 1),
            "actual_ci95": [round(wlo, 4), round(whi, 4)],
            "within_3_points": abs(dead_cnt * 10000 - pred_bp) <= TARGET_BP * n,
            "would_be_shown_on_card": all(not r["odds_display_hidden"]
                                          for r in rows),
        })
    return bins


def calibration_summary(scored):
    bins = summarize_bins(scored)
    target_bins = [b for b in bins if b["n"] >= MIN_N]
    target_met = bool(target_bins) and all(b["within_3_points"] for b in target_bins)
    if not target_bins:
        verdict_text = f"insufficient data: no predicted bin has N >= {MIN_N}"
    elif target_met:
        verdict_text = f"met: every bin with N >= {MIN_N} sits within 3 points of its prediction"
    else:
        verdict_text = f"missed: at least one bin with N >= {MIN_N} is more than 3 points from its prediction"
    return {
        "bins": bins,
        "target_bins": target_bins,
        "verdict": verdict_text,
        "misses_published": [b for b in bins if not b["within_3_points"]],
    }


DEFAULT_REGISTRY = "/root/long-tail/data/registry.db"
DEFAULT_FIT_FROM = "2026-11-27T18:00:00Z"
DEFAULT_FIT_TO = "2026-11-29T00:00:00Z"
DEFAULT_TEST_FROM = "2026-11-29T00:00:00Z"
DEFAULT_TEST_TO = "2026-11-30T00:00:00Z"
DEFAULT_OUT_JSON = os.path.join(ROOT, "docs", "heldout-7d.json")
DEFAULT_OUT_MD = os.path.join(ROOT, "docs", "heldout-7d.md")
_RUN_TAG_RE = re.compile(r"-r(\d{8}T\d{6})(?:\.|$)")


def _effective_cutoff_ts(obs_end, ohlcv_file=None):
    """Conservative observation cutoff: never exceed batch-start run tag when present."""
    cutoff = calendar.timegm(time.strptime(obs_end, "%Y-%m-%dT%H:%M:%SZ"))
    if ohlcv_file:
        m = _RUN_TAG_RE.search(str(ohlcv_file))
        if m:
            try:
                run_start = calendar.timegm(time.strptime(m.group(1), "%Y%m%dT%H%M%S"))
                cutoff = min(cutoff, run_start)
            except ValueError:
                pass
    return cutoff


def _ensure_parent_dir(path):
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)


def _write_output_pair_atomic(json_path, json_text, md_path, md_text):
    if (os.path.abspath(json_path) == os.path.abspath(md_path) or
            (os.path.exists(json_path) and os.path.exists(md_path) and
             os.path.samefile(json_path, md_path))):
        raise ValueError("JSON and Markdown output paths must be distinct")
    staged = []
    backups = []

    def stage(path, text):
        fd, tmp = tempfile.mkstemp(
            prefix=os.path.basename(path) + ".",
            dir=os.path.dirname(path) or ".",
            text=True,
        )
        try:
            with os.fdopen(fd, "w") as f:
                f.write(text)
                f.flush()
                os.fsync(f.fileno())
        except Exception:
            os.unlink(tmp)
            raise
        try:
            mode = os.stat(path).st_mode & 0o777
        except FileNotFoundError:
            mode = 0o644
        os.chmod(tmp, mode)
        staged.append((tmp, path))

    def backup(path):
        if not os.path.exists(path):
            return (path, None)
        fd, tmp = tempfile.mkstemp(
            prefix=os.path.basename(path) + ".backup.",
            dir=os.path.dirname(path) or ".",
        )
        os.close(fd)
        try:
            shutil.copy2(path, tmp)
        except Exception:
            os.unlink(tmp)
            raise
        return (path, tmp)

    try:
        for path in (json_path, md_path):
            if os.path.isdir(path):
                raise IsADirectoryError(path)
        stage(json_path, json_text)
        stage(md_path, md_text)
        backups.append(backup(json_path))
        backups.append(backup(md_path))

        replaced = []
        try:
            for tmp, path in staged:
                os.replace(tmp, path)
                replaced.append(path)
        except Exception:
            backup_by_path = dict(backups)
            for path in reversed(replaced):
                backup_tmp = backup_by_path[path]
                if backup_tmp is None:
                    if os.path.exists(path):
                        os.unlink(path)
                else:
                    os.replace(backup_tmp, path)
            raise
    finally:
        for tmp, _ in staged:
            if os.path.exists(tmp):
                os.unlink(tmp)
        for _, tmp in backups:
            if tmp and os.path.exists(tmp):
                os.unlink(tmp)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--registry", default=DEFAULT_REGISTRY)
    ap.add_argument("--fit-from", default=DEFAULT_FIT_FROM,
                    help="fit cohort birth window start (inclusive)")
    ap.add_argument("--fit-to", default=DEFAULT_FIT_TO,
                    help="fit cohort birth window end (exclusive)")
    ap.add_argument("--test-from", default=DEFAULT_TEST_FROM,
                    help="test cohort birth window start (inclusive)")
    ap.add_argument("--test-to", default=DEFAULT_TEST_TO,
                    help="test cohort birth window end (exclusive)")
    ap.add_argument("--out-json", default=DEFAULT_OUT_JSON)
    ap.add_argument("--out-md", default=DEFAULT_OUT_MD)
    args = ap.parse_args()

    try:
        args.fit_from, fit_from_ts = parse_window_ts(args.fit_from, "--fit-from")
        args.fit_to, fit_to_ts = parse_window_ts(args.fit_to, "--fit-to")
        args.test_from, test_from_ts = parse_window_ts(args.test_from, "--test-from")
        args.test_to, test_to_ts = parse_window_ts(args.test_to, "--test-to")
    except ValueError as exc:
        sys.exit(str(exc))
    if fit_from_ts >= fit_to_ts:
        sys.exit("--fit-from must be earlier than --fit-to")
    if test_from_ts >= test_to_ts:
        sys.exit("--test-from must be earlier than --test-to")

    # the test day must be entirely out of sample: no fit pool may be
    # born at or after the first test birth
    if fit_to_ts > test_from_ts:
        sys.exit("fit window overlaps the test window: the test day "
                 "must be entirely out of sample")

    keepalive = []
    install_pure_function_caches(keepalive)

    import sqlite3
    con = sqlite3.connect(f"file:{args.registry}?mode=ro", uri=True)
    con.execute("BEGIN")
    fit_rows = con.execute(
        "SELECT address, obs_end, ohlcv_file FROM pool_cohort "
        "WHERE unbiased=1 AND candle_count>0 "
        "AND created_at >= ? AND created_at < ?",
        (args.fit_from, args.fit_to)).fetchall()
    fit_files = sorted({r[2] for r in fit_rows if r[2]})
    fit_meta = {r[0]: (r[1], r[2]) for r in fit_rows}
    if not fit_files or not fit_meta:
        sys.exit("no labelled pools in the fit birth window")
    test_rows = con.execute(
        "SELECT c.address, c.dex, c.created_at, c.obs_end, c.ohlcv_file "
        "FROM pool_cohort c "
        "WHERE c.unbiased=1 "
        "AND c.created_at >= ? AND c.created_at < ? "
        "ORDER BY c.created_at, c.address",
        (args.test_from, args.test_to)).fetchall()
    n_test_births = len(test_rows)
    print(f"fit files: {fit_files}", flush=True)
    print(f"test window {args.test_from} .. {args.test_to}: "
          f"{n_test_births} labelled births", flush=True)

    eng = lookalike.LookalikeEngine(args.registry, unbiased_only=True,
                                    include_files=fit_files, connection=con)
    filtered_pools = []
    filtered_by_dex = {}
    for p in eng.pools:
        if not (fit_from_ts <= p["birth"] < fit_to_ts):
            continue
        meta = fit_meta.get(p["address"])
        if meta is not None:
            p["obs_age"] = min(
                p["obs_age"],
                _effective_cutoff_ts(meta[0], meta[1]) - p["birth"],
            )
        filtered_pools.append(p)
        filtered_by_dex.setdefault(p["dex"], []).append(p)
    eng.pools = filtered_pools
    eng.by_dex = filtered_by_dex
    if not eng.pools:
        sys.exit("no labelled pools remain in the fit birth window after bounds filtering")
    print(f"fit cohort: {len(eng.pools)} pools born "
          f"{args.fit_from} .. {args.fit_to}", flush=True)

    scoring_rows = []
    no_outcome = 0
    for address, dex, created_at, obs_end, ohlcv_file in test_rows:
        birth = calendar.timegm(time.strptime(created_at, "%Y-%m-%dT%H:%M:%SZ"))
        obs_age = _effective_cutoff_ts(obs_end, ohlcv_file) - birth
        if obs_age < CHECK_AGE_H * 3600:
            no_outcome += 1  # 7-day outcome not yet observable
            continue
        candles = con.execute(
            "SELECT ts, open, high, low, close, volume FROM ohlcv_candles "
            "WHERE pool_address=? ORDER BY ts", (address,)).fetchall()
        keepalive.append(candles)
        scoring_rows.append((address, dex, birth, candles))
    con.close()

    # v0-style baseline: the fit cohort's dead-at-check rate per launchpad
    # (pools featurizable at the query age with the outcome observable -
    # the same population the engine's 7-day neighbours come from)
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
        print(f"  baseline {k}: dead@{CHECK_AGE_H}h {d/n:.4f} N={n}",
              flush=True)

    t0 = time.time()
    scored = []
    no_candles = 0
    no_bin = 0
    for i, (address, dex, birth, candles) in enumerate(scoring_rows):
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
        o = res["odds"]["dead_7d"]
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
        if (i + 1) % 500 == 0:
            r = (i + 1) / (time.time() - t0)
            print(f"  {i + 1}/{len(scoring_rows)} outcome-observable births, "
                  f"{len(scored)} scored ({r:.1f}/s)", flush=True)
    print(f"scored {len(scored)} test pools in {time.time()-t0:.0f}s "
          f"(no candles at {QUERY_AGE_H}h: {no_candles}, "
          f"no cohort bin: {no_bin}, outcome not observable: {no_outcome})",
          flush=True)
    # bins of 5 points (integer basis points prevent float precision drift at 0.70/0.85/0.95)
    summary = calibration_summary(scored)
    bins = summary["bins"]
    target_bins = summary["target_bins"]
    verdict_text = summary["verdict"]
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

    repro_parts = ["python3", "odds/heldout_7d.py"]
    for flag, val, dflt in (
        ("--registry", args.registry, DEFAULT_REGISTRY),
        ("--fit-from", args.fit_from, DEFAULT_FIT_FROM),
        ("--fit-to", args.fit_to, DEFAULT_FIT_TO),
        ("--test-from", args.test_from, DEFAULT_TEST_FROM),
        ("--test-to", args.test_to, DEFAULT_TEST_TO),
        ("--out-json", args.out_json, DEFAULT_OUT_JSON),
        ("--out-md", args.out_md, DEFAULT_OUT_MD),
    ):
        if val != dflt:
            repro_parts.extend([flag, shlex.quote(str(val))])
    repro_cmd = " ".join(repro_parts)
    fit_desc = f"{args.fit_from} .. {args.fit_to} (survivorship-free stratum)"
    test_desc = f"{args.test_from} .. {args.test_to} (out of sample)"
    doc = {
        "model": "lookalike-v1",
        "test": "7-day held-out calibration",
        "fit_cohort": fit_desc,
        "test_cohort": test_desc,
        "fit_window": [args.fit_from, args.fit_to],
        "test_window": [args.test_from, args.test_to],
        "fit_files": fit_files,
        "query_age_hours": QUERY_AGE_H,
        "check_age_hours": CHECK_AGE_H,
        "prediction": "p_dead at the 7-day-ahead check "
                      f"(age {QUERY_AGE_H}h + 7d = {CHECK_AGE_H}h from birth)",
        "n_test_births": n_test_births,
        "n_test_scored": len(scored),
        "n_no_candles_at_6h": no_candles,
        "n_no_cohort_bin": no_bin,
        "n_outcome_not_observable": no_outcome,
        "bin_width": BIN_WIDTH,
        "target": f"every bin with N >= {MIN_N} within "
                  f"{int(TARGET_PTS*100)} points of its prediction",
        "verdict": verdict_text,
        "misses_published": summary["misses_published"],
        "baseline_launchpad_rates": {k: {"dead": d, "n": n,
                                         "rate": round(d / n, 4)}
                                     for k, (d, n) in base.items()},
        "bins": bins,
        "brier": brier_out,
        "brier_baseline_launchpad_rate": brier_base_out,
        "brier_skill_vs_launchpad_rate": round(skill, 4) if skill is not None else None,
        "hidden_note": "predictions from launchpads with fewer than 300 "
                       "fit pools are flagged odds_display_hidden; the "
                       "table grades them anyway (as the forward test does) "
                       "and marks which bins would be shown on a card",
        "reproducibility": "read-only from the local registry SQLite "
                           f"({args.registry}); no live "
                           "CoinGecko/Helius calls. Birth lists are "
                           "provable from proofs/registry CSVs; the 7-day "
                           "outcomes need the re-pulled candles "
                           "(day-*-r2026120*.ndjson imports of the same "
                           f"births). Re-run: {repro_cmd}",
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }
    _ensure_parent_dir(args.out_json)
    json_text = json.dumps(doc, indent=1)

    lines = [
        f"# 7-day held-out calibration ({args.test_from} .. {args.test_to}, lookalike engine v1)",
        "",
        f"**Fit:** {args.fit_from} .. {args.fit_to} (survivorship-free stratum). "
        f"**Test:** {args.test_from} .. {args.test_to} -",
        "fully out of sample; none of them is in the fit cohort. Each",
        f"test pool is scored at age {QUERY_AGE_H}h with its point-in-time",
        "features; the prediction is the probability of being dead at",
        f"the check 7 days later (age {CHECK_AGE_H}h from birth: no trade",
        "volume in the preceding 24h, or price at or below 10% of the",
        "peak high). The outcome is graded only when the pool's own",
        "candles extend past the check.",
        "",
        f"Labelled births ({args.test_from} .. {args.test_to}): **{n_test_births}**; scored: "
        f"**{len(scored)}**"
        f" (no candles by age 6h: {no_candles}, no cohort bin: {no_bin},"
        f" 7-day outcome not yet observable: "
        f"{no_outcome}).",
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
        + (", ".join(f"{b['bin'][0]:.2f}-{b['bin'][1]:.2f} "
                     f"({b['gap_points']:+.1f} pts)"
                     for b in target_bins) or "none") + ".",
        "",
        "**Published misses** (every bin outside the 3-point target,",
        "the same list as the JSON's misses_published; bins with N < 100",
        "are advisory only - the target binds at N >= 100):",
        " ".join(
            f"{b['bin'][0]:.2f}-{b['bin'][1]:.2f} (N={b['n']}, predicted "
            f"{b['mean_predicted']:.2f}, actual {b['actual_dead_rate']:.2f}, "
            f"{b['gap_points']:+.1f} pts"
            + ("" if b["n"] >= MIN_N else ", N<100)")
            + ")"
            for b in summary["misses_published"]) or
        "none - every bin is within 3 points.",
        "Misses are published, not hidden.",
        "",
        f"Brier score: **{doc['brier']}** vs "
        f"{doc['brier_baseline_launchpad_rate']} for the plain launchpad",
        "base rate (v0-style, no features) - Brier skill "
        f"**{doc['brier_skill_vs_launchpad_rate']}**.",
        "",
        "Predictions from launchpads with fewer than 300 fit pools are",
        "flagged odds_display_hidden (graded here anyway, exactly as the",
        "forward test grades them).",
        "",
        "Method: identical to the 24-hour held-out check "
        "([docs/heldout-24h.md](heldout-24h.md)) at the 7-day horizon; "
        "computed offline from the local registry (no live API calls). "
        f"Reproduce with `{repro_cmd}`.",
        "",
        f"Generated {doc['generated_at']}.",
    ]
    _ensure_parent_dir(args.out_md)
    _write_output_pair_atomic(args.out_json, json_text,
                              args.out_md, "\n".join(lines) + "\n")
    print(json.dumps({k: doc[k] for k in
                      ("n_test_scored", "brier", "brier_skill_vs_launchpad_rate")}))
    for b in bins:
        print(f"  bin {b['bin']} N={b['n']} pred={b['mean_predicted']} "
              f"actual={b['actual_dead_rate']} gap={b['gap_points']}pts "
              f"{'OK' if b['within_3_points'] else 'MISS'}")


if __name__ == "__main__":
    main()

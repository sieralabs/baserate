#!/usr/bin/env python3
"""Life curve, median price path and exit check for a launchpad's cohort.

The odds card answers "how many lookalikes died". Three neighbouring
facts make the card readable, all from the same point-in-time candles the
engine uses (features.complete_by), over the launchpad's whole
survivorship-free cohort - NOT the 500 nearest. The card labels them as
the full cohort so the numbers are never confused.

  life       share of the labelled pools still trading past each age
             from birth. Robust (every pool counts) and the launchpad's
             real base rate: most pools print one candle and stop.
  price      median price path, as a multiple of the first-trade price
             (the base of the engine's price multiple), over the pools
             that printed a trade in each hour.
  exit_check of the pools that traded in the hour before the query
             pool's age, the share that traded again in the next exit_h
             hours, and how far the printed prices of the entry set fell.

Why price is not the headline: a dead pool keeps its last print forever,
so an unconditional "median exit value" is a 1.0 line that reads as
risk-free. Death here is quiet, not a crash - the pool stops trading and
there is no counterparty - so the card reports the trading state and,
separately, how far the prints that did move fell.

No look-ahead: hour h uses only candles complete by h. Every statistic
looks a fixed number of hours ahead and uses only pools observed that
far, so a pool's numbers never depend on how long its candle pull ran,
and a pool censored before a horizon is left out, never counted as
stopped.

A trade is a bucket with volume. The cohort mixes hourly pulls (a bucket
only for hours that traded) and 15-minute pulls that also list every
empty interval inside the trading span; the bucket length is inferred
per pool (features.bucket_sec) and empty buckets never count as trades.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                "..", "features"))
import features  # noqa: E402

HOUR = 3600
LIFE_LOOK_AHEAD_H = 24      # "still trading past h" looks this far past the last h shown
MIN_EXIT_ENTRIES = 20
MIN_PATH_SAMPLES = 30
EMPTY = (None, None, None)


def hourly_series(candles, birth_ts, obs_age_s, max_h=168, bucket=None):
    """[(close, end_offset_s, first_open)] for each age hour 0..H.

    Index h holds the last traded candle (volume > 0) complete by
    birth + h*HOUR: its close, the offset at which it ended relative to
    birth, and the open of the pool's first traded candle (the base of
    the engine's price multiple); (None, None, None) before the first
    trade. H = min(obs_age_hours, max_h). bucket defaults to the candle
    list's own bucket length (hourly or 15-minute).
    """
    if bucket is None:
        bucket = features.bucket_sec(candles)
    H = min(int(obs_age_s // HOUR), max_h)
    out = [EMPTY] * (H + 1)
    i, n = 0, len(candles)
    close = end = first_open = None
    for h in range(H + 1):
        edge = birth_ts + h * HOUR
        while i < n and candles[i][0] + bucket <= edge:
            c = candles[i]
            if c[5] > 0:
                if first_open is None and c[1] > 0:
                    first_open = c[1]
                close, end = c[4], c[0] + bucket - birth_ts
            i += 1
        out[h] = (close, end, first_open)
    return out


def population(engine, launchpad, max_h=168):
    """Hour-indexed series for every cohort pool of one launchpad."""
    return [hourly_series(p["candles"], p["birth"], p["obs_age"], max_h)
            for p in engine.by_dex.get(launchpad, [])]


def _quantile(sorted_vals, q):
    n = len(sorted_vals)
    if n == 0:
        return None
    pos = (n - 1) * q
    lo = int(pos)
    hi = min(lo + 1, n - 1)
    frac = pos - lo
    return sorted_vals[lo] * (1 - frac) + sorted_vals[hi] * frac


def _r3(x):
    return None if x is None else round(x, 3)


def traded_in_hour(series, h):
    """True if a traded candle ended in (h-1, h]: the pool printed a
    trade in the hour ending at age h."""
    if h < 1 or h >= len(series):
        return False
    end = series[h][1]
    return end is not None and end > (h - 1) * HOUR


def cohort_life(pop, horizon=48, look_ahead=LIFE_LOOK_AHEAD_H):
    """Share of labelled pools still trading past each age, from birth.

    A pool counts as trading past age h if it printed a trade ending at
    or after h hours, looking no further than horizon + look_ahead hours.
    Only pools observed that far count, so the curve never depends on how
    long a pool's candle pull ran. Monotone by construction.
    """
    cap = horizon + look_ahead
    obs = [s for s in pop if len(s) - 1 >= cap]
    if not obs:
        return {"n_pools": 0, "points": []}
    n = len(obs)
    ends = [s[cap][1] for s in obs if s[cap][1] is not None]
    if not ends:
        return {"n_pools": n, "points": []}
    hmax = min(horizon, int(max(ends) // HOUR))
    points = []
    for h in range(1, hmax + 1):
        alive = sum(1 for e in ends if e >= h * HOUR)
        points.append({"h": h, "alive": round(alive / n, 4),
                       "n_alive": alive})
    return {"n_pools": n, "points": points}


def exit_check(pop, age_h, exit_h=24):
    """Trading state over the exit_h hours after age A.

    Entry set: every pool that printed a trade in the hour ending at
    hour a = floor(A) and whose candles reach a + exit_h (a censored pool
    is left out, not counted as stopped). For each, whether it traded
    again in (a, a + exit_h] - the complement of the engine's "quiet"
    death - and where its last print by a + exit_h sat against the entry
    price. In this market most deaths are quiet, not crashes: a pool that
    stops trading keeps its last print, so a median price over the entry
    set is a tautology; the trading state is what means something.
    """
    a = int(age_h)
    # truncated, not rounded: 5.9996 must not read 6.0 beside entry hour 5
    base = {"age_hours": int(age_h * 1000) / 1000, "entry_hour": a,
            "n_entry": 0, "exit": None}
    if a < 1:
        return base
    vals, trading = [], 0
    for series in pop:
        if a + exit_h >= len(series) or not traded_in_hour(series, a):
            continue
        entry = series[a][0]
        if entry is None or entry <= 0:
            continue
        later_close, later_end, _ = series[a + exit_h]
        if later_end is not None and later_end > a * HOUR:
            trading += 1
        vals.append(later_close / entry)
    n_entry = len(vals)
    base["n_entry"] = n_entry
    if n_entry < MIN_EXIT_ENTRIES:
        return base
    below10 = sum(1 for v in vals if v <= 0.1)
    below50 = sum(1 for v in vals if v <= 0.5)
    base["exit"] = {
        "horizon_h": exit_h,
        "n_trading": trading,
        "n_below_10pct": below10,
        "n_below_50pct": below50,
        "share_trading": round(trading / n_entry, 4),
        "share_below_10pct": round(below10 / n_entry, 3),
        "share_below_50pct": round(below50 / n_entry, 3),
    }
    return base


def median_price_path(pop, horizon=48):
    """Median printed price path of the launchpad's tokens, from birth.

    A pool contributes at age h only if it printed a trade in the hour
    ending at h - a live tape, not a frozen last print - valued as a
    multiple of its first-trade price (the open of its first traded
    candle, the same base as the engine's price multiple). The trade gate
    is what keeps the median from collapsing to 1.0 on the many pools
    that died in their first hour and never printed again. The sample
    thins with age (the life curve shows how fast); the path stops where
    fewer than 30 pools traded. IQR band; h uses only candles complete
    by h.
    """
    if not pop:
        return {"n_pools": 0, "points": []}
    samples = [[] for _ in range(horizon + 1)]
    for series in pop:
        for h in range(1, min(horizon, len(series) - 1) + 1):
            close, _end, first_open = series[h]
            if not traded_in_hour(series, h):
                continue
            if close is not None and close > 0 and first_open:
                samples[h].append(close / first_open)
    points = []
    for h in range(1, horizon + 1):
        v = sorted(samples[h])
        if len(v) < MIN_PATH_SAMPLES:
            break
        points.append({
            "h": h,
            "p50": _r3(_quantile(v, 0.5)),
            "p25": _r3(_quantile(v, 0.25)),
            "p75": _r3(_quantile(v, 0.75)),
            "n": len(v),
        })
    return {"n_pools": len(pop), "points": points}


def query_traded_in_hour(candles, birth_ts, age_s):
    """Did the query pool itself print a trade in the hour ending at
    floor(age)? The exit check only compares like with like."""
    a = int(age_s // HOUR)
    if a < 1:
        return False
    return traded_in_hour(hourly_series(candles, birth_ts, age_s), a)

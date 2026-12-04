#!/usr/bin/env python3
"""Life curve, median price path and exit check for a launchpad's cohort.

The odds card answers "how many lookalikes died". Three neighbouring
facts make the card readable, all from the same point-in-time candles the
engine uses (features.complete_by), over the launchpad's whole
survivorship-free cohort - NOT the 500 nearest. The card labels them as
the full cohort so the numbers are never confused.

  life       share of all labelled pools still trading at each age from
             birth. Robust (every pool counts) and the launchpad's real
             base rate: most pools print one candle and stop.
  price      median price path, as a multiple of the first print, over
             the pools that printed a trade in each hour.
  exit_check of the pools still trading at the query pool's age, the
             share still trading exit_h hours later, and how far the
             printed prices of the entry set fell.

Why price is not the headline: a dead pool keeps its last print forever,
so an unconditional "median exit value" is a 1.0 line that reads as
risk-free. Death here is quiet, not a crash - the pool stops trading and
there is no counterparty - so the card reports the trading state and,
separately, how far the prints that did move fell.

No look-ahead: hour h uses only candles complete by h, and a pool's path
is censored where its candle pull ended. Never guessed.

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


def hourly_series(candles, birth_ts, obs_age_s, max_h=168, bucket=None):
    """[(close, end_offset_s)] for each age hour 0..H.

    Index h holds the last traded candle (volume > 0) complete by
    birth + h*HOUR: its close and the offset at which that candle ended
    relative to birth, or (None, None) before the pool's first trade.
    H = min(obs_age_hours, max_h). bucket defaults to the candle list's
    own bucket length (hourly or 15-minute).
    """
    if bucket is None:
        bucket = features.bucket_sec(candles)
    H = min(int(obs_age_s // HOUR), max_h)
    out = [(None, None)] * (H + 1)
    i, last, n = 0, (None, None), len(candles)
    for h in range(H + 1):
        end = birth_ts + h * HOUR
        while i < n and candles[i][0] + bucket <= end:
            if candles[i][5] > 0:
                last = (candles[i][4], candles[i][0] + bucket - birth_ts)
            i += 1
        out[h] = last
    return out


def population(engine, launchpad, max_h=168):
    """Hour-indexed series for every cohort pool of one launchpad."""
    return [hourly_series(p["candles"], p["birth"], p["obs_age"], max_h)
            for p in engine.by_dex.get(launchpad, [])]


def _last_end(series):
    """Offset (s) at which the pool's last complete traded candle ended."""
    for close, end in reversed(series):
        if close is not None and end is not None:
            return end
    return None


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
    _close, end = series[h]
    return end is not None and end > (h - 1) * HOUR


def cohort_life(pop, horizon=48):
    """Share of labelled pools still trading by each age, from birth.

    A pool counts as trading at age h if it printed a traded candle ending
    at or after h hours - it had a live market then. Only pools observed
    for the whole horizon count, so a pool whose candle pull ended early
    is never scored as stopped. Monotone by construction, and the same
    rule the exit check uses, so the two never disagree.
    """
    obs = [s for s in pop if len(s) - 1 >= horizon]
    if not obs:
        return {"n_pools": 0, "points": []}
    n = len(obs)
    ends = [e for e in (_last_end(s) for s in obs) if e is not None]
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
    """Trading state exit_h hours after age A, for pools alive at A.

    Entry set: every pool that printed a trade in the hour ending at A
    and whose candles reach A + exit_h (a censored pool is left out, not
    counted as stopped). In this market most deaths are quiet, not
    crashes: a pool that stops trading keeps its last print, so a median
    price over the entry set is a tautology. What means something is the
    trading state - who was still printing trades, and how far the prints
    that did move fell.
    """
    a = int(age_h)
    if a < 1:
        return {"age_hours": age_h, "n_entry": 0, "exit": None}
    vals, trading = [], 0
    n_entry = 0
    for series in pop:
        if a + exit_h >= len(series) or not traded_in_hour(series, a):
            continue
        entry = series[a][0]
        if entry is None or entry <= 0:
            continue
        n_entry += 1
        end_last = _last_end(series)
        if end_last is not None and end_last >= (a + exit_h) * HOUR:
            trading += 1
        h = a + exit_h
        if h >= len(series) or series[h][0] is None:
            continue
        v = series[h][0] / entry
        if v <= 0:
            continue
        vals.append(v)
    if n_entry < 20:
        return {"age_hours": age_h, "n_entry": n_entry, "exit": None}
    return {
        "age_hours": age_h,
        "n_entry": n_entry,
        "exit": {
            "horizon_h": exit_h,
            "n_trading": trading,
            "n_below_10pct": sum(1 for v in vals if v <= 0.1),
            "n_below_50pct": sum(1 for v in vals if v <= 0.5),
            "share_trading": round(trading / n_entry, 4),
            "share_below_10pct": round(sum(1 for v in vals if v <= 0.1)
                                       / n_entry, 3),
            "share_below_50pct": round(sum(1 for v in vals if v <= 0.5)
                                       / n_entry, 3),
        },
    }


def median_price_path(pop, horizon=48):
    """Median printed price path of the launchpad's tokens, from birth.

    A pool contributes at age h only if it printed a trade in the hour
    ending at h - a live tape, not a frozen last print - valued as a
    multiple of the pool's first close. That gate is what keeps the
    median from collapsing to 1.0 on the many pools that died in their
    first hour and never printed again. The sample still thins with age:
    the life curve beside the chart shows how fast. IQR band; h uses only
    candles complete by h.
    """
    if not pop:
        return {"n_pools": 0, "points": []}
    samples = [[] for _ in range(horizon + 1)]
    for series in pop:
        first = next((c for c, _e in series if c is not None and c > 0), None)
        if first is None:
            continue
        for h in range(1, min(horizon, len(series) - 1) + 1):
            if not traded_in_hour(series, h):
                continue
            close = series[h][0]
            if close is not None and close > 0:
                samples[h].append(close / first)
    points = []
    for h in range(1, horizon + 1):
        v = sorted(samples[h])
        if len(v) < 30:
            break
        points.append({
            "h": h,
            "p50": _r3(_quantile(v, 0.5)),
            "p25": _r3(_quantile(v, 0.25)),
            "p75": _r3(_quantile(v, 0.75)),
            "n": len(v),
        })
    return {"n_pools": len(pop), "points": points}

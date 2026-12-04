#!/usr/bin/env python3
"""Point-in-time features and outcomes from hourly candles (no look-ahead).

Everything in this module answers one question: given a pool's hourly
candles and an age A, what could an observer know at age A - and nothing
after it?

Information set at age A ("complete candles"):
  hourly USD buckets from CoinGecko; a bucket exists only for hours with
  trades. Only buckets COMPLETE by age A (bucket end <= birth + A) are used.
  The in-progress bucket is ignored so that features computed from
  historical candles match features computed for a live pool at the same
  age (a live observer would see the in-progress bucket; we deliberately
  drop it everywhere).

Features (age A, launchpad, graduation are recorded alongside):
  age_hours          A (identical for every candidate scored at the same
                     query age, so it is not a distance feature)
  cum_volume_usd     sum of volume over complete candles
  vol_last_1h        volume of complete candles overlapping the hour before
                     age A (bucket start > birth + A - 2h)
  vol_last_6h        volume of complete candles overlapping the 6 hours
                     before age A (bucket start > birth + A - 7h)
  price_multiple     close of the last complete candle / open of the first
                     complete candle (price multiple since first trade)
  drawdown           1 - close(last complete candle) / max(high of complete
                     candles); 0 = at the peak
  traded_hours       count of complete candles with volume > 0
  launchpad         the pool's DEX (candidate filter, not a distance feature)

Omitted on purpose (cannot be computed point-in-time from stored data):
  graduation status  hourly candles carry no graduation field, and a
                     pump.fun pool that graduates migrates to a NEW pool
                     address (a PumpSwap pool), so graduation is not
                     observable for the same address from candles; the
                     registry does not record it. Never faked.
  unique wallets, sell share, sniper share: need the trades-in-range
  endpoint per pool and per age; not pulled for the cohort. Never faked.

Outcomes (from the same candles; checked only when fully observable):
  dead at age X   no candle volume overlapping the 24 hours before age X,
                  or the close of the last candle complete by X is at or
                  below 10% of the maximum high to date (same definition as
                  the published v0 odds)
  reached Mx      max high over candles complete by age X >= M x the first
                  candle's open

Censoring: an outcome at age X is observable only if X <= obs_end_age
(the pool's age when its candles were pulled). Outcome horizons that have
not fully elapsed are never guessed: the caller hides them.
"""

import math

HOUR = 3600
DAY = 86400


def parse_candles(raw):
    """Return [(ts, open, high, low, close, volume)], ascending by ts."""
    out = []
    for c in raw:
        try:
            out.append((int(c[0]), float(c[1]), float(c[2]), float(c[3]),
                        float(c[4]), float(c[5])))
        except (TypeError, ValueError, IndexError):
            continue
    out.sort(key=lambda x: x[0])
    return out


def complete_by(candles, birth_ts, age_s):
    """Candles whose bucket ends at or before age A (the observable set)."""
    end = birth_ts + age_s
    return [c for c in candles if c[0] + HOUR <= end]


def features_at(candles, birth_ts, age_s):
    """Point-in-time feature vector at age A, or None if not computable.

    Returns None when no candle is complete by age A (the pool has no
    observable trading history yet at that age).
    """
    comp = complete_by(candles, birth_ts, age_s)
    if not comp:
        return None
    end = birth_ts + age_s
    first_open = comp[0][1]
    last_close = comp[-1][4]
    peak = max(c[2] for c in comp)
    vol_1h = sum(c[5] for c in comp if c[0] > end - 2 * HOUR)
    vol_6h = sum(c[5] for c in comp if c[0] > end - 7 * HOUR)
    traded = sum(1 for c in comp if c[5] > 0)
    if first_open <= 0:
        return None
    return {
        "age_hours": age_s / HOUR,
        "cum_volume_usd": sum(c[5] for c in comp),
        "vol_last_1h": vol_1h,
        "vol_last_6h": vol_6h,
        "price_multiple": last_close / first_open,
        "drawdown": 1.0 - (last_close / peak if peak > 0 else 1.0),
        "traded_hours": traded,
    }


def dead_at(candles, birth_ts, age_s):
    """Dead at the age-A check (same definition as the published v0 odds).

    quiet: no candle volume overlapping the 24 hours before the check
    crash: close of the last candle complete by the check <= 10% of the
           maximum high to date
    dead = quiet or crash.
    """
    T = birth_ts + age_s
    lo = T - DAY
    quiet = not any(c[5] > 0 and c[0] < T and c[0] + HOUR > lo
                    for c in candles)
    if quiet:
        return True
    complete = [c for c in candles if c[0] + HOUR <= T]
    if not complete:
        return False
    last_close = complete[-1][4]
    peak = max(c[2] for c in complete)
    return last_close <= 0.1 * peak


def reached_multiple(candles, birth_ts, from_age_s, multiple, until_age_s):
    """Reached `multiple` x the first open between age from_age_s and
    until_age_s, judged only on candles complete by until_age_s.

    Returns True/False, or None when until_age_s is not observable.
    The caller must check observability (until_age_s <= obs_end_age).
    """
    hi = birth_ts + until_age_s
    lo = birth_ts + from_age_s
    complete = [c for c in candles
                if c[0] + HOUR <= hi and c[0] + HOUR > lo]
    if not complete:
        return False
    first_open = next((c[1] for c in candles if c[1] > 0), None)
    if first_open is None:
        return None
    return any(c[2] >= multiple * first_open for c in complete)


def wilson(p, n, z=1.96):
    """Wilson 95% score interval for p successes out of n."""
    if n == 0:
        return (0.0, 1.0)
    phat = p / n
    denom = 1 + z * z / n
    centre = (phat + z * z / (2 * n)) / denom
    half = z * math.sqrt(phat * (1 - phat) / n + z * z / (4 * n * n)) / denom
    return (max(0.0, centre - half), min(1.0, centre + half))

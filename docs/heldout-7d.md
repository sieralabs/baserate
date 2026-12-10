# 7-day held-out calibration (2026-11-29T00:00:00Z .. 2026-11-30T00:00:00Z, lookalike engine v1)

**Fit:** 2026-11-27T18:00:00Z .. 2026-11-29T00:00:00Z (survivorship-free stratum). **Test:** 2026-11-29T00:00:00Z .. 2026-11-30T00:00:00Z -
fully out of sample; none of them is in the fit cohort. Each
test pool is scored at age 6h with its point-in-time
features; the prediction is the probability of being dead at
the check 7 days later (age 174h from birth: no trade
volume in the preceding 24h, or price at or below 10% of the
peak high). The outcome is graded only when the pool's own
candles extend past the check.

Labelled births (2026-11-29T00:00:00Z .. 2026-11-30T00:00:00Z): **14545**; scored: **13464** (no candles by age 6h: 29, no candles at all: 22, no cohort bin: 0, 7-day outcome not yet observable: 1030).

| predicted bin | N | mean predicted | actual dead | gap (pts) | actual 95% CI | within 3 pts | shown on card |
|---|---|---|---|---|---|---|---|
| 0.70-0.75 | 23 | 0.714 | 0.957 | +24.2 | [0.790, 0.992] | n/a (N<100) | no |
| 0.75-0.80 | 54 | 0.798 | 0.833 | +3.5 | [0.713, 0.910] | n/a (N<100) | no |
| 0.85-0.90 | 152 | 0.883 | 0.921 | +3.8 | [0.867, 0.954] | MISS | no |
| 0.90-0.95 | 433 | 0.932 | 0.947 | +1.4 | [0.922, 0.964] | yes | no |
| 0.95-1.00 | 12802 | 0.996 | 0.993 | -0.3 | [0.992, 0.995] | yes | no |

**Verdict:** missed: at least one bin with N >= 100 is more than 3 points from its prediction. Bins with N >= 100: 0.85-0.90 (+3.8 pts), 0.90-0.95 (+1.4 pts), 0.95-1.00 (-0.3 pts).

**Published misses** (every bin outside the 3-point target,
the same list as the JSON's misses_published; bins with N < 100
are advisory only - the target binds at N >= 100):
0.70-0.75 (N=23, predicted 0.71, actual 0.96, +24.2 pts, N<100) 0.75-0.80 (N=54, predicted 0.80, actual 0.83, +3.5 pts, N<100) 0.85-0.90 (N=152, predicted 0.88, actual 0.92, +3.8 pts)
Misses are published, not hidden.

Brier score: **0.00942** vs 0.00956 for the plain launchpad
base rate (v0-style, no features) - Brier skill **0.0149**.

Predictions from launchpads with fewer than 300 fit pools are
flagged odds_display_hidden (graded here anyway, exactly as the
forward test grades them).

Method: identical to the 24-hour held-out check ([docs/heldout-24h.md](heldout-24h.md)) at the 7-day horizon; computed offline from the local registry (no live API calls). Reproduce with `python3 odds/heldout_7d.py`.

Generated 2026-12-10T11:58:49Z.

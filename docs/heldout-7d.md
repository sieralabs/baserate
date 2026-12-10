# 7-day held-out calibration (lookalike engine v1)

**Fit:** 27 Nov 2026 births from 18:00 UTC (survivorship-free
stratum) through 28 Nov births. **Test:** 29 Nov 2026 births -
fully out of sample; none of them is in the fit cohort. Each
test pool is scored at age 6h with its point-in-time
features; the prediction is the probability of being dead at
the check 7 days later (age 174h from birth: no trade
volume in the preceding 24h, or price at or below 10% of the
peak high). The outcome is graded only when the pool's own
candles extend past the check.

Labelled 29 Nov births: **14523**; scored: **13464** (no candles by age 6h: 29, launchpad without a fit cohort: 0, 7-day outcome not yet observable: 1030).

| predicted bin | N | mean predicted | actual dead | gap (pts) | actual 95% CI | within 3 pts | shown on card |
|---|---|---|---|---|---|---|---|
| 0.70-0.75 | 23 | 0.714 | 0.957 | +24.2 | [0.790, 0.992] | n/a (N<100) | no |
| 0.75-0.80 | 54 | 0.798 | 0.833 | +3.5 | [0.713, 0.910] | n/a (N<100) | no |
| 0.85-0.90 | 152 | 0.883 | 0.921 | +3.8 | [0.867, 0.954] | MISS | no |
| 0.90-0.95 | 469 | 0.934 | 0.940 | +0.6 | [0.915, 0.958] | yes | no |
| 0.95-1.00 | 12766 | 0.996 | 0.994 | -0.2 | [0.992, 0.995] | yes | no |

**Verdict:** missed: at least one bin with N >= 100 is more than 3 points from its prediction. Bins with N >= 100: 0.85-0.90 (+3.8 pts), 0.90-0.95 (+0.6 pts), 0.95-1.00 (-0.2 pts).

**Published misses** (bins that missed the 3-point target, with
their real numbers):
0.85-0.90 (N=152, predicted 0.88, actual 0.92, +3.8 pts)
Misses are published, not hidden.

Brier score: **0.00942** vs 0.00956 for the plain launchpad
base rate (v0-style, no features) - Brier skill **0.0149**.

Predictions from launchpads with fewer than 300 fit pools are
flagged odds_display_hidden (graded here anyway, exactly as the
forward test grades them).

Method: identical to the 24-hour held-out check ([docs/heldout-24h.md](heldout-24h.md)) at the 7-day horizon; computed offline from the local registry (no live API calls). Reproduce with `python3 odds/heldout_7d.py`.

Generated 2026-12-10T08:47:16Z.

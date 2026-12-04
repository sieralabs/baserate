# 24-hour held-out calibration (lookalike engine v1)

**Fit:** 27 Nov 2026 births from 18:00 UTC (survivorship-free
stratum) plus all sampled 28 Nov births. **Test:** sampled 29 Nov
births - fully out of sample. Each test pool is scored at age
6h with its point-in-time features; the prediction is
the probability of being dead at the check 24 hours later (age
30h from birth: no trade volume in the preceding 24h,
or price at or below 10% of the peak high).

Scored: **1483** test pools (no candles by age 6h: 2, launchpad without a fit cohort: 3).

| predicted bin | N | mean predicted | actual dead | gap (pts) | actual 95% CI | within 3 pts | shown on card |
|---|---|---|---|---|---|---|---|
| 0.50-0.55 | 3 | 0.500 | 0.333 | -16.7 | [0.061, 0.792] | n/a (N<100) | no |
| 0.55-0.60 | 1 | 0.600 | 0.000 | -60.0 | [0.000, 0.793] | n/a (N<100) | no |
| 0.65-0.70 | 1 | 0.667 | 1.000 | +33.3 | [0.206, 1.000] | n/a (N<100) | no |
| 0.70-0.75 | 14 | 0.741 | 0.214 | -52.7 | [0.076, 0.476] | n/a (N<100) | yes |
| 0.75-0.80 | 86 | 0.785 | 0.605 | -18.1 | [0.499, 0.701] | n/a (N<100) | yes |
| 0.80-0.85 | 138 | 0.832 | 0.841 | +0.9 | [0.770, 0.892] | yes | no |
| 0.85-0.90 | 95 | 0.882 | 0.916 | +3.3 | [0.843, 0.957] | n/a (N<100) | no |
| 0.90-0.95 | 480 | 0.937 | 0.917 | -2.0 | [0.888, 0.938] | yes | no |
| 0.95-1.00 | 665 | 0.978 | 0.974 | -0.4 | [0.959, 0.984] | yes | no |

**Verdict:** met: every bin with N >= 100 sits within 3 points of its prediction. Bins with N >= 100: 0.80-0.85 (+0.9 pts), 0.90-0.95 (-2.0 pts), 0.95-1.00 (-0.4 pts).

**Published misses** (bins that missed the 3-point target, with
their real numbers):
none - every N>=100 bin is within 3 points.
Misses are published, not hidden. The band shown on the card is
therefore WIDENED to predictions below 0.85 overstate death for pools still actively trading at the query age (the 500-neighbour average over a small labelled cohort mixes in quiet pools); until the 6 Dec 20,000-pool pull, predictions below 0.85 carry a +/-20-point band on the card when the table
says the engine is not calibrated in a region.

Brier score: **0.07363** vs 0.08211 for the plain launchpad
base rate (v0-style, no features) - Brier skill **0.1033**.

Predictions from launchpads with fewer than 300 fit pools are
flagged odds_display_hidden (graded here anyway, exactly as the
forward test grades them).

Generated 2026-12-04T13:16:09Z.

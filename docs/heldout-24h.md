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
| 0.80-0.85 | 139 | 0.832 | 0.842 | +1.0 | [0.772, 0.893] | yes | no |
| 0.85-0.90 | 95 | 0.882 | 0.916 | +3.3 | [0.843, 0.957] | n/a (N<100) | no |
| 0.90-0.95 | 490 | 0.936 | 0.918 | -1.8 | [0.891, 0.940] | yes | no |
| 0.95-1.00 | 654 | 0.979 | 0.973 | -0.6 | [0.957, 0.983] | yes | no |

**Verdict:** met: every bin with N >= 100 sits within 3 points of its prediction. Bins with N >= 100: 0.80-0.85 (+1.0 pts), 0.90-0.95 (-1.8 pts), 0.95-1.00 (-0.6 pts).

**Published misses (all below the N = 100 target size):** the
0.70-0.75 and 0.75-0.80 bins overpredict death for pools still
actively trading at the query age (actual 0.21 and 0.60 against
predicted 0.74 and 0.79); the 0.85-0.90 bin (N=95) is +3.3
points. The cause is known and documented: with a small labelled
cohort the 500-neighbour average mixes quiet pools into the
neighbourhoods of active pools. The band is therefore WIDENED:
predictions below 0.85 overstate death for pools still actively trading at the query age (the 500-neighbour average over a small labelled cohort mixes in quiet pools); until the 6 Dec 20,000-pool pull, predictions below 0.85 carry a +/-20-point band on the card.

Brier score: **0.07423** vs 0.08266 for the plain launchpad
base rate (v0-style, no features) - Brier skill **0.1019**.

Predictions from launchpads with fewer than 300 fit pools are
flagged odds_display_hidden (graded here anyway, exactly as the
forward test grades them).

Generated 2026-12-04T02:43:58Z.

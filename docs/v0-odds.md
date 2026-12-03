# v0 odds: launchpad base rates (published 3 Dec 2026, ~21:00 UTC)

Computed from the labelled cohort: 4,992 Solana pools born 27 Nov 2026
(UTC), sampled by birth hour from the birth registry, recorded at birth by
the Base Rate capture before CoinGecko's day-7 drop, with full hourly
candles pulled per pool.

## Survivorship note (read first)

CoinGecko's pool screener drops pools that stopped trading soon after they
turn 7 days old. The sweep captured the full population for births from
27 Nov 18:00 UTC onward, but only survivors of births before that. The v0
headline numbers below are the **unbiased stratum** (births
27 Nov 18:00–24:00 UTC). The full JSON also carries the full-day tables,
which understate death for early births.

## Dead at the 24-hour check, by launchpad (unbiased stratum)

"Dead" = no trade volume in the 24 hours before the check, or price at or
below 10% of the maximum high to date. Wilson 95% interval. Odds are hidden
below N = 300 in the product.

| Launchpad | N | Dead at 24h | 95% CI |
|---|---|---|---|
| pump-fun | 1011 | 22.6% | 20.1% – 25.2% |
| meteora-damm-v2 | 119 | 31.9% | 24.2% – 40.8% |
| pumpswap | 45 | 66.7% | 52.1% – 78.6% |
| meteora-dbc | 42 | 0.0% | 0.0% – 8.4% |
| raydium-launchlab | 16 | 6.2% | 1.1% – 28.3% |
| bags-fm | 3 | 0.0% | 0.0% – 56.1% |
| raydium | 3 | 33.3% | 6.2% – 79.2% |
| stonkfun | 3 | 0.0% | 0.0% – 56.1% |
| meteora | 2 | 0.0% | 0.0% – 65.8% |
| orca | 2 | 0.0% | 0.0% – 65.8% |
| fluxbeam | 1 | 0.0% | 0.0% – 79.3% |
| letsbonk-fun | 1 | 0.0% | 0.0% – 79.3% |

## Reached 2x by 24h (unbiased stratum)

| Launchpad | N | 2x by 24h | 95% CI |
|---|---|---|---|
| pump-fun | 1011 | 25.5% | 22.9% – 28.3% |
| meteora-damm-v2 | 119 | 49.6% | 40.8% – 58.4% |
| pumpswap | 45 | 48.9% | 35.0% – 63.0% |
| meteora-dbc | 42 | 33.3% | 21.0% – 48.4% |
| raydium-launchlab | 16 | 25.0% | 10.2% – 49.5% |
| bags-fm | 3 | 0.0% | 0.0% – 56.1% |
| raydium | 3 | 0.0% | 0.0% – 56.1% |
| stonkfun | 3 | 0.0% | 0.0% – 56.1% |
| meteora | 2 | 0.0% | 0.0% – 65.8% |
| orca | 2 | 0.0% | 0.0% – 65.8% |
| fluxbeam | 1 | 100.0% | 20.6% – 100.0% |
| letsbonk-fun | 1 | 0.0% | 0.0% – 79.3% |

## Age-band transitions (unbiased stratum)

P(dead at the next check | alive at the band start). Used by the forward
logger to score live pools. Only launchpads with N >= 100 are usable at v0.

| Launchpad | Age band | N | p(dead, next check) | 95% CI |
|---|---|---|---|---|
| pump-fun | 1h | 797 | 1.8% | 1.1% – 2.9% |
| pump-fun | 6h | 785 | 0.2% | 0.1% – 0.9% |
| pump-fun | 24h | 783 | 94.4% | 92.5% – 95.8% |

## What this means (example card)

"This token is 3 hours old on pump.fun. Of the 797 pools in our cohort that
were alive at 1 hour, 1.8% (95% CI 1.1–2.9) were dead at the 24-hour check,
and 25.5% reached 2x within 24 hours (N = 1011)."

The v0 model has one feature (launchpad) and age bands. The full lookalike
engine (500 nearest pools, volume and drawdown features, held-out
calibration) arrives with the Day 5-6 build. Every number above carries its
N and interval; nothing is imputed; censored pools are excluded (0 pools had
no candles in this cohort).

Data: CoinGecko Pro API (Analyst). Cohort recorded at birth by this repo's
capture pipeline; candles pulled 3 Dec 2026.

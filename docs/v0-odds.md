# v0 odds: launchpad base rates (updated 4 Dec 2026, ~11:35 UTC)

Computed from the labelled cohort: Solana pools born 27-29 Nov 2026
(UTC), recorded at birth by the Base Rate capture before CoinGecko's
day-7 drop. Candles: hourly for the 27-29 Nov sample pulls, 15-minute
(aggregate=15, include_empty_intervals=true) for the 4 Dec deficit
pull; one shared set of outcome definitions covers both. The 4 Dec
deficit pull added the thin launchpads (every non-pump.fun pool born
in range, oldest first), so all six launchpads now have N >= 500.

## Survivorship note (read first)

CoinGecko's pool screener drops pools that stopped trading soon after they
turn 7 days old. The registry captured the full population for births from
27 Nov 18:00 UTC onward, but only survivors of births before that. The v0
headline numbers below are the **unbiased stratum** (births from
27 Nov 18:00 UTC onward).

## Dead at the 24-hour check, by launchpad (unbiased stratum)

"Dead" = no trade volume in the 24 hours before the check, or price at or
below 10% of the maximum high to date. Wilson 95% interval. Odds are hidden
below N = 300 in the product.

| Launchpad | N | Dead at 24h | 95% CI |
|---|---|---|---|
| meteora-damm-v2 | 537 | 35.6% | 31.6% – 39.7% |
| meteora-dbc | 563 | 1.8% | 1.0% – 3.2% |
| pump-fun | 3419 | 20.1% | 18.8% – 21.5% |
| pumpswap | 554 | 57.2% | 53.1% – 61.3% |
| raydium-launchlab | 586 | 0.7% | 0.3% – 1.7% |
| stonkfun | 508 | 0.4% | 0.1% – 1.4% |

## Reached 2x by 24h (unbiased stratum)

| Launchpad | N | 2x by 24h | 95% CI |
|---|---|---|---|
| meteora-damm-v2 | 537 | 42.8% | 38.7% – 47.0% |
| meteora-dbc | 563 | 29.3% | 25.7% – 33.2% |
| pump-fun | 3419 | 24.1% | 22.7% – 25.5% |
| pumpswap | 554 | 54.9% | 50.7% – 59.0% |
| raydium-launchlab | 586 | 25.9% | 22.6% – 29.6% |
| stonkfun | 508 | 3.5% | 2.2% – 5.5% |

## Age-band transitions (unbiased stratum)

P(dead at the next check | alive at the band start). Only launchpads with
N >= 100 are shown.

| Launchpad | Age band | N | p(dead, next check) | 95% CI |
|---|---|---|---|---|
| meteora-damm-v2 | 1h | 354 | 3.7% | 2.2% – 6.2% |
| meteora-damm-v2 | 24h | 346 | 96.0% | 93.3% – 97.6% |
| meteora-damm-v2 | 6h | 346 | 0.6% | 0.2% – 2.1% |
| meteora-dbc | 1h | 553 | 0.0% | 0.0% – 0.7% |
| meteora-dbc | 24h | 553 | 98.6% | 97.2% – 99.3% |
| meteora-dbc | 6h | 553 | 0.0% | 0.0% – 0.7% |
| pump-fun | 1h | 2760 | 1.2% | 0.9% – 1.7% |
| pump-fun | 24h | 2731 | 94.2% | 93.3% – 95.1% |
| pump-fun | 48h | 157 | 82.8% | 76.1% – 87.9% |
| pump-fun | 6h | 2733 | 0.2% | 0.1% – 0.4% |
| pumpswap | 1h | 288 | 20.5% | 16.2% – 25.5% |
| pumpswap | 24h | 237 | 96.2% | 92.9% – 98.0% |
| pumpswap | 6h | 245 | 7.3% | 4.7% – 11.3% |
| raydium-launchlab | 1h | 582 | 0.2% | 0.0% – 1.0% |
| raydium-launchlab | 24h | 582 | 92.1% | 89.6% – 94.0% |
| raydium-launchlab | 6h | 583 | 0.2% | 0.0% – 1.0% |
| stonkfun | 1h | 504 | 0.2% | 0.0% – 1.1% |
| stonkfun | 24h | 506 | 98.0% | 96.4% – 98.9% |
| stonkfun | 6h | 503 | 0.0% | 0.0% – 0.8% |

## Notes

The v0 model has one feature (launchpad) and age bands. The lookalike
engine (500 nearest pools, point-in-time volume and drawdown features,
per-outcome neighbours observable at the horizon) is the live estimator;
see docs/lookalike-v1.md and docs/heldout-24h.md. Every number above
carries its N and interval; nothing is imputed; censored pools are
excluded (0 pools had no candles at all - dead from birth,
counted as candle-less, never as survivors).

Data: CoinGecko Pro API (Analyst). Cohort recorded at birth by this repo's
capture pipeline; candles pulled 3-4 Dec 2026. Registry proof:
SHA-256 of the full survivorship-free stratum committed to Solana devnet
before its oldest births turned 7 days old (see proofs/).

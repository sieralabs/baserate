# Lookalike engine v1

Given a Solana pool, its launchpad and its current age, the engine finds
the **500 nearest labelled pools in the same launchpad** and reports what
happened to them after that age. Every number carries N and a Wilson 95%
confidence interval. An odd is **hidden** ("insufficient data") when N < 300
- never shown without its sample size.

Example output for a pool at age 6h:

```json
{"launchpad": "pump-fun", "age_hours": 6.0, "age_band": "6h",
 "n_candidates": 1011, "n_neighbors": 500, "k_requested": 500,
 "odds": {
   "dead_next24h": {"status": "ok", "n": 500, "successes": 478,
                    "p": 0.956, "ci95": [0.9322, 0.9712],
                    "odds_display_hidden": false},
   "dead_7d": {"status": "insufficient_data", "n": 0},
   "reached_2x_7d": {"status": "insufficient_data", "n": 0},
   "reached_5x_7d": {"status": "insufficient_data", "n": 0}},
 "estimate_source": "lookalike_v1_same_launchpad"}
```

## Training data

The labelled cohort from the birth registry: pools recorded at birth
(the CoinGecko megafilter lists every Solana pool for its first 7 days,
then drops the ones that stopped trading), with hourly candles pulled
once their outcomes are observable. Only the **survivorship-free
stratum** is used for training: births that were still younger than
7 days when captured, so dead pools count. For the 27 Nov 2026 cohort
this is births from 18:00 UTC onward (1,248 pools; 1,011 pump.fun).

## Point-in-time features (no look-ahead)

All features at age A are computed **only from candles complete by age
A** (`features/features.py`); the in-progress bucket is dropped so
historical and live inputs match:

| feature | definition at age A |
|---|---|
| cumulative volume | sum of volume over complete candles |
| last-1h volume | volume of complete candles overlapping the hour before age A |
| last-6h volume | volume of complete candles overlapping the 6 hours before age A |
| price multiple | close of the last complete candle / open of the first |
| drawdown | 1 - last close / max high over complete candles |
| traded hours | count of complete candles with volume |
| age | A - identical for every candidate, so not a distance feature |
| launchpad | candidate filter, not a distance feature |

Omitted honestly (not computable point-in-time from stored data, never
faked): **graduation status** (hourly candles carry no graduation field,
and a pump.fun pool that graduates migrates to a new pool address);
**unique wallets, sell share, sniper share** (need per-pool
trades-in-range pulls, not yet in the cohort).

## Distance

1. transform: `log1p` of cumulative/last-1h/last-6h volume and traded
   hours; `log` of the price multiple; raw drawdown;
2. each transformed feature becomes its **within-population percentile**
   (fraction of the same-launchpad candidate population strictly below);
   zero-variance features are dropped;
3. distance = Euclidean norm over the percentile vectors;
4. ties broken by pool address - fully deterministic.

Candidates must be **observable at the query age** (their candle data
extends past age A); the query pool itself is excluded. Neighbours are
selected **per outcome**: for each horizon the K nearest are taken among
candidates observable at **A + horizon**, so a censored candidate never
takes a neighbour slot a fully observable candidate could have filled,
and every outcome's denominator is a full K of observable neighbours.
(The distance ordering is shared - percentile ranks are computed once
over all A-observable candidates - so a per-horizon subset keeps the
same nearest pools a fresh K-search on it would return.)

## Outcomes

| odd | definition |
|---|---|
| dead_next24h | dead at age A+24h: no trade volume in the 24h before the check, or price at the check <= 10% of the peak high to date |
| dead_7d | dead at age A+7d |
| reached_2x_7d | high >= 2x the first open between age A and A+7d; neighbours that had already reached 2x by age A are excluded from the denominator (the outcome would be known, not forecast) |
| reached_5x_7d | same at 5x |

**Censoring is honest.** An outcome is graded only on neighbours whose
horizon is fully observable. On the 27 Nov cohort (candles pulled ~6.1
days after birth) the 7-day horizons were censored for most pools; the
daily D+9 pull (each birth day read once at age >= 8 days, from 5 Dec)
extends observation and fills the 7-day horizons in as it goes. Nothing
is extrapolated.

## Cohort test (27 Nov, 100 held-out pools, age 6h)

`tests/test_engine_cohort.py`, full report in
`data/odds/engine-test-27nov.json`:

- pump.fun queries: dead_next24h shown with N=500 and a Wilson 95% CI;
- every rare launchpad (meteora-damm-v2 N=119, pumpswap N=45, ...):
  all odds hidden below N=300, small N reported;
- mean CI width 0.0985 at K=100 vs 0.0369 at K=500 - intervals narrow
  as N grows;
- pools still trading at age 6h get mean p_dead_next24h **0.906** vs
  **0.962** for pools quiet since their birth hour (true cohort rates:
  0.767 vs 0.963) - the features discriminate in the right direction,
  shrunk toward the population mean because K=500 spans about half of
  the 1,011-pool launchpad population. This is the small-cohort
  limitation of v1; the scheduled 20,000-pool labelled cohort makes
  the 500 nearest a thin slice of the population instead of half of it;
- 7-day horizons: honestly censored (insufficient data) on this cohort.

## Usage

```bash
python3 engine/lookalike.py --address <pool> --age-hours 6
python3 engine/lookalike.py --launchpad pump-fun --age-hours 9.4 \
    --birth 2026-12-04T01:23:45Z --candles-json pool.json
```

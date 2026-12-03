# Base Rate

Calibrated survival odds for any Solana token at its current age.

> This token is 9 hours old on PumpSwap. Of the 500 pools most like it at 9
> hours old, 71% were dead 7 days later (95% CI 67 to 75%), 4% reached 2x.

N and the confidence interval are always shown. Odds are hidden when the
cohort has fewer than 300 comparable pools.

## Why this exists

Most screeners and dashboards only show tokens that still trade. CoinGecko's
pool screener lists every new Solana pool for its first 7 days, then drops the
pools that stopped trading. Any survival study that samples pools *after*
day 7 therefore over-represents survivors — it measures the living, not the
cohort. Base Rate fixes this by recording every Solana pool **at birth** and
following each one by address, so dead pools count in the base rates.

## Architecture

```
capture/                     birth registry (every Solana pool, recorded at birth)
  sweep_e2b.py               one-off 7-day backfill sweep; runs inside an E2B
                             sandbox, 5-minute creation windows, oldest first
  sweep_driver.py            drives the sandbox, pulls window batches into SQLite
  capture_daemon.py          persistent capture: every 5 minutes, sweeps the
                             window that just closed (runs under systemd)
  registry.py                SQLite schema + import helpers
ohlcv/
  pull_ohlcv.py              hourly OHLCV for a stratified sample of registry
                             pools (one CoinGecko call per pool, 1000 candles)
odds/
  v0_odds.py                 v0 odds: launchpad-by-age base rates with Wilson
                             95% intervals, from the labelled cohort
forward/
  logger.py                  every 6 hours: score the 50 most-traded pools aged
                             1h..7d, write the prediction JSON, commit its
                             SHA-256 to the Solana devnet Memo program
  memo.py                    devnet Memo sender (solders, public devnet RPC)
```

Data lives outside the repo: SQLite registry, OHLCV NDJSON, forward-test runs.
The CoinGecko API key is read from a file and never logged or committed.

## Outcomes (definitions)

- **dead at the age-A check**: no trade volume in the 24 hours ending at age
  A, or price at the check at or below 10% of the maximum price to date
- **2x by age A**: maximum high up to age A at least 2x the first trade price
- **censoring**: outcomes are computed only for pools whose outcome window
  has fully elapsed; the counts of censored pools are reported, never imputed

Every published number carries its N and a Wilson 95% confidence interval.
If a bin misses or a number is uncertain, the real number is published and
the band widened.

## Forward test

Every 6 hours the logger scores the 50 most-traded pools aged 1 hour to 7
days and writes the SHA-256 of the prediction JSON to the Solana devnet Memo
program *before the outcomes exist*. Each run is later graded against the
same candle-based definitions, so the calibration claim is checkable by
anyone with a CoinGecko key and the signatures on devnet.

## Running

```bash
# birth registry backfill (E2B sandbox, ~1 hour for 7 days)
python3 capture/sweep_driver.py --key-file <coingecko-key-file> \
        --registry <path>/registry.db

# persistent capture (systemd)
systemctl enable --now baserate-capture.service

# labelled cohort + v0 odds
python3 ohlcv/pull_ohlcv.py --day 2026-11-27 --sample 5000
python3 odds/v0_odds.py --ohlcv data/ohlcv/day-2026-11-27.ndjson

# forward logger (systemd timer, every 6 hours)
systemctl enable --now baserate-forward-logger.timer
```

Dependencies: capture and odds scripts use only the Python standard library;
`sweep_driver.py` needs `e2b`, `forward/` needs `solders`
(`pip install -r requirements.txt`).

CoinGecko Pro API (Analyst) supplies the pool data: the pool megafilter,
per-pool hourly OHLCV, and multi-pool snapshots.

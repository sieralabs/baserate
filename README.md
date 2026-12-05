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
                             window that just closed (runs under systemd);
                             stores the full megafilter row (raw_megafilter)
                             and enriches every new pool's birth snapshot
                             from pools/multi (launchpad graduation details,
                             fees, locked liquidity, net buy volume)
  registry.py                SQLite schema + import helpers
ohlcv/
  pull_ohlcv.py              15-minute OHLCV for registry pools (one
                             CoinGecko call per pool, aggregate=15,
                             limit=1000, include_empty_intervals=true:
                             10.4 days of coverage, zero-volume buckets
                             recorded explicitly)
features/
  features.py                point-in-time features and outcomes from candle
                             data (15-minute or hourly) - no look-ahead, only
                             complete buckets
  builder.py                 imports the labelled cohort into the registry DB
                             and builds the feature grid + outcome labels
engine/
  lookalike.py               lookalike engine v1: cohort odds from the 500
                             nearest labelled pools in the same launchpad
ask/
  core.py                    deterministic plain-English cohort questions:
                             fixed-rule parsing, read-only parameterized SQL,
                             grounded aggregate answers with N and Wilson CIs
odds/
  v0_odds.py                 v0 odds: launchpad-by-age base rates with Wilson
                             95% intervals, from the labelled cohort
  heldout_24h.py             24-hour held-out calibration table (fit on births
                             of 27-28 Nov, test on 29 Nov births)
forward/
  logger.py                  every 6 hours: select ~500 pools by quota
                             (top 50 by volume, per launchpad x age band,
                             100 random registry pools), score all four
                             odds with the lookalike engine, grade previous
                             runs, write the prediction JSON, commit its
                             SHA-256 to the Solana devnet Memo program,
                             publish the run JSON to docs/forward/
  grader.py                  grades past runs at +25h (dead_next24h) and
                             +7d+1h (all four odds) with candles - a
                             429-graded "not found" would be ambiguous
  memo.py                    devnet Memo sender (solders, public devnet RPC)
web/
  server.py                  the product card and its JSON API: stdlib HTTP
                             server for /api/score, /api/featured,
                             /api/health, the Solana blink and the static card
  blink.py                   Solana Actions glue: actions.json, mint-to-pool
                             resolution, blink metadata and no-signature
                             action responses built from the same card
  service.py                 builds one card: engine odds + path stats +
                             live CoinGecko candles and pool data
  pathstats.py               life curve, median price path and exit check
                             over the launchpad's labelled cohort
  live.py                    CoinGecko reads (15-minute OHLCV as the forward
                             logger pulls it, pool data, pools/multi) behind
                             a 2-minute on-disk cache and a daily call cap
  static/                    the card: index.html, app.js, app.css,
                             favicon.svg, fonts
bot/
  bot.py                     the Telegram bot (@baserate_solana_bot):
                             stdlib long polling over the Bot API, every
                             reply built by the web card's CardService
  reply.py                   address extraction, mint -> pool resolution,
                             the odds reply text and the error messages
  baserate-bot.service       systemd unit to run the bot as a daemon
proofs/
  registry_proof.py          pre-register the birth registry on devnet: SHA-256
                             over address,created_at,dex of every pool born in
                             scope, one memo per proof, CSV committed so anyone
                             can recompute the hash (daily timer at 00:15 UTC)
  engine_proof.py            pre-register the scored engine config (K, features,
                             distance, age grid, held-out test definition)
                             before any held-out scoring
tests/                       unit + cohort tests (synthetic no-look-ahead
                             checks, stored-vs-raw recomputation, engine
                             behavior, 100 held-out cohort scores, web card
                             server, API and path statistics)
docs/
  v0-odds.md                 published v0 base rates (real data)
  lookalike-v1.md            engine v1: features, distance, outcomes, tests
  heldout-24h.md             24-hour held-out calibration table
  web.md                     web card: what it shows, how a card is built,
                             caching, API reference
  blink.md                   Solana blink: actions.json, metadata, POST action,
                             mint resolution and hiding rules
```

Data lives outside the repo: SQLite registry, OHLCV NDJSON, forward-test runs.
The CoinGecko API key is read from a file and never logged or committed.

## Model

- **v0** — launchpad-by-age base rates from the labelled cohort
  (docs/v0-odds.md).
- **v1** — the lookalike engine: the 500 nearest labelled pools in the
  same launchpad, scored at the pool's exact age with point-in-time
  features, cohort odds with N and a Wilson 95% interval
  (docs/lookalike-v1.md). Odds below N=300 return "insufficient data"
  instead of a number; horizons that have not fully elapsed are
  censored, never extrapolated. The forward logger and the calibration
  table (docs/heldout-24h.md) grade v1 out of sample.

## Outcomes (definitions)

- **dead at the age-A check**: no trade volume in the 24 hours ending at age
  A, or price at the check at or below 10% of the maximum price to date
- **2x by age A**: maximum high up to age A at least 2x the first trade price
- **censoring**: outcomes are computed only for pools whose outcome window
  has fully elapsed; the counts of censored pools are reported, never imputed

Every published number carries its N and a Wilson 95% confidence interval.
If a bin misses or a number is uncertain, the real number is published and
the band widened.

## Survivorship proof (on devnet, before the evidence disappears)

The registry's integrity is only provable if it is hashed *before*
CoinGecko's day-7 screener drop erases the pools that died. Two memos on
the Solana devnet Memo program make that checkable:

- **registry** — `baserate:registry:v1:<first>:<last>:<rows>:<sha256>`:
  SHA-256 over the committed CSV (`proofs/registry/`, one line per pool
  `address,created_at,dex`, sorted). The full survivorship-free stratum
  (births from 27 Nov 2026 18:00 UTC) was committed on 4 Dec 2026, before
  the first of its births turned 7 days old; every UTC day since is
  committed at 00:15 UTC by a systemd timer. Verify with
  `gunzip -c proofs/registry/registry-full.csv.gz | sha256sum` and match
  it against the memo (see `proofs/registry/index.json` for signatures).
  The CSVs are committed gzip-compressed because GitHub's push protection
  false-positives on Solana pool addresses that collide with API-key
  patterns (base58 addresses can start with AKTP/AKLT/...); the hash is
  over the uncompressed bytes.
- **engine** — `baserate:engine:v1:<sha256>`: the scored configuration
  (K, features, transforms, distance, age grid, held-out test-day
  definition), committed before any held-out scoring.

## Forward test

Every 6 hours the logger scores ~500 pools selected by quota - the top 50
by 24h volume, a fixed quota per launchpad x age band (so every launchpad
is covered at every age, not just the high rollers), and 100 random
registry pools as a population check - and writes the SHA-256 of the
prediction JSON to the Solana devnet Memo program *before the outcomes
exist*. All four odds (dead at 24h, dead at 7d, reached 2x, reached 5x)
are pre-registered with N and a Wilson 95% interval, hidden below N=300
on the product card but still graded. Each run is graded at +25 h and
+7 d + 1 h against the same candle-based definitions, so the calibration
claim is checkable by anyone with a CoinGecko key and the signatures on
devnet. Run JSONs and grades are published under docs/forward/.

## Web card

```bash
python3 web/server.py --port 3000    # then open http://127.0.0.1:3000/
```

Paste any Solana pool address, or open `?pool=<address>`. A Solana blink is
also served at `/blink` (action API `/api/blink`): paste a token mint and the
compatible client shows the same dead@24h and 2x cohort odds as a
no-signature action. Reference: docs/blink.md. The card shows
the share of the 500 most similar pools on the same launchpad that were
dead 24 hours after the same age, with N and the Wilson 95% interval (no
number below N=300); the six readings the lookalikes were matched on; the
7-day block, locked until 300 lookalikes have a full week of candles; the
launchpad's life curve and median price path with a "you are here"
marker; an exit check for the next 24 hours; a share PNG; and the API call
behind every number (`GET /api/score?address=<pool>`). Live pools are read
from CoinGecko through a 2-minute on-disk cache and one `pools/multi` call
covers the featured pools: a demo costs a handful of calls per pool on top
of about 700 a day for the background featured refresh, and a daily cap
plus per-client limits bound the spend (behind a reverse proxy, run it
with `--trust-proxy`; never without one). Mobile first, standard library only, no build step. Reference:
docs/web.md.

## Telegram bot

```bash
python3 bot/bot.py --token-file /root/long-tail/telegram-bot-token
# or as a daemon: bot/baserate-bot.service
```

[@baserate_solana_bot](https://t.me/baserate_solana_bot) answers a Solana
mint (or pool) address with the same card the web product builds: dead
at 24 hours and 2x cohort odds of the most similar pools on the same
launchpad, with N and the Wilson 95% interval (hidden below N=300), the
median path summary and the 24-hour exit check. Standard library only,
long polling, no webhook; every reply is built by `web/service.py`, so
the bot adds no odds of its own and no CoinGecko spend beyond the
cached card reads each chat asks for. Reference: docs/bot.md.

## Running

```bash
# birth registry backfill (E2B sandbox, ~1 hour for 7 days)
python3 capture/sweep_driver.py --key-file <coingecko-key-file> \
        --registry <path>/registry.db

# persistent capture (systemd)
systemctl enable --now baserate-capture.service

# labelled cohort + features/outcomes + odds
python3 ohlcv/pull_ohlcv.py --day 2026-11-27 --sample 5000
python3 features/builder.py import --ndjson data/ohlcv/day-2026-11-27.ndjson \
        --obs-end <pull-completion-instant>
python3 features/builder.py build
python3 odds/v0_odds.py --ohlcv data/ohlcv/day-2026-11-27.ndjson

# engine + tests
python3 engine/lookalike.py --address <pool-address> --age-hours 6
python3 tests/test_features.py && python3 tests/test_engine.py
python3 tests/test_web.py

# web card + blink (http://127.0.0.1:3000, action at /api/blink)
python3 web/server.py --port 3000

# held-out calibration table (needs fit + test days imported)
python3 odds/heldout_24h.py

# forward logger (systemd timer, every 6 hours)
systemctl enable --now baserate-forward-logger.timer

# telegram bot (systemd)
systemctl enable --now baserate-bot.service
```

Dependencies: capture, odds and the web card use only the Python standard library;
`sweep_driver.py` needs `e2b`, `forward/` needs `solders`
(`pip install -r requirements.txt`).

CoinGecko Pro API (Analyst) supplies the pool data: the pool megafilter,
per-pool 15-minute OHLCV, and batched multi-pool snapshots
(`pools/multi`, 50 addresses per call).

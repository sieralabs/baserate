# Web card

The product card: paste a Solana pool address, get what happened to the
pools most like it at the same age. One page, one JSON API, Python
standard library only, no build step.

```bash
python3 web/server.py --port 3000
# open http://127.0.0.1:3000/            (opens on a live pool)
#      http://127.0.0.1:3000/?pool=<address>   (any pool, shareable)
```

| flag | default | meaning |
|---|---|---|
| `--host` | `127.0.0.1` | bind address |
| `--port` | `3000` | `0` picks a free port, printed at startup |
| `--registry` | `/root/long-tail/data/registry.db` | birth registry + labelled cohort (opened read-only) |
| `--cache-dir` | `web/cache` | on-disk CoinGecko cache (one JSON file per pool) |
| `--key-file` | `/root/long-tail/coingecko-api-key` | CoinGecko key; without a readable key there are no live reads and the card serves the cohort snapshot |
| `--no-warm` | off | serve at once and build the featured set in the background |

Startup loads the engine (about 0.6 s for 6,225 labelled pools), binds the
port, builds the featured set (about 3-5 s, one `pools/multi` call plus one
candle call per candidate), then serves.

## What the card shows

| block | source | rule |
|---|---|---|
| odds line | lookalike engine (`engine/lookalike.py`) | "X% of the N pools most like this one when it was A old were dead 24 hours later", Wilson 95% CI, N; no number when N < 300 |
| lookalike definition | the engine's features for this pool | the six readings the 500 nearest are matched on (volume so far, last hour, last 6 hours, price multiple since the first trade, drawdown from the peak, hours with trades), each taken at the pool's age |
| 7-day block | engine `dead_7d` | real numbers once 300 lookalikes have a full week of candles after this age; until then the lock and the count |
| life curve | `web/pathstats.py` | share of the launchpad's labelled pools still trading at each age (log scale), with a "you are here" marker |
| median price path | `web/pathstats.py` | median price as a multiple of the first print, over pools that printed a trade in that hour, with the middle half shaded; stops where fewer than 30 pools still trade |
| exit check | `web/pathstats.py` | of the labelled pools that traded in the hour before this age, how many still traded 24 hours later and how many sat below half the entry price |
| header | CoinGecko pool data | price, FDV or market cap, 24h volume; labelled "at birth" when only the registry's first-sighting snapshot is available |
| Share card | browser canvas | a 1200x630 PNG of the odds line, CI, N and the dead definition; the native share sheet on phones, a download elsewhere |
| Show the API | this API | the `curl` for this card and a link to its JSON |

The life curve, price path and exit check describe the launchpad's whole
survivorship-free labelled cohort, not the 500 nearest; the card labels
them that way. They follow the engine's no-look-ahead rule: hour h uses only
candles complete by h, a trade is a bucket with volume (15-minute pulls
list empty intervals too), the bucket length is inferred per pool, and a
pool whose candle pull ends before a horizon is left out instead of being
counted as stopped.

Definitions (shared with the engine, see `docs/lookalike-v1.md`):

- **dead** at a check: no trade in the 24 hours before it, or price at or
  below 10% of the peak so far;
- **lookalikes**: same launchpad, featurized at the query's exact age from
  candles complete by then, percentile-ranked, 500 nearest by Euclidean
  distance, per outcome among pools whose outcome is observable.

## How a card is built

`web/service.py`, `CardService.card(address, age_hours=None, fresh=False)`:

1. **Identity.** The registry row gives the creation time, launchpad and
   name. A pool the registry has never seen is looked up on CoinGecko
   (`/pools/{address}`); its launchpad comes from the `dex` relationship.
2. **Candles.** Hourly OHLCV from CoinGecko
   (`/pools/{address}/ohlcv/hour`, up to 1,000 candles). If the refresh
   fails, the last good copy is used and the card says `data: "cached"`;
   a cohort pool with no live candles uses its stored pull
   (`data: "cohort_snapshot"`).
3. **Age.** The pool is scored at the age its candles cover (`as_of`), never
   later: an old copy knows nothing about the time since, and a bucket that
   was still open when it was read must not pass for a complete one.
   `age=<hours>` scores an earlier age instead.
4. **Odds.** `LookalikeEngine.score(launchpad, age, candles, birth)`.
5. **Path.** `pathstats.cohort_life`, `median_price_path` and `exit_check`
   over the launchpad's cohort (computed once per launchpad and kept).
6. **Market data.** Price, FDV, market cap and 24h volume from CoinGecko
   pool data; the featured set primes it for 40 pools with one
   `pools/multi` call (`capture/cgapi.py`). When CoinGecko is unreachable
   the registry's first-sighting values are shown, flagged
   `market_source: "birth_snapshot"`.

Nothing on the card is estimated in the browser: `web/static/app.js`
formats the numbers the API returns.

## Caching and the CoinGecko budget

| what | lifetime | cost |
|---|---|---|
| candles, per pool | 120 s on disk | 1 call per pool per 2 minutes, at most |
| pool data, per pool | 120 s on disk | 1 call per pool per 2 minutes, at most (0 for featured pools) |
| card, per pool and age minute | 60 s in memory | 0 |
| featured set (6 live pump.fun pools aged 3-14 h: of the 40 with the most volume at first sighting, the busiest by live 24h volume) | rebuilt every 15 minutes | 1 `pools/multi` call + 1 candle call per candidate tried |

Outbound calls are spaced to at most 120 a minute. `/api/*` allows each
client address 120 requests a minute (HTTP 429 beyond). `fresh=1` (the
Rescore button) rebuilds the card at the pool's current age but never
bypasses the 120-second CoinGecko cache, so no client can force paid calls.
Behind a reverse proxy every client shares the proxy's address and
therefore one rate-limit bucket.

## API

All routes are `GET`, return JSON with `Access-Control-Allow-Origin: *`, and
carry `ok: true` or `ok: false` with `error` and `detail`.

### `GET /api/score?address=<pool>[&age=<hours>][&fresh=1]`

One card. `age` (hours, >= 0) scores the pool at an earlier age; it is
clamped to the pool's true age.

```json
{
 "ok": true,
 "generated_at": "2026-12-04T13:41:56Z",
 "pool": {
  "address": "BxRkzBzQdd37t4cqDPBidocZQT5PaKJ6uecjCFx4PZKZ",
  "name": "PQD / DOGE", "symbol": "PQD", "launchpad": "pump-fun",
  "created_at": "2026-12-04T00:52:22Z", "age_hours": 12.8,
  "price_usd": 2.99e-06, "mcap_usd": null, "fdv_usd": 2988.5,
  "vol_h24_usd": 109332.36,
  "market_source": "live", "market_as_of": "2026-12-04T13:40:03Z",
  "in_cohort": false, "data": "live", "as_of": "2026-12-04T13:40:04Z"
 },
 "score": {
  "age_hours": 12.795, "launchpad": "pump-fun", "n_candidates": 3418,
  "features": {"cum_volume_usd": 109332.4, "vol_last_1h": 0.14,
               "vol_last_6h": 457.6, "price_multiple": 0.788,
               "drawdown": 0.894, "traded_hours": 10.0, "age_hours": 12.795},
  "odds": {
   "dead_next24h": {"status": "ok", "n": 500, "successes": 356, "p": 0.712,
                    "ci95": [0.6708, 0.75], "odds_display_hidden": false},
   "dead_7d": {"status": "insufficient_data", "n": 0},
   "reached_2x_7d": {"status": "insufficient_data", "n": 0,
                     "n_excluded_already_reached": 0},
   "reached_5x_7d": {"status": "insufficient_data", "n": 0,
                     "n_excluded_already_reached": 0}
  },
  "estimate_source": "lookalike_v1_same_launchpad"
 },
 "path": {
  "life": {"n_pools": 3419,
           "points": [{"h": 1, "alive": 0.2755, "n_alive": 942}, "..."]},
  "price": {"n_pools": 3419,
            "points": [{"h": 2, "p50": 0.986, "p25": 0.913, "p75": 0.999,
                        "n": 557}, "..."]},
  "exit": {"age_hours": 12.795, "n_entry": 44,
           "exit": {"horizon_h": 24, "n_trading": 20, "n_below_10pct": 0,
                    "n_below_50pct": 3, "share_trading": 0.4545,
                    "share_below_10pct": 0.0, "share_below_50pct": 0.068}}
 },
 "provenance": {"registry_pools": 369255, "cohort_pools": 9969,
                "cohort_unbiased": 6225, "model": "lookalike-v1",
                "engine_doc": "docs/lookalike-v1.md",
                "launchpad_cohort": 3419, "launchpad_known": true}
}
```

- `score` is the engine's contract (`docs/lookalike-v1.md`). Below N = 300
  an odd keeps `n` and `odds_display_hidden: true` but has no `p` or
  `ci95`. A pool the engine cannot score has `score.reason`
  (`no_candles_by_age`: no complete candle yet; `no_candidates`: no labelled
  pool on that launchpad is observable at that age) and `path: null`.
- `pool.data`: `live` (candles read within the last 2 minutes), `cached`
  (an older copy, CoinGecko did not answer) or `cohort_snapshot` (the
  cohort's stored pull). `pool.as_of` is the instant those candles cover.
- `pool.market_source`: `live`, `cached` or `birth_snapshot`;
  `pool.market_as_of` is when those values were read.
- `path.exit.exit` is `null` when fewer than 20 labelled pools traded at
  this age; `path.price.points` stops where fewer than 30 pools traded.

### `GET /api/featured`

`{"ok": true, "items": [<card>, ...], "stale": false}`: up to six live
cards (the chips under the search box), refreshed every 15 minutes. When
no live card can be built (no key, CoinGecko down) the items are cohort
pools scored at 6 hours on their stored candles (`data: "cohort_snapshot"`).
`stale` is true when the set is older than 15 minutes.

### `GET /api/health`

`{"ok": true, "model": "lookalike-v1", "registry_pools": ..., "cohort_pools": ..., "cohort_unbiased": ...}`

### Errors

| status | `error` | when |
|---|---|---|
| 400 | `bad_address` | not 32-44 base58 characters |
| 400 | `bad_age` | `age` is not a finite number of hours >= 0 |
| 404 | `unknown_pool` | not in the registry and unknown to CoinGecko |
| 404 | `not_found` | unknown route or static file |
| 403 | `forbidden` | a static path outside `web/static` |
| 405 | `method_not_allowed` | anything but GET or HEAD |
| 409 | `no_birth` | the pool's creation time is unknown |
| 429 | `rate_limited` | more than 120 API requests a minute from one address |
| 500 | `internal` | an unexpected failure (logged with its trace) |
| 503 | `candles_unavailable` | CoinGecko returned no candles and the pool is not in the cohort |

## Frontend

`web/static/`: `index.html`, `app.js` (vanilla JS, two SVG charts, one
canvas share image), `app.css`, `favicon.svg`, and the Inter, Space Grotesk
and Instrument Serif webfonts. Single column, mobile first, SIERA house
tokens (background `#141416`, text `#f3f5f8`, mint `#5eead4`, lavender
`#d6adf2`, rose `#fb7185` for risk). Checked in headless Chrome at 320 px,
390 px and 1,440 px wide: no horizontal overflow, no text under 11 px.

A live card re-reads itself once a minute while the tab is visible; a
failed background refresh keeps the card on screen. HTML, JS and CSS are
served `Cache-Control: no-cache` so a deploy reaches returning visitors;
fonts are immutable.

## Tests

```bash
python3 tests/test_web.py
```

A throwaway registry with known pool shapes; the real `web/server.py`
started as a subprocess with no key (startup, `/api/health`, the cohort
snapshot from `/api/featured`); the same server in-process with a stub
CoinGecko layer (payload shape, fresh vs birth-snapshot market data, stale
and cohort fallbacks, pools outside the registry, odds hidden below 300,
caching, every error code, static-root escapes, rate limiting, cache
headers); and unit tests of the path statistics (15-minute buckets, empty
intervals, censoring, the 20- and 30-pool floors). No network.

# Web card

The product card: paste a Solana pool address, get what happened to the
pools most like it at the same age. One page, one JSON API, Python
standard library only, no build step.

```bash
python3 web/server.py --port 3000
# open http://127.0.0.1:3000/                  (opens on a live pool)
#      http://127.0.0.1:3000/?pool=<address>   (any pool, shareable)
#      http://127.0.0.1:3000/?pool=<address>&age=6   (that pool as it was at 6 hours)
```

| flag | default | meaning |
|---|---|---|
| `--host` | `127.0.0.1` | bind address |
| `--port` | `3000` | `0` picks a free port, printed at startup |
| `--registry` | `/root/long-tail/data/registry.db` | birth registry + labelled cohort (opened read-only) |
| `--cache-dir` | `web/cache` | on-disk CoinGecko cache (one JSON file per pool) |
| `--key-file` | `/root/long-tail/coingecko-api-key` | CoinGecko key; without a readable key there are no live reads and the card serves the cohort snapshot |
| `--max-calls-per-day` | `5000` | CoinGecko calls this server may make per UTC day; past it every card falls back to cached data |
| `--trust-proxy` | off | behind one reverse proxy: rate-limit by the last `X-Forwarded-For` hop (across all header lines) instead of the socket peer. Never without the proxy: clients could then pick their own address |
| `--no-warm` | off | serve at once and build the featured set in the background |

Startup loads the engine (about 0.6 s for 6,225 labelled pools), binds the
port, builds the featured set (3-6 s: one `pools/multi` call plus one
candle call per candidate tried), then serves.

## What the card shows

| block | source | rule |
|---|---|---|
| odds line | lookalike engine (`engine/lookalike.py`) | "X% of the N pools most like this one when it was A old were dead 24 hours later", Wilson 95% CI, N; no number when N < 300 |
| lookalike definition | the engine's features for this pool | the six readings the 500 nearest are matched on (volume so far, last hour, last 6 hours, price multiple since the first trade, drawdown from the peak, hours with trades), each taken at the pool's age |
| 7-day block | engine `dead_7d` | real numbers once 300 lookalikes have a full week of candles after this age; until then the lock and the count |
| life curve | `web/pathstats.py` | share of the launchpad's labelled pools still trading past each age (log scale), with a "you are here" marker |
| median price path | `web/pathstats.py` | median and middle half of the launchpad's pools still trading in each hour, as a multiple of each pool's first-trade price; the marker is this pool's own multiple (the engine's reading, same base); stops where fewer than 30 pools still trade |
| exit check | `web/pathstats.py` | of the labelled pools that traded in the same hour of their life as this pool did, how many traded again in the next 24 hours and how many had a last price under half the entry |
| header | CoinGecko pool data | price, FDV or market cap, 24h volume; labelled "at birth" when only the registry's first-sighting snapshot is available |
| Share card | browser canvas | a 1200x630 PNG of the odds line, CI, N, the as-of time and the dead definition; the native share sheet on phones, a download elsewhere |
| Show the API | this API | the `curl` for this card and a link to its JSON |

The life curve, price path and exit check describe the launchpad's whole
survivorship-free labelled cohort, not the 500 nearest, and the card
labels them that way. They follow the engine's no-look-ahead rule: hour h
uses only candles complete by h. A trade is a bucket with volume (15-minute
pulls list empty intervals too) and the bucket length is inferred per
pool. Every statistic looks a fixed distance ahead and uses only pools
observed that far, so its numbers never depend on how long a pool's
candle pull ran:

- **life**: a pool is still trading past age h if it printed a trade at or
  after h, looking no further than 72 hours (the 48-hour curve plus a
  day); pools observed for less than 72 hours are left out;
- **exit check**: entry hour a = the whole hour of this pool's age; the
  entry set is every labelled pool that traded in the hour ending at a and
  is observed to a + 24 hours; "traded again" means a trade in
  (a, a + 24h], the opposite of the engine's quiet death. Its numbers need
  at least 20 pools and are shown only when this pool itself traded in
  that hour, because otherwise the entry set is not like it; the card says
  which of the two is missing instead.

Definitions shared with the engine (`docs/lookalike-v1.md`):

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
2. **Candles.** 15-minute OHLCV from CoinGecko with empty intervals, the
   endpoint and parameters the forward logger uses
   (`/pools/{address}/ohlcv/minute?aggregate=15&limit=1000&currency=usd&include_empty_intervals=true`),
   so the card scores a pool the way the pre-registered forward test does.
   If the refresh fails, the last good copy is used and the card says
   `data: "cached"`; a cohort pool with no live candles (or an empty live
   list) uses its stored pull (`data: "cohort_snapshot"`). An empty list
   never replaces a copy that had trades, and rows that are not six finite
   numbers are dropped. Each upstream read times out after 8 seconds.
3. **Age.** The pool is scored at the age its candles cover (`as_of`), never
   later: an old copy knows nothing about the time since, and a bucket that
   was still open when it was read must not pass for a complete one.
   `age=<hours>` scores an earlier age instead.
4. **Odds.** `LookalikeEngine.score(launchpad, age, candles, birth)`.
5. **Path.** `pathstats.cohort_life`, `median_price_path` and `exit_check`
   over the launchpad's cohort (series computed once per launchpad and
   kept), plus whether this pool traded in its entry hour.
6. **Market data.** Price, FDV, market cap and 24h volume from CoinGecko
   pool data; the featured set primes it for its 40 candidates with one
   `pools/multi` call (`capture/cgapi.py`). When CoinGecko is unreachable
   the registry's first-sighting values are shown, flagged
   `market_source: "birth_snapshot"`. Token names are HTML-unescaped.

Nothing on the card is estimated in the browser: `web/static/app.js`
formats the numbers the API returns.

## Caching and the CoinGecko budget

| what | lifetime | cost |
|---|---|---|
| candles, per pool | 120 s on disk | at most 1 call per pool per 2 minutes; a failed read is retried after 60 s, never per request |
| pool data, per pool | 120 s on disk | the same (0 for the cards of a featured rebuild, which primes it) |
| "CoinGecko has no usable pool here" (HTTP 404, or a document without a creation time) | 10 minutes on disk | 0 for repeats |
| card, per pool and age minute | 60 s in memory (relabelled `cached` once its candles pass 2 minutes) | 0 |
| featured set: 6 live pump.fun pools aged 3-14 h, the busiest by live 24h volume among the 40 with the most volume at first sighting | rebuilt every 15 minutes | 1 `pools/multi` call + 1 candle call per candidate tried: about 7 a rebuild, some 700 a day in the background |

Concurrent reads of one pool share a single call. Spend has hard limits
whatever clients send:

- outbound calls come from a token bucket (bursts of 10, 120 a minute on
  average); a call that would wait more than 2 seconds is skipped (the
  card falls back) instead of queued;
- at most `--max-calls-per-day` calls (5,000) per UTC day per server
  process;
- each client address is charged once per card build that actually makes
  a call, right before the call goes out (cached builds are free, and a
  call the server's own limiter skips is refunded in full): 10 such builds
  a minute (HTTP 429 `rate_limited`), and per UTC day 600 such builds and
  300 distinct pools (HTTP 429 `daily_limit`), within 60 `/api/*` requests
  a minute. One client can therefore spend at most about 1,200 of the
  5,000 daily calls. An open card re-reads itself every 5 minutes, which
  costs up to 2 calls a time once the 2-minute cache has lapsed: about 24
  calls an hour for a tab left visible.

`fresh=1` (the Rescore button) rebuilds the card (at the pool's current
age, or at the age the card was opened at) but never bypasses the
120-second CoinGecko cache. A public deployment
belongs behind a reverse proxy, since the standard-library server only
times out idle reads (10 s), not slow clients; run it with
`--trust-proxy` there, or every visitor shares the proxy's address and
therefore one allowance. Cache files untouched for a day are deleted at
each featured refresh.

## API

The card API routes answer `GET` and `HEAD`, return JSON with
`Access-Control-Allow-Origin: *`, and carry `ok: true`, or `ok: false` with
`error` and `detail`. `/api/pool` is an alias of `/api/score`. The Solana
Action endpoints (`/actions.json` and `/api/blink`) also accept `POST` and
`OPTIONS` and follow the Actions response contract instead; see
docs/blink.md.

### `GET /api/score?address=<pool>[&age=<hours>][&fresh=1]`

One card. `age` (hours, >= 0) scores the pool at an earlier age; it is
clamped to the age its candles cover.

```json
{
 "ok": true,
 "generated_at": "2026-12-04T14:44:07Z",
 "pool": {
  "address": "Ap1tUgFoUXaHqgyVFoPxEytehSskKZ5ZbWzD7tuJXwbv",
  "name": "Peter / GLDx", "symbol": "Peter", "launchpad": "pump-fun",
  "created_at": "2026-12-04T08:00:01Z", "age_hours": 6.72,
  "price_usd": 4.3e-06, "mcap_usd": null, "fdv_usd": 4300.34,
  "vol_h24_usd": 129372.3,
  "market_source": "live", "market_as_of": "2026-12-04T14:43:16Z",
  "in_cohort": false, "data": "live", "as_of": "2026-12-04T14:43:17Z",
  "scored_at": "2026-12-04T14:43:17Z"
 },
 "score": {
  "age_hours": 6.721, "age_band": "6h", "launchpad": "pump-fun",
  "n_candidates": 3417, "k_requested": 500,
  "n_neighbors_per_outcome": {"dead_next24h": 500, "dead_7d": 0,
                              "reached_2x_7d": 0, "reached_5x_7d": 0},
  "features": {"age_hours": 6.721, "cum_volume_usd": 129372.3,
               "vol_last_1h": 1.2, "vol_last_6h": 21370.9,
               "price_multiple": 1.075, "drawdown": 0.894,
               "traded_hours": 4.75},
  "odds": {
   "dead_next24h": {"status": "ok", "n": 500, "successes": 331, "p": 0.662,
                    "ci95": [0.6194, 0.7021], "odds_display_hidden": false},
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
           "points": [{"h": 1, "alive": 0.2688, "n_alive": 919}, "..."]},
  "price": {"n_pools": 3419,
            "points": [{"h": 1, "p50": 0.906, "p25": 0.331, "p75": 1.004,
                        "n": 3413}, "..."]},
  "exit": {"age_hours": 6.721, "entry_hour": 6, "n_entry": 75,
           "query_traded": true,
           "exit": {"horizon_h": 24, "n_trading": 45, "n_below_10pct": 0,
                    "n_below_50pct": 2, "share_trading": 0.6,
                    "share_below_10pct": 0.0, "share_below_50pct": 0.027}}
 },
 "provenance": {"registry_pools": 371194, "cohort_pools": 9969,
                "cohort_unbiased": 6225, "model": "lookalike-v1",
                "engine_doc": "docs/lookalike-v1.md",
                "launchpad_cohort": 3419, "launchpad_known": true}
}
```

- `score` is the engine's contract (`docs/lookalike-v1.md`). Below N = 300
  an odd keeps `n` and `odds_display_hidden: true` but has no `p`, `ci95`
  or `successes` (the API drops `successes`, from which `p` would follow). A pool the engine cannot score has `score.reason`
  (`no_candles_by_age`: no complete candle yet; `no_candidates`: no labelled
  pool on that launchpad is observable at that age) and `path: null`.
- `pool.data`: `live` (candles read within the last 2 minutes), `cached`
  (an older copy, because CoinGecko did not answer or the copy comes from
  the featured set) or `cohort_snapshot` (the cohort's stored pull).
  `pool.as_of` is when those candles were read (the end of the stored pull
  for a snapshot); `pool.scored_at` is the instant the card describes,
  birth + `age_hours`, which the card's "as of" stamp shows.
- `pool.market_source`: `live`, `cached` or `birth_snapshot`;
  `pool.market_as_of` is when those values were read.
- `path.life.points[].n_alive` is the count behind `alive`.
- `path.exit.exit` is `null` when fewer than 20 labelled pools traded in
  the entry hour; `query_traded` says whether this pool did.
  `path.price.points` stops where fewer than 30 pools traded.

### `GET /api/featured`

`{"ok": true, "items": [<card>, ...], "stale": false}`: up to six live
cards (the chips under the search box), rebuilt every 15 minutes; a card
older than 2 minutes is served as `data: "cached"`. When no live card can
be built (no key, CoinGecko down) the items are cohort pools scored at
6 hours on their stored candles (`data: "cohort_snapshot"`). `stale` is
true when a rebuild was missed (the set is older than 30 minutes).

### `GET /api/ask?q=<question>`

A deterministic cohort answer to a supported plain-English question. The
payload carries `answer`, the parsed interpretation, the grounded result
(`n`/`lookalike_count`, successes, rate, Wilson interval, censored count),
and the exact parameterized SQL in `query.sql` + `query.params`. Supported
question shapes and limitations are documented in `docs/ask.md`; unsupported
questions return `unsupported_question` rather than a guessed answer.

### `GET /api/health`

`{"ok": true, "model": "lookalike-v1", "registry_pools": ..., "cohort_pools": ..., "cohort_unbiased": ...}`

### Errors

| status | `error` | when |
|---|---|---|
| 400 | `bad_address` | not 32-44 base58 characters |
| 400 | `bad_age` | `age` is not a finite number of hours >= 0 |
| 400 | `unsupported_question` | `/api/ask` cannot ground the question in the supported cohort grammar |
| 403 | `forbidden` | a static path outside `web/static` |
| 404 | `unknown_pool` | not in the registry, and CoinGecko answered that it does not know the address |
| 404 | `not_found` | unknown route or static file |
| 405 | `method_not_allowed` | any method but GET or HEAD (with `Allow: GET, HEAD`) |
| 409 | `no_birth` | the pool's creation time is unknown |
| 409 | `history_truncated` | `age` is given and CoinGecko's latest 1,000 candles start after the pool's birth |
| 429 | `rate_limited` | more than 60 API requests a minute, or more than 10 paid card builds a minute, from one address (`Retry-After: 60`) |
| 429 | `daily_limit` | one address used today's 600 paid builds or 300 distinct pools (`Retry-After` = seconds to 00:00 UTC) |
| 500 | `internal` | an unexpected failure (logged with its trace) |
| 503 | `pool_unavailable` | not in the registry, and CoinGecko did not answer for it (`Retry-After: 60`) |
| 503 | `candles_unavailable` | no candles from CoinGecko and the pool is not in the cohort (`Retry-After: 60`) |
| 503 | `cohort_unavailable` | `/api/ask` cannot read the registry cohort tables |

## Frontend

`web/static/`: `index.html`, `app.js` (vanilla JS, two SVG charts, one
canvas share image), `app.css`, `favicon.svg`, and the Inter, Space Grotesk
and Instrument Serif webfonts. Single column, mobile first, SIERA house
tokens (background `#141416`, text `#f3f5f8`, mint `#5eead4`, lavender
`#d6adf2`, rose `#fb7185` for risk; secondary text meets 4.5:1 contrast).
Checked in headless Chrome at 320 px, 390 px and 1,440 px wide: no
horizontal overflow, no text under 11 px.

A card re-reads itself every 5 minutes (counted from when the previous
read was asked) while the tab is visible, and at once when the tab comes
back after longer than that (unless it is the offline cohort snapshot);
after a failed re-read it tries once a minute. A failed background
refresh keeps the card on screen: once its last good read is more than
10 minutes old it is labelled "last read" and shows the age it was scored
at. A refresh never overwrites a pool the visitor opened meanwhile.
Requests give up after 30 seconds; an answer whose body cannot be read
counts as no answer. A card opened at an earlier age (`&age=` in its URL,
or an offline snapshot chip) keeps that age through re-reads, Rescore and
the shared link, and its age box does not tick. The chips follow the
featured set every 5 minutes and stay as they are when a refresh fails; if
the first read fails, it is retried every 30 seconds while the tab is
visible, and the landing card opens once a read brings pools. A replayed
card labels its market data with the time it was read ("prices as of").
The share image and "Show the API" carry the same instant and age as the
card. Screen readers hear the headline once per pool and per change, and
every failure of a request the visitor made, from a dedicated live
region. Buttons without something to act on are
disabled. HTML, JS and CSS are served
`Cache-Control: no-cache`, so a deploy reaches returning visitors; fonts
are immutable.

## Tests

```bash
python3 tests/test_web.py
```

A throwaway registry with known pool shapes; the real `web/server.py`
started as a subprocess with no key (startup, `/api/health`, the cohort
snapshot from `/api/featured`); the same server in-process with a stub
CoinGecko layer (payload shape, fresh vs birth-snapshot market data,
stale and cohort fallbacks, pools outside the registry, odds hidden below
300, featured relabelling and ranking, caching, every error code and its
headers, static-root escapes, rate limiting, cache headers); the CoinGecko
layer itself (the 404 memory, `fresh=1` never refetching inside the TTL,
the burst, fail-fast, daily and per-client limits, charging only calls
that go out, failure back-off, one shared call per pool without blocking
other pools, malformed and empty candle lists, refused redirects checked
against a real redirecting server, cache pruning); the path statistics
(15-minute buckets, empty intervals, censoring, pull-length independence,
the 20- and 30-pool floors); and, where Playwright and Chrome are
installed, the card itself in headless Chrome at 320, 390 and 1,440 px
(renders, no horizontal overflow, no text under 11 px, no page errors).
No network.

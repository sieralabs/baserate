# Ask the cohort

A deterministic natural-language interface over the Base Rate registry. A
question is parsed by fixed rules into a parameterized SQLite query over the
same survivorship-free labelled cohort the engine uses. The answer, every
count, every rate, and every Wilson interval are computed from registry rows;
unsupported questions fail closed, and censored or missing outcomes produce a
plain no-data answer rather than a guess.

## Interfaces

```bash
# CLI: human-readable answer plus the exact query
python3 -m ask "what are the odds for pump.fun tokens launched yesterday?"

# CLI: full JSON payload
python3 -m ask --json 'which launchpad has the lowest dead@24h for tokens under $100k mcap?'

# API, on the existing web service
curl 'http://127.0.0.1:3000/api/ask?q=what%20are%20the%20odds%20for%20pump.fun%20tokens%20launched%20yesterday%3F'
```

The card page also has an **Ask the cohort** box under the pool search.

## Supported question shapes

### 1. Cohort rate

```text
what are the odds for pump.fun tokens launched yesterday?
what is the death rate at 24h for raydium pools?
share of meteora tokens dead@48h launched on 2026-11-27
what is the 2x rate for pump.fun pools under $100k mcap?
```

A generic “odds” question means the product headline outcome, `dead@24h`.
The supported outcomes are exactly the labelled outcomes already built by
`features/builder.py`:

- `dead@24h` / dead at 24 hours
- `dead@48h` / dead at 48 hours
- `dead@7d` / dead at 7 days
- reached `2x` by 24h
- reached `2x` by 7d (the default when a 2x question does not name 24h)
- reached `5x` by 7d

### 2. Launchpad comparison

```text
which launchpad has the lowest dead@24h for tokens under $100k mcap?
which launchpad has the highest 2x rate for pools launched on 2026-11-27?
compare launchpads by worst dead@7d
```

Comparisons report the **observed cohort rate** for each launchpad, not a
forecast and not a significance-tested ranking. The winner is deterministic:
rate first, then launchpad name for ties.

### 3. Cohort count

```text
how many pump.fun tokens launched yesterday?
how many pools under $1m fdv launched in the last 24 hours?
```

Counts use the same cohort eligibility rules as rates: labelled pools with
candles in the unbiased survivorship-free stratum. When a count names an
outcome (“how many pump.fun tokens died at 24h?”), the numerator counts only
pools whose stored outcome label is true and `N` is the observable-outcome
denominator. Otherwise the count is the number of matching cohort pools.

## Filters

The parser understands these filters when phrased in either direction
(“tokens under $100k mcap” or “mcap under $100k”):

- `mcap` / `market cap` — `pools.mcap_usd` at the birth snapshot
- `fdv` / `fully diluted valuation` — `pools.fdv_usd` at the birth snapshot
- `volume` / `24h volume` — `pools.vol_h24_usd` at the birth snapshot
- `price` — `pools.price_usd` at the birth snapshot
- `liquidity` / `reserve` — `pools.reserve_usd` at the birth snapshot

Supported operators: under/below/less than, at most, over/above/more than,
and at least. Amounts accept plain numbers, commas, `$`, and `k`, `m`, or
`b` suffixes. Constraints are conjunctive only: unsupported metrics and
Boolean `or` alternatives fail closed instead of being silently ignored or
rewritten.

These market fields are first-sighting registry snapshots, not live market
data. Rows with a missing value do not match a numeric comparison; the
interface never substitutes FDV for market cap or vice versa.

Time filters are UTC and can be:

- `yesterday`
- `today`
- `last N hours` / `last N days`
- `on YYYY-MM-DD`
- `on 27 November 2026` or `on November 27, 2026`

Launchpads can be named explicitly (`pump.fun`, `pump.fun`-style aliases,
PumpSwap, Raydium, Meteora, Orca, Jupiter, and named compound aliases such
as Raydium LaunchLab) or as single-token `<name> tokens` / `<name> pools`;
names are normalized to the registry's DEX spelling. Unsupported multi-word
custom names fail closed rather than being partially interpreted.

## Answer contract

A successful `/api/ask` response contains:

- `answer` — the plain-English answer;
- `parsed` — the deterministic interpretation of the question;
- `result.n` / `result.lookalike_count` — `N`: matched cohort pools for an
  ordinary count, otherwise matched pools with an observable outcome;
- `result.successes`, `result.p`, `result.ci95` — the outcome count, rate,
  and Wilson 95% interval;
- `result.censored` — matched pools whose outcome window is not yet
  observable;
- `result.missing_labels` — matched pools with no stored outcome label
  (normally a pending rebuild);
- `query.sql` and `query.params` — the exact parameterized query that was
  run.

For comparisons, `result.rows` contains one row per launchpad and
`result.winner` repeats the winning row.

Rates with `N < 300` are shown as descriptive cohort statistics and labelled
as such. They are not product-card odds: the card still hides odds below the
engine's N=300 display threshold.

## Honest no-data behavior

Examples of answers that deliberately do **not** estimate a number:

- no cohort pool matches the filters;
- pools match, but none has an observable outcome at the requested horizon;
- the market field named in the filter is missing for the matching rows;
- the question asks for an unsupported metric, horizon, or free-form token
  analysis;
- the question cannot be parsed into one of the supported shapes above.

In those cases the response says that the question cannot be answered from
the cohort and gives `N=0` or the observable count when one exists.

## Scope and limitations

Ask the cohort is an aggregation interface. It does not score one token
against its 500 nearest lookalikes; that is `GET /api/score`. It does not
answer questions about wallets, snipers, migrations, liquidity locks, or
other data not present in the cohort tables. It reads the registry read-only
and never writes to it.

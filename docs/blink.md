# Solana Blink

Base Rate serves a Solana Action from the existing web service. A blink turns
a token mint into the same cohort odds the web card shows; it is read-only, so
it uses the Actions specification's `post` response type and never asks the
wallet to sign or send a transaction.

## Share and action URLs

`actions.json` is served at the domain root and maps shareable URLs to the
Action API:

| share URL | action endpoint |
|---|---|
| `/blink` | `/api/blink` |
| `/blink/<mint>` | `/api/blink/<mint>` |
| `/blink?mint=<mint>` | `/api/blink?mint=<mint>` |

The API paths also have idempotent mapping rules, so they can be shared
directly. Query parameters are preserved by blink clients when they follow the
mapping rules. In an ordinary browser the share URL is the universal fallback:
`/blink` redirects to the web card and a valid mint-bearing share URL resolves
the mint, then redirects to `/?pool=<pool>`.

## GET metadata

`GET /api/blink` returns the generic action metadata with one required text
parameter, `mint`:

```json
{
  "type": "action",
  "icon": "https://example.com/favicon.svg",
  "title": "Base Rate token odds",
  "description": "Paste a Solana token mint...",
  "label": "Get cohort odds",
  "links": {
    "actions": [{
      "type": "post",
      "href": "https://example.com/api/blink?mint={mint}",
      "label": "Get cohort odds",
      "parameters": [{
        "type": "text",
        "name": "mint",
        "label": "Paste the token mint address",
        "required": true,
        "pattern": "^[1-9A-HJ-NP-Za-km-z]{32,44}$"
      }]
    }]
  }
}
```

`GET /api/blink?mint=<mint>` or `GET /api/blink/<mint>` resolves the mint,
builds the card through `CardService`, and returns metadata whose description
already carries the cohort odds. A token-specific metadata response also adds a
one-click `Refresh cohort odds` action.

## POST action

Blink clients POST a JSON body containing the user's Solana `account`. The
mint normally arrives in the URL because the client substituted the input into
the linked action's `href`; `data.mint` is accepted as a fallback:

```json
{"account": "<wallet>", "data": {"mint": "<mint>"}}
```

The response is a specification-compliant no-signature action. Its inline
`completed` next action is the odds card:

```json
{
  "type": "post",
  "message": "Base Rate: 66.2% of lookalikes were dead 24 hours later",
  "links": {
    "next": {
      "type": "inline",
      "action": {
        "type": "completed",
        "title": "Base Rate: TOKEN",
        "description": "TOKEN on pump-fun, 6.0h old\ndead@24h: 66.2% (95% CI 61.9% to 70.2%, N=500)\n2x by 7d: hidden (N=0 lookalikes, below 300)\n...",
        "label": "Cohort odds loaded"
      }
    }
  }
}
```

The numbers are not recalculated in `web/blink.py`: mint resolution only picks
the pool address, then the existing `CardService.card()` path builds live
candles and calls `LookalikeEngine.score()` exactly as `/api/score` does.
`dead@24h` is the engine's `dead_next24h`; `2x by 7d` is `reached_2x_7d`.
Each line carries that outcome's own N because outcomes can have different
observability and denominator rules. When N is below 300, no percentage,
success count or Wilson interval is exposed.

## Mint resolution

The registry stores CoinGecko token relationship ids, commonly
`solana_<mint>`. Resolution accepts that prefixed form and the raw mint. Pools
where the mint is the base token are preferred because the card's price and
market fields are denominated in the base token; quote-token matches are only
a fallback. If a registry row points at a migrated pool that is also recorded
for the mint, the migrated pool is canonical. Otherwise the resolver picks the
pool with the strongest birth liquidity, then birth volume, then the newest
creation time.

Resolution never writes to the registry. Unknown mints return a 404 Action
error; malformed mints and missing or malformed accounts return 400. HTTP
error bodies follow the specification's `ActionError` shape directly:
`{"message": "..."}`.

## Headers and limits

`actions.json` and every blink endpoint return the Actions CORS headers,
`x-action-version: 2.4`, and the Solana mainnet CAIP-2 id in
`x-blockchain-ids`. `OPTIONS` answers preflight requests with 204.

Blink requests share the web service's 60-requests-per-minute client bucket.
Building a previously uncached card uses the same CoinGecko cache, outbound
call budget and per-client paid-build budget as `/api/score`; no blink-only
spend path exists.

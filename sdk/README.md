# Base Rate TypeScript SDK

Typed TypeScript client for the public Base Rate API at `https://baserate.sieralabs.com`.

The client wraps only endpoints documented in [`../docs/web.md`](../docs/web.md) and [`../docs/blink.md`](../docs/blink.md) and verified against the live service:

| Method | Endpoint |
| --- | --- |
| `health()` | `GET /api/health` |
| `featured()` | `GET /api/featured` |
| `score(address, options?)` | `GET /api/score` |
| `pool(address, options?)` | `GET /api/pool` (documented alias of `/api/score`) |
| `ask(question)` | `GET /api/ask` |
| `actionsJson()` | `GET /actions.json` |
| `blinkMetadata(mint?)` | `GET /api/blink` |
| `postBlink({ account, mint })` | `POST /api/blink` |

Endpoints that require interactive wallet authentication, billing, key management, or Solana transaction relay are not included.

## Install and build

This package is not published to the npm registry. From this repository checkout:

```bash
npm install
npm run build
```

To use it from another local project, install the folder directly:

```bash
npm install /path/to/baserate/sdk
```

## Usage

```ts
import { BaseRateClient } from "@baserate/sdk";

const client = new BaseRateClient();

const health = await client.health();
console.log(`registry pools: ${health.registry_pools}`);

const featured = await client.featured();
const first = featured.items[0];
if (first) {
  const card = await client.score(first.pool.address);
  console.log(card.pool.symbol, card.score.odds?.dead_next24h);
}

const answer = await client.ask("compare launchpads by worst dead@7d");
console.log(answer.answer);
```

Runnable example from the repository root after `npm install && npm run build`:

```bash
node --input-type=module -e '
import { BaseRateClient } from "./sdk/dist/index.js";
const client = new BaseRateClient();
const health = await client.health();
console.log(`registry pools: ${health.registry_pools}`);
const featured = await client.featured();
if (featured.items[0]) {
  const card = await client.score(featured.items[0].pool.address);
  console.log(`scored: ${card.pool.symbol ?? card.pool.address}`);
}
'
```

## Optional metered API key

Anonymous requests use the service's public limits. If you have a Base Rate API key, pass it when constructing the client:

```ts
const client = new BaseRateClient({ apiKey: "br_live_YOUR_KEY" });
```

Metered requests that carry `x-api-key` require an HTTPS `baseUrl` and reject redirects instead of forwarding the key to a redirect target; use the final deployment URL in `baseUrl`. Deployment URLs with query strings or fragments are rejected so the effective request path stays inside the configured path prefix.

A custom deployment or test server can be selected with `baseUrl`:

```ts
const client = new BaseRateClient({ baseUrl: "http://127.0.0.1:3000" });
```

## Errors

HTTP errors and JSON bodies with `ok: false` throw `BaseRateApiError`. The error exposes `status`, `code`, `detail`, and the parsed response `body` when available.

## Tests

```bash
npm test --workspace @baserate/sdk
```

The tests use mocked HTTP responses and do not call the live service.

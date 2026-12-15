https://github.com/user-attachments/assets/be49c6c6-759a-45c6-a1da-64a44c89130f

<p align="center">Also on YouTube: <a href="https://youtu.be/fqhu8O08UVg">https://youtu.be/fqhu8O08UVg</a></p>

<div align="center">

<h1>Base Rate</h1>

<p><strong>Empirical survival oracle for Solana tokens — calibrated <code>dead@24h</code> and <code>dead@7d</code> odds at the exact age you meet a pool.</strong></p>

<p>
  <a href="https://baserate.sieralabs.com"><img src="https://img.shields.io/badge/Live_App-baserate.sieralabs.com-5eead4?style=for-the-badge" alt="Live App" /></a>
  <a href="https://baserate.sieralabs.com/dashboard"><img src="https://img.shields.io/badge/Console-Solflare_%2B_USDC_Billing-9945FF?style=for-the-badge" alt="Developer Console" /></a>
  <a href="https://t.me/baserate_solana_bot"><img src="https://img.shields.io/badge/Telegram-@baserate__solana__bot-26A5E4?style=for-the-badge&logo=telegram&logoColor=white" alt="Telegram Bot" /></a>
</p>

<p>
  <a href="https://baserate.sieralabs.com/docs"><img src="https://img.shields.io/badge/Handbook-Technical_Docs-0ea5e9?style=flat-square" alt="Technical Handbook" /></a>
  <a href="https://baserate.sieralabs.com/api/docs"><img src="https://img.shields.io/badge/API_Docs-OpenAPI_%2F_Swagger_UI-85EA2D?style=flat-square&logo=swagger&logoColor=black" alt="OpenAPI / Swagger UI" /></a>
  <a href="https://baserate.sieralabs.com/api/docs/json"><img src="https://img.shields.io/badge/OpenAPI-3.0.3_JSON-38bdf8?style=flat-square" alt="OpenAPI 3.0.3 JSON" /></a>
  <a href="https://baserate.sieralabs.com/pitch"><img src="https://img.shields.io/badge/Pitch_Deck-10_Slides-f59e0b?style=flat-square" alt="10-Slide Pitch Deck" /></a>
</p>

<p>
  <a href="https://www.coingecko.com/en/api"><img src="https://img.shields.io/badge/Data-CoinGecko_Pro_API-8DC63F?style=flat-square&logo=coingecko&logoColor=white" alt="CoinGecko Pro API" /></a>
  <a href="https://solana.com"><img src="https://img.shields.io/badge/Solana-Mainnet_USDC_%2B_Devnet_Memo-9945FF?style=flat-square&logo=solana&logoColor=white" alt="Solana" /></a>
  <a href="#verify--tests"><img src="https://img.shields.io/badge/Core_Tests-259%2F259_Passing-10b981?style=flat-square" alt="Tests Passing" /></a>
  <a href="https://www.python.org/"><img src="https://img.shields.io/badge/Python-3.12_(Stdlib_%2B_PyNaCl)-3776AB?style=flat-square&logo=python&logoColor=white" alt="Python 3.12" /></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/License-MIT-yellow?style=flat-square" alt="License: MIT" /></a>
</p>

<p>
  <a href="https://baserate.sieralabs.com/docs">Technical Handbook</a> ·
  <a href="https://baserate.sieralabs.com/api/docs">OpenAPI / Swagger UI</a> ·
  <a href="https://baserate.sieralabs.com/api/docs/json">OpenAPI 3.0.3 JSON</a> ·
  <a href="https://baserate.sieralabs.com/pitch">10-Slide Pitch Deck</a>
</p>

<p>
  <a href="#why-base-rate">Why Base Rate</a> ·
  <a href="#how-coingecko-api-is-used">How CoinGecko API is used</a> ·
  <a href="#how-solana-is-used">How Solana is used</a> ·
  <a href="#screenshots">Screenshots</a> ·
  <a href="#business-model--api-tiers">API &amp; Pricing</a> ·
  <a href="#architecture">Architecture</a> ·
  <a href="#setup-from-zero">Setup from Zero</a>
</p>

</div>

---

> *"This token is 6h 41m old on `pump-fun`. Of the **500** same-launchpad pools closest to its age and closed-candle readings, **33%** were dead 24 hours later (95% Wilson CI `29%–37%`, `N = 500`), and **92%** were dead 7 days later."*

Built by **SIERA Labs** for the **Superteam × CoinGecko Trading Track**, **Base Rate** pairs continuous CoinGecko on-chain birth capture with Solana Actions/Blinks, cryptographic Solflare SIWS authentication, Mainnet USDC metered API billing, and pre-registered Solana Devnet Memo audit proofs.

Built during the CoinGecko × Superteam Long Tail hackathon (December 2026). First commit 3 Dec 2026; the 27 Nov date in the dataset refers to the birth-cohort start, not the build.

| Benchmark & Dataset Metric | Live Verified Value | Scope & Source |
| :--- | :--- | :--- |
| **Birth Registry** | `732,000+` Solana pools recorded at birth | Continuous 5-min CoinGecko capture (`capture/capture_daemon.py` → `registry.db`; live count via `/api/health`) |
| **Survivorship-Free Cohort** | `94,664+` survivorship-free labelled pools (`114,981` total cohort) | Closed-candle lookback without survivorship pruning |
| **Held-Out 24h Brier Score** | `0.07363` vs `0.08211` baseline (**`+10.3%` skill**) | `1,483` unseen out-of-sample test births ([`docs/heldout-24h.json`](docs/heldout-24h.json)) |
| **24h Calibration Accuracy** | `< 3 pts` error across every bin with `N ≥ 100` | Explicit `N < 300` censorship avoids thin-sample false confidence |
| **Held-Out 7d Brier Score** | `0.00942` vs `0.00956` baseline (**`+1.5%` skill**) | `13,464` unseen 29 Nov test births ([`docs/heldout-7d.md`](docs/heldout-7d.md)); published miss on `0.85–0.90` (`N = 152`, `+3.8 pts`), while `0.90–0.95` (`+1.4 pts`) and `0.95–1.00` (`-0.3 pts`, 98% of pools) stay `< 3 pts` |
| **Deterministic Execution** | Zero-lookahead 15m candles + Wilson 95% CIs | Public JSON endpoints, NL-SQL explorer, Blinks, Telegram bot & SDK billing |

---

## Live Surfaces

| Surface | URL | Purpose |
| :--- | :--- | :--- |
| **Live Pool Scorer & Ask SQL** | [baserate.sieralabs.com](https://baserate.sieralabs.com) | Three.js risk observatory, live pool scorer, life curves, median paths & cohort SQL explorer |
| **Developer Console (`/dashboard`)** | [baserate.sieralabs.com/dashboard](https://baserate.sieralabs.com/dashboard) | Solflare Ed25519 SIWS login, Free Sandbox keys, 14-day Pro Trial & Mainnet USDC checkout |
| **Solana Actions / Blinks** | [baserate.sieralabs.com/actions.json](https://baserate.sieralabs.com/actions.json) | Token-mint odds preview (`GET/POST /api/blink`) for Blink-compatible Solana clients |
| **Live Health & Proof Telemetry** | [baserate.sieralabs.com/api/health](https://baserate.sieralabs.com/api/health) | Real-time registry SQLite row counts + out-of-sample held-out Brier stats |
| **Technical Handbook (`/docs`)** | [baserate.sieralabs.com/docs](https://baserate.sieralabs.com/docs) | Technical Handbook covering survival methodology, zero-lookahead features & calibration proofs |
| **OpenAPI / Swagger UI (`/api/docs`)** | [baserate.sieralabs.com/api/docs](https://baserate.sieralabs.com/api/docs) | Interactive OpenAPI / Swagger UI explorer for all public & metered Base Rate endpoints |
| **OpenAPI 3.0.3 JSON (`/api/docs/json`)** | [baserate.sieralabs.com/api/docs/json](https://baserate.sieralabs.com/api/docs/json) | Machine-readable OpenAPI 3.0.3 JSON specification for SDKs, agents & client codegen |
| **10-Slide Pitch Deck (`/pitch`)** | [baserate.sieralabs.com/pitch](https://baserate.sieralabs.com/pitch) | 10-Slide Pitch Deck covering the survivorship bias problem, dataset moat, architecture & business model |
| **Telegram Bot** | [@baserate_solana_bot](https://t.me/baserate_solana_bot) | Instant mobile lookup for any Solana token mint or pool address |

---

## Why Base Rate

- **The Trader & Agent Problem:** Most on-chain screeners only retain actively trading tokens after day 7, creating structural survivorship bias. When a trading bot or retail trader buys a 3-hour-old meme pool, they have no statistically grounded base rate for whether comparable launches survived the next 24 hours—or whether they are entering the worst-decaying decile of that launchpad.
- **Age-Normalized Lookalike Oracle:** Rather than guessing tomorrow's price, Base Rate compares every pool strictly against **up to 500 nearest historical pools on the exact same launchpad** measured at the **exact same age** from **already-closed 15-minute candles** (zero future leakage) across six features: cumulative volume, 1h volume, 6h volume, first-trade price multiple, drawdown from peak, and active trading hours.
- **Honest Scientific Guardrails:** Every output publishes exact sample size `N` and a **Wilson 95% confidence interval**. Whenever fewer than **300** comparable pools have observed outcomes, or closed candles do not yet cover a specific outcome horizon (`24h`, `7d`, etc.), that horizon's odds stay hidden (`insufficient_data`) while covered shorter horizons can still publish.
- **The Moat — A Birth Registry Nobody Can Backfill:** Base Rate records every Solana pool at birth, including the ones that die within hours and vanish from screeners. Snapshot 2026-12-15 16:02 WIB: **904,054 pools** in the registry and **133,604 survivorship-free labelled pools** (live count at [/api/health](https://baserate.sieralabs.com/api/health)). A competitor starting today cannot buy yesterday's births; the dead pools are gone from every screener, so this dataset can only be accumulated in real time, never reconstructed after the fact. That accumulated registry — not the scoring formula — is the asset.

---

## Screenshots

<table>
  <tr>
    <td width="50%">
      <a href="docs/screenshots/01-hero-benchmark.png"><img src="docs/screenshots/01-hero-benchmark.png" alt="Base Rate Hero and Held-Out Benchmark" /></a>
      <br /><sub><strong>1. Live Observatory &amp; Out-of-Sample Proof</strong> — Live registry scale (<code>/api/health</code>), held-out <code>+10.3%</code> Brier skill, and CoinGecko × Solana ecosystem attribution.</sub>
    </td>
    <td width="50%">
      <a href="docs/screenshots/02-live-pool-scorer.png"><img src="docs/screenshots/02-live-pool-scorer.png" alt="Live Pool Scorer and Cohort Survival Curves" /></a>
      <br /><sub><strong>2. Live Pool Scorer &amp; Cohort Exit Check</strong> — Real-time <code>dead@24h</code> odds, 95% Wilson CIs, six point-in-time feature readings, and interactive launchpad survival curves.</sub>
    </td>
  </tr>
  <tr>
    <td width="50%">
      <a href="docs/screenshots/03-pricing-and-blinks.png"><img src="docs/screenshots/03-pricing-and-blinks.png" alt="API Pricing Tiers and Business Model" /></a>
      <br /><sub><strong>3. SaaS Pricing &amp; Business Model</strong> — Clear self-serve entry from Free Sandbox (<code>0 USDC</code>) and 14-day Pro Trial (<code>0 USDC</code>) to Pro (<code>10 USDC</code>) and Institutional Feed (<code>50 USDC</code>).</sub>
    </td>
    <td width="50%">
      <a href="docs/screenshots/04-developer-console.png"><img src="docs/screenshots/04-developer-console.png" alt="Solflare Developer Console and Mainnet USDC Checkout" /></a>
      <br /><sub><strong>4. Solflare SIWS Auth &amp; Mainnet USDC Console</strong> — Passwordless Ed25519 wallet login, 1-click 14-day trial activation, SPL Mainnet USDC settlement, and SQLite per-key usage metering.</sub>
    </td>
  </tr>
</table>

---

## How CoinGecko API is used

CoinGecko Pro On-chain API and GeckoTerminal are the core market-discovery and candle infrastructure behind Base Rate. Rather than replacing screeners, Base Rate turns CoinGecko's real-time Solana pool and OHLCV streams into an unbiased, age-normalized pre-trade risk oracle:

| Pipeline Stage | CoinGecko Endpoint | Purpose & Module |
| :--- | :--- | :--- |
| **1. Continuous Birth Discovery** | `GET /api/v3/onchain/pools/megafilter` (`networks=solana`, 5m creation windows) | Captures every new Solana DEX pool within minutes of creation, before attrition biases the sample ([`capture/sweep_e2b.py`](capture/sweep_e2b.py), [`capture/capture_daemon.py`](capture/capture_daemon.py)). |
| **2. Batched Birth & Live Metadata** | `GET /api/v3/onchain/networks/solana/pools/multi/{csv}` (up to 50 pools/call) | Enriches pool creation timestamps, DEX/launchpad IDs, FDV, reserves, and 24h volume; refreshes all 6 featured pools in one batched call every 15 minutes ([`capture/cgapi.py`](capture/cgapi.py), [`web/live.py`](web/live.py)). |
| **3. Explicit Closed-Candle OHLCV** | `GET /api/v3/onchain/networks/solana/pools/{address}/ohlcv/minute?aggregate=15&limit=1000&include_empty_intervals=true` | Pulls 10.4 days of 15-minute buckets per pool with explicit zero-volume intervals so inactive hours are never skipped ([`ohlcv/pull_ohlcv.py`](ohlcv/pull_ohlcv.py), [`web/live.py`](web/live.py)). |
| **4. Quota & Spend Protection** | 2-minute on-disk cache + per-process UTC daily budget cap | Enforces `--max-calls-per-day` per running server process (`RateLimiter._day_calls` is held in memory and resets on restart) with graceful cache fallback when limits are hit ([`web/live.py`](web/live.py)). |

---

## How Solana is used

Solana serves four native production roles across settlement, distribution, authentication, and cryptographic auditability:

1. **Solflare SIWS Auth & Mainnet-Beta USDC Billing ([`web/keys.py`](web/keys.py), [`web/static/dashboard.js`](web/static/dashboard.js)):**
   - **Ed25519 Authentication:** Developers sign a cryptographic nonce challenge in **Solflare** (`POST /api/auth/challenge` → `POST /api/auth/verify`), verified server-side via `PyNaCl` (`VerifyKey`) without passwords, emails, or gas fees.
   - **On-Chain SPL USDC Settlement:** Upgrading to **Pro (`10 USDC`)** or **Enterprise (`50 USDC`)** builds a browser-signed Solana Mainnet-Beta transaction (`TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA` + `CreateAssociatedTokenAccountIdempotent` + `TransferChecked` + `Memo`) for **Mainnet USDC (`EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v`)** paid directly to treasury [`283KaftTNJVVi1SX8JzGhK61L6e5AiUGXvdzte4mafsK`](https://solscan.io/account/283KaftTNJVVi1SX8JzGhK61L6e5AiUGXvdzte4mafsK).
   - **Server-Side Verification & RPC Relay:** Helius Mainnet RPC calls stay server-side behind `/api/solana/context` and `/api/solana/send` (no private RPC keys exposed to browsers), and `/api/billing/confirm` verifies transaction signer, net treasury USDC credit delta, and single-use replay protection before issuing the API key.

2. **Native Solana Actions / Blinks ([`web/blink.py`](web/blink.py), [`/actions.json`](https://baserate.sieralabs.com/actions.json)):**
   - Any Solana Action client resolving `/api/blink` can pass a token mint and immediately display `dead@24h`, `reached_2x@7d`, and `24h` exit survival context inline before a user signs a swap.

3. **Tamper-Evident Solana Devnet Memo Audit Trail ([`forward/memo.py`](forward/memo.py), [`forward/logger.py`](forward/logger.py), [`proof/registry_proof.py`](proof/registry_proof.py)):**
   - **Forward Calibration Commitments:** Every 6 hours, Base Rate scores ~500 pools, writes the prediction JSON to [`docs/forward/runs/`](docs/forward/runs/), and anchors its `SHA-256` hash to the Solana Devnet Memo program *before* future outcomes occur.
   - **Daily Birth-Registry Proofs:** Compressed daily pool snapshots in [`proofs/registry/`](proofs/registry/index.json) carry deterministic `SHA-256` digests and verifiable Devnet signatures (e.g., [`4g54uge433...SKAJZPt`](https://explorer.solana.com/tx/4g54uge433LkrxCwrn9DBKFVoSsxkG5LAEcCrqL5EANyRuPTQdWZa2XB5w4uzF1ieuJfFQHEaEq28MNGXSkAJZPt?cluster=devnet) for `319,893` pools and [`3RLzSKea6Y...KKhR`](https://explorer.solana.com/tx/3RLzSKea6YSX4SWfj25c3g77k2rvswDbAyu3Gx5HdcuE5FCeY73pcTLcho3jBnyLB1kWKShmVZqT2MPF1AeKKKhR?cluster=devnet) for `48,035` Dec 4 births).

4. **Infrastructure & Sponsors:**
   - **Superteam × CoinGecko Trading Track:** Designed end-to-end as real pre-trade Solana infrastructure bridging CoinGecko market data and on-chain execution.
   - **Helius RPC:** Low-latency Mainnet-Beta blockhash/balance context & finalized tx verification (`web/keys.py`), plus Devnet Memo submission.
   - **Solflare Wallet:** First-class Sign-In With Solana and SPL Mainnet USDC checkout (`web/static/dashboard.js`).
   - **E2B Cloud Sandboxes:** Sandboxed historical 7-day birth-registry backfill (`capture/sweep_e2b.py`, `capture/sweep_driver.py`).

---

## Business Model & API Tiers

Public web cards and Blinks serve as an open distribution wedge; trading bots, copy-trading terminals, DEX frontends, and quant teams pay directly via Solflare Mainnet USDC:

| Tier | Price | Daily Quota | Rate Limit | Activation Method |
| :--- | :--- | :--- | :--- | :--- |
| **Explorer Sandbox (`free`)** | `0 USDC` | `500 req/day` | `60 RPM` | Self-serve via Solflare SIWS (up to 3 active keys/wallet) |
| **Pro 14-Day Trial (`pro_trial`)** | `0 USDC` (14d) | `50,000 req/day` | `300 RPM` | 1× wallet-gated instant trial via Solflare |
| **Pro Agent API (`pro`)** | `10 USDC` (one-time pass, no expiry) | `50,000 req/day` | `300 RPM` | Mainnet USDC transfer (activates after finalized on-chain confirmation) |
| **Enterprise High-Volume API (`enterprise`)** | `50 USDC` (one-time pass, no expiry) | `500,000 req/day` | `1,200 RPM` | Mainnet USDC transfer (activates after finalized on-chain confirmation; higher 500k/day & 1,200 RPM quota) |

> **Cached vs. Live CoinGecko Builds:** API-key daily and RPM ceilings govern `/api/ask`, `/api/featured`, and cached `/api/score` / `/api/pool` reads. Uncached live score builds requiring CoinGecko calls also share a per-IP burst budget (`10` initial live builds, refilling at `10/min`) with anonymous traffic and may return `429` during bursts even while key quota remains.

### Metered & Public REST Endpoints

```bash
# Public health & live SQLite/proof counts
curl -sS "https://baserate.sieralabs.com/api/health"

# Score any Solana DEX pool (with optional API key metering headers)
curl -sS -H "X-API-Key: br_live_YOUR_KEY" \
  "https://baserate.sieralabs.com/api/score?address=DkgGgYzmMA7ZodNeBLdpTZoPkZQUupaSfRyXb21pPK1C"

# Deterministic Natural-Language -> Read-Only SQL Cohort Query
curl -sS -H "X-API-Key: br_live_YOUR_KEY" \
  "https://baserate.sieralabs.com/api/ask?q=compare%20launchpads%20by%20worst%20dead%407d"
```

---

## TypeScript SDK & MCP Server

- [`sdk/`](sdk/) (`@sieralabsbaserate/sdk`) — typed TypeScript client published on npm for the verified public API endpoints (`/api/health`, `/api/featured`, `/api/score`, `/api/pool`, `/api/ask`, `/actions.json`, and `/api/blink`), with mock-HTTP tests.
- [`mcp/`](mcp/) (`@sieralabsbaserate/mcp`) — stdio MCP server published on npm exposing those endpoints as MCP tools, with an `npx` client configuration snippet.

Both packages build from the repository root with `npm install && npm run build`. Wallet-authenticated billing, key-management, and Solana relay endpoints are intentionally outside the SDK surface.

---

## SDK + MCP Tutorial

### 1. Install and build

Install the published SDK directly from npm:

```bash
npm install @sieralabsbaserate/sdk
```

Or clone the repository and build both workspace packages from source:

```bash
git clone https://github.com/sieralabs/baserate.git
cd baserate
npm install
npm run build
```

### 2. SDK quickstart

Save this as `quickstart.mjs`, then run `node quickstart.mjs`:

```js
import { BaseRateClient } from "@sieralabsbaserate/sdk";

const client = new BaseRateClient();

const health = await client.health();
console.log(`registry pools: ${health.registry_pools}`);

const featured = await client.featured();
const first = featured.items[0];
if (!first) {
  throw new Error("No featured pools are available right now");
}

const card = await client.score(first.pool.address);
const dead24 = card.score.odds?.dead_next24h;
console.log(`${card.pool.symbol ?? card.pool.address}: dead@24h ${dead24?.p ?? "hidden"} (N=${dead24?.n ?? 0})`);
```

The example uses the live public API by default. Pass `new BaseRateClient({ apiKey: "br_live_YOUR_KEY" })` only if you have a metered key; do not commit real keys.

### 3. Run the MCP server

Run the published `@sieralabsbaserate/mcp` server over stdio via `npx`:

```bash
npx -y @sieralabsbaserate/mcp
```

MCP client configuration:

```json
{
  "mcpServers": {
    "baserate": {
      "command": "npx",
      "args": ["-y", "@sieralabsbaserate/mcp"],
      "env": {
        "BASERATE_BASE_URL": "https://baserate.sieralabs.com"
      }
    }
  }
}
```

Or run from a local source build (`npm install && npm run build`, then `node mcp/dist/index.js`).

`BASERATE_BASE_URL` is optional because it defaults to the live service. Add `"BASERATE_API_KEY": "br_live_YOUR_KEY"` to `env` only when using a real metered key.

### 4. MCP tools

| Tool | Description |
| --- | --- |
| `baserate_health` | Get live service health, registry row counts, cohort counts, and held-out benchmark telemetry. |
| `baserate_featured` | Get current featured pool cards with survival odds, paths, provenance, and cache status. |
| `baserate_score` | Score a Solana DEX pool at its current age or a requested historical age. |
| `baserate_pool` | Call the documented `/api/pool` alias for the same score response as `/api/score`. |
| `baserate_ask` | Ask a supported plain-English cohort question and receive the deterministic answer and read-only SQL. |
| `baserate_actions_json` | Get the Solana Actions mapping rules for Base Rate Blinks. |
| `baserate_blink_metadata` | Get Base Rate Blink metadata, optionally for a specific token mint. |
| `baserate_post_blink` | Run the read-only Blink action for a wallet account and token mint without requesting a transaction signature. |

---

## Architecture

```text
baserate/
├── capture/                  # CoinGecko megafilter & pools/multi Solana birth capture + SQLite schema
├── ohlcv/                    # 15-minute closed-candle CoinGecko OHLCV puller (include_empty_intervals=true)
├── features/                 # Zero-lookahead point-in-time feature builder (percentile ranks & dead labels)
├── engine/                   # Lookalike v1 engine (500 nearest Euclidean neighbors on same launchpad & age)
├── ask/                      # Deterministic NL-to-SQL cohort parser (read-only parameterized SQLite + Wilson CIs)
├── odds/                     # Out-of-sample held-out calibration evaluator & launchpad base-rate tables
├── forward/                  # 6h automated forward scorer, +25h/+7d grader & Solana Devnet Memo commitments
├── proof/ & proofs/          # Verifiable gzipped registry snapshots, SHA-256 index & Devnet tx signatures
├── bot/                      # Standard-library Telegram bot (@baserate_solana_bot) backed by web/service.py
├── web/
│   ├── server.py             # Stdlib HTTP/JSON API server, reverse-proxy rate limiter & CORS/security headers
│   ├── service.py            # Live card assembly, 30s SQLite/proof stats TTL & feature-cohort cache
│   ├── keys.py               # SQLite KeyStore: PyNaCl SIWS auth, key hashing, usage metering & USDC verifier
│   ├── blink.py              # Solana Actions metadata & token-mint resolution (/actions.json, /api/blink)
│   ├── live.py               # 2-minute cached CoinGecko Pro reads with daily UTC spend budget
│   ├── pathstats.py          # Cohort survival life curves, median price paths & next-24h exit stats
│   └── static/               # WebGL Three.js observatory, scorer UI, Solflare /dashboard & self-hosted vendor JS
└── tests/                    # End-to-end API, NL-SQL, Telegram bot, engine & Playwright responsive browser tests
```

---

## Setup from Zero

### 1. Prerequisites & Installation

- **Python `3.10+`** (tested on Python `3.12`)
- Optional for Devnet backfill sandboxes or Browser tests: `E2B` API key, `Playwright`

```bash
git clone https://github.com/sieralabs/baserate.git
cd baserate

python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt

cp .env.example .env
# Edit `.env` with your CoinGecko Pro key and Solana RPC URLs (`web/server.py`
# auto-loads `.env` on startup, and systemd loads it via EnvironmentFile).
set -a && source .env && set +a
```

### 2. Initialize Sample Registry or Real Data

Choose one of the paths below:

#### Path A — Empty Local Registry (Zero External Keys / UI, Docs & Auth Explorer)

Initialize an empty local SQLite registry with all schema tables (`pools`, `ohlcv_candles`, `pool_cohort`, `pool_features`, `pool_outcomes`) without needing `E2B_API_KEY` or `CG_API_KEY`, then continue directly to **Step 3** (pass `--no-warm` if `./data/coingecko-api-key` is absent, and select **Current origin** (`/`) in the Swagger UI `Servers` dropdown on `/api/docs` before clicking **Try it out** so requests stay on your local server):

```bash
mkdir -p ./data
python3 -c "from capture import registry; from features import builder; con = registry.connect('./data/registry.db'); builder.ensure_schema(con); con.close()"
```

#### Path B — Prebuilt `registry.db` (no `E2B_API_KEY` required)

If you already built or pulled a populated `registry.db`, place it at `./data/registry.db`, write your CoinGecko Pro key into `./data/coingecko-api-key` for live scoring, skip `capture/sweep_driver.py` and the E2B/OHLCV backfill steps below, and jump directly to **Step 3**:

```bash
mkdir -p ./data
cp /path/to/prebuilt/registry.db ./data/registry.db
(umask 077 && printf '%s\n' "$CG_API_KEY" > ./data/coingecko-api-key)
```

#### Path C — Backfill from CoinGecko via E2B Sandbox

Requires both `E2B_API_KEY` and `CG_API_KEY`:

```bash
# Write a local key file from CG_API_KEY inside git-ignored `./data/`, then backfill recent
# Solana births from CoinGecko (via E2B sandbox, last 168h)
mkdir -p ./data
(umask 077 && printf '%s\n' "$CG_API_KEY" > ./data/coingecko-api-key)
python3 capture/sweep_driver.py --key-file ./data/coingecko-api-key --registry ./data/registry.db --hours 168

# Pull 15-minute OHLCV candles for a UTC day seeded by the sweep above (3 UTC days ago so even
# right after midnight UTC every birth has >=48h of observation for 24h@6h outcomes), then build
# features using the pull completion time
DAY=$(python3 -c "from datetime import datetime, timezone, timedelta; print((datetime.now(timezone.utc) - timedelta(days=3)).strftime('%Y-%m-%d'))")
python3 ohlcv/pull_ohlcv.py --day "$DAY" --sample 5000 --registry ./data/registry.db --out ./data/ohlcv --key-file ./data/coingecko-api-key
OBS_END=$(python3 -c "from datetime import datetime, timezone; print(datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ'))")
python3 features/builder.py import --ndjson "./data/ohlcv/day-$DAY.ndjson" --registry ./data/registry.db --obs-end "$OBS_END"
python3 features/builder.py build --registry ./data/registry.db
```

### 3. Run the Web Server, Developer Console & Blinks

```bash
# Development server (local HTTP; add --no-warm and omit --key-file if using Path A without CG_API_KEY)
python3 web/server.py --registry ./data/registry.db --key-file ./data/coingecko-api-key --port 3000
```

For production deployment with systemd, origin TLS (`--tls-cert` / `--tls-key`), Traefik (`--trust-proxy`), and UFW proxy isolation matching the supplied `deploy/baserate.yaml` route, follow [`deploy/README.md`](deploy/README.md).

Open **`http://127.0.0.1:3000/`** for the Live Pool Scorer, and **`http://127.0.0.1:3000/dashboard`** for the Solflare Developer Console & Mainnet USDC Billing.

### 4. Optional Daemons (Birth Capture, Forward Logger & Telegram Bot)

```bash
python3 capture/capture_daemon.py --key-file ./data/coingecko-api-key --registry ./data/registry.db
python3 forward/logger.py --key-file ./data/coingecko-api-key --registry ./data/registry.db --dry-run
python3 bot/bot.py --token-file /path/to/telegram-bot-token --registry ./data/registry.db --key-file ./data/coingecko-api-key
```

For an on-chain Devnet forward run (without `--dry-run`), also pass a funded Solana Devnet keypair via `--keypair <path>` (and optional `--fund-from <path>`) plus `DEVNET_RPC_URL` in `.env` so memo commitment transactions can pay Devnet SOL fees.

---

## Verify & Tests

Run the core web, billing, NL-SQL, Telegram bot, and lookalike engine test suites (creates isolated throwaway SQLite registries in temp directories — zero network required):

```bash
python3 -m unittest tests.test_web tests.test_ask tests.test_bot tests.test_engine
```

Latest verification run on the VPS host with headless Chromium and Playwright installed: **`Ran 259 tests ... OK`** across `tests.test_web`, `tests.test_ask`, `tests.test_bot`, and `tests.test_engine` (covers PyNaCl Ed25519 SIWS auth, Mainnet USDC settlement verification, API quota enforcement, 14-day Pro trial guards, `/api/score`, `/api/ask`, `/api/blink`, `/docs`, `/api/docs`, `/api/docs/json`, Telegram formatting, and Playwright `TestBrowser`; note that `TestBrowser` skips automatically when Playwright or Chromium is unavailable). You can run the Playwright UI suite explicitly with:

```bash
python3 -m unittest tests.test_web.TestBrowser
```

---

## Security & Honesty Boundaries

- **Non-Custodial Signing Only:** Users authenticate with off-chain Solflare signatures and construct USDC transfers client-side in their own wallet; the server never sees user private keys.
- **On-Chain Settlement Verification:** Paid API keys are minted only after `/api/billing/confirm` verifies on Solana Mainnet-Beta (`getTransaction` with `commitment="finalized"`) that the authenticated wallet signed the transaction, treasury-owned token accounts received a net USDC increase `>= tier_amount` (checking token-balance `owner` metadata first, with the derived canonical treasury ATA used as fallback only when `owner` metadata is omitted), and both `tx_signature` and the `baserate:<intent_id>` memo have never been used before.
- **No Unbacked Odds or Private RPC Leaks:** Lookalikes below `N = 300` display `insufficient_data`, private Helius RPC URLs stay server-side behind `/api/solana/*`, and every metric ties strictly to its database row count or published JSON proof artifact.
- **Informational Only:** Survival odds describe historical labelled cohorts for pre-trade risk sizing and bot gating; they are not financial advice.

---

<p align="center">
  Built by <a href="https://github.com/sieralabs"><strong>SIERA Labs</strong></a> · Powered by <a href="https://www.coingecko.com/en/api"><strong>CoinGecko API</strong></a> &amp; <a href="https://solana.com"><strong>Solana</strong></a> · Released under the <a href="LICENSE">MIT License</a>.
</p>

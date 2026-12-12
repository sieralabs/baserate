(() => {
  'use strict';

  const SLIDES = [
    {
      id: 'cover',
      number: '01',
      navLabel: 'Cover',
      layout: 'cover',
      kicker: 'SIERA LABS · SUPERTEAM × COINGECKO TRADING TRACK',
      title: 'Survival odds for any Solana token, <em>at the age you meet it.</em>',
      subtitle:
        'Empirical survival oracle built on continuous CoinGecko birth capture, 500 same-launchpad closed-candle lookalikes, and Wilson 95% intervals.',
      badges: ['CoinGecko Pro API', '500 EUCLIDEAN LOOKALIKES', 'Solana Actions + Mainnet USDC'],
      ctas: [
        { label: 'Launch Live Scorer →', href: '/#scorer', primary: true },
        { label: 'Developer Console', href: '/dashboard' },
        { label: 'Calibration Proof', href: '/#calibration' }
      ],
      proofTag: 'OUT-OF-SAMPLE HELD-OUT PROOF',
      proofPill: '1,483 Unseen Pools',
      proofHeroVal: '+10.3%',
      proofHeroDesc: 'Brier skill over launchpad baseline (0.07363 vs 0.08211)',
      kpis: [
        { val: '732,000+', label: 'Birth pools recorded', id: 'deck-stat-registry' },
        { val: '94,664', label: 'Survivorship-free cohort', id: 'deck-stat-cohort' },
        { val: '< 3 pts', label: 'Calibrated error (N ≥ 100)', id: 'deck-stat-error' }
      ],
      note: 'Lead directly with why traders and bots need an empirical base rate: surviving 7-day tokens hide the true mortality of early meme pools.'
    },
    {
      id: 'problem',
      number: '02',
      navLabel: 'Problem',
      layout: 'cards-3',
      kicker: '02 · THE TRADER & AGENT PROBLEM',
      title: 'DEX screeners prune losers—hiding <em>true mortality risk.</em>',
      subtitle:
        'Buying a 3-hour-old pool based on surviving winners creates fatal survivorship bias before risk is ever sized.',
      cards: [
        {
          kicker: 'BIAS 01 · SURVIVORSHIP',
          title: 'Dead Launches Vanish from Leaderboards',
          body: 'Standard trackers prune inactive pairs after a few days, making new pools look far safer than historical cohorts.',
          code: 'Pruned index ≠ true launchpad odds',
          tone: 'risk'
        },
        {
          kicker: 'BIAS 02 · AGE MISMATCH',
          title: 'Comparing New Pools to Old Survivors',
          body: 'A 6-hour token must be judged against peers at exact age 6h—not survivors still trading weeks later.',
          code: 'Zero-lookahead age normalization',
          tone: 'lav'
        },
        {
          kicker: 'BIAS 03 · THIN SAMPLES',
          title: 'Point Guesses Without Confidence Bounds',
          body: 'Bare percentages conceal small-sample noise. Bots need honest sample counts and statistical intervals before execution.',
          code: 'Explicit N < 300 censorship',
          tone: 'mint'
        }
      ],
      callout: {
        label: 'CORE INSIGHT',
        text: 'Rather than guessing tomorrow’s price, Base Rate measures what 500 identical-age historical pools actually did next.'
      },
      note: 'Keep the thesis crystal clear: price prediction fails on thin meme pools; empirical survival rates generalize cleanly out of sample.'
    },
    {
      id: 'solution',
      number: '03',
      navLabel: 'Lookalike v1',
      layout: 'cards-3',
      kicker: '03 · AGE-NORMALIZED LOOKALIKE ENGINE',
      title: 'Five hundred nearest peers from <em>closed-candle features.</em>',
      subtitle:
        'Every prediction reads strictly closed 15-minute candles up to query age—eliminating future leakage at every horizon.',
      cards: [
        {
          kicker: 'STEP 01 · SIX FEATURES',
          title: 'Percentile-Ranked Pool Telemetry',
          body: 'Total volume, 1h & 6h volume, price multiple from first trade, drawdown from peak, and active trading hours.',
          code: 'engine/lookalike.py (6 closed features)',
          tone: 'mint'
        },
        {
          kicker: 'STEP 02 · SAME LAUNCHPAD',
          title: '500 Nearest Euclidean Neighbors',
          body: 'Matches strictly inside the pool’s launchpad cohort at matching age so pump-fun and Raydium dynamics stay separated.',
          code: 'N ≤ 500 Euclidean distance match',
          tone: 'lav'
        },
        {
          kicker: 'STEP 03 · EXPLICIT GATES',
          title: 'Dead Definition + Wilson 95% CI',
          body: 'Dead = zero trades for 24h or price ≤ 10% of peak. Horizons with N < 300 remain withheld as insufficient_data.',
          code: 'Wilson 95% CI · N < 300 withheld',
          tone: 'mint'
        }
      ],
      callout: {
        label: 'SCIENTIFIC HONESTY',
        text: '7d survival stays locked until ≥ 300 lookalikes hold a full week of post-age candles; short horizons still publish safely.'
      },
      note: 'Highlight the zero-lookahead 15m candle rule and N < 300 gate—judges love explicit refusal of unbacked numbers.'
    },
    {
      id: 'calibration',
      number: '04',
      navLabel: 'Calibration',
      layout: 'calibration',
      kicker: '04 · HELD-OUT OUT-OF-SAMPLE PROOF',
      title: 'Calibrated across <em>1,483 unseen 24h</em> &amp; 13,464 7d births.',
      subtitle:
        'Evaluated on out-of-sample birth days; forward predictions anchor SHA-256 hashes on Solana Devnet Memo every 6 hours.',
      rows: [
        { bin: '0.80 – 0.85', n: '138', pred: '83.2%', actual: '84.1%', gap: '+0.9 pts', cls: 'br-mint' },
        { bin: '0.85 – 0.90', n: '95', pred: '88.2%', actual: '91.6%', gap: '+3.3 pts', cls: 'br-lav' },
        { bin: '0.90 – 0.95', n: '480', pred: '93.7%', actual: '91.7%', gap: '-2.0 pts', cls: 'br-mint' },
        { bin: '0.95 – 1.00', n: '665', pred: '97.8%', actual: '97.4%', gap: '-0.4 pts', cls: 'br-mint' },
        { bin: '7d Overall (13,464)', n: '13,464', pred: '0.00942 Brier', actual: 'vs 0.00956 base', gap: '+1.5% skill', cls: 'br-lav' }
      ],
      bounds: [
        { label: '24h Held-Out Brier', value: '0.07363 vs 0.08211 (+10.3% skill)', tone: 'mint' },
        { label: 'Bin Error (N ≥ 100)', value: '< 3 percentage points across every bin', tone: 'mint' },
        { label: 'Devnet Memo Audit', value: '6h forward SHA-256 + daily snapshots', tone: 'lav' }
      ],
      note: 'Point out that every N >= 100 24h calibration bin holds within < 3 percentage points, and 7d error on 98% of pools stays < 3 pts too.'
    },
    {
      id: 'coingecko',
      number: '05',
      navLabel: 'CoinGecko',
      layout: 'grid-2x2',
      kicker: '05 · HOW COINGECKO PRO API IS USED',
      title: 'Continuous birth discovery &amp; <em>explicit closed-candle OHLCV.</em>',
      subtitle:
        'Transforms live CoinGecko On-chain streams into an unpruned historical survival registry without client-side key exposure.',
      cards: [
        {
          kicker: 'STAGE 01 · BIRTH STREAM',
          title: '5-Minute Solana Pool Discovery',
          body: 'Continuous sweep captures every newborn Solana DEX pool within minutes of deployment before attrition removes losers.',
          code: 'GET /api/v3/onchain/pools/megafilter',
          tone: 'mint'
        },
        {
          kicker: 'STAGE 02 · BATCH ENRICH',
          title: 'Up to 50 Pools per Call',
          body: 'Fetches launchpad ID, creation timestamp, FDV, reserves, and 24h volume; refreshes featured pools every 15 minutes.',
          code: 'GET /onchain/networks/solana/pools/multi/{csv}',
          tone: 'lav'
        },
        {
          kicker: 'STAGE 03 · 15M OHLCV',
          title: 'Explicit Empty Intervals Included',
          body: 'Pulls 10.4 days of 15-minute buckets with include_empty_intervals=true so zero-trade hours count honestly.',
          code: 'GET .../ohlcv/minute?aggregate=15&include_empty_intervals=true',
          tone: 'mint'
        },
        {
          kicker: 'STAGE 04 · BUDGET GUARD',
          title: '2m Disk Cache + Daily UTC Cap',
          body: 'Per-process UTC call limiter with graceful stale cache fallback keeps live CoinGecko spend bounded under traffic spikes.',
          code: '--max-calls-per-day + web/live.py',
          tone: 'lav'
        }
      ],
      bounds: [
        { label: 'Registry Scale', value: '732,000+ pools recorded at birth', tone: 'mint' },
        { label: 'Labelled Cohort', value: '94,664 survivorship-free pools w/ 15m candles', tone: 'mint' },
        { label: 'Credential Hygiene', value: 'Server-only CoinGecko Pro key', tone: 'lav' }
      ],
      note: 'Highlight include_empty_intervals=true: without explicit zero-volume intervals, dead hours disappear and bias activity models.'
    },
    {
      id: 'solana',
      number: '06',
      navLabel: 'Solana Native',
      layout: 'grid-2x2',
      kicker: '06 · HOW SOLANA & BLINKS ARE USED',
      title: 'Four native Solana roles across <em>auth, billing, Blinks &amp; proofs.</em>',
      subtitle:
        'From cryptographic wallet authentication to on-chain Mainnet USDC settlement and tamper-evident Devnet calibration logs.',
      cards: [
        {
          kicker: 'ROLE 01 · SOLFLARE SIWS',
          title: 'Passwordless Ed25519 Sessions',
          body: 'Developers sign a nonce at /api/auth/challenge verified via PyNaCl VerifyKey—zero email, passwords, or gas fees.',
          code: 'POST /api/auth/verify (PyNaCl)',
          tone: 'mint'
        },
        {
          kicker: 'ROLE 02 · MAINNET USDC',
          title: 'Non-Custodial SPL Checkout',
          body: 'Builds TransferChecked + Memo (baserate:<intent_id>) to treasury ATA; /api/billing/confirm validates finalized balance delta.',
          code: 'EPjFWdd5…TDt1v · finalized tx check',
          tone: 'lav'
        },
        {
          kicker: 'ROLE 03 · ACTIONS & BLINKS',
          title: 'Inline Swap Odds Preview',
          body: 'Solana Action clients resolve /actions.json and /api/blink for any mint to display dead@24h & reached_2x@7d before swap.',
          code: 'GET /actions.json · /api/blink',
          tone: 'mint'
        },
        {
          kicker: 'ROLE 04 · DEVNET MEMO',
          title: 'Pre-Registered Forecast Proofs',
          body: 'Anchors 6h prediction SHA-256 digests and daily gzipped birth snapshots directly on Solana Devnet Memo.',
          code: 'forward/memo.py · proofs/registry/',
          tone: 'lav'
        }
      ],
      bounds: [
        { label: 'Custody Model', value: 'Zero user keys held server-side', tone: 'mint' },
        { label: 'RPC Security', value: 'Helius URLs isolated behind /api/solana/*', tone: 'lav' },
        { label: 'Telegram Wedge', value: '@baserate_solana_bot live', tone: 'mint' }
      ],
      note: 'Show that Solana is integrated across auth, settlement, distribution (Actions/Blinks), and verifiable audit trails (Devnet Memo).'
    },
    {
      id: 'api-ask',
      number: '07',
      navLabel: 'API & NL-SQL',
      layout: 'api-terminal',
      kicker: '07 · DETERMINISTIC JSON, NL-SQL & TELEGRAM BOT',
      title: 'One pool score call &amp; <em>read-only cohort SQL</em> for bots.',
      subtitle:
        'Trading bots and quant terminals query /api/score for point-in-time mortality odds or ask natural-language cohort questions via /api/ask.',
      steps: [
        {
          kicker: 'ENDPOINT 01 · /API/SCORE',
          title: 'Point-in-Time Lookalike Odds',
          body: 'Returns dead@24h, dead@7d, 95% Wilson CI, matched launchpad N, and percentile ranks.',
          code: 'GET /api/score?address=<pool>'
        },
        {
          kicker: 'ENDPOINT 02 · /API/ASK',
          title: 'Deterministic NL-to-SQL Cohort Engine',
          body: 'Compiles natural language into parameterized read-only SQLite queries with SQL provenance.',
          code: 'GET /api/ask?q=...'
        },
        {
          kicker: 'SURFACE 03 · TELEGRAM & CONSOLE',
          title: 'Self-Serve Keys + Mobile Bot',
          body: 'Mint Explorer & 14d Pro Trial keys in /dashboard, or query any token via @baserate_solana_bot.',
          code: '@baserate_solana_bot'
        }
      ],
      curlCmd:
        'curl -sS -H "X-API-Key: br_live_YOUR_KEY" \\\n  "https://baserate.sieralabs.com/api/score?address=3W7gugHENhZdMQZNXreqceS1aSZrcyxT4wfkcLqhqJG5m"',
      sampleJson: `{
  "launchpad": "pump-fun",
  "age_hours": 6.68,
  "lookalikes": 500,
  "dead_24h": 0.33,
  "wilson_95_ci": [0.29, 0.37],
  "dead_7d": 0.92,
  "status": "calibrated"
}`,
      note: 'Show real API ergonomics: clean JSON schema, exact Wilson confidence interval, and natural-language SQL provenance.'
    },
    {
      id: 'business',
      number: '08',
      navLabel: 'Pricing',
      layout: 'pricing',
      kicker: '08 · BUSINESS MODEL & MAINNET USDC BILLING',
      title: 'Free distribution wedge. <em>Metered bot &amp; fund scale in USDC.</em>',
      subtitle:
        'Public cards, Blinks, and @baserate_solana_bot drive discovery; bots and desks pay via Mainnet SPL USDC in /dashboard.',
      tiers: [
        {
          stage: 'Free Sandbox',
          name: 'Explorer API',
          price: '0 USDC',
          rpm: '60 RPM',
          quota: '500 req / day',
          desc: 'Self-serve via Solflare SIWS (up to 3 active keys/wallet) across cached & /api/ask endpoints.'
        },
        {
          stage: '14-Day Trial → Paid',
          name: 'Pro Agent API',
          price: '10 USDC',
          rpm: '300 RPM',
          quota: '50,000 req / day',
          desc: 'Pre-trade circuit breaker for sniper bots, terminals, and agents with 1-click 14-day trial.',
          featured: true
        },
        {
          stage: 'Enterprise Feed',
          name: 'High-Volume API',
          price: '50 USDC',
          rpm: '1,200 RPM',
          quota: '500,000 req / day',
          desc: 'High-throughput cohort SQL access, Blinks integration, and Devnet calibration proofs.'
        }
      ],
      settlement:
        'Anti-Replay On-Chain Settlement: /api/billing/confirm checks finalized Solana RPC signer, net treasury ATA USDC credit delta ≥ tier amount, unique tx_signature lock, and single-use baserate:<intent_id> memo.',
      note: 'Clarify burst protection honestly: live uncached CoinGecko builds share a 10-burst/min per-IP ceiling while cached /api/score and /api/ask scale up to 500k req/day.'
    },
    {
      id: 'moat',
      number: '09',
      navLabel: 'Moat & Proof',
      layout: 'moat',
      kicker: '09 · COMPOUNDING MOAT & VERIFIED CODEBASE',
      title: 'A time-series birth dataset <em>screener forks cannot backfill.</em>',
      subtitle:
        'Continuous capture of every newborn pool paired with 243 core / 259 full passing unit & Playwright tests.',
      rows: [
        {
          cap: 'Historical Birth Registry',
          screeners: 'Prunes dead meme tokens after days',
          baserate: '732,000+ pools logged since birth + 94,664 cohort'
        },
        {
          cap: 'Feature Timing Integrity',
          screeners: 'Static snapshots or future leakage',
          baserate: 'Zero-lookahead closed 15m candles at exact query age'
        },
        {
          cap: 'Uncertainty & Calibration',
          screeners: 'Zero confidence intervals or Brier eval',
          baserate: 'Wilson 95% CI, N < 300 withheld, 0.07363 held-out Brier'
        },
        {
          cap: 'Agent Auth & Settlement',
          screeners: 'Card paywalls or brittle scraping',
          baserate: 'PyNaCl Solflare SIWS + Mainnet USDC + Solana Blinks'
        }
      ],
      bounds: [
        { label: 'Core & Full Tests', value: '243 Core · 259 Full Suite Passing', tone: 'mint' },
        { label: 'Forward Commitments', value: '6h Devnet Memo SHA-256 Proofs', tone: 'lav' },
        { label: 'Stack Footprint', value: 'Python 3.12 Stdlib + PyNaCl + Three.js', tone: 'mint' }
      ],
      note: 'Why the dataset compounds every day: late entrants cannot reconstruct empty-interval candles for pruned dead pools.'
    },
    {
      id: 'roadmap',
      number: '10',
      navLabel: 'Roadmap & CTA',
      layout: 'roadmap',
      kicker: '10 · LIVE TODAY & NEXT MILESTONES',
      title: 'Verify survival odds live on <em>baserate.sieralabs.com.</em>',
      subtitle:
        'Production web oracle, Solana Blinks, Telegram bot, and Solflare USDC Console running continuously today.',
      shipped: [
        {
          kicker: 'LIVE NOW',
          title: '5-Min Capture Daemon + Lookalike v1',
          body: 'Recording live Solana DEX births into SQLite registry, serving /api/score, /api/ask, and 6h Devnet Memo proofs.',
          tone: 'mint'
        },
        {
          kicker: 'LIVE NOW',
          title: 'Console, Blinks & Telegram Bot',
          body: 'Ed25519 Solflare SIWS, Explorer/14d Trial/Pro/Enterprise USDC keys, Solana Actions, and @baserate_solana_bot.',
          tone: 'mint'
        }
      ],
      nextUp: [
        {
          kicker: 'NEXT PHASE',
          title: 'Expanded DEX Cohort Coverage',
          body: 'Per-launchpad calibration tables as additional Solana DEX routers pass the N ≥ 300 lookalike volume gate.',
          tone: 'lav'
        },
        {
          kicker: 'NEXT PHASE',
          title: 'Real-Time Agent Guard Webhooks',
          body: 'Streaming cohort mortality shifts and Devnet proof verification hooks for Pro & Enterprise execution bots.',
          tone: 'lav'
        }
      ],
      actions: [
        { label: 'Launch Live Scorer →', href: '/#scorer', primary: true },
        { label: 'Open /dashboard Console', href: '/dashboard' },
        { label: 'Open Telegram Bot ↗', href: 'https://t.me/baserate_solana_bot', external: true },
        { label: 'Audit GitHub Repo ↗', href: 'https://github.com/sieralabs/baserate', external: true }
      ],
      note: 'Invite judges to score any pool on /#scorer, query /api/ask, test /actions.json Blink, or claim a Free Sandbox / 14d Trial key on /dashboard.'
    }
  ];

  let activeIndex = 0;
  let viewMode = 'stage';
  let showNotes = false;
  let copiedCurl = false;
  let liveStats = null;

  const root = document.getElementById('br-pitch-root');
  if (!root) return;

  function esc(str) {
    return String(str)
      .replace(/&/g, '&amp;')
      .replace(/</g, '&lt;')
      .replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;');
  }

  function renderBody(slide) {
    if (slide.layout === 'cover') {
      const kpis = slide.kpis
        .map((k) => {
          let val = k.val;
          if (k.id === 'deck-stat-registry' && liveStats && liveStats.registry_pools) {
            val = Number(liveStats.registry_pools).toLocaleString('en-US') + '+';
          }
          if (k.id === 'deck-stat-cohort' && liveStats && liveStats.cohort_pools) {
            val = Number(liveStats.cohort_pools).toLocaleString('en-US');
          }
          return `<div class="br-kpi-box"><b>${esc(val)}</b><span>${esc(k.label)}</span></div>`;
        })
        .join('');
      return `
        <div class="br-cover-grid">
          <div class="br-cover-copy">
            <div class="br-pill-row">${slide.badges.map((b) => `<span class="br-meta-pill">${esc(b)}</span>`).join('')}</div>
            <div class="br-action-row">${slide.ctas
              .map((c) => `<a href="${esc(c.href)}" class="${c.primary ? 'br-btn-primary' : 'br-btn-secondary'}">${esc(c.label)}</a>`)
              .join('')}</div>
          </div>
          <aside class="br-proof-panel" aria-label="Benchmark summary">
            <div class="br-proof-top">
              <span class="br-proof-tag">${esc(slide.proofTag)}</span>
              <span class="br-proof-pill">${esc(slide.proofPill)}</span>
            </div>
            <div class="br-proof-hero">
              <strong>${esc(slide.proofHeroVal)}</strong>
              <span>${esc(slide.proofHeroDesc)}</span>
            </div>
            <div class="br-proof-kpis">${kpis}</div>
          </aside>
        </div>
      `;
    }

    if (slide.layout === 'cards-3') {
      return `
        <div class="br-stack">
          <div class="br-cards-3">${slide.cards
            .map(
              (c) => `
              <article class="br-card tone-${c.tone || 'mint'}">
                <span class="br-card-kicker">${esc(c.kicker)}</span>
                <h3>${esc(c.title)}</h3>
                <p>${esc(c.body)}</p>
                ${c.code ? `<code>${esc(c.code)}</code>` : ''}
              </article>`
            )
            .join('')}</div>
          ${slide.callout ? `<div class="br-callout"><strong>${esc(slide.callout.label)}</strong><span>${esc(slide.callout.text)}</span></div>` : ''}
        </div>
      `;
    }

    if (slide.layout === 'calibration') {
      return `
        <div class="br-stack">
          <div class="br-cal-table-wrap">
            <table class="br-table">
              <thead>
                <tr>
                  <th>Predicted Bin / Cohort</th>
                  <th>Test Pools</th>
                  <th>Predicted / Brier</th>
                  <th>Actual Outcome</th>
                  <th>Calibration Error / Skill</th>
                </tr>
              </thead>
              <tbody>${slide.rows
                .map(
                  (r) => `
                  <tr>
                    <td><strong>${esc(r.bin)}</strong></td>
                    <td>${esc(r.n)}</td>
                    <td>${esc(r.pred)}</td>
                    <td>${esc(r.actual)}</td>
                    <td class="${esc(r.cls)}">${esc(r.gap)}</td>
                  </tr>`
                )
                .join('')}</tbody>
            </table>
          </div>
          <div class="br-bounds-row">${slide.bounds
            .map((b) => `<div class="br-bound-pill tone-${b.tone || 'mint'}"><span>${esc(b.label)}</span><strong>${esc(b.value)}</strong></div>`)
            .join('')}</div>
        </div>
      `;
    }

    if (slide.layout === 'grid-2x2') {
      return `
        <div class="br-stack">
          <div class="br-grid-2x2">${slide.cards
            .map(
              (c) => `
              <article class="br-card tone-${c.tone || 'mint'}">
                <span class="br-card-kicker">${esc(c.kicker)}</span>
                <h3>${esc(c.title)}</h3>
                <p>${esc(c.body)}</p>
                ${c.code ? `<code>${esc(c.code)}</code>` : ''}
              </article>`
            )
            .join('')}</div>
          <div class="br-bounds-row">${slide.bounds
            .map((b) => `<div class="br-bound-pill tone-${b.tone || 'mint'}"><span>${esc(b.label)}</span><strong>${esc(b.value)}</strong></div>`)
            .join('')}</div>
        </div>
      `;
    }

    if (slide.layout === 'api-terminal') {
      return `
        <div class="br-api-grid">
          <div class="br-api-steps">${slide.steps
            .map(
              (s) => `
              <article class="br-step-card">
                <span class="br-card-kicker">${esc(s.kicker)}</span>
                <h3>${esc(s.title)}</h3>
                <p>${esc(s.body)}</p>
                <code>${esc(s.code)}</code>
              </article>`
            )
            .join('')}</div>
          <div class="br-terminal">
            <div class="br-term-top">
              <span class="br-term-title">GET /api/score · point-in-time response</span>
              <button type="button" class="br-copy-btn" data-action="copy-curl">${copiedCurl ? 'Copied ✓' : 'Copy curl'}</button>
            </div>
            <pre class="br-term-cmd"><code>$ ${esc(slide.curlCmd)}</code></pre>
            <pre class="br-term-json"><code>${esc(slide.sampleJson)}</code></pre>
          </div>
        </div>
      `;
    }

    if (slide.layout === 'pricing') {
      return `
        <div class="br-stack">
          <div class="br-cards-3">${slide.tiers
            .map(
              (t) => `
              <article class="br-tier-card ${t.featured ? 'is-featured' : ''}">
                <span class="br-card-kicker">${esc(t.stage)}</span>
                <h3>${esc(t.name)}</h3>
                <strong class="br-tier-price">${esc(t.price)}</strong>
                <div class="br-tier-metrics">
                  <span>${esc(t.rpm)}</span>
                  <span>${esc(t.quota)}</span>
                </div>
                <p>${esc(t.desc)}</p>
              </article>`
            )
            .join('')}</div>
          <div class="br-settlement-box">
            <span class="br-card-kicker">ON-CHAIN MAINNET USDC CHECKOUT</span>
            <p>${esc(slide.settlement)}</p>
          </div>
        </div>
      `;
    }

    if (slide.layout === 'moat') {
      return `
        <div class="br-stack">
          <div class="br-moat-wrap">
            <table class="br-table">
              <thead>
                <tr>
                  <th>Dimension</th>
                  <th>Public DEX Screeners</th>
                  <th>Base Rate (SIERA Labs)</th>
                </tr>
              </thead>
              <tbody>${slide.rows
                .map(
                  (r) => `
                  <tr>
                    <td><strong>${esc(r.cap)}</strong></td>
                    <td>${esc(r.screeners)}</td>
                    <td class="br-mint">${esc(r.baserate)}</td>
                  </tr>`
                )
                .join('')}</tbody>
            </table>
          </div>
          <div class="br-bounds-row">${slide.bounds
            .map((b) => `<div class="br-bound-pill tone-${b.tone || 'mint'}"><span>${esc(b.label)}</span><strong>${esc(b.value)}</strong></div>`)
            .join('')}</div>
        </div>
      `;
    }

    // roadmap
    return `
      <div class="br-stack">
        <div class="br-roadmap-cols">
          <div>
            <span class="br-card-kicker">DEPLOYED IN PRODUCTION TODAY</span>
            <div class="br-roadmap-cards">${slide.shipped
              .map(
                (i) => `
                <article class="br-card tone-${i.tone}">
                  <span class="br-card-kicker">${esc(i.kicker)}</span>
                  <h3>${esc(i.title)}</h3>
                  <p>${esc(i.body)}</p>
                </article>`
              )
              .join('')}</div>
          </div>
          <div>
            <span class="br-card-kicker">NEXT EXPANSION</span>
            <div class="br-roadmap-cards">${slide.nextUp
              .map(
                (i) => `
                <article class="br-card tone-${i.tone}">
                  <span class="br-card-kicker">${esc(i.kicker)}</span>
                  <h3>${esc(i.title)}</h3>
                  <p>${esc(i.body)}</p>
                </article>`
              )
              .join('')}</div>
          </div>
        </div>
        <div class="br-action-row">${slide.actions
          .map((a) =>
            a.external
              ? `<a href="${esc(a.href)}" target="_blank" rel="noopener noreferrer" class="br-btn-secondary">${esc(a.label)}</a>`
              : `<a href="${esc(a.href)}" class="${a.primary ? 'br-btn-primary' : 'br-btn-secondary'}">${esc(a.label)}</a>`
          )
          .join('')}</div>
      </div>
    `;
  }

  function render() {
    const total = SLIDES.length;
    const active = SLIDES[activeIndex];
    const pct = Math.round(((activeIndex + 1) / total) * 100);

    const slidesHtml = SLIDES.map((slide, idx) => {
      const isAct = idx === activeIndex;
      const heading = idx === 0 ? `<h1 class="br-heading">${slide.title}</h1>` : `<h2 class="br-heading">${slide.title}</h2>`;
      const edgeArrows =
        viewMode === 'stage'
          ? `
          <button type="button" class="br-edge-arrow is-prev no-print" data-action="prev" aria-label="Previous slide" ${idx === 0 ? 'disabled' : ''}>‹</button>
          <button type="button" class="br-edge-arrow is-next no-print" data-action="next" aria-label="Next slide" ${idx === total - 1 ? 'disabled' : ''}>›</button>`
          : '';
      const inlineNav =
        viewMode === 'stage'
          ? `
          <div class="br-inline-nav no-print">
            <button type="button" class="br-inline-btn" data-action="prev" ${idx === 0 ? 'disabled' : ''}>← Prev</button>
            <div class="br-inline-progress" aria-hidden="true"><div class="br-inline-progress-fill" style="width:${pct}%"></div></div>
            <span class="br-inline-count">${slide.number}/${String(total).padStart(2, '0')}</span>
            <button type="button" class="br-inline-btn is-next" data-action="next" ${idx === total - 1 ? 'disabled' : ''}>Next Slide →</button>
          </div>`
          : '';

      return `
        <section id="${esc(slide.id)}" class="br-slide-frame ${isAct ? 'is-stage-active' : ''}" aria-label="Slide ${slide.number}">
          ${edgeArrows}
          <header class="br-slide-head">
            <div class="br-title-group">
              <p class="br-kicker">${slide.kicker}</p>
              ${heading}
              <p class="br-subtitle">${slide.subtitle}</p>
            </div>
            <div class="br-counter-badge">
              <span>SLIDE</span>
              <strong>${slide.number} / ${String(total).padStart(2, '0')}</strong>
            </div>
          </header>
          <div class="br-slide-body">${renderBody(slide)}</div>
          <footer class="br-slide-foot">
            <span class="br-foot-meta">Base Rate · SIERA Labs · Superteam × CoinGecko Trading Track</span>
            ${inlineNav}
          </footer>
        </section>
      `;
    }).join('');

    const pillsHtml =
      viewMode === 'stage'
        ? `<nav class="br-slide-pills chips no-print" aria-label="Pitch deck slide index">${SLIDES.map(
            (s, i) => `
            <button type="button" class="br-slide-pill ${i === activeIndex ? 'is-active' : ''}" data-slide-idx="${i}" ${i === activeIndex ? 'aria-current="step"' : ''}>
              <span>${s.number}</span>
              <strong>${esc(s.navLabel)}</strong>
            </button>`
          ).join('')}</nav>`
        : '';

    const notesHtml =
      viewMode === 'stage' && showNotes
        ? `<aside class="br-notes-drawer no-print" aria-label="Speaker notes">
            <span class="br-card-kicker">SPEAKER NOTES · SLIDE ${active.number}</span>
            <p>${esc(active.note)}</p>
          </aside>`
        : '';

    root.innerHTML = `
      <div class="br-deck-toolbar no-print">
        <div class="br-deck-left">
          <p class="br-deck-kicker"><span class="br-deck-dot"></span>PITCH DECK · 10 SLIDES</p>
          <span class="br-score-badge">CALIBRATED ORACLE · 100/100 SPEC</span>
        </div>
        <div class="br-deck-actions">
          <div class="br-mode-group" role="group" aria-label="Deck view mode">
            <button type="button" class="br-mode-btn ${viewMode === 'stage' ? 'is-active' : ''}" data-mode="stage">Stage (${active.number}/10)</button>
            <button type="button" class="br-mode-btn ${viewMode === 'all' ? 'is-active' : ''}" data-mode="all">All 10 Slides</button>
          </div>
          <button type="button" class="br-tool-btn ${showNotes ? 'is-active' : ''}" data-action="toggle-notes" aria-pressed="${showNotes}">${showNotes ? 'Hide Notes' : 'Speaker Notes'}</button>
          <button type="button" class="br-print-btn" data-action="print">Print / Save PDF</button>
        </div>
      </div>
      ${pillsHtml}
      <div class="${viewMode === 'all' ? 'br-all-slides' : 'br-stage-list'}">${slidesHtml}</div>
      ${notesHtml}
    `;
  }

  function goTo(idx) {
    activeIndex = Math.max(0, Math.min(SLIDES.length - 1, idx));
    const slide = SLIDES[activeIndex];
    if (slide && window.history && window.history.replaceState) {
      window.history.replaceState(null, '', '#' + slide.id);
    }
    render();
  }

  function syncHash() {
    const hash = window.location.hash.replace(/^#/, '');
    if (!hash) return;
    const idx = SLIDES.findIndex((s) => s.id === hash || s.number === hash);
    if (idx >= 0) activeIndex = idx;
  }

  root.addEventListener('click', (e) => {
    const btn = e.target.closest('button');
    if (!btn) return;
    const action = btn.dataset.action;
    if (btn.dataset.slideIdx !== undefined) {
      goTo(Number(btn.dataset.slideIdx));
      return;
    }
    if (btn.dataset.mode) {
      viewMode = btn.dataset.mode;
      render();
      return;
    }
    if (action === 'prev') goTo(activeIndex - 1);
    else if (action === 'next') goTo(activeIndex + 1);
    else if (action === 'toggle-notes') {
      showNotes = !showNotes;
      render();
    } else if (action === 'print') {
      window.print();
    } else if (action === 'copy-curl') {
      const apiSlide = SLIDES.find((s) => s.layout === 'api-terminal');
      if (apiSlide && navigator.clipboard && navigator.clipboard.writeText) {
        navigator.clipboard.writeText(apiSlide.curlCmd).then(() => {
          copiedCurl = true;
          render();
          setTimeout(() => {
            copiedCurl = false;
            render();
          }, 1800);
        }).catch(() => {});
      }
    }
  });

  window.addEventListener('keydown', (e) => {
    const tag = document.activeElement && document.activeElement.tagName;
    if (tag === 'INPUT' || tag === 'TEXTAREA' || tag === 'SELECT') return;
    if (e.metaKey || e.ctrlKey || e.altKey) return;
    if ((e.key === 'ArrowRight' || e.key === 'PageDown') && viewMode === 'stage') {
      e.preventDefault();
      goTo(activeIndex + 1);
    } else if ((e.key === 'ArrowLeft' || e.key === 'PageUp') && viewMode === 'stage') {
      e.preventDefault();
      goTo(activeIndex - 1);
    } else if (e.key === 'Home') {
      e.preventDefault();
      goTo(0);
    } else if (e.key === 'End') {
      e.preventDefault();
      goTo(SLIDES.length - 1);
    } else if (e.key.toLowerCase() === 'g') {
      e.preventDefault();
      viewMode = viewMode === 'stage' ? 'all' : 'stage';
      render();
    } else if (e.key.toLowerCase() === 'n') {
      e.preventDefault();
      showNotes = !showNotes;
      render();
    }
  });

  window.addEventListener('hashchange', () => {
    syncHash();
    render();
  });

  syncHash();
  render();

  fetch('/api/health', { headers: { accept: 'application/json' } })
    .then((r) => (r.ok ? r.json() : null))
    .then((data) => {
      if (!data) return;
      liveStats = {
        registry_pools: data.registry_pools || data.pools,
        cohort_pools: data.cohort_unbiased || data.cohort_pools || data.unbiased_pools
      };
      const pulse = document.getElementById('pulse');
      const status = document.getElementById('status');
      if (pulse) pulse.classList.add('on');
      if (status) status.textContent = 'live';
      if (activeIndex === 0) render();
    })
    .catch(() => {});
})();

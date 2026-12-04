/* Base Rate card. Vanilla JS: one fetch per pool, two SVG charts, one
   canvas share image. No framework, no build step. Numbers are rendered
   exactly as the engine returns them; nothing is estimated client-side. */

(() => {
  'use strict';

  const $ = (s) => document.querySelector(s);
  const state = { address: null, card: null, tick: null, seq: 0 };
  const ADDRESS_RE = /^[1-9A-HJ-NP-Za-km-z]{32,44}$/;

  /* ---------- formatting ---------- */
  const pct = (x, d = 0) => `${(x * 100).toFixed(d)}%`;

  function fmtAge(hours) {
    if (!isFinite(hours) || hours < 0) return '—';
    if (hours < 1) return `${Math.round(hours * 60)}m`;
    if (hours < 48) {
      const h = Math.floor(hours);
      const m = Math.round((hours - h) * 60);
      if (m === 60) return `${h + 1}h`;
      return m ? `${h}h ${m}m` : `${h}h`;
    }
    const d = Math.floor(hours / 24);
    const h = Math.round(hours - d * 24);
    if (h === 24) return `${d + 1}d`;
    return h ? `${d}d ${h}h` : `${d}d`;
  }

  function shortAge(hours) {
    if (hours < 10) return fmtAge(hours);
    if (hours < 48) return `${Math.floor(hours)}h`;
    return fmtAge(hours);
  }

  function money(x) {
    if (x == null || !isFinite(x)) return null;
    if (x >= 1e9) return `$${(x / 1e9).toFixed(1)}B`;
    if (x >= 1e6) return `$${(x / 1e6).toFixed(1)}M`;
    if (x >= 1e3) return `$${(x / 1e3).toFixed(1)}k`;
    return `$${x.toFixed(0)}`;
  }

  function price(x) {
    if (x == null || !isFinite(x) || x <= 0) return null;
    if (x < 0.001) return `$${x.toPrecision(2)}`;
    if (x < 1) return `$${x.toPrecision(4)}`;
    return `$${x.toFixed(2)}`;
  }

  const esc = (s) => String(s == null ? '' : s)
    .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;');

  const count = (n) => Number(n || 0).toLocaleString('en-US');

  function utcTime(iso) {
    if (!iso) return '';
    const d = new Date(iso);
    if (isNaN(d)) return '';
    return `${String(d.getUTCHours()).padStart(2, '0')}:${String(d.getUTCMinutes()).padStart(2, '0')} UTC`;
  }

  function utcDate(iso) {
    const d = new Date(iso);
    if (isNaN(d)) return '';
    return `${d.getUTCDate()} ${d.toLocaleString('en-US', { month: 'short', timeZone: 'UTC' })}`;
  }

  async function getJSON(url) {
    const r = await fetch(url, { headers: { Accept: 'application/json' } });
    let body = null;
    try { body = await r.json(); } catch (_) { body = null; }
    return [r.status, body];
  }

  const curlFor = (addr) => `curl "${location.origin}/api/score?address=${addr}"`;

  /* ---------- render ---------- */
  function metaLine(card) {
    const p = card.pool;
    const bits = [];
    const mcap = money(p.mcap_usd ?? p.fdv_usd);
    if (mcap) bits.push(`${mcap} ${p.mcap_usd != null ? 'mcap' : 'FDV'}`);
    if (price(p.price_usd)) bits.push(price(p.price_usd));
    const vol = money(p.vol_h24_usd);
    if (vol) bits.push(`${vol} 24h vol`);
    if (bits.length) {
      const lag = Date.parse(card.generated_at) - Date.parse(p.market_as_of);
      if (p.market_source === 'birth_snapshot') {
        bits.push(`at birth${p.market_as_of ? ` (${utcDate(p.market_as_of)} ${utcTime(p.market_as_of)})` : ''}`);
      } else if (lag > 10 * 60 * 1000) {
        bits.push(`as of ${utcTime(p.market_as_of)}`);
      }
    }
    bits.push(`${p.address.slice(0, 4)}…${p.address.slice(-4)}`);
    return bits.join(' · ');
  }

  function render(card) {
    state.card = card;
    state.address = card.pool.address;
    const p = card.pool;
    const s = card.score || {};
    const odds = s.odds || {};
    const el = $('#card');
    el.setAttribute('aria-busy', 'false');
    el.classList.remove('is-error');

    $('#sym').textContent = p.symbol || p.name || 'Unknown pool';
    $('#pad').textContent = p.launchpad || 'unknown launchpad';
    $('#meta').textContent = metaLine(card);

    /* the age ticks only on a live read; a snapshot shows the age it was scored at */
    const born = Date.parse(p.created_at);
    const showAge = () => {
      const h = p.data === 'live' ? (Date.now() - born) / 3.6e6 : p.age_hours;
      $('#age').textContent = fmtAge(Math.max(0, h));
    };
    showAge();
    clearInterval(state.tick);
    if (p.data === 'live') state.tick = setInterval(showAge, 1000);

    const label = { live: 'live', cached: 'cached copy', cohort_snapshot: 'cohort snapshot' }[p.data] || p.data;
    $('#asof').textContent = `${label} · as of ${utcTime(p.as_of || card.generated_at)}`;
    $('#apicode').textContent = curlFor(p.address);
    $('#apilink').href = `/api/score?address=${encodeURIComponent(p.address)}`;
    fillProvenance(card);
    markChip(p.address);

    const big = $('#big');
    const verdict = $('#verdict');
    const ci = $('#ci');

    if (s.reason) {
      big.className = 'big is-hidden';
      big.textContent = '—';
      verdict.innerHTML = reasonCopy(s.reason, card);
      ci.textContent = '';
      clearPanels();
      return;
    }

    const dead = odds.dead_next24h || {};
    const n24 = dead.n || 0;
    if (dead.p == null) {
      big.className = 'big is-hidden';
      big.textContent = 'N<300';
      verdict.innerHTML = n24
        ? `Only <b>${n24}</b> labelled lookalikes on <b>${esc(p.launchpad)}</b> have a 24-hour outcome ` +
          'at this age. Below 300 the card publishes no odds: a rate from fewer pools is noise with ' +
          'a confidence interval attached.'
        : `No labelled lookalike on <b>${esc(p.launchpad)}</b> has a 24-hour outcome at this age yet, ` +
          'so the card publishes no odds.';
      ci.textContent = `candidates at this age: ${count(s.n_candidates)} · with a 24h outcome: ${count(n24)}`;
    } else {
      big.className = 'big';
      big.innerHTML = `${(dead.p * 100).toFixed(0)}<span class="pct">%</span>`;
      verdict.innerHTML = `of the <b>${count(n24)}</b> pools most like this one when it was ` +
        `<b>${esc(shortAge(p.age_hours))}</b> old were <span class="dead">dead</span> ` +
        '24 hours later.';
      ci.innerHTML = `<strong>95% CI ${pct(dead.ci95[0])}–${pct(dead.ci95[1])}</strong> · N = ${count(n24)} · ` +
        'dead = no trade in 24h, or price ≤ 10% of its peak';
    }

    /* the lookalike definition, with this pool's own readings */
    drawMatch(card);

    /* 7-day block: real numbers when they exist, the lock and its reason when they don't */
    const strip = $('#strip7d');
    const d7 = odds.dead_7d || {};
    strip.hidden = false;
    if (d7.p != null) {
      strip.innerHTML = '<b class="live">7 days</b>' +
        `<span>${pct(d7.p)} of ${count(d7.n)} lookalikes were dead 7 days later ` +
        `(95% CI ${pct(d7.ci95[0])}–${pct(d7.ci95[1])}).</span>`;
    } else {
      const n7 = d7.n || 0;
      strip.innerHTML = '<b>7-day odds</b><span>Locked: ' +
        (n7 ? `only ${count(n7)} lookalikes have a full week of candles after this age, ` +
          'and no rate is published below 300.'
          : 'no lookalike has a full week of candles after this age yet.') +
        ' It fills in as older birth days are pulled again with a full week of candles.</span>';
    }

    $('#life-fig').hidden = false;
    $('#price-fig').hidden = false;
    drawLife(card);
    drawPrice(card);
    drawExit(card);
  }

  function reasonCopy(reason, card) {
    const p = card.pool;
    if (reason === 'no_candles_by_age') {
      return 'No complete hourly candle yet. The first honest read of this pool is at one hour old.';
    }
    if (reason === 'no_candidates') {
      const known = (card.provenance || {}).launchpad_known;
      return known
        ? `No labelled <b>${esc(p.launchpad)}</b> pool is observable at <b>${esc(fmtAge(p.age_hours))}</b> old. ` +
          'The labelled cohort covers the first days of a pool\'s life.'
        : `The labelled cohort has no pools from <b>${esc(p.launchpad)}</b> yet, so there are no lookalikes to count.`;
    }
    return `The engine returned no score (${esc(reason)}).`;
  }

  function clearPanels() {
    $('#match').hidden = true;
    $('#strip7d').hidden = true;
    $('#exit').hidden = true;
    $('#life-fig').hidden = true;
    $('#price-fig').hidden = true;
    $('#chart').innerHTML = '';
    $('#readout').textContent = '';
    $('#life-sub').textContent = '';
    $('#pricechart').innerHTML = '';
    $('#pricereadout').textContent = '';
    $('#price-sub').textContent = '';
  }

  /* ---------- lookalike definition ---------- */
  function drawMatch(card) {
    const box = $('#match');
    const f = (card.score || {}).features;
    if (!f) {
      box.hidden = true;
      return;
    }
    const num = (x) => (Number.isInteger(x) ? String(x) : x.toFixed(1));
    const n = ((card.score.odds || {}).dead_next24h || {}).n;
    $('#match-lab').innerHTML = `Lookalikes: ${n ? `the <b>${count(n)}</b>` : 'the'} ` +
      `${esc(card.pool.launchpad)} pools nearest to these six readings, each taken at ` +
      `<b>${esc(shortAge(card.pool.age_hours))}</b> old`;
    const items = [
      [money(f.cum_volume_usd) || '$0', 'volume so far'],
      [money(f.vol_last_1h) || '$0', 'last hour'],
      [money(f.vol_last_6h) || '$0', 'last 6 hours'],
      [`${f.price_multiple >= 10 ? f.price_multiple.toFixed(0) : f.price_multiple.toFixed(2)}×`, 'first-trade price'],
      [pct(f.drawdown), 'below its peak'],
      [num(f.traded_hours), f.traded_hours === 1 ? 'hour with trades' : 'hours with trades'],
    ];
    $('#match-list').innerHTML = items
      .map(([v, lab]) => `<li><b>${esc(v)}</b> ${esc(lab)}</li>`).join('');
    box.hidden = false;
  }

  /* ---------- chart frame ---------- */
  function frame(wrap) {
    /* build at the container's real width so 1 SVG unit = 1 CSS px */
    const W = Math.max(240, Math.min(760, Math.round(wrap.clientWidth || 620)));
    const narrow = W < 480;
    return { W, H: narrow ? 210 : 236, L: narrow ? 40 : 46, R: 14, T: 16, B: 30, narrow };
  }

  function marker(x, y, W, R, yBase) {
    const lx = Math.min(x + 9, W - R - 64);
    return `
  <line x1="${x.toFixed(1)}" x2="${x.toFixed(1)}" y1="${y.toFixed(1)}" y2="${yBase.toFixed(1)}"
        stroke="rgba(243,245,248,.42)" stroke-width="1" stroke-dasharray="3 3"/>
  <circle cx="${x.toFixed(1)}" cy="${y.toFixed(1)}" r="4.5" class="you-dot" stroke="#141416" stroke-width="2"/>
  <text x="${lx.toFixed(1)}" y="${(y - 10).toFixed(1)}" class="you">you are here</text>`;
  }

  /* ---------- life curve ---------- */
  function drawLife(card) {
    const life = (card.path && card.path.life) || { points: [] };
    const pts = life.points || [];
    const wrap = $('#chart');
    const pad = card.pool.launchpad;
    $('#life-sub').textContent =
      `share of ${life.n_pools ? count(life.n_pools) : 'the'} labelled ${pad} pools still trading, by age`;

    if (pts.length < 3) {
      wrap.innerHTML = '<p class="readout chart-empty">Not enough labelled history on this launchpad to draw a life curve.</p>';
      $('#readout').textContent = '';
      return;
    }

    const { W, H, L, R, T, B, narrow } = frame(wrap);
    const HMAX = 48;
    const YMIN = 0.001;
    const x = (h) => L + (Math.log2(Math.max(1, Math.min(HMAX, h))) / Math.log2(HMAX)) * (W - L - R);
    const y = (v) => T + (1 - (Math.log10(Math.max(YMIN, Math.min(1, v))) + 3) / 3) * (H - T - B);

    const path = pts.map((q, i) => `${i ? 'L' : 'M'}${x(q.h).toFixed(1)},${y(q.alive).toFixed(1)}`).join('');
    const area = `${path}L${x(pts[pts.length - 1].h).toFixed(1)},${y(YMIN)}L${x(pts[0].h).toFixed(1)},${y(YMIN)}Z`;

    const age = card.pool.age_hours;
    const last = pts[pts.length - 1];
    const inRange = age <= last.h;
    const at = pts.filter((q) => q.h <= Math.floor(age)).pop() || pts[0];
    const xm = x(Math.max(1, Math.min(HMAX - 0.4, age)));

    let grid = '';
    [[1, '100%'], [0.1, '10%'], [0.01, '1%'], [0.001, '0.1%']].forEach(([v, lab]) => {
      grid += `<line x1="${L}" x2="${W - R}" y1="${y(v)}" y2="${y(v)}" stroke="rgba(243,245,248,${v === 1 ? 0.13 : 0.055})"/>`;
      grid += `<text x="${L - 8}" y="${y(v) + 3.5}" text-anchor="end" class="ax">${lab}</text>`;
    });
    (narrow ? [1, 2, 4, 8, 24, 48] : [1, 2, 4, 8, 16, 24, 48]).forEach((h) => {
      grid += `<text x="${x(h)}" y="${H - 12}" text-anchor="middle" class="ax">${h}h</text>`;
    });

    wrap.innerHTML = `
<svg viewBox="0 0 ${W} ${H}" role="img" aria-label="Share of ${esc(pad)} pools still trading by age">
  <defs>
    <linearGradient id="lifeFill" x1="0" y1="0" x2="0" y2="1">
      <stop offset="0" stop-color="#5eead4" stop-opacity=".20"/>
      <stop offset="1" stop-color="#5eead4" stop-opacity="0"/>
    </linearGradient>
    <clipPath id="pastClip"><rect x="0" y="0" width="${(inRange ? xm : W).toFixed(1)}" height="${H}"/></clipPath>
  </defs>
  ${grid}
  <path d="${area}" fill="url(#lifeFill)" opacity=".6"/>
  <path d="${path}" fill="none" stroke="#5eead4" stroke-width="2" stroke-opacity=".34"
        stroke-linejoin="round" stroke-linecap="round"/>
  <g clip-path="url(#pastClip)">
    <path d="${path}" fill="none" stroke="#5eead4" stroke-width="2.2"
          stroke-linejoin="round" stroke-linecap="round"/>
  </g>
  ${inRange ? marker(xm, y(at.alive), W, R, y(YMIN)) : ''}
</svg>`;

    const lines = [];
    /* a small cohort reads as counts: "385 in every 1,000" of 13 pools is false precision */
    const small = life.n_pools < 300;
    const share = (q) => (small
      ? `<b>${count(q.n_alive)}</b> of the ${count(life.n_pools)}`
      : `<b>${Math.round(q.alive * 1000)}</b> in every 1,000`);
    if (inRange) {
      lines.push(`At <b>${at.h}h</b> old, ${share(at)} labelled ${esc(pad)} pools were still trading.`);
      const by24 = pts.find((q) => q.h === 24);
      if (by24 && at.h < 24) {
        lines.push(small ? `By 24h: ${count(by24.n_alive)}.` : `By 24h: ${Math.round(by24.alive * 1000)} in 1,000.`);
      }
    } else {
      lines.push(`The curve covers the first <b>${last.h}h</b>: by then ${share(last)} labelled ${esc(pad)} ` +
        `pools were still trading. This pool is ${esc(fmtAge(age))} old.`);
    }
    $('#readout').innerHTML = lines.join(' ');
  }

  /* ---------- median price path ---------- */
  function drawPrice(card) {
    const wrap = $('#pricechart');
    const out = $('#pricereadout');
    const pad = card.pool.launchpad;
    const series = card.path && card.path.price;
    const pts = (series && series.points) || [];
    $('#price-sub').textContent =
      `multiples of the first print, for ${pad} pools still trading each hour`;

    if (pts.length < 3) {
      wrap.innerHTML = '<p class="readout chart-empty">Fewer than 30 labelled pools on this launchpad print a trade ' +
        'in each of the first hours, too few to draw a median path.</p>';
      out.textContent = '';
      return;
    }

    const { W, H, L, R, T, B, narrow } = frame(wrap);
    const last = pts[pts.length - 1];
    const HMAX = Math.max(6, last.h);
    const LO = 0.1, HI = 10;                     /* y domain: 0.1× – 10× first print */
    const x = (h) => L + (Math.min(h, HMAX) / HMAX) * (W - L - R);
    const y = (m) => T + (1 - (Math.log10(Math.max(LO, Math.min(HI, m))) + 1) / 2) * (H - T - B);
    const mul = (m) => `${m >= 10 ? m.toFixed(0) : m.toFixed(2)}×`;

    const band = pts.map((q, i) => `${i ? 'L' : 'M'}${x(q.h).toFixed(1)},${y(q.p75).toFixed(1)}`)
      .join('') +
      pts.slice().reverse().map((q) => `L${x(q.h).toFixed(1)},${y(q.p25).toFixed(1)}`).join('') + 'Z';
    const line = pts.map((q, i) => `${i ? 'L' : 'M'}${x(q.h).toFixed(1)},${y(q.p50).toFixed(1)}`).join('');
    const dots = pts.map((q) =>
      `<circle cx="${x(q.h).toFixed(1)}" cy="${y(q.p50).toFixed(1)}" r="2.2" fill="#5eead4" opacity=".85"/>`).join('');

    let grid = '';
    [[0.1, '0.1×'], [0.25, '0.25×'], [0.5, '0.5×'], [1, '1×'], [2, '2×'], [4, '4×'], [10, '10×']]
      .forEach(([v, lab]) => {
        const strong = v === 1;
        grid += `<line x1="${L}" x2="${W - R}" y1="${y(v)}" y2="${y(v)}" ` +
          `stroke="rgba(243,245,248,${strong ? 0.13 : 0.055})"${strong ? ' stroke-dasharray="2 4"' : ''}/>`;
        grid += `<text x="${L - 8}" y="${y(v) + 3.5}" text-anchor="end" class="ax">${lab}</text>`;
      });
    /* hour labels at least ~28px apart so they never collide on a phone */
    const ticks = [1, 2, 3, 4, 6, 8, 12, 16, 24, 36].filter((h) => h < HMAX);
    let lastX = -Infinity;
    ticks.concat([HMAX]).forEach((h, i, all) => {
      const xh = x(h);
      const isEnd = i === all.length - 1;
      if (!isEnd && (xh - lastX < 28 || x(HMAX) - xh < 28)) return;
      grid += `<text x="${xh}" y="${H - 12}" text-anchor="middle" class="ax">${h}h</text>`;
      lastX = xh;
    });

    const age = card.pool.age_hours;
    const inRange = age >= 1 && age < last.h + 1;
    const at = pts.filter((q) => q.h <= Math.floor(age)).pop() || pts[0];
    const xm = x(Math.max(1, Math.min(HMAX, age)));

    wrap.innerHTML = `
<svg viewBox="0 0 ${W} ${H}" role="img" aria-label="Median price path for ${esc(pad)} pools, as a multiple of the first print">
  <defs>
    <linearGradient id="priceFill" x1="0" y1="0" x2="0" y2="1">
      <stop offset="0" stop-color="#5eead4" stop-opacity=".16"/>
      <stop offset="1" stop-color="#5eead4" stop-opacity=".02"/>
    </linearGradient>
  </defs>
  ${grid}
  <path d="${band}" fill="url(#priceFill)" stroke="none"/>
  <path d="${line}" fill="none" stroke="#5eead4" stroke-width="2"
        stroke-linejoin="round" stroke-linecap="round"/>
  ${dots}${inRange ? marker(xm, y(at.p50), W, R, y(LO)) : ''}
</svg>`;

    out.innerHTML = inRange
      ? `At <b>${at.h}h</b>, the median ${esc(pad)} pool still printing trades sat at <b>${mul(at.p50)}</b> ` +
        `its first print (middle half ${mul(at.p25)}–${mul(at.p75)}), across <b>${count(at.n)}</b> pools ` +
        'that traded in that hour.'
      : `The path stops at <b>${last.h}h</b>, where fewer than 30 labelled ${esc(pad)} pools still printed ` +
        `a trade in an hour. This pool is ${esc(fmtAge(age))} old.`;
  }

  /* ---------- exit check ---------- */
  function drawExit(card) {
    const box = $('#exit');
    const path = card.path || {};
    const ex = path.exit && path.exit.exit;
    if (!ex) {
      box.hidden = true;
      return;
    }
    box.hidden = false;
    const n = path.exit.n_entry;
    const small = n < 100;
    const cell = (value, label) => small
      ? `<div class="exit-cell"><b>${value}</b><span>of ${n} · ${label}</span></div>`
      : `<div class="exit-cell"><b>${value}</b><span>${label}</span></div>`;
    const share = (v) => pct(v, v > 0 && v < 0.1 ? 1 : 0);
    box.innerHTML = `
  <p class="exit-lab">Exit check: the next ${ex.horizon_h} hours</p>
  <div class="exit-grid">
    ${cell(small ? ex.n_trading : share(ex.share_trading), 'still trading')}
    ${cell(small ? n - ex.n_trading : share(1 - ex.share_trading), 'stopped trading')}
    ${cell(small ? ex.n_below_50pct : share(ex.share_below_50pct), 'below half the entry price')}
  </div>
  <p class="exit-note">Of the <b>${count(n)}</b> labelled ${esc(card.pool.launchpad)} pools that traded in
    the hour before this age, ${count(ex.n_trading)} were still trading ${ex.horizon_h} hours later.
    A pool that stops trading keeps its last print: the price on screen is the last trade, not a bid.</p>`;
  }

  /* ---------- states ---------- */
  function fail(title, detail) {
    state.card = null;
    clearInterval(state.tick);
    const el = $('#card');
    el.setAttribute('aria-busy', 'false');
    el.classList.add('is-error');
    $('#sym').textContent = 'No card';
    $('#pad').textContent = '—';
    $('#meta').textContent = '';
    $('#age').textContent = '—';
    $('#asof').textContent = '';
    $('#big').className = 'big is-hidden';
    $('#big').textContent = '—';
    $('#verdict').innerHTML = `<b>${esc(title)}</b> ${esc(detail || '')}`;
    $('#ci').textContent = '';
    clearPanels();
  }

  function skeleton() {
    $('#card').setAttribute('aria-busy', 'true');
    $('#verdict').textContent = 'Reading the labelled cohort…';
  }

  /* ---------- data ---------- */
  async function load(address, opts = {}) {
    const clean = (address || '').trim();
    if (!ADDRESS_RE.test(clean)) {
      fail('That is not a pool address.', 'A Solana pool address is 32–44 base58 characters.');
      return;
    }
    const seq = ++state.seq;
    if (!opts.silent) {
      state.address = clean;                  /* Rescore and the refresh follow the pool being opened */
      skeleton();
    }
    const fresh = opts.fresh ? '&fresh=1' : '';
    let status = 0;
    let body = null;
    try {
      [status, body] = await getJSON(`/api/score?address=${encodeURIComponent(clean)}${fresh}`);
    } catch (_) {
      status = 0;
    }
    if (seq !== state.seq) return;            /* a newer request owns the card */
    if (status === 200 && body && body.ok) {
      render(body);
      history.replaceState(null, '', `?pool=${clean}`);
      return;
    }
    if (opts.silent && state.card) return;    /* a failed background refresh keeps the card */
    if (status === 0) {
      fail('The API is not answering.', 'Check the connection and try again in a minute.');
      return;
    }
    const detail = (body && (body.detail || body.error)) || `HTTP ${status}`;
    fail('No card for this pool.', detail);
    if (status === 404) {
      $('#verdict').innerHTML += ' Check the address, or try one of the live pools above.';
    }
  }

  function renderChips(items) {
    const box = $('#chips');
    box.innerHTML = items.map((it) => {
      const sym = esc(it.pool.symbol || 'pool');
      return `<button class="chip" type="button" data-addr="${esc(it.pool.address)}">` +
        `<b>${sym}</b><span>${esc(fmtAge(it.pool.age_hours))}</span></button>`;
    }).join('');
  }

  function markChip(addr) {
    document.querySelectorAll('.chip').forEach((c) => {
      c.classList.toggle('active', c.dataset.addr === addr);
    });
  }

  function fillProvenance(card) {
    const pv = card.provenance || {};
    if (pv.registry_pools == null) return;
    $('#prov-pools').textContent = count(pv.registry_pools);
    $('#prov-cohort').textContent = count(pv.cohort_unbiased);
    $('#prov-lp').textContent = count(pv.launchpad_cohort);
    $('#prov-pad').textContent = card.pool.launchpad;
  }

  /* ---------- share image ---------- */
  function wrapText(g, text, x, y, max, lh) {
    const words = text.split(' ');
    let line = '';
    words.forEach((w, i) => {
      const test = line ? `${line} ${w}` : w;
      if (g.measureText(test).width > max && line) {
        g.fillText(line, x, y);
        line = w;
        y += lh;
      } else {
        line = test;
      }
      if (i === words.length - 1) g.fillText(line, x, y);
    });
    return y + lh;
  }

  function fitText(g, text, max, weight, size, family) {
    let px = size;
    g.font = `${weight} ${px}px ${family}`;
    while (px > 18 && g.measureText(text).width > max) {
      px -= 2;
      g.font = `${weight} ${px}px ${family}`;
    }
  }

  function shareImage(card) {
    const W = 1200, H = 630;
    const c = document.createElement('canvas');
    c.width = W; c.height = H;
    const g = c.getContext('2d');
    const DISP = '"Space Grotesk", Inter, sans-serif';
    const TEXT = 'Inter, sans-serif';
    g.fillStyle = '#141416'; g.fillRect(0, 0, W, H);
    const grad = g.createRadialGradient(W * 0.5, -120, 40, W * 0.5, -120, 760);
    grad.addColorStop(0, 'rgba(94,234,212,.10)');
    grad.addColorStop(1, 'rgba(94,234,212,0)');
    g.fillStyle = grad; g.fillRect(0, 0, W, H);

    g.fillStyle = '#f3f5f8';
    g.font = `600 26px ${DISP}`;
    g.fillText('Base Rate', 64, 76);
    g.font = `400 18px ${TEXT}`;
    g.fillStyle = '#9ba1aa';
    g.fillText('survival odds, at the age you meet it', 64, 106);

    const p = card.pool;
    const title = `${p.symbol || p.name || 'Pool'} · ${p.launchpad}`;
    g.fillStyle = '#f3f5f8';
    fitText(g, title, W - 128, 600, 44, DISP);
    g.fillText(title, 64, 196);
    g.fillStyle = '#9ba1aa';
    g.font = `400 22px ${TEXT}`;
    g.fillText(`${fmtAge(p.age_hours)} old · ${p.address.slice(0, 4)}…${p.address.slice(-4)}`, 64, 234);

    const dead = ((card.score || {}).odds || {}).dead_next24h || {};
    if (dead.p != null) {
      g.fillStyle = '#fb7185';
      g.font = `600 176px ${DISP}`;
      g.fillText(`${(dead.p * 100).toFixed(0)}%`, 56, 410);
      g.fillStyle = '#f3f5f8';
      g.font = `500 32px ${DISP}`;
      wrapText(g, `of the ${count(dead.n)} pools most like this one at ${shortAge(p.age_hours)} old ` +
        'were dead 24 hours later.', 64, 470, W - 128, 40);
      g.fillStyle = '#9ba1aa';
      g.font = `400 20px ${TEXT}`;
      g.fillText(`95% CI ${pct(dead.ci95[0])}–${pct(dead.ci95[1])} · N = ${count(dead.n)} · ` +
        `as of ${utcTime(p.as_of || card.generated_at)}`, 64, 556);
    } else {
      const s = card.score || {};
      const n = dead.n || 0;
      const line = s.reason === 'no_candles_by_age'
        ? 'No complete hourly candle yet: the first honest read is at one hour old.'
        : s.reason
          ? 'No labelled lookalikes are observable at this age yet, so no odds are published.'
          : `Only ${count(n)} lookalikes have a 24-hour outcome at this age: below 300, no odds are published.`;
      g.fillStyle = '#9ba1aa';
      g.font = `500 30px ${DISP}`;
      wrapText(g, line, 64, 400, W - 128, 40);
    }

    g.fillStyle = '#797f88';
    g.font = `400 18px ${TEXT}`;
    g.fillText('Base Rate · SIERA Labs · dead = no trade in 24h, or price ≤ 10% of its peak', 64, 598);
    return c;
  }

  function share() {
    const card = state.card;
    if (!card) return;
    const p = card.pool;
    const name = `baserate-${(p.symbol || 'pool').replace(/[^a-z0-9]/gi, '') || 'pool'}-${Math.round(p.age_hours)}h.png`;
    shareImage(card).toBlob(async (blob) => {
      if (!blob) return;
      const file = new File([blob], name, { type: 'image/png' });
      /* phones get the native share sheet; everything else downloads the PNG */
      const coarse = window.matchMedia && window.matchMedia('(pointer: coarse)').matches;
      if (coarse && navigator.canShare && navigator.canShare({ files: [file] })) {
        try {
          await navigator.share({ files: [file], title: 'Base Rate card' });
          return;
        } catch (e) {
          if (e && e.name === 'AbortError') return;
        }
      }
      const a = document.createElement('a');
      a.href = URL.createObjectURL(blob);
      a.download = name;
      document.body.appendChild(a);
      a.click();
      a.remove();
      setTimeout(() => URL.revokeObjectURL(a.href), 4000);
    }, 'image/png');
  }

  /* ---------- wiring ---------- */
  $('#find').addEventListener('submit', (e) => {
    e.preventDefault();
    load($('#addr').value);
  });

  $('#chips').addEventListener('click', (e) => {
    const chip = e.target.closest('.chip');
    if (chip) load(chip.dataset.addr);
  });

  $('#rescore').addEventListener('click', () => {
    if (state.address) load(state.address, { fresh: true });
  });

  $('#share').addEventListener('click', share);

  $('#apibtn').addEventListener('click', () => {
    const pop = $('#apipop');
    pop.hidden = !pop.hidden;
    $('#apibtn').setAttribute('aria-expanded', String(!pop.hidden));
    $('#apibtn').textContent = pop.hidden ? 'Show the API' : 'Hide the API';
  });

  $('#apicopy').addEventListener('click', async () => {
    try {
      await navigator.clipboard.writeText($('#apicode').textContent);
      $('#apicopy').textContent = 'Copied';
      setTimeout(() => { $('#apicopy').textContent = 'Copy curl'; }, 1400);
    } catch (_) { /* clipboard blocked: the text is selectable anyway */ }
  });

  /* keep a live card honest: re-read it once a minute while visible */
  setInterval(() => {
    if (document.visibilityState !== 'visible') return;
    if (!state.card || state.card.pool.data !== 'live') return;
    load(state.address, { silent: true });
  }, 60000);

  let resizeT = null;
  let lastWidth = window.innerWidth;
  window.addEventListener('resize', () => {
    if (window.innerWidth === lastWidth) return;   /* mobile URL-bar scrolls only change height */
    lastWidth = window.innerWidth;
    clearTimeout(resizeT);
    resizeT = setTimeout(() => {
      if (state.card && !state.card.score.reason) { drawLife(state.card); drawPrice(state.card); }
    }, 180);
  });

  async function boot() {
    const wanted = new URLSearchParams(location.search).get('pool');
    let items = [];
    let reachable = false;
    try {
      const [status, data] = await getJSON('/api/featured');
      reachable = status === 200;
      items = (data && data.items) || [];
    } catch (_) { /* handled below */ }
    renderChips(items);
    const live = items.filter((it) => it.pool.data === 'live').length;
    $('#pulse').classList.toggle('on', live > 0);
    $('#status').textContent = live ? `${live} live pools`
      : items.length ? 'cohort snapshot' : reachable ? 'no live pools' : 'offline';

    if (wanted) { load(wanted); return; }
    if (items.length) {
      render(items[0]);
      history.replaceState(null, '', `?pool=${items[0].pool.address}`);
      return;
    }
    if (reachable) {
      fail('No live card right now.', 'The featured set could not be scored. Paste a pool address above, or reload in a minute.');
    } else {
      fail('The API is not answering.', 'Start the server with python3 web/server.py, then reload.');
    }
  }

  boot();
})();

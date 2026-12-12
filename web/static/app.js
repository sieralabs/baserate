/* Base Rate card. Vanilla JS: one fetch per pool, two SVG charts, one
   canvas share image. No framework, no build step. Numbers are rendered
   exactly as the API returns them; nothing is estimated client-side. */

(() => {
  'use strict';

  const $ = (s) => document.querySelector(s);
  /* seq: id of the newest request allowed to paint the card; busy: a
     user-started load is in flight (the background refresh waits) */
  const state = { address: null, card: null, tick: null, staleTick: null, seq: 0, busy: false, skew: 0,
    silentSeq: 0, silentBusy: false, pendingSilent: null, readAt: 0, featured: [],
    cards: new Map(), loadCtl: null, said: '', featuredRetry: null,
    featuredStale: false, bootFailed: false, age: null, askSeq: 0 };                      /* age: an earlier age the visitor asked for */
  const MAX_CARD_CACHE = 32;
  const cardKey = (addr, age) => `${addr}::${age != null && isFinite(age) ? Number(age) : ''}`;
  function delCardCache(k) {
    state.cards.delete(k);
  }
  function getCardCache(k) {
    const hit = state.cards.get(k);
    if (!hit) return undefined;
    state.cards.delete(k);
    state.cards.set(k, hit);
    return hit;
  }
  function cacheCard(card, askedAt, ageVal, strictNewer = false) {
    if (!card || !card.pool || !card.pool.address) return;
    const p = card.pool;
    const parsedObs = Date.parse(p.as_of);
    const obsAt = isFinite(parsedObs) ? parsedObs : (askedAt + state.skew);
    const k = cardKey(p.address, ageVal);
    const prev = state.cards.get(k);
    const prevObs = prev ? (prev.obsAt != null ? prev.obsAt : prev.readAt) : -Infinity;
    const isNewer = strictNewer
      ? obsAt > prevObs
      : (obsAt > prevObs || (obsAt === prevObs && askedAt >= (prev ? prev.readAt : 0)));
    if (!prev || isNewer) {
      state.cards.delete(k);
      state.cards.set(k, { card, readAt: askedAt, obsAt });
      while (state.cards.size > MAX_CARD_CACHE) {
        const oldestKey = state.cards.keys().next().value;
        state.cards.delete(oldestKey);
      }
    }
  }
  const TIMEOUT_MS = 30000;                      /* the server answers within ~20 s */
  const REREAD_MS = 5 * 60000;
  const ADDRESS_RE = /^[1-9A-HJ-NP-Za-km-z]{32,44}$/;
  const MONTHS = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec'];

  /* ---------- formatting ---------- */
  const pct = (x, d = 0) => `${(x * 100).toFixed(d)}%`;
  const count = (n) => Number(n || 0).toLocaleString('en-US');
  const plural = (n, one, many) => `${count(n)} ${n === 1 ? one : many}`;
  const mul = (m) => `${m >= 10 ? m.toFixed(0) : m.toFixed(2)}×`;
  const now = () => Date.now() + state.skew;     /* server clock, not the phone's */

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

  function money(x) {
    if (x == null || !isFinite(x)) return null;
    if (x >= 1e9) return `$${(x / 1e9).toFixed(1)}B`;
    if (x >= 1e6) return `$${(x / 1e6).toFixed(1)}M`;
    if (x >= 1e3) return `$${(x / 1e3).toFixed(1)}k`;
    if (x > 0 && x < 1) return '<$1';
    return `$${x.toFixed(0)}`;
  }

  function price(x) {
    if (x == null || !isFinite(x) || x <= 0) return null;
    if (x < 0.001) return `$${x.toFixed(Math.min(20, 1 - Math.floor(Math.log10(x))))}`;
    if (x < 1) return `$${x.toPrecision(4)}`;
    return `$${x.toFixed(2)}`;
  }

  const esc = (s) => String(s == null ? '' : s)
    .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;');

  /* "14:05 UTC" today, "20 Nov 06:52 UTC" any other day */
  function stamp(iso, withDate = false) {
    const d = new Date(iso);
    if (!iso || isNaN(d)) return '';
    const hm = `${String(d.getUTCHours()).padStart(2, '0')}:${String(d.getUTCMinutes()).padStart(2, '0')} UTC`;
    const today = new Date(now());
    const sameDay = d.getUTCFullYear() === today.getUTCFullYear() &&
      d.getUTCMonth() === today.getUTCMonth() && d.getUTCDate() === today.getUTCDate();
    return withDate || !sameDay ? `${d.getUTCDate()} ${MONTHS[d.getUTCMonth()]} ${hm}` : hm;
  }

  async function getJSON(url, externalCtl) {
    /* a stalled request gives up after 30 s instead of holding the card;
       an answer whose body cannot be read counts as no answer (status 0) */
    const ctl = externalCtl || new AbortController();
    const timer = setTimeout(() => ctl.abort(), TIMEOUT_MS);
    try {
      const r = await fetch(url, { headers: { Accept: 'application/json' }, signal: ctl.signal });
      const served = Date.parse(r.headers.get('Date'));
      if (isFinite(served)) state.skew = served - Date.now();   /* the server's clock, now */
      try {
        const body = await r.json();
        return body && typeof body === 'object' && !Array.isArray(body) ? [r.status, body] : [0, null];
      } catch (_) {
        return [0, null];
      }
    } finally {
      clearTimeout(timer);
    }
  }

  /* the instant a card describes: birth + the age it was scored at */
  const described = (card) => card.pool.scored_at || card.pool.as_of || card.generated_at;

  /* the API call behind the card, including an earlier age when one was asked for */
  const apiPath = (addr) => `/api/score?address=${encodeURIComponent(addr)}` +
    (state.age != null ? `&age=${encodeURIComponent(state.age)}` : '');
  const curlFor = (addr) => `curl "${location.origin}${apiPath(addr)}"`;

  /* ---------- render ---------- */
  function metaLine(card) {
    const p = card.pool;
    const bits = [];
    const mc = p.mcap_usd > 0 ? p.mcap_usd : null;
    const cap = money(mc ?? p.fdv_usd);
    if (cap) bits.push(`${cap} ${mc != null ? 'mcap' : 'FDV'}`);
    if (price(p.price_usd)) bits.push(`price ${price(p.price_usd)}`);
    const vol = money(p.vol_h24_usd);
    if (vol) bits.push(`${vol} 24h vol`);
    if (bits.length) {
      const read = Date.parse(p.market_as_of);
      const stale = Date.parse(card.generated_at) - read > 10 * 60 * 1000;
      /* a card replayed at an earlier age still shows today's market data */
      const later = read - Date.parse(described(card)) > 10 * 60 * 1000;
      if (p.market_source === 'birth_snapshot') {
        bits.push(`at birth${p.market_as_of ? ` (${stamp(p.market_as_of, true)})` : ''}`);
      } else if (stale || later) {
        bits.push(`prices as of ${stamp(p.market_as_of)}`);
      }
    }
    bits.push(`${p.address.slice(0, 4)}…${p.address.slice(-4)}`);
    return bits.join(' · ');
  }

  function setActions(address) {
    /* every button does something, or is visibly off */
    $('#share').disabled = !state.card;
    $('#rescore').disabled = !address;
    $('#apibtn').disabled = !address;
    const gt = $('#gtlink');
    if (gt) {
      gt.href = address
        ? `https://www.geckoterminal.com/solana/pools/${encodeURIComponent(address)}`
        : 'https://www.geckoterminal.com';
    }
    if (address) {
      $('#apicode').textContent = curlFor(address);
      $('#apilink').href = apiPath(address);
    } else {
      $('#apipop').hidden = true;
      $('#apibtn').setAttribute('aria-expanded', 'false');
      $('#apibtn').textContent = 'Show the API';
    }
  }

  function render(card, askedAt = Date.now()) {
    state.card = card;
    state.address = card.pool.address;
    state.readAt = askedAt;                        /* re-reads count from when this one was asked */
    const p = card.pool;
    cacheCard(card, askedAt, state.age, false);
    const resBtn = $('#rescore');
    if (resBtn) resBtn.textContent = 'Rescore';
    const s = card.score || {};
    const odds = s.odds || {};
    const el = $('#card');
    el.setAttribute('aria-busy', 'false');
    el.classList.remove('is-error');

    $('#sym').textContent = p.symbol || p.name || 'Unknown pool';
    $('#pad').textContent = p.launchpad || 'unknown launchpad';
    $('#meta').textContent = metaLine(card);
    $('.age-lab').hidden = false;

    /* the age ticks only on a live read at the pool's current age whose
       candle read (pool.as_of) is recent; stale server-cached reads stay labelled cached copy */
    const born = Date.parse(p.created_at);
    const asOfMs = Date.parse(p.as_of);
    const isLiveAtRender = p.data === 'live' && isFinite(asOfMs);
    const stampText = stamp(described(card));
    const showAge = () => {
      const freshLive = isLiveAtRender && (now() - asOfMs) <= REREAD_MS;
      const ticking = freshLive && state.age == null;
      const h = ticking ? (now() - born) / 3.6e6 : p.age_hours;
      $('#age').textContent = fmtAge(Math.max(0, h));
      const label = freshLive
        ? 'live'
        : ({ live: 'cached copy', cached: 'cached copy', cohort_snapshot: 'cohort snapshot' }[p.data] || p.data);
      $('#asof').textContent = `${label} · as of ${stampText}`;
      if (!ticking && state.tick) {
        clearInterval(state.tick);
        state.tick = null;
      }
    };
    clearInterval(state.tick);
    state.tick = null;
    clearTimeout(state.staleTick);
    state.staleTick = null;
    showAge();
    if (isLiveAtRender && (now() - asOfMs) <= REREAD_MS) {
      if (state.age == null) {
        state.tick = setInterval(showAge, 1000);
      } else {
        const armStaleTimer = () => {
          clearTimeout(state.staleTick);
          state.staleTick = null;
          if (state.card !== card || !isLiveAtRender) return;
          const elapsed = now() - asOfMs;
          if (elapsed <= REREAD_MS) {
            const delayMs = Math.max(100, REREAD_MS - elapsed + 250);
            state.staleTick = setTimeout(() => {
              state.staleTick = null;
              if (state.card !== card) return;
              if ((now() - asOfMs) <= REREAD_MS) {
                armStaleTimer();
              } else {
                showAge();
              }
            }, delayMs);
          } else {
            showAge();
          }
        };
        armStaleTimer();
      }
    }
    setActions(p.address);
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
      announce(`${p.symbol || 'This pool'}: no odds yet.`);
      return;
    }

    const dead = odds.dead_next24h || {};
    const n24 = dead.n || 0;
    if (dead.p == null) {
      big.className = 'big is-hidden';
      big.textContent = 'N < 300';
      verdict.innerHTML = n24
        ? `Only <b>${count(n24)}</b> labelled lookalikes on <b>${esc(p.launchpad)}</b> have a 24-hour outcome ` +
          'at this age. Below 300 the card publishes no odds: a rate from fewer pools is noise with ' +
          'a confidence interval attached.'
        : `No labelled lookalike on <b>${esc(p.launchpad)}</b> has a 24-hour outcome at this age yet, ` +
          'so the card publishes no odds.';
      ci.textContent = `candidates at this age: ${count(s.n_candidates)} · with a 24h outcome: ${count(n24)}`;
    } else {
      big.className = 'big';
      big.innerHTML = `${(dead.p * 100).toFixed(0)}<span class="pct">%</span>`;
      verdict.innerHTML = `of the <b>${count(n24)}</b> pools most like this one when it was ` +
        `<b>${esc(fmtAge(p.age_hours))}</b> old were <span class="dead">dead</span> ` +
        '24 hours later.';
      ci.innerHTML = `<strong>95% CI ${pct(dead.ci95[0])}–${pct(dead.ci95[1])}</strong> · N = ${count(n24)} · ` +
        'dead = no trade in 24h, or price ≤ 10% of its peak';
    }
    /* screen readers hear the headline once per pool and per change, not every re-read */
    announce(dead.p == null
      ? `${p.symbol || 'This pool'}: no odds below 300 lookalikes.`
      : `${p.symbol || 'This pool'}: ${pct(dead.p)} of ${count(n24)} lookalikes dead 24 hours later.`);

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
        ' The count grows as each birth day is pulled again once it is a week old.</span>';
    }

    $('#life-fig').hidden = false;
    $('#price-fig').hidden = false;
    drawLife(card);
    drawPrice(card);
    drawExit(card);
  }

  function announce(text) {
    if (text === state.said) return;
    state.said = text;
    $('#announce').textContent = text;
  }

  function reasonCopy(reason, card) {
    const p = card.pool;
    if (reason === 'no_candles_by_age') {
      return 'No complete candle yet: the first honest read of this pool comes once its first ' +
        '15-minute bucket has closed.';
    }
    if (reason === 'no_candidates') {
      if (!p.launchpad || p.launchpad === 'unknown') {
        return 'CoinGecko does not say which launchpad this pool is on, so there are no lookalikes to count.';
      }
      return (card.provenance || {}).launchpad_known
        ? `No labelled <b>${esc(p.launchpad)}</b> pool is observable at <b>${esc(fmtAge(p.age_hours))}</b> old. ` +
          'The labelled cohort covers the first days of a pool\'s life.'
        : `The labelled cohort has no <b>${esc(p.launchpad)}</b> pools yet, so there are no lookalikes to count.`;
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
    const num = (x) => (Number.isInteger(x) ? String(x) : x.toFixed(2).replace(/0$/, ''));
    const n = ((card.score.odds || {}).dead_next24h || {}).n;
    $('#match-lab').innerHTML = `Lookalikes: ${n ? `the <b>${count(n)}</b>` : 'the'} ` +
      `${esc(card.pool.launchpad)} pools nearest to these six readings, each taken at ` +
      `<b>${esc(fmtAge(card.pool.age_hours))}</b> old`;
    const items = [
      [money(f.cum_volume_usd) || '$0', 'volume so far'],
      [money(f.vol_last_1h) || '$0', 'last hour'],
      [money(f.vol_last_6h) || '$0', 'last 6 hours'],
      [mul(f.price_multiple), 'first-trade price'],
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
    const W = Math.max(240, Math.min(860, Math.round(wrap.clientWidth || 620)));
    const narrow = W < 480;
    return { W, H: narrow ? 210 : 236, L: narrow ? 40 : 46, R: 14, T: 16, B: 30, narrow };
  }

  function marker(x, y, W, R, yBase, avoidY) {
    const bw = 82;
    const bh = 19;
    const bx = Math.max(46, Math.min(x + 8, W - R - bw));
    const aboveConflict = isFinite(avoidY) && Math.abs((y - 14) - avoidY) < 18 && y >= avoidY - 6;
    const placeBelow = y - bh - 7 < 2 || aboveConflict;
    const by = placeBelow ? Math.min(yBase - bh - 3, y + 9) : y - bh - 7;
    const ty = by + 12.5;
    const tx = bx + bw / 2;
    return `
  <line x1="${x.toFixed(1)}" x2="${x.toFixed(1)}" y1="${y.toFixed(1)}" y2="${yBase.toFixed(1)}"
        stroke="rgba(243,245,248,.42)" stroke-width="1" stroke-dasharray="3 3"/>
  <circle cx="${x.toFixed(1)}" cy="${y.toFixed(1)}" r="5" class="you-ring"/>
  <circle cx="${x.toFixed(1)}" cy="${y.toFixed(1)}" r="4.5" class="you-dot" stroke="#141416" stroke-width="2"/>
  <rect x="${bx.toFixed(1)}" y="${by.toFixed(1)}" width="${bw}" height="${bh}" rx="4"
        fill="rgba(20,20,22,0.92)" stroke="rgba(214,173,242,0.48)" stroke-width="1"/>
  <text x="${tx.toFixed(1)}" y="${ty.toFixed(1)}" text-anchor="middle" class="you">you are here</text>`;
  }

  function captureChartFocus(wrap) {
    const prev = wrap.querySelector('svg');
    const focused = Boolean(prev && document.activeElement === prev);
    const idx = focused && prev.dataset.scrubIdx != null ? Number(prev.dataset.scrubIdx) : -1;
    return { restoreFocus: focused, restoreIdx: isFinite(idx) ? idx : -1 };
  }

  function attachScrub(wrap, opts) {
    const svg = wrap.querySelector('svg');
    const layer = svg && svg.querySelector('.scrub-layer');
    const sLine = svg && svg.querySelector('.scrub-line');
    const sDot = svg && svg.querySelector('.scrub-dot');
    const tip = wrap.querySelector('.chart-tip');
    if (!svg || !layer || !sLine || !sDot || !tip || !opts.points.length) return;

    svg.setAttribute('tabindex', '0');
    const baseAria = svg.getAttribute('aria-label') || 'Interactive chart';
    svg.setAttribute('aria-label', `${baseAria}. Use Left or Right arrow keys to inspect points.`);
    tip.setAttribute('role', 'status');
    tip.setAttribute('aria-live', 'polite');

    let activeIdx = -1;
    let kbIdx = -1;
    const showPoint = (best, idx, fromPointer = false) => {
      const rect = svg.getBoundingClientRect();
      if (!rect.width) return;
      activeIdx = idx;
      if (!fromPointer) {
        kbIdx = idx;
      }
      svg.dataset.scrubIdx = String(kbIdx >= 0 ? kbIdx : idx);
      const px = opts.x(best);
      const py = opts.y(best);
      sLine.setAttribute('x1', px.toFixed(1));
      sLine.setAttribute('x2', px.toFixed(1));
      sDot.setAttribute('cx', px.toFixed(1));
      sDot.setAttribute('cy', py.toFixed(1));
      layer.removeAttribute('hidden');

      tip.innerHTML = opts.format(best);
      tip.hidden = false;
      const cssX = (px / opts.W) * rect.width;
      const tw = tip.offsetWidth || 130;
      const left = Math.max(4, Math.min(cssX + 10, rect.width - tw - 4));
      const finalLeft = cssX + 10 + tw > rect.width - 4 ? Math.max(4, cssX - tw - 10) : left;
      tip.style.left = `${finalLeft.toFixed(1)}px`;
    };

    const showAtClientX = (clientX) => {
      const rect = svg.getBoundingClientRect();
      if (!rect.width) return;
      const svgX = ((clientX - rect.left) / rect.width) * opts.W;
      let bestIdx = 0;
      let bestDist = Infinity;
      opts.points.forEach((pt, idx) => {
        const px = opts.x(pt);
        const d = Math.abs(px - svgX);
        if (d < bestDist) {
          bestDist = d;
          bestIdx = idx;
        }
      });
      showPoint(opts.points[bestIdx], bestIdx, true);
    };

    const hide = (clearKb = true) => {
      if (clearKb) {
        kbIdx = -1;
        delete svg.dataset.scrubIdx;
      }
      activeIdx = kbIdx;
      layer.setAttribute('hidden', '');
      tip.hidden = true;
    };

    const leaveHover = () => {
      if (document.activeElement === svg && kbIdx >= 0 && kbIdx < opts.points.length) {
        showPoint(opts.points[kbIdx], kbIdx, false);
        return;
      }
      hide(false);
    };

    svg.addEventListener('pointermove', (e) => showAtClientX(e.clientX));
    svg.addEventListener('pointerdown', (e) => showAtClientX(e.clientX));
    svg.addEventListener('pointerleave', leaveHover);
    svg.addEventListener('pointercancel', leaveHover);
    svg.addEventListener('focus', () => {
      if (kbIdx >= 0 && kbIdx < opts.points.length) {
        showPoint(opts.points[kbIdx], kbIdx, false);
      } else if (activeIdx < 0 && !opts.restoreFocus) {
        showPoint(opts.points[0], 0, false);
      }
    });
    svg.addEventListener('blur', () => hide(true));
    svg.addEventListener('keydown', (e) => {
      const curIdx = kbIdx >= 0 ? kbIdx : activeIdx;
      const last = opts.points.length - 1;
      if (e.key === 'ArrowRight' || e.key === 'ArrowUp') {
        e.preventDefault();
        const next = curIdx < 0 ? 0 : Math.min(last, curIdx + 1);
        showPoint(opts.points[next], next, false);
      } else if (e.key === 'ArrowLeft' || e.key === 'ArrowDown') {
        e.preventDefault();
        const prev = curIdx < 0 ? last : Math.max(0, curIdx - 1);
        showPoint(opts.points[prev], prev, false);
      } else if (e.key === 'Home') {
        e.preventDefault();
        showPoint(opts.points[0], 0, false);
      } else if (e.key === 'End') {
        e.preventDefault();
        showPoint(opts.points[last], last, false);
      } else if (e.key === 'Escape') {
        hide();
      }
    });

    if (opts.restoreFocus) {
      try { svg.focus({ preventScroll: true }); } catch (_) { svg.focus(); }
      if (opts.restoreIdx >= 0) {
        const targetIdx = Math.min(opts.points.length - 1, opts.restoreIdx);
        showPoint(opts.points[targetIdx], targetIdx);
      }
    }
  }

  /* ---------- life curve ---------- */
  function drawLife(card) {
    const life = (card.path && card.path.life) || { points: [] };
    const pts = life.points || [];
    const wrap = $('#chart');
    const pad = card.pool.launchpad;
    $('#life-sub').textContent = life.n_pools
      ? `share of ${count(life.n_pools)} labelled ${pad} pools still trading past each age`
      : `share of labelled ${pad} pools still trading past each age`;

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
    const inRange = age >= 1 && age <= last.h;
    const at = pts.filter((q) => q.h <= Math.floor(age)).pop() || pts[0];
    const xm = x(Math.max(1, Math.min(last.h, age)));
    /* the dot sits on the drawn segment, not on the floored hour */
    const nxt = pts.find((q) => q.h > at.h);
    const ym = nxt && xm > x(at.h)
      ? y(at.alive) + (xm - x(at.h)) / (x(nxt.h) - x(at.h)) * (y(nxt.alive) - y(at.alive))
      : y(at.alive);

    let grid = '';
    [[1, '100%'], [0.1, '10%'], [0.01, '1%'], [0.001, '0.1%']].forEach(([v, lab]) => {
      grid += `<line x1="${L}" x2="${W - R}" y1="${y(v)}" y2="${y(v)}" stroke="rgba(243,245,248,${v === 1 ? 0.13 : 0.055})"/>`;
      grid += `<text x="${L - 8}" y="${y(v) + 3.5}" text-anchor="end" class="ax">${lab}</text>`;
    });
    (narrow ? [1, 2, 4, 8, 24, 48] : [1, 2, 4, 8, 16, 24, 48]).forEach((h) => {
      grid += `<text x="${x(h)}" y="${H - 12}" text-anchor="middle" class="ax">${h}h</text>`;
    });

    const focusState = captureChartFocus(wrap);
    wrap.innerHTML = `
<svg viewBox="0 0 ${W} ${H}" role="img" aria-label="Share of ${esc(pad)} pools still trading past each age">
  <defs>
    <linearGradient id="lifeFill" x1="0" y1="0" x2="0" y2="1">
      <stop offset="0" stop-color="#5eead4" stop-opacity=".20"/>
      <stop offset="1" stop-color="#5eead4" stop-opacity="0"/>
    </linearGradient>
    <clipPath id="pastClip"><rect x="0" y="0" width="${(inRange ? xm : age < 1 ? 0 : W).toFixed(1)}" height="${H}"/></clipPath>
  </defs>
  ${grid}
  <path d="${area}" fill="url(#lifeFill)" opacity=".6"/>
  <path d="${path}" fill="none" stroke="#5eead4" stroke-width="2" stroke-opacity=".34"
        stroke-linejoin="round" stroke-linecap="round"/>
  <g clip-path="url(#pastClip)">
    <path d="${path}" pathLength="100" class="chart-line-anim" fill="none" stroke="#5eead4" stroke-width="2.2"
          stroke-linejoin="round" stroke-linecap="round"/>
  </g>
  <g class="scrub-layer" hidden>
    <line class="scrub-line" x1="0" x2="0" y1="${T}" y2="${(H - B).toFixed(1)}"
          stroke="rgba(94,234,212,.55)" stroke-width="1" stroke-dasharray="2 3"/>
    <circle class="scrub-dot" cx="0" cy="0" r="4.2" fill="#5eead4" stroke="#141416" stroke-width="2"/>
  </g>
  ${inRange ? marker(xm, ym, W, R, y(YMIN)) : ''}
</svg><div class="chart-tip" hidden></div>`;

    attachScrub(wrap, {
      W,
      points: pts,
      x: (q) => x(q.h),
      y: (q) => y(q.alive),
      format: (q) => `<b>${q.h}h</b> · ${pct(q.alive, q.alive < 0.1 ? 1 : 0)} alive` +
        (q.n_alive != null && life.n_pools ? ` <span>(${count(q.n_alive)} / ${count(life.n_pools)})</span>` : ''),
      ...focusState,
    });

    /* a small cohort reads as counts: "385 in every 1,000" of 13 pools is false precision */
    const small = life.n_pools < 300;
    const share = (q) => (small
      ? `<b>${count(q.n_alive)}</b> of the ${count(life.n_pools)}`
      : `<b>${Math.round(q.alive * 1000)}</b> in every 1,000`);
    const lines = [];
    if (age < 1) {
      lines.push(`The curve starts at 1h; this pool is ${esc(fmtAge(age))} old. At 1h, ${share(pts[0])} ` +
        `labelled ${esc(pad)} pools kept trading past that age.`);
    } else if (inRange) {
      lines.push(`At <b>${at.h}h</b> old, ${share(at)} labelled ${esc(pad)} pools kept trading past that age.`);
      const by24 = pts.find((q) => q.h === 24);
      if (by24 && at.h < 24) {
        lines.push(small
          ? `Past 24h: ${count(by24.n_alive)} of the ${count(life.n_pools)}.`
          : `Past 24h: ${Math.round(by24.alive * 1000)} in 1,000.`);
      }
    } else {
      lines.push(`The curve covers the first <b>${last.h}h</b>: ${share(last)} labelled ${esc(pad)} ` +
        `pools kept trading past that age. This pool is ${esc(fmtAge(age))} old.`);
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
      `multiples of the first-trade price: the median and middle half of ${pad} pools still trading each hour, and this pool`;

    if (pts.length < 3) {
      wrap.innerHTML = '<p class="readout chart-empty">Fewer than 30 labelled pools on this launchpad print a trade ' +
        'in each of the first hours, too few to draw a median path.</p>';
      out.textContent = '';
      return;
    }

    const { W, H, L, R, T, B } = frame(wrap);
    const last = pts[pts.length - 1];
    const HMAX = Math.max(6, last.h);
    const LO = 0.1, HI = 10;                     /* y domain: 0.1× – 10× the first-trade price */
    const x = (h) => L + (Math.min(h, HMAX) / HMAX) * (W - L - R);
    const y = (m) => T + (1 - (Math.log10(Math.max(LO, Math.min(HI, m))) + 1) / 2) * (H - T - B);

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

    /* this pool: its own price multiple (the engine's reading), at its age */
    const age = card.pool.age_hours;
    const own = ((card.score || {}).features || {}).price_multiple;
    const ageIn = age >= 1 && age < last.h + 1;
    const hasOwn = isFinite(own) && own > 0;
    const at = pts.filter((q) => q.h <= Math.floor(age)).pop() || pts[0];
    const xm = x(Math.max(1, Math.min(HMAX, age)));

    const focusState = captureChartFocus(wrap);
    wrap.innerHTML = `
<svg viewBox="0 0 ${W} ${H}" role="img" aria-label="Median price path for ${esc(pad)} pools, as a multiple of the first-trade price">
  <defs>
    <linearGradient id="priceFill" x1="0" y1="0" x2="0" y2="1">
      <stop offset="0" stop-color="#5eead4" stop-opacity=".16"/>
      <stop offset="1" stop-color="#5eead4" stop-opacity=".02"/>
    </linearGradient>
  </defs>
  ${grid}
  <path d="${band}" fill="url(#priceFill)" stroke="none"/>
  <path d="${line}" pathLength="100" class="chart-line-anim" fill="none" stroke="#5eead4" stroke-width="2"
        stroke-linejoin="round" stroke-linecap="round"/>
  ${dots}
  <g class="scrub-layer" hidden>
    <line class="scrub-line" x1="0" x2="0" y1="${T}" y2="${(H - B).toFixed(1)}"
          stroke="rgba(94,234,212,.55)" stroke-width="1" stroke-dasharray="2 3"/>
    <circle class="scrub-dot" cx="0" cy="0" r="4.2" fill="#5eead4" stroke="#141416" stroke-width="2"/>
  </g>
  ${ageIn && hasOwn ? marker(xm, y(own), W, R, y(LO), y(at.p50)) : ''}
</svg><div class="chart-tip" hidden></div>`;

    attachScrub(wrap, {
      W,
      points: pts,
      x: (q) => x(q.h),
      y: (q) => y(q.p50),
      format: (q) => `<b>${q.h}h</b> · median ${mul(q.p50)} <span>(${mul(q.p25)}–${mul(q.p75)} · ${count(q.n)})</span>`,
      ...focusState,
    });

    const median = `the median ${esc(pad)} pool still trading in that hour sat at <b>${mul(at.p50)}</b> ` +
      `(middle half ${mul(at.p25)}–${mul(at.p75)}, ${count(at.n)} pools)`;
    const mine = hasOwn
      ? `This pool is at <b>${mul(own)}</b> its first-trade price${own < LO || own > HI ? ' (off the chart)' : ''}. `
      : '';
    if (ageIn) {
      out.innerHTML = `${mine}At <b>${at.h}h</b>, ${median}.`;
    } else if (age < 1) {
      out.innerHTML = `${mine}The path starts at 1h; this pool is ${esc(fmtAge(age))} old. At 1h, ${median}.`;
    } else {
      out.innerHTML = `${mine}The path stops at <b>${last.h}h</b>, where fewer than 30 labelled ${esc(pad)} ` +
        `pools still traded in an hour. This pool is ${esc(fmtAge(age))} old.`;
    }
  }

  /* ---------- exit check ---------- */
  function drawExit(card) {
    const box = $('#exit');
    const blk = (card.path || {}).exit;
    if (!blk || !(blk.entry_hour >= 1)) {
      box.hidden = true;
      return;
    }
    const a = Number(blk.entry_hour);
    const pad = esc(card.pool.launchpad);
    const ex = blk.exit;
    const horizon = ex ? Number(ex.horizon_h) : 24;
    const head = `<p class="exit-lab">Exit check: the next ${horizon} hours</p>`;
    box.hidden = false;
    if (blk.query_traded === false) {
      box.innerHTML = `${head}<p class="exit-note">This pool printed no trade between ${a - 1}h and ${a}h old. ` +
        `The exit check compares pools that did, so it would not describe this one.</p>`;
      return;
    }
    if (!ex) {
      const who = blk.n_entry
        ? `Only ${plural(blk.n_entry, 'labelled pool', 'labelled pools')} on ${pad}`
        : `No labelled pool on ${pad}`;
      box.innerHTML = `${head}<p class="exit-note">${who} traded between ${a - 1}h and ${a}h old ` +
        'with a full day of candles after it (20 are needed), so no exit numbers are shown.</p>';
      return;
    }
    const n = Number(blk.n_entry);
    const small = n < 100;
    const cell = (value, label) => small
      ? `<div class="exit-cell"><b>${value}</b><span>of ${n} · ${label}</span></div>`
      : `<div class="exit-cell"><b>${value}</b><span>${label}</span></div>`;
    const share = (v) => pct(v, v > 0 && v < 0.1 ? 1 : 0);
    box.innerHTML = `${head}
  <div class="exit-grid">
    ${cell(small ? Number(ex.n_trading) : share(ex.share_trading), 'traded again')}
    ${cell(small ? n - Number(ex.n_trading) : share(1 - ex.share_trading), 'no trade since')}
    ${cell(small ? Number(ex.n_below_50pct) : share(ex.share_below_50pct), 'last price under half the entry')}
  </div>
  <p class="exit-note">Of the <b>${count(n)}</b> labelled ${pad} pools that traded between ${a - 1}h and
    ${a}h old, like this one, ${count(ex.n_trading)} traded again in the next ${horizon} hours.
    A pool that stops trading keeps its last print: the price on screen is the last trade, not a bid.</p>`;
  }

  /* ---------- states ---------- */
  const ERROR_COPY = {
    bad_address: ['That is not a pool address.', 'A Solana pool address is 32–44 base58 characters.'],
    unknown_pool: ['No pool with this address.', 'Neither the registry nor CoinGecko knows it. A token mint is ' +
      'not a pool address: paste the pool (pair) address from the token\'s chart page.'],
    candles_unavailable: ['CoinGecko did not return candles for this pool.', 'Try again in a minute.'],
    pool_unavailable: ['CoinGecko did not answer for this pool.', 'Try again in a minute.'],
    history_truncated: ['That age cannot be replayed.', 'CoinGecko only returns this pool\'s latest candles, ' +
      'which start after its birth.'],
    rate_limited: ['Too many requests from this connection.', 'Wait a minute and try again.'],
    daily_limit: ['This connection has opened its new pools for today.', 'Pools already opened today still ' +
      'load; new ones open again at 00:00 UTC.'],
    internal: ['The card could not be built.', 'Something failed on our side. Try again in a minute.'],
  };

  function fail(title, detail) {
    state.card = null;
    clearInterval(state.tick);
    state.tick = null;
    clearTimeout(state.staleTick);
    state.staleTick = null;
    const el = $('#card');
    el.setAttribute('aria-busy', 'false');
    el.classList.add('is-error');
    $('#sym').textContent = 'No card';
    $('#pad').textContent = '—';
    $('#meta').textContent = '';
    $('#age').textContent = '';
    $('.age-lab').hidden = true;
    $('#asof').textContent = '';
    $('#big').className = 'big is-hidden';
    $('#big').textContent = '—';
    $('#verdict').innerHTML = `<b>${esc(title)}</b> ${esc(detail || '')}`;
    state.said = '';                           /* a failure is always announced */
    announce(title);
    $('#ci').textContent = '';
    clearPanels();
    const addr = ADDRESS_RE.test(state.address || '') ? state.address : null;
    setActions(addr);
    markChip(null);
    history.replaceState(null, '', addr ? cardUrl(addr) : location.pathname);
  }

  /* the card's own URL: the pool, and the earlier age when one was asked for */
  const cardUrl = (addr) => `?pool=${addr}${state.age != null ? `&age=${state.age}` : ''}`;

  function skeleton() {
    $('#card').setAttribute('aria-busy', 'true');
    $('#verdict').textContent = 'Reading the labelled cohort…';
  }

  /* ---------- data ---------- */
  async function load(address, opts = {}) {
    const clean = (address || '').trim();
    const reqAge = opts.age != null && isFinite(opts.age) && opts.age >= 0 ? Number(opts.age) : null;
    if (!opts.silent) {
      state.seq += 1;                         /* anything in flight loses the card */
      state.pendingSilent = null;
      state.silentSeq += 1;                   /* abandon earlier background refresh so chip clicks update promptly */
      state.silentBusy = false;
      if (state.loadCtl) {
        try { state.loadCtl.abort(); } catch (_) {}
        state.loadCtl = null;
      }
      state.busy = false;
      state.address = ADDRESS_RE.test(clean) ? clean : null;
      state.age = reqAge;
      if (state.address) markChip(state.address);
    }
    if (!ADDRESS_RE.test(clean)) {
      if (!opts.silent) fail(...ERROR_COPY.bad_address);
      return;
    }
    if (!opts.silent && !opts.fresh && !opts.skipCache) {
      const hit = getCardCache(cardKey(clean, state.age));
      if (hit && hit.card) {
        const ageMs = Date.now() - hit.readAt;
        const freshCached = hit.card.pool.data === 'cohort_snapshot' || ageMs <= 60000;
        if (freshCached) {
          render(hit.card, hit.readAt);
          if (!opts.preserveUrl) history.replaceState(null, '', cardUrl(clean));
          if (ageMs > 30000) {
            load(clean, { silent: true, age: state.age });
          }
          return;
        }
        opts = { ...opts, fallbackCard: opts.fallbackCard || hit.card };
      }
    }
    if (opts.silent && (state.busy || state.silentBusy)) {
      state.pendingSilent = { address: clean, opts };
      return;
    }
    const seq = state.seq;
    const silentSeq = opts.silent ? ++state.silentSeq : 0;
    let ctl = null;
    if (opts.silent) {
      state.silentBusy = true;
    } else {
      state.busy = true;
      ctl = new AbortController();
      state.loadCtl = ctl;
      if (opts.fresh && state.card && state.card.pool.address === clean) {
        const resBtn = $('#rescore');
        if (resBtn) resBtn.textContent = 'Rescoring…';
      } else {
        skeleton();
      }
    }
    const fresh = opts.fresh ? '&fresh=1' : '';
    /* re-reads and Rescore keep the age the visitor asked for */
    const effAge = reqAge != null ? reqAge : state.age;
    const age = effAge != null ? `&age=${encodeURIComponent(effAge)}` : '';
    const askedAt = Date.now();
    let status = 0;
    let body = null;
    try {
      [status, body] = await getJSON(`/api/score?address=${encodeURIComponent(clean)}${fresh}${age}`, ctl);
    } catch (_) {
      status = 0;
    }
    if (ctl && state.loadCtl === ctl) state.loadCtl = null;
    if (opts.silent && silentSeq === state.silentSeq) state.silentBusy = false;
    const drainPendingSilent = () => {
      if (state.pendingSilent && state.address === state.pendingSilent.address
          && !state.busy && !state.silentBusy) {
        const next = state.pendingSilent;
        state.pendingSilent = null;
        load(next.address, next.opts);
      }
    };
    if (seq !== state.seq) {
      drainPendingSilent();
      return;            /* a newer user request owns the card */
    }
    const isTerminalCardError = (st, payload) => (
      st >= 400 && st < 500 && st !== 429 && payload && (
        payload.error === 'history_truncated' || payload.error === 'unknown_pool'
        || payload.error === 'bad_address' || payload.error === 'bad_age'
      )
    );
    if (opts.silent) {
      /* a background refresh only ever replaces the card it refreshed */
      if (silentSeq !== state.silentSeq || state.busy || !state.card ||
          state.card.pool.address !== clean || effAge !== state.age) {
        drainPendingSilent();
        return;
      }
      if (status === 200 && body && body.ok) {
        const curAsOf = state.card && state.card.pool ? Date.parse(state.card.pool.as_of) : NaN;
        const nextAsOf = body.pool ? Date.parse(body.pool.as_of) : NaN;
        if (isFinite(curAsOf) && isFinite(nextAsOf) && nextAsOf < curAsOf) {
          drainPendingSilent();
          return;
        }
        render(body, askedAt);
      } else if (isTerminalCardError(status, body)) {
        delCardCache(cardKey(clean, effAge));
        const known = ERROR_COPY[body.error];
        if (known) {
          fail(...known);
        } else {
          const detail = body.detail || body.error || `HTTP ${status}`;
          fail('No card for this pool.', `${detail.charAt(0).toUpperCase()}${detail.slice(1)}.`);
        }
      } else if (Date.now() - state.readAt > 2 * REREAD_MS) {
        /* re-reads keep failing: stop presenting the card as live, and
           show the age it was scored at, like the stamp beside it */
        const p = state.card.pool;
        clearInterval(state.tick);
        $('#age').textContent = fmtAge(p.age_hours);
        $('#asof').textContent = `last read · as of ${stamp(described(state.card))}`;
      }
      drainPendingSilent();
      return;
    }
    state.busy = false;
    const resBtn = $('#rescore');
    if (resBtn) resBtn.textContent = 'Rescore';
    if (status === 200 && body && body.ok) {
      render(body, askedAt);
      if (!opts.preserveUrl) history.replaceState(null, '', cardUrl(clean));
      drainPendingSilent();
      return;
    }
    if (opts.fallbackCard && (status === 0 || status === 429 || status >= 500)) {
      const fb = opts.fallbackCard;
      const fbAt = Date.parse(fb.pool && fb.pool.as_of) - state.skew;
      render(fb, isFinite(fbAt) ? Math.min(fbAt, Date.now()) : undefined);
      if (!opts.preserveUrl) history.replaceState(null, '', cardUrl(clean));
      drainPendingSilent();
      return;
    }
    if (status === 0) {
      fail('The API is not answering.', 'Check the connection and try again in a minute.');
      return;
    }
    if (isTerminalCardError(status, body)) {
      delCardCache(cardKey(clean, effAge));
    }
    const known = body && ERROR_COPY[body.error];
    if (known) {
      fail(...known);
    } else {
      const detail = (body && (body.detail || body.error)) || `HTTP ${status}`;
      fail('No card for this pool.', `${detail.charAt(0).toUpperCase()}${detail.slice(1)}.`);
    }
  }

  function renderChips(items) {
    const box = $('#chips');
    box.innerHTML = items.map((it) => {
      const sym = esc(it.pool.symbol || 'pool');
      const live = (now() - Date.parse(it.pool.created_at)) / 3.6e6;
      /* a snapshot chip shows the age the card was scored at, like its card */
      const age = it.pool.data === 'cohort_snapshot' || !isFinite(live) ? it.pool.age_hours : live;
      return `<button class="chip" type="button" data-addr="${esc(it.pool.address)}">` +
        `<b>${sym}</b><span>${esc(fmtAge(age))}</span></button>`;
    }).join('');
    if (state.card) markChip(state.card.pool.address);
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

  async function refreshHealth() {
    try {
      const [status, data] = await getJSON('/api/health');
      if (status !== 200 || !data || !data.ok) return;
      const regEl = $('#stat-registry');
      const regSubEl = $('#stat-registry-sub');
      const unbEl = $('#stat-unbiased');
      const unbSubEl = $('#stat-unbiased-sub');
      const ledgerEl = $('#stat-ledger');
      const brierEl = $('#stat-brier');
      const brierSubEl = $('#stat-brier-sub');
      if (regEl && data.registry_pools != null) regEl.textContent = count(data.registry_pools);
      if (unbEl && data.cohort_unbiased != null) unbEl.textContent = count(data.cohort_unbiased);
      if (regSubEl && unbSubEl) {
        if (data.stats_stale) {
          const at = data.stats_collected_at ? ` (${String(data.stats_collected_at).slice(11, 16)} UTC)` : '';
          regSubEl.textContent = `Cached pool count — stale${at}`;
          unbSubEl.textContent = `Cached cohort count — stale${at}`;
        } else {
          regSubEl.textContent = 'Solana pools recorded at birth';
          unbSubEl.textContent = 'Survivorship-free cohort';
        }
      }
      if (ledgerEl && data.cohort_unbiased != null) {
        const k = Math.floor(Number(data.cohort_unbiased) / 1000);
        ledgerEl.textContent = `${count(k)}k+ survivorship-free cohort via /api/ask`;
      }
      if (brierEl && data.heldout_brier != null) brierEl.textContent = Number(data.heldout_brier).toFixed(5);
      if (brierSubEl && data.heldout_skill_pct != null) {
        const sk = Number(data.heldout_skill_pct);
        brierSubEl.textContent = `Held-out Brier (${sk >= 0 ? '+' : ''}${sk.toFixed(1)}% skill)`;
      }
    } catch (_) { /* hero defaults stay visible */ }
  }

  async function refreshFeatured() {
    let items = [];
    let reachable = false;
    let status = 0;
    try {
      let data = null;
      [status, data] = await getJSON('/api/featured');
      reachable = status === 200;
      items = (data && data.items) || [];
    } catch (_) { /* reported in the status line */ }
    const answered = status !== 0;
    /* a failed refresh keeps the chips already on screen */
    if (!reachable && $('#chips').children.length) return [items, answered];
    if (!reachable) {
      $('#pulse').classList.remove('on');
      $('#status').textContent = 'pools offline';
      if (!state.featuredRetry) {              /* one retry pending at a time */
        state.featuredRetry = setTimeout(() => {
          state.featuredRetry = null;
          if ($('#chips').children.length) return;
          if (document.visibilityState === 'visible') refreshFeatured();
          else state.featuredStale = true;     /* retried when the tab comes back */
        }, 30000);
      }
      return [items, answered];
    }
    state.featured = items;
    items.forEach((it) => {
      if (!it || !it.pool || !it.pool.address) return;
      const snapAge = it.pool.data === 'cohort_snapshot' ? it.pool.age_hours : null;
      const parsed = Date.parse(it.pool.as_of) - state.skew;
      const obsAt = isFinite(parsed) ? Math.min(parsed, Date.now()) : Date.now();
      cacheCard(it, obsAt, snapAge, true);
    });
    renderChips(items);
    /* nothing opened yet (a failed boot): the recovered set opens the card */
    if (state.bootFailed && state.seq === 0 && !state.card && openFirst(items)) {
      state.bootFailed = false;
    }
    const live = items.filter((it) => it.pool.data !== 'cohort_snapshot').length;
    $('#pulse').classList.toggle('on', live > 0);
    $('#status').textContent = live ? plural(live, 'live pool', 'live pools')
      : items.length ? 'cohort snapshot' : 'no live pools';
    return [items, answered];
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

  function rrect(g, x, y, w, h, r) {
    const rad = Math.min(r, w / 2, h / 2);
    g.beginPath();
    g.moveTo(x + rad, y);
    g.lineTo(x + w - rad, y);
    g.quadraticCurveTo(x + w, y, x + w, y + rad);
    g.lineTo(x + w, y + h - rad);
    g.quadraticCurveTo(x + w, y + h, x + w - rad, y + h);
    g.lineTo(x + rad, y + h);
    g.quadraticCurveTo(x, y + h, x, y + h - rad);
    g.lineTo(x, y + rad);
    g.quadraticCurveTo(x, y, x + rad, y);
    g.closePath();
  }

  function fitTitle(g, name, tail, max) {
    /* shrink to 28px, then cut the name (never the launchpad) with an
       ellipsis: token names can run to 260 characters */
    let px = 46;
    const font = (s) => `700 ${s}px "Space Grotesk", Inter, sans-serif`;
    g.font = font(px);
    while (px > 28 && g.measureText(name + tail).width > max) {
      px -= 2;
      g.font = font(px);
    }
    if (g.measureText(name + tail).width <= max) return name + tail;
    let cut = name;
    while (cut.length > 1 && g.measureText(`${cut}…${tail}`).width > max) cut = cut.slice(0, -1);
    return `${cut}…${tail}`;
  }

  function shareImage(card) {
    /* 1200x900 (4:3) with generous outer + inner margins prevents Android
       native Sharing sheet center-crop from clipping any edge or text. */
    const W = 1200, H = 900;
    const c = document.createElement('canvas');
    c.width = W; c.height = H;
    const g = c.getContext('2d');
    const DISP = '"Space Grotesk", Inter, sans-serif';
    const TEXT = 'Inter, sans-serif';

    /* Deep obsidian stage + subtle radial atmospheric glow */
    g.fillStyle = '#0d0f12';
    g.fillRect(0, 0, W, H);
    const glowTop = g.createRadialGradient(W * 0.22, 40, 20, W * 0.22, 40, 660);
    glowTop.addColorStop(0, 'rgba(94,234,212,0.14)');
    glowTop.addColorStop(1, 'rgba(94,234,212,0)');
    g.fillStyle = glowTop; g.fillRect(0, 0, W, H);

    const p = card.pool || {};
    const s = card.score || {};
    const dead = (s.odds || {}).dead_next24h || {};
    const hasOdds = dead.p != null;
    const riskCol = !hasOdds ? '#9ba1aa'
      : dead.p >= 0.70 ? '#fb7185'
      : dead.p >= 0.40 ? '#e3b866'
      : '#5eead4';
    const riskTint = !hasOdds ? 'rgba(155,161,170,0.10)'
      : dead.p >= 0.70 ? 'rgba(251,113,133,0.14)'
      : dead.p >= 0.40 ? 'rgba(227,184,102,0.14)'
      : 'rgba(94,234,212,0.14)';

    const glowBot = g.createRadialGradient(W * 0.84, H - 60, 20, W * 0.84, H - 60, 560);
    glowBot.addColorStop(0, riskTint);
    glowBot.addColorStop(1, 'rgba(0,0,0,0)');
    g.fillStyle = glowBot; g.fillRect(0, 0, W, H);

    /* Subtle structural dot grid across background */
    g.fillStyle = 'rgba(243,245,248,0.04)';
    for (let gx = 36; gx < W; gx += 36) {
      for (let gy = 36; gy < H; gy += 36) {
        g.fillRect(gx, gy, 1.5, 1.5);
      }
    }

    /* Inner card shell (safe margin: 64px sides, 42px top/bottom) */
    const CX = 64, CY = 42, CW = W - 128, CH = H - 84;
    const PX = CX + 44, PW = CW - 88;
    rrect(g, CX, CY, CW, CH, 26);
    g.fillStyle = '#15171b';
    g.fill();
    g.strokeStyle = 'rgba(243,245,248,0.13)';
    g.lineWidth = 2;
    g.stroke();

    /* Subtle top accent bar inside card */
    g.save();
    rrect(g, CX, CY, CW, CH, 26);
    g.clip();
    const barGrad = g.createLinearGradient(CX, CY, CX + CW, CY);
    barGrad.addColorStop(0, '#5eead4');
    barGrad.addColorStop(0.55, '#d6adf2');
    barGrad.addColorStop(1, riskCol);
    g.fillStyle = barGrad;
    g.fillRect(CX, CY, CW, 5);
    g.restore();

    /* 1. Brand header + β mark + Calibration chip */
    rrect(g, PX, CY + 32, 44, 44, 12);
    g.fillStyle = 'rgba(94,234,212,0.14)';
    g.fill();
    g.strokeStyle = 'rgba(94,234,212,0.45)';
    g.lineWidth = 1.5;
    g.stroke();
    g.fillStyle = '#5eead4';
    g.font = `700 25px ${DISP}`;
    g.textBaseline = 'middle';
    g.fillText('β', PX + 14, CY + 54);
    g.textBaseline = 'alphabetic';

    g.fillStyle = '#f3f5f8';
    g.font = `700 25px ${DISP}`;
    g.fillText('Base Rate', PX + 58, CY + 52);
    g.fillStyle = '#9ba1aa';
    g.font = `400 16px ${TEXT}`;
    g.fillText('survival odds, at the age you meet it', PX + 58, CY + 74);

    /* Right pill: calibrated N or mode */
    const hdrBadge = hasOdds && dead.n ? `N = ${count(dead.n)} LOOKALIKES` : 'SOLANA COHORT AUDIT';
    g.font = `600 14px ${DISP}`;
    const hbW = g.measureText(hdrBadge).width + 30;
    rrect(g, PX + PW - hbW, CY + 36, hbW, 36, 18);
    g.fillStyle = 'rgba(94,234,212,0.10)';
    g.fill();
    g.strokeStyle = 'rgba(94,234,212,0.34)';
    g.lineWidth = 1.5;
    g.stroke();
    g.fillStyle = '#5eead4';
    g.fillText(hdrBadge, PX + PW - hbW + 15, CY + 59);

    /* Divider */
    g.fillStyle = 'rgba(243,245,248,0.08)';
    g.fillRect(PX, CY + 96, PW, 1.5);

    /* 2. Pool title + Launchpad pill + Metadata line */
    const padLabel = (p.launchpad || 'solana').toLowerCase();
    g.font = `600 17px ${DISP}`;
    const padPillW = g.measureText(padLabel).width + 28;
    const titleStr = fitTitle(g, p.symbol || p.name || 'Pool', '', PW - padPillW - 20);
    g.fillStyle = '#f3f5f8';
    g.fillText(titleStr, PX, CY + 154);

    rrect(g, PX + PW - padPillW, CY + 122, padPillW, 36, 18);
    g.fillStyle = 'rgba(214,173,242,0.12)';
    g.fill();
    g.strokeStyle = 'rgba(214,173,242,0.35)';
    g.lineWidth = 1.5;
    g.stroke();
    g.fillStyle = '#d6adf2';
    g.font = `600 17px ${DISP}`;
    g.fillText(padLabel, PX + PW - padPillW + 14, CY + 146);

    g.fillStyle = '#9ba1aa';
    g.font = `400 19px ${TEXT}`;
    const addrTxt = p.address ? `${p.address.slice(0, 5)}…${p.address.slice(-5)}` : '';
    g.fillText(`${fmtAge(p.age_hours)} old  ·  ${addrTxt}  ·  as of ${stamp(described(card), true)}`, PX, CY + 188);

    /* 3. Hero Odds Panel */
    const HX = PX, HY = CY + 214, HW = PW, HH = 282;
    rrect(g, HX, HY, HW, HH, 20);
    g.fillStyle = '#1b1d23';
    g.fill();
    g.strokeStyle = hasOdds ? 'rgba(243,245,248,0.11)' : 'rgba(243,245,248,0.08)';
    g.lineWidth = 1.5;
    g.stroke();

    if (hasOdds) {
      const deadPctVal = Math.round(dead.p * 100);
      const survPctVal = Math.max(0, 100 - deadPctVal);

      /* Eyebrow label */
      g.fillStyle = riskCol;
      g.font = `600 15px ${DISP}`;
      g.fillText('24-HOUR EXTINCTION PROBABILITY', HX + 32, HY + 38);

      /* Big hero figure */
      g.fillStyle = riskCol;
      g.font = `700 124px ${DISP}`;
      const mainNum = `${deadPctVal}%`;
      g.fillText(mainNum, HX + 28, HY + 154);
      const numW = g.measureText(mainNum).width;

      /* Right side complement card inside hero */
      const SX = HX + Math.max(330, numW + 66);
      const SW = HX + HW - 32 - SX;
      if (SW >= 220) {
        rrect(g, SX, HY + 34, SW, 120, 16);
        g.fillStyle = '#14161a';
        g.fill();
        g.strokeStyle = 'rgba(94,234,212,0.22)';
        g.lineWidth = 1.5;
        g.stroke();

        g.fillStyle = '#9ba1aa';
        g.font = `600 14px ${DISP}`;
        g.fillText('24H SURVIVAL ODDS', SX + 22, HY + 66);
        g.fillStyle = '#5eead4';
        g.font = `700 48px ${DISP}`;
        g.fillText(`${survPctVal}%`, SX + 22, HY + 120);
        g.fillStyle = '#9ba1aa';
        g.font = `400 14px ${TEXT}`;
        g.fillText('not classified as dead', SX + 22, HY + 142);
      }

      /* Split probability bar */
      const BX = HX + 32, BY = HY + 180, BW = HW - 64, BH = 12;
      rrect(g, BX, BY, BW, BH, 6);
      g.fillStyle = 'rgba(94,234,212,0.26)';
      g.fill();
      const fillW = Math.max(16, Math.round(BW * Math.min(1, Math.max(0, dead.p))));
      rrect(g, BX, BY, fillW, BH, 6);
      g.fillStyle = riskCol;
      g.fill();

      /* Verdict sentence */
      g.fillStyle = '#f3f5f8';
      g.font = `500 24px ${DISP}`;
      wrapText(
        g,
        `of the ${count(dead.n)} pools most like this one at ${fmtAge(p.age_hours)} old were dead 24 hours later.`,
        HX + 32, HY + 228, HW - 64, 32
      );
    } else {
      g.fillStyle = '#e3b866';
      g.font = `600 15px ${DISP}`;
      g.fillText('HONEST ABSTENTION · SAMPLE THRESHOLD', HX + 32, HY + 46);
      const line = s.reason === 'no_candles_by_age'
        ? 'No complete candle yet: the first honest read comes once its first 15-minute bucket closes.'
        : s.reason
          ? 'No labelled lookalikes are observable at this age, so no odds are published.'
          : `Only ${count(dead.n)} lookalikes have a 24-hour outcome at this age: below 300, no odds are published.`;
      g.fillStyle = '#ccd2d9';
      g.font = `500 28px ${DISP}`;
      wrapText(g, line, HX + 32, HY + 112, HW - 64, 38);
    }

    /* 4. Bottom Strip: 3 Calibration Stat Tiles + Auto-Scaled Mini Survival Curve */
    const MY = CY + 518, MH = 178;
    const pts = (card.path && card.path.life && card.path.life.points) || [];
    const hasCurve = pts.length >= 3;
    const leftW = hasCurve ? Math.round(PW * 0.44) : PW;

    if (hasOdds) {
      const stats = [
        { k: '95% CONFIDENCE', v: `${pct(dead.ci95[0])}–${pct(dead.ci95[1])}`, c: '#f3f5f8' },
        { k: 'MATCHED COHORT', v: `${count(dead.n)} pools`, c: '#5eead4' },
        { k: 'CALIBRATION', v: `${padLabel} · 24h`, c: '#d6adf2' },
      ];
      const tileH = hasCurve ? 52 : 108;
      const gap = 11;
      stats.forEach((st, idx) => {
        const tx = hasCurve ? PX : PX + idx * ((PW - gap * 2) / 3 + gap);
        const ty = hasCurve ? MY + idx * (tileH + gap) : MY;
        const tw = hasCurve ? leftW : (PW - gap * 2) / 3;
        rrect(g, tx, ty, tw, tileH, 14);
        g.fillStyle = '#1b1d23';
        g.fill();
        g.strokeStyle = 'rgba(243,245,248,0.08)';
        g.lineWidth = 1.5;
        g.stroke();

        if (hasCurve) {
          g.fillStyle = '#9ba1aa';
          g.font = `600 13px ${DISP}`;
          g.fillText(st.k, tx + 18, ty + 31);
          g.fillStyle = st.c;
          g.font = `700 20px ${DISP}`;
          const vw = g.measureText(st.v).width;
          g.fillText(st.v, tx + tw - 18 - vw, ty + 33);
        } else {
          g.fillStyle = '#9ba1aa';
          g.font = `600 14px ${DISP}`;
          g.fillText(st.k, tx + 20, ty + 36);
          g.fillStyle = st.c;
          g.font = `700 26px ${DISP}`;
          g.fillText(st.v, tx + 20, ty + 78);
        }
      });
    }

    if (hasCurve) {
      const KX = PX + leftW + 20, KY = MY, KW = PW - leftW - 20, KH = MH;
      rrect(g, KX, KY, KW, KH, 16);
      g.fillStyle = '#1b1d23';
      g.fill();
      g.strokeStyle = 'rgba(94,234,212,0.18)';
      g.lineWidth = 1.5;
      g.stroke();

      const maxAlive = Math.max(...pts.map((pt) => Number(pt.alive || 0)));
      const yMax = Math.max(0.18, Math.min(1.0, maxAlive * 1.25));

      g.fillStyle = '#9ba1aa';
      g.font = `600 13px ${DISP}`;
      g.fillText(`${padLabel.toUpperCase()} SURVIVAL CURVE (0–${Math.round(yMax * 100)}%)`, KX + 20, KY + 30);

      const gx0 = KX + 24, gy0 = KY + 46, gw = KW - 48, gh = KH - 74;
      const lastPt = pts[pts.length - 1];
      const hMax = Math.max(6, lastPt.h || 24);
      const pxAt = (h) => gx0 + (Math.min(h, hMax) / hMax) * gw;
      const pyAt = (a) => gy0 + (1 - Math.max(0, Math.min(1, a / yMax))) * gh;

      g.strokeStyle = 'rgba(243,245,248,0.06)';
      g.lineWidth = 1;
      [0.33, 0.66].forEach((r) => {
        const yy = gy0 + r * gh;
        g.beginPath(); g.moveTo(gx0, yy); g.lineTo(gx0 + gw, yy); g.stroke();
      });

      g.beginPath();
      pts.forEach((pt, i) => {
        if (i === 0) g.moveTo(pxAt(pt.h), pyAt(pt.alive));
        else g.lineTo(pxAt(pt.h), pyAt(pt.alive));
      });
      g.lineTo(pxAt(lastPt.h), gy0 + gh);
      g.lineTo(pxAt(pts[0].h), gy0 + gh);
      g.closePath();
      const areaG = g.createLinearGradient(0, gy0, 0, gy0 + gh);
      areaG.addColorStop(0, 'rgba(94,234,212,0.28)');
      areaG.addColorStop(1, 'rgba(94,234,212,0.02)');
      g.fillStyle = areaG;
      g.fill();

      g.beginPath();
      pts.forEach((pt, i) => {
        if (i === 0) g.moveTo(pxAt(pt.h), pyAt(pt.alive));
        else g.lineTo(pxAt(pt.h), pyAt(pt.alive));
      });
      g.strokeStyle = '#5eead4';
      g.lineWidth = 3;
      g.stroke();

      const ageVal = Number(p.age_hours);
      if (Number.isFinite(ageVal) && ageVal >= pts[0].h && ageVal <= lastPt.h) {
        const atPt = pts.filter((pt) => pt.h <= ageVal).pop() || pts[0];
        const nextPt = pts.find((pt) => pt.h > ageVal);
        const mx = pxAt(ageVal);
        const alive = nextPt
          ? atPt.alive + ((ageVal - atPt.h) / (nextPt.h - atPt.h)) * (nextPt.alive - atPt.alive)
          : atPt.alive;
        const my = pyAt(alive);
        g.beginPath(); g.arc(mx, my, 7, 0, Math.PI * 2);
        g.fillStyle = riskCol; g.fill();
        g.strokeStyle = '#15171b'; g.lineWidth = 2.5; g.stroke();
      }

      g.fillStyle = '#858b94';
      g.font = `400 13px ${TEXT}`;
      g.fillText('0h', gx0, KY + KH - 10);
      const endLab = `${hMax}h`;
      g.fillText(endLab, gx0 + gw - g.measureText(endLab).width, KY + KH - 10);
    }

    /* 5. Footer Attribution */
    g.fillStyle = 'rgba(243,245,248,0.08)';
    g.fillRect(PX, CY + CH - 92, PW, 1.5);

    g.fillStyle = '#f3f5f8';
    g.font = `600 18px ${DISP}`;
    g.fillText('baserate.sieralabs.com', PX, CY + CH - 52);

    g.fillStyle = '#858b94';
    g.font = `400 15px ${TEXT}`;
    g.fillText('dead = no trade in 24h, or price ≤ 10% of peak · zero blind guesses', PX, CY + CH - 26);

    const cgLabel = 'Powered by CoinGecko API';
    g.font = `600 15px ${DISP}`;
    const cgW = g.measureText(cgLabel).width + 26;
    rrect(g, PX + PW - cgW, CY + CH - 72, cgW, 34, 17);
    g.fillStyle = 'rgba(141,198,63,0.14)';
    g.fill();
    g.strokeStyle = 'rgba(141,198,63,0.42)';
    g.lineWidth = 1.5;
    g.stroke();
    g.fillStyle = '#a3e635';
    g.fillText(cgLabel, PX + PW - cgW + 13, CY + CH - 50);

    return c;
  }

  function flashShare(label) {
    const btn = $('#share');
    if (!btn) return;
    if (!btn._origLabel) btn._origLabel = btn.textContent;
    btn.textContent = label;
    clearTimeout(btn._shareTimer);
    btn._shareTimer = setTimeout(() => {
      btn.textContent = btn._origLabel || 'Share card';
    }, 1600);
  }

  function share() {
    const card = state.card;
    if (!card) return;
    const p = card.pool;
    const sym = (p.symbol || 'pool').replace(/[^a-z0-9]/gi, '').slice(0, 24) || 'pool';
    const name = `baserate-${sym}-${Math.round(p.age_hours)}h.png`;
    shareImage(card).toBlob(async (blob) => {
      if (!blob) return;
      const file = new File([blob], name, { type: 'image/png' });
      /* phones get the native share sheet; everything else downloads the PNG */
      const coarse = window.matchMedia && window.matchMedia('(pointer: coarse)').matches;
      if (coarse && navigator.canShare && navigator.canShare({ files: [file] })) {
        try {
          await navigator.share({ files: [file], title: 'Base Rate card' });
          flashShare('Shared!');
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
      flashShare('Saved PNG!');
      setTimeout(() => URL.revokeObjectURL(a.href), 4000);
    }, 'image/png');
  }

  async function copyCurl() {
    const text = $('#apicode').textContent;
    if (!text) return;
    let ok = false;
    try {
      await navigator.clipboard.writeText(text);
      ok = true;
    } catch (_) {
      /* no clipboard API (plain http): select the text and use the legacy copy */
      const range = document.createRange();
      range.selectNodeContents($('#apicode'));
      const sel = window.getSelection();
      sel.removeAllRanges();
      sel.addRange(range);
      try { ok = document.execCommand('copy'); } catch (_) { ok = false; }
    }
    $('#apicopy').textContent = ok ? 'Copied' : 'Selected: copy it';
    setTimeout(() => { $('#apicopy').textContent = 'Copy curl'; }, 1600);
  }

  /* ---------- ask the cohort ---------- */
  async function askCohort(question) {
    const box = $('#askresult');
    const out = $('#askanswer');
    const sql = $('#asksql');
    const button = $('#askform button');
    const seq = ++state.askSeq;
    box.hidden = false;
    out.classList.remove('error');
    out.textContent = 'Reading the labelled cohort…';
    sql.textContent = '';
    button.disabled = true;
    try {
      const [status, body] = await getJSON(`/api/ask?q=${encodeURIComponent(question)}`);
      if (seq !== state.askSeq) return;
      if (body && body.ok) {
        out.textContent = body.answer;
        const params = body.query && body.query.params ? ` params=${JSON.stringify(body.query.params)}` : '';
        sql.textContent = `${(body.query && body.query.sql) || ''}${params}`;
      } else {
        out.classList.add('error');
        out.textContent = (body && (body.detail || body.error)) ||
          `The cohort question could not be answered (HTTP ${status || 'error'}).`;
        sql.textContent = '';
      }
    } catch (_) {
      if (seq !== state.askSeq) return;
      out.classList.add('error');
      out.textContent = 'The API did not answer. Try again in a minute.';
      sql.textContent = '';
    } finally {
      if (seq === state.askSeq) button.disabled = false;
    }
  }

  /* ---------- wiring ---------- */
  $('#find').addEventListener('submit', (e) => {
    e.preventDefault();
    load($('#addr').value);
  });

  $('#askform').addEventListener('submit', (e) => {
    e.preventDefault();
    const question = $('#askq').value.trim();
    if (question) askCohort(question);
  });

  document.querySelectorAll('.ask-suggest').forEach((btn) => {
    btn.addEventListener('click', () => {
      const q = (btn.dataset.q || '').trim();
      if (!q) return;
      $('#askq').value = q;
      askCohort(q);
    });
  });

  const focusBtn = $('#hero-launch-btn');
  if (focusBtn) {
    focusBtn.addEventListener('click', () => {
      setTimeout(() => {
        const addrEl = $('#addr');
        if (addrEl) addrEl.focus({ preventScroll: true });
      }, 280);
    });
  }

  const dockItems = Array.from(document.querySelectorAll('.dock-item'));
  if (dockItems.length) {
    const updateDock = () => {
      const cutoff = window.innerHeight * 0.42;
      let activeId = 'overview';
      ['overview', 'scorer', 'ask', 'calibration', 'method'].forEach((id) => {
        const el = document.getElementById(id);
        if (el && el.getBoundingClientRect().top <= cutoff) activeId = id;
      });
      dockItems.forEach((item) => {
        item.classList.toggle('is-active', item.dataset.dock === activeId);
      });
    };
    window.addEventListener('scroll', updateDock, { passive: true });
    dockItems.forEach((item) => {
      item.addEventListener('click', () => {
        dockItems.forEach((d) => d.classList.toggle('is-active', d === item));
      });
    });
  }

  $('#chips').addEventListener('click', (e) => {
    const chip = e.target.closest('.chip');
    if (!chip) return;
    /* an offline snapshot chip opens its card at the age it was scored at */
    const it = state.featured.find((f) => f.pool.address === chip.dataset.addr);
    const snap = it && it.pool.data === 'cohort_snapshot';
    load(chip.dataset.addr, snap ? { age: it.pool.age_hours } : {});
  });

  $('#rescore').addEventListener('click', () => {
    if (state.address) load(state.address, { fresh: true, age: state.age });
  });

  $('#share').addEventListener('click', share);

  $('#apibtn').addEventListener('click', () => {
    const pop = $('#apipop');
    pop.hidden = !pop.hidden;
    $('#apibtn').setAttribute('aria-expanded', String(!pop.hidden));
    $('#apibtn').textContent = pop.hidden ? 'Show the API' : 'Hide the API';
  });

  $('#apicopy').addEventListener('click', copyCurl);

  /* keep a card honest: re-read it every 5 minutes while visible, unless
     it is the offline cohort snapshot; after a failed re-read, once a
     minute until one succeeds */
  setInterval(() => {
    if (document.visibilityState !== 'visible') return;
    if (!state.card || state.card.pool.data === 'cohort_snapshot') return;
    if (Date.now() - state.readAt >= REREAD_MS - 1000) load(state.address, { silent: true });
  }, 60000);

  /* back on the tab after a while: re-read at once instead of waiting */
  document.addEventListener('visibilitychange', () => {
    if (document.visibilityState !== 'visible') return;
    if (state.featuredStale) {
      state.featuredStale = false;
      refreshFeatured();
    }
    if (!state.card || state.card.pool.data === 'cohort_snapshot') return;
    if (Date.now() - state.readAt > REREAD_MS) load(state.address, { silent: true });
  });

  /* the chips and the live count follow the server's 15-minute refresh; registry scale polls every 30s */
  setInterval(() => {
    if (document.visibilityState === 'visible') refreshFeatured();
  }, 5 * 60000);
  setInterval(() => {
    if (document.visibilityState === 'visible') refreshHealth();
  }, 30000);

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

  function openFirst(items) {
    const first = items[0];
    if (!first) return false;
    if (first.pool.data === 'cohort_snapshot') {
      /* an offline snapshot opens at the age it was scored at, like its chip */
      load(first.pool.address, { age: first.pool.age_hours, preserveUrl: true });
      return true;
    }
    state.age = null;
    /* avoid flashing a minutes-old featured snapshot when /api/score can render live immediately */
    const asOfMs = Date.parse(first.pool.as_of) - state.skew;
    const isVeryFresh = first.pool.data === 'live' && isFinite(asOfMs) && (Date.now() - asOfMs) <= 60000;
    if (isVeryFresh) {
      render(first, Math.min(asOfMs, Date.now()));
      return true;
    }
    load(first.pool.address, { preserveUrl: true, skipCache: true, fallbackCard: first });
    return true;
  }

  async function boot() {
    setActions(null);
    refreshHealth();
    const params = new URLSearchParams(location.search);
    const wanted = params.get('pool');
    if (wanted) {
      /* a shared link opens its pool (at its age, if it names one) at once;
         the chips load alongside */
      refreshFeatured();
      const age = params.get('age');
      load(wanted, age != null && age !== '' ? { age: Number(age) } : {});
      return;
    }
    const [items, answered] = await refreshFeatured();
    if (state.seq > 0 || state.card) return;   /* the visitor (or a recovery) opened a pool */
    if (openFirst(items)) return;
    state.bootFailed = true;                   /* a later featured read opens the card */
    fail(answered ? 'No live card right now.' : 'The API is not answering.',
      answered ? 'The featured set could not be loaded. Paste a pool address above, or reload in a minute.'
        : 'Reload the page in a minute.');
  }

  boot();
})();

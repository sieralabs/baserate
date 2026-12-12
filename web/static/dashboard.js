/* Base Rate Developer Console — Solflare SIWS Auth & Solana Mainnet USDC Billing */
(() => {
  'use strict';

  const $ = (s) => document.querySelector(s);
  const SESSION_KEY = 'baserate_sol_session';
  const PENDING_PAY_KEY = 'baserate_pending_payment';
  const B58 = '123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz';
  const TOKEN_PROGRAM_ID = 'TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA';
  const ATOKEN_PROGRAM_ID = 'ATokenGPvbdGVxr1b2hvZbsiqW5xWH25efTNsLJA8knL';
  const MEMO_PROGRAM_ID = 'MemoSq4gqABAXKb96qnH8TysNcWxMyWCqXgDLGmfcHr';

  const urlParams = new URLSearchParams(window.location.search);
  const PLAN_META = {
    free: { name: 'Explorer Free Sandbox', price: '0 USDC · Forever', quota: '500 req/day · 60 RPM' },
    pro: { name: 'Pro Agent API', price: '10 USDC (one-time pass)', quota: '50,000 req/day · 300 RPM' },
    enterprise: { name: 'Enterprise & Institutional', price: '50 USDC (one-time pass)', quota: '500,000 req/day · 1,200 RPM' },
  };
  const planAlias = (urlParams.get('plan') || '').trim().toLowerCase();
  const rawTier = (urlParams.get('tier') || '').trim().toLowerCase();
  const requestedTier = PLAN_META[rawTier]
    ? rawTier
    : (planAlias === 'pro_trial' ? 'pro' : (PLAN_META[planAlias] ? planAlias : ''));
  const requestedTrial = (urlParams.get('trial') === '1' || planAlias === 'pro_trial')
    && requestedTier === 'pro';
  const requestedCheckout = (urlParams.get('checkout') === '1' || planAlias === 'pro' || planAlias === 'enterprise')
    && (requestedTier === 'pro' || requestedTier === 'enterprise');

  const state = {
    token: '',
    wallet: '',
    sessionEpoch: 0,
    authOpSeq: 0,
    confirmEpoch: 0,
    ctx: null,
    ctxReqSeq: 0,
    keys: [],
    serverPending: [],
    rotatingKeys: Object.create(null),
    rawKeys: Object.create(null), // raw secret held in tab memory for keys created/purchased this session
    latestSecret: '',
    pendingCheckoutDone: false,
    checkoutInFlight: false,
    checkoutOpSeq: 0,
    activeCheckoutOp: 0,
    activeAuthOp: 0,
    payMsgTarget: '#pay-msg',
    keysListEpoch: 0,
    pendingCreateOp: null,
    unreleasedIntentId: '',
    unreleasedAt: 0,
    prunedPending: null,
  };

  function genOpId() {
    if (typeof crypto !== 'undefined' && typeof crypto.randomUUID === 'function') {
      return crypto.randomUUID();
    }
    return `op_${Date.now().toString(36)}_${Math.random().toString(36).slice(2, 10)}`;
  }

  function b58encode(bytes) {
    if (!bytes || !bytes.length) return '';
    const digits = [0];
    for (let i = 0; i < bytes.length; i++) {
      let carry = bytes[i];
      for (let j = 0; j < digits.length; j++) {
        carry += digits[j] << 8;
        digits[j] = carry % 58;
        carry = (carry / 58) | 0;
      }
      while (carry > 0) {
        digits.push(carry % 58);
        carry = (carry / 58) | 0;
      }
    }
    let out = '';
    for (let k = 0; k < bytes.length && bytes[k] === 0; k++) out += '1';
    for (let q = digits.length - 1; q >= 0; q--) out += B58[digits[q]];
    return out;
  }

  function esc(s) {
    return String(s == null ? '' : s)
      .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;');
  }

  function count(n) {
    return Number(n || 0).toLocaleString('en-US');
  }

  function shortAddr(a) {
    return a && a.length > 10 ? `${a.slice(0, 6)}…${a.slice(-4)}` : (a || '—');
  }

  function getSolflareProvider() {
    if (window.solflare && window.solflare.isSolflare) return window.solflare;
    if (window.solflare) return window.solflare;
    if (window.solana && window.solana.isSolflare) return window.solana;
    return null;
  }

  function setMsg(id, text, isErr = false) {
    const el = $(id);
    if (!el) return;
    if (!text) {
      el.hidden = true;
      el.textContent = '';
      return;
    }
    el.textContent = text;
    el.classList.toggle('is-error', Boolean(isErr));
    el.hidden = false;
  }

  function setPayMsgTarget(target) {
    state.payMsgTarget = target === '#checkout-msg' ? '#checkout-msg' : '#pay-msg';
    setMsg('#pay-msg', '');
    setMsg('#checkout-msg', '');
  }

  function setPayMsg(text, isErr = false) {
    const bar = $('#checkout-bar');
    const barVisible = Boolean(bar && !bar.hidden);
    const target = state.payMsgTarget === '#checkout-msg' && barVisible ? '#checkout-msg' : '#pay-msg';
    const other = target === '#checkout-msg' ? '#pay-msg' : '#checkout-msg';
    setMsg(other, '');
    setMsg(target, text, isErr);
  }

  function flashBtn(btn, label) {
    const orig = btn.textContent;
    btn.textContent = label;
    setTimeout(() => { btn.textContent = orig; }, 1500);
  }

  async function api(path, opts = {}) {
    const headers = Object.assign({ Accept: 'application/json' }, opts.headers || {});
    if (state.token) headers['X-Session-Token'] = state.token;
    let body = opts.body;
    if (body && typeof body === 'object' && !(body instanceof Uint8Array)) {
      headers['Content-Type'] = 'application/json';
      body = JSON.stringify(body);
    }
    const timeoutMs = Number(opts.timeoutMs) > 0 ? Number(opts.timeoutMs) : 45000;
    const ctl = typeof AbortController === 'function' ? new AbortController() : null;
    let timedOut = false;
    const timer = ctl ? setTimeout(() => {
      timedOut = true;
      try { ctl.abort(); } catch (_) {}
    }, timeoutMs) : null;
    try {
      const r = await fetch(path, {
        method: opts.method || 'GET',
        headers,
        body,
        signal: ctl ? ctl.signal : undefined,
      });
      const rawText = await r.text();
      let data = null;
      if (rawText) {
        try {
          data = JSON.parse(rawText);
        } catch (parseErr) {
          if (r.ok) throw parseErr;
        }
      }
      return [r.status, data, r.headers];
    } catch (err) {
      if (timedOut) {
        throw new Error('Request timed out waiting for server response — check connection or click Retry Confirmation.');
      }
      throw err;
    } finally {
      if (timer) clearTimeout(timer);
    }
  }

  function saveSession(token, wallet, opts) {
    const o = opts || {};
    const prevWallet = state.wallet;
    state.sessionEpoch += 1;
    state.token = token || '';
    state.wallet = wallet || '';
    if (!state.token || !state.wallet || (prevWallet && prevWallet !== state.wallet)) {
      state.confirmEpoch += 1;
      state.keys = [];
      state.serverPending = [];
      state.rotatingKeys = Object.create(null);
      state.rawKeys = Object.create(null);
      state.latestSecret = '';
      state.pendingCheckoutDone = false;
      state.payMsgTarget = '#pay-msg';
      state.activeCheckoutOp = 0;
      state.pendingCreateOp = null;
      state.unreleasedIntentId = '';
      state.unreleasedAt = 0;
      state.prunedPending = null;
      setCheckoutBusy(false);
      state.keysListEpoch += 1;
      const sb = $('#secret-banner');
      if (sb) sb.hidden = true;
      const sv = $('#secret-val');
      if (sv) sv.textContent = '';
      const kl = $('#keys-list');
      if (kl) kl.innerHTML = '<p class="dash-empty">Loading API keys…</p>';
      const kc = $('#keys-count');
      if (kc) kc.textContent = '0 keys';
      const wSol = $('#w-sol');
      if (wSol) wSol.textContent = '— SOL';
      const wUsdc = $('#w-usdc');
      if (wUsdc) wUsdc.textContent = '— USDC';
      setMsg('#pay-msg', '');
      setMsg('#checkout-msg', '');
      setMsg('#free-msg', '');
    }
    if (!o.skipStorage) {
      try {
        if (state.token && state.wallet) {
          localStorage.setItem(SESSION_KEY, JSON.stringify({ token: state.token, wallet: state.wallet }));
        } else {
          localStorage.removeItem(SESSION_KEY);
        }
      } catch (_) {}
    }
  }

  function isActiveSession(epoch, wallet) {
    return epoch === state.sessionEpoch && Boolean(wallet) && state.wallet === wallet;
  }

  function _readPendingMap() {
    try {
      const raw = JSON.parse(localStorage.getItem(PENDING_PAY_KEY) || 'null');
      if (!raw || typeof raw !== 'object') return {};
      // Migrate legacy flat record { wallet, intent_id, tx_signature }
      if (raw.wallet && raw.intent_id && raw.tx_signature) {
        return { [raw.wallet]: { [raw.intent_id]: raw } };
      }
      return raw;
    } catch (_) {
      return {};
    }
  }

  function readPendingPayment(wallet, intentId) {
    if (!wallet) return null;
    const byIntent = Object.create(null);
    const map = _readPendingMap();
    const localWalletMap = map[wallet];
    if (localWalletMap && typeof localWalletMap === 'object') {
      Object.values(localWalletMap).forEach((rec) => {
        if (rec && rec.wallet === wallet && rec.intent_id && rec.tx_signature) {
          byIntent[rec.intent_id] = rec;
        }
      });
    }
    if (wallet === state.wallet && Array.isArray(state.serverPending)) {
      state.serverPending.forEach((rec) => {
        if (!rec || rec.wallet !== wallet || !rec.intent_id || !rec.tx_signature) return;
        const localRec = byIntent[rec.intent_id];
        if (!localRec || localRec.tx_signature !== rec.tx_signature) {
          byIntent[rec.intent_id] = rec;
        }
      });
    }
    if (intentId) return byIntent[intentId] || null;
    const list = Object.values(byIntent).sort((a, b) =>
      String(b.saved_at || '').localeCompare(String(a.saved_at || ''))
    );
    return list[0] || null;
  }

  function savePendingPayment(rec) {
    if (!rec || !rec.wallet || !rec.intent_id || !rec.tx_signature) return false;
    try {
      const map = _readPendingMap();
      if (!map[rec.wallet] || typeof map[rec.wallet] !== 'object') {
        map[rec.wallet] = {};
      }
      map[rec.wallet][rec.intent_id] = rec;
      localStorage.setItem(PENDING_PAY_KEY, JSON.stringify(map));
    } catch (_) {
      return false;
    }
    if (rec.wallet === state.wallet) {
      const idx = state.serverPending.findIndex((p) => p.intent_id === rec.intent_id);
      if (idx >= 0) state.serverPending[idx] = rec;
      else state.serverPending.unshift(rec);
    }
    return true;
  }

  function clearPendingPayment(wallet, intentId) {
    if (!wallet || !intentId) return;
    if (wallet === state.wallet && Array.isArray(state.serverPending)) {
      state.serverPending = state.serverPending.filter((p) => p.intent_id !== intentId);
    }
    try {
      const map = _readPendingMap();
      if (map[wallet] && typeof map[wallet] === 'object') {
        delete map[wallet][intentId];
        if (!Object.keys(map[wallet]).length) delete map[wallet];
      }
      if (Object.keys(map).length) {
        localStorage.setItem(PENDING_PAY_KEY, JSON.stringify(map));
      } else {
        localStorage.removeItem(PENDING_PAY_KEY);
      }
    } catch (_) {}
  }

  function syncCheckoutButtons() {
    const holdBuy = Boolean(state.unreleasedIntentId);
    document.querySelectorAll('.btn-buy-usdc').forEach((b) => {
      if (b) b.disabled = state.checkoutInFlight || holdBuy;
    });
    const nowBtn = $('#btn-checkout-now');
    if (nowBtn) {
      const isBuyMode = (nowBtn.dataset.mode || '') === 'buy';
      nowBtn.disabled = state.checkoutInFlight || (isBuyMode && holdBuy);
    }
    const trialBtn = $('#btn-pro-trial');
    if (trialBtn) trialBtn.disabled = state.checkoutInFlight;
    const relBtn = $('#btn-release-pruned');
    if (relBtn) relBtn.disabled = state.checkoutInFlight;
  }

  function setCheckoutBusy(busy) {
    state.checkoutInFlight = Boolean(busy);
    syncCheckoutButtons();
  }

  function beginCheckoutBusy() {
    const op = ++state.checkoutOpSeq;
    state.activeCheckoutOp = op;
    setCheckoutBusy(true);
    return op;
  }

  function endCheckoutBusy(op) {
    if (op && state.activeCheckoutOp === op) {
      state.activeCheckoutOp = 0;
      setCheckoutBusy(false);
    }
  }

  function paintHeader() {
    const btn = $('#hdr-wallet-btn');
    if (state.wallet) {
      btn.textContent = shortAddr(state.wallet);
      btn.title = state.wallet;
    } else {
      btn.textContent = 'Connect Solflare';
      btn.title = '';
    }
  }

  function applyRequestedPlan() {
    const meta = PLAN_META[requestedTier];
    const authChip = $('#auth-plan-chip');
    const authBtn = $('#btn-connect-solflare');
    if (meta && authChip && authBtn) {
      if (requestedTrial) {
        $('#auth-plan-name').textContent = `Selected: Pro 14-Day Free Trial (${meta.quota})`;
        $('#auth-plan-price').textContent = '0 USDC · 14d';
        authBtn.textContent = 'Connect Solflare & Start 14-Day Trial →';
      } else if (requestedTier === 'pro' || requestedTier === 'enterprise') {
        $('#auth-plan-name').textContent = `Selected Plan: ${meta.name} (${meta.quota})`;
        $('#auth-plan-price').textContent = meta.price;
        authBtn.textContent = `Connect Solflare & Pay ${meta.price} →`;
      } else {
        $('#auth-plan-name').textContent = `Selected Plan: ${meta.name} (${meta.quota})`;
        $('#auth-plan-price').textContent = meta.price;
        authBtn.textContent = 'Connect Solflare to Start Free →';
      }
      authChip.hidden = false;
    }

    document.querySelectorAll('.tier-buy').forEach((card) => {
      card.classList.toggle('is-selected', card.dataset.tier === requestedTier);
    });

    const bar = $('#checkout-bar');
    if (bar) {
      const pending = readPendingPayment(state.wallet);
      const nowBtn = $('#btn-checkout-now');
      const relBtn = $('#btn-release-pruned');
      if (relBtn) {
        const showRel = Boolean(
          pending
          && state.prunedPending
          && state.prunedPending.intent_id === pending.intent_id
          && state.prunedPending.tx_signature === pending.tx_signature
        );
        relBtn.hidden = !showRel;
      }
      if (pending) {
        const pmeta = PLAN_META[pending.tier] || { name: pending.tier, price: '' };
        $('#checkout-summary').textContent =
          `Pending Confirmation: ${pmeta.name} (tx ${shortAddr(pending.tx_signature)})`;
        if (nowBtn) {
          nowBtn.textContent = 'Retry Confirmation (No Second Transfer) →';
          nowBtn.dataset.mode = 'retry';
          nowBtn.dataset.pendingIntent = pending.intent_id || '';
        }
        bar.hidden = false;
      } else if (requestedTrial) {
        $('#checkout-summary').textContent = `Pro 14-Day Free Trial · ${meta.quota} (0 USDC upfront)`;
        if (nowBtn) {
          nowBtn.textContent = 'Claim 14-Day Free Trial →';
          nowBtn.dataset.mode = 'trial';
          nowBtn.dataset.pendingIntent = '';
        }
        bar.hidden = false;
      } else if (meta && (requestedTier === 'pro' || requestedTier === 'enterprise')) {
        $('#checkout-summary').textContent = `${meta.name} · ${meta.price} (${meta.quota})`;
        if (nowBtn) {
          nowBtn.textContent = `Pay ${meta.price} with Solflare →`;
          nowBtn.dataset.mode = 'buy';
          nowBtn.dataset.pendingIntent = '';
        }
        bar.hidden = false;
      } else {
        if (nowBtn) {
          nowBtn.dataset.mode = '';
          nowBtn.dataset.pendingIntent = '';
        }
        bar.hidden = true;
      }
      syncCheckoutButtons();
    }
  }

  function showAuth(msg) {
    document.body.classList.add('is-auth-mode');
    $('#auth-view').hidden = false;
    $('#console-view').hidden = true;
    paintHeader();
    applyRequestedPlan();
    const syncInstallLink = () => {
      const inst = $('#btn-install-solflare');
      if (inst) inst.hidden = Boolean(getSolflareProvider());
    };
    syncInstallLink();
    setTimeout(syncInstallLink, 400);
    setTimeout(syncInstallLink, 1000);
    if (msg) setMsg('#auth-msg', msg, true);
  }

  function showConsole() {
    document.body.classList.remove('is-auth-mode');
    $('#auth-view').hidden = true;
    $('#console-view').hidden = false;
    paintHeader();
    applyRequestedPlan();
    const wa = $('#w-addr');
    wa.textContent = shortAddr(state.wallet);
    wa.href = `https://solscan.io/account/${encodeURIComponent(state.wallet)}`;
    wa.title = state.wallet;
  }

  async function loadContext(ata, opts) {
    const myEpoch = state.sessionEpoch;
    const myWallet = state.wallet;
    const myCtxSeq = ++state.ctxReqSeq;
    const o = opts || {};
    const qs = new URLSearchParams();
    if (myWallet) qs.set('wallet', myWallet);
    let effAta = ata;
    if (!effAta && myWallet && window.solanaWeb3 && window.solanaWeb3.PublicKey) {
      try {
        const mintAddr = (state.ctx && state.ctx.usdc_mint) || 'EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v';
        effAta = findAssociatedTokenAddress(myWallet, mintAddr).toBase58();
      } catch (_) {}
    }
    if (effAta) qs.set('ata', effAta);
    if (o.fresh) qs.set('fresh', '1');
    const q = qs.toString() ? `?${qs.toString()}` : '';
    let st = 0;
    let data = null;
    try {
      [st, data] = await api(`/api/solana/context${q}`);
    } catch (err) {
      if (myWallet && !isActiveSession(myEpoch, myWallet)) return null;
      throw err;
    }
    if (myWallet && !isActiveSession(myEpoch, myWallet)) return null;
    if (st !== 200 || !data || !data.ok) {
      const detail = data && (data.detail || data.error);
      throw new Error(detail
        ? `Wallet telemetry refresh failed: ${detail}`
        : `Wallet telemetry refresh failed (HTTP ${st || 'no response'}).`);
    }
    if (myCtxSeq >= state.ctxReqSeq) {
      state.ctx = data;
      const tEl = $('#auth-treasury');
      if (tEl && data.treasury) tEl.textContent = shortAddr(data.treasury);
      if (myWallet && isActiveSession(myEpoch, myWallet)) {
        $('#w-sol').textContent = data.sol_lamports != null
          ? `${(data.sol_lamports / 1e9).toFixed(4)} SOL`
          : '— SOL';
        const wUsdc = $('#w-usdc');
        if (data.usdc_ata_atomic != null && data.usdc_atomic != null && data.usdc_ata_atomic !== data.usdc_atomic) {
          wUsdc.textContent = `${(data.usdc_ata_atomic / 1e6).toFixed(2)} USDC (ATA) · ${(data.usdc_atomic / 1e6).toFixed(2)} total`;
          wUsdc.title = 'Checkout spends from your Associated Token Account (ATA); keep required USDC in the ATA.';
        } else if (data.usdc_ata_atomic != null) {
          wUsdc.textContent = `${(data.usdc_ata_atomic / 1e6).toFixed(2)} USDC`;
          wUsdc.title = 'Associated Token Account spendable USDC balance';
        } else {
          wUsdc.textContent = data.usdc_balance != null
            ? `${Number(data.usdc_balance).toFixed(2)} USDC`
            : '— USDC';
          wUsdc.title = '';
        }
      }
    }
    return data;
  }

  function keyPreview(rawKey) {
    const s = String(rawKey || '');
    if (!s) return '';
    return s.length <= 14 ? `${s.slice(0, 4)}\u2026` : `${s.slice(0, 12)}\u2026${s.slice(-4)}`;
  }

  function showSecretBanner(rawKey) {
    state.latestSecret = rawKey;
    $('#secret-val').textContent = rawKey;
    $('#secret-banner').hidden = false;
  }

  function isKeyExpired(k) {
    if (!k || !k.expires_at) return false;
    const ts = Date.parse(k.expires_at);
    return isFinite(ts) && ts <= Date.now();
  }

  function isKeyActive(k) {
    return Boolean(k && !k.revoked && !isKeyExpired(k));
  }

  function renderKeys() {
    const list = $('#keys-list');
    const items = state.keys || [];
    $('#keys-count').textContent = `${items.length} ${items.length === 1 ? 'key' : 'keys'}`;
    if (!items.length) {
      list.innerHTML = '<p class="dash-empty">No API keys issued for this wallet yet. Create a Free Sandbox key or activate a Pro/Enterprise key above.</p>';
      return;
    }

    list.innerHTML = items.map((k) => {
      const expired = !k.revoked && isKeyExpired(k);
      const active = isKeyActive(k);
      const statusText = k.revoked ? 'Revoked' : (expired ? 'Expired' : 'Active');
      const used = Number(k.requests_today || 0);
      const limit = Math.max(1, Number(k.daily_limit || 500));
      const pct = used > 0 ? Math.max(2, Math.min(100, Math.round((used / limit) * 1000) / 10)) : 0;
      const raw = state.rawKeys[k.id] || '';
      const txHtml = k.tx_signature
        ? `<a class="key-tx" href="https://solscan.io/tx/${encodeURIComponent(k.tx_signature)}" target="_blank" rel="noopener noreferrer">Mainnet USDC Tx ↗</a>`
        : '';
      const lastAtTxt = k.last_used_at
        ? `${esc(String(k.last_used_at).replace('T', ' ').slice(0, 19))} UTC`
        : '';
      const lastTxt = k.last_used_at
        ? (k.last_endpoint ? `${esc(k.last_endpoint)} · ${lastAtTxt}` : lastAtTxt)
        : 'Not used yet';

      const expHtml = k.expires_at
        ? `<small>${expired ? 'Trial ended' : 'Trial ends'} ${esc(k.expires_at.slice(0, 10))}</small>`
        : `<small>Created ${esc((k.created_at || '').slice(0, 10))}</small>`;

      return `
      <article class="key-row ${active ? '' : 'is-revoked'}" data-key-id="${esc(k.id)}">
        <div class="kr-head">
          <div>
            <div class="kr-title-row">
              <strong>${esc(k.label)}</strong>
              <span class="biz-stage ${k.tier === 'free' || k.tier === 'pro_trial' ? 'is-live' : ''}">${esc(k.tier_name || k.tier)}</span>
              <span class="kr-status ${active ? 'is-active' : 'is-revoked'}">${statusText}</span>
            </div>
            <div class="kr-sub">
              <code>${esc(raw || k.preview)}</code>
              ${txHtml}
            </div>
          </div>
          <div class="kr-actions">
            ${raw && active ? `<button type="button" class="btn dd-test-btn btn-test-key" data-id="${esc(k.id)}">Test Live (/api/ask)</button>` : ''}
            ${active ? `<button type="button" class="btn dd-test-btn btn-rotate-key" data-id="${esc(k.id)}"${state.rotatingKeys[k.id] ? ' disabled' : ''}>${state.rotatingKeys[k.id] ? 'Rotating…' : 'Rotate Secret'}</button>` : ''}
            ${!k.revoked ? `<button type="button" class="btn dd-revoke btn-revoke-key" data-id="${esc(k.id)}">Revoke</button>` : ''}
          </div>
        </div>
        <div class="kr-stats">
          <div class="kr-stat">
            <span>Today Usage</span>
            <b>${count(used)} / ${count(limit)}</b>
            <div class="dd-bar"><span style="width:${pct}%"></span></div>
          </div>
          <div class="kr-stat">
            <span>All-Time Requests</span>
            <b>${count(k.requests_total)}</b>
            <small>${count(k.score_calls_today)} score · ${count(k.ask_calls_today)} ask today</small>
          </div>
          <div class="kr-stat">
            <span>Rate Limit</span>
            <b>${count(k.rpm_limit)} RPM</b>
            <small>${count(k.remaining_today)} remaining today</small>
          </div>
          <div class="kr-stat">
            <span>Last Metered Call</span>
            <b>${lastTxt}</b>
            ${expHtml}
          </div>
        </div>
        <p class="dd-test-out kr-test-out" hidden></p>
      </article>`;
    }).join('');
  }

  function invalidateKeysReads() {
    state.keysListEpoch += 1;
  }

  async function loadKeys() {
    const myEpoch = state.sessionEpoch;
    const myWallet = state.wallet;
    const myKeysSeq = ++state.keysListEpoch;
    const reqConfirmEpoch = state.confirmEpoch;
    try {
      const [st, data] = await api('/api/keys');
      if (!isActiveSession(myEpoch, myWallet) || myKeysSeq < state.keysListEpoch) return;
      if (st === 401) {
        saveSession('', '');
        showAuth('Session expired. Sign in again with Solflare.');
        return;
      }
      if (st === 200 && data && data.ok) {
        state.keys = data.keys || [];
        const byId = new Map(state.keys.map((k) => [k.id, k]));
        Object.keys(state.rawKeys).forEach((kid) => {
          const rec = byId.get(kid);
          const raw = state.rawKeys[kid];
          if (!rec || !isKeyActive(rec) || (rec.preview && keyPreview(raw) !== rec.preview)) {
            delete state.rawKeys[kid];
          }
        });
        if (state.latestSecret) {
          const latestPrev = keyPreview(state.latestSecret);
          const latestMatch = state.keys.some((k) => isKeyActive(k) && (!k.preview || k.preview === latestPrev));
          if (!latestMatch) {
            state.latestSecret = '';
            const sb = $('#secret-banner');
            const sv = $('#secret-val');
            if (sb) sb.hidden = true;
            if (sv) sv.textContent = '';
          }
        }
        if (Array.isArray(data.pending_intents) && reqConfirmEpoch === state.confirmEpoch) {
          state.serverPending = data.pending_intents;
          applyRequestedPlan();
        }
        renderKeys();
      } else {
        const kl = $('#keys-list');
        if (kl) kl.innerHTML = '<p class="dash-empty">Could not load API keys — click Refresh to retry.</p>';
      }
    } catch (err) {
      if (isActiveSession(myEpoch, myWallet) && myKeysSeq >= state.keysListEpoch) {
        const kl = $('#keys-list');
        if (kl && !state.keys.length) {
          kl.innerHTML = '<p class="dash-empty">Could not load API keys — click Refresh to retry.</p>';
        }
      }
      throw err;
    }
  }

  function setAuthBtnsDisabled(disabled) {
    const mainBtn = $('#btn-connect-solflare');
    const hdrBtn = $('#hdr-wallet-btn');
    if (mainBtn) mainBtn.disabled = Boolean(disabled);
    if (hdrBtn) hdrBtn.disabled = Boolean(disabled);
  }

  async function connectAndSignIn() {
    if (state.activeAuthOp) return;
    setMsg('#auth-msg', '');
    const provider = getSolflareProvider();
    if (!provider) {
      const inst = $('#btn-install-solflare');
      if (inst) inst.hidden = false;
      setMsg('#auth-msg', 'Solflare wallet extension not detected in this browser. Install Solflare to sign in.', true);
      return;
    }
    const myAuthOp = ++state.authOpSeq;
    state.activeAuthOp = myAuthOp;
    setAuthBtnsDisabled(true);
    try {
      await provider.connect();
      if (myAuthOp !== state.authOpSeq) return;
      const pubkey = provider.publicKey && provider.publicKey.toString();
      if (!pubkey) throw new Error('Wallet connection did not return a public key');

      setMsg('#auth-msg', 'Requesting sign-in challenge…', false);
      const [cst, cdata] = await api('/api/auth/challenge', {
        method: 'POST',
        body: { wallet: pubkey },
      });
      if (myAuthOp !== state.authOpSeq) return;
      if (cst !== 200 || !cdata || !cdata.ok) {
        throw new Error((cdata && cdata.detail) || `Console auth backend is unavailable or outdated (HTTP ${cst || 'no response'}).`);
      }

      setMsg('#auth-msg', 'Approve signature in your Solflare wallet…', false);
      const encoded = new TextEncoder().encode(cdata.message);
      const signed = await provider.signMessage(encoded, 'utf8');
      if (myAuthOp !== state.authOpSeq) return;
      const sigBytes = signed && (signed.signature || signed);
      if (!(sigBytes instanceof Uint8Array) || sigBytes.length !== 64) {
        throw new Error('Unexpected wallet signature format');
      }
      const sigB58 = b58encode(sigBytes);

      const [vst, vdata] = await api('/api/auth/verify', {
        method: 'POST',
        body: { wallet: pubkey, nonce: cdata.nonce, signature: sigB58 },
      });
      if (myAuthOp !== state.authOpSeq) return;
      if (vst !== 200 || !vdata || !vdata.ok || !vdata.token) {
        throw new Error((vdata && vdata.detail) || `Console session verification backend is unavailable or outdated (HTTP ${vst || 'no response'}).`);
      }

      saveSession(vdata.token, vdata.wallet);
      setMsg('#auth-msg', '');
      showConsole();
      const myEpoch = state.sessionEpoch;
      const myWallet = state.wallet;
      try {
        await Promise.all([loadContext(), loadKeys()]);
      } catch (_) {
        if (isActiveSession(myEpoch, myWallet)) {
          setMsg('#pay-msg', 'Signed in, but telemetry refresh failed — click Refresh to retry.', true);
        }
        if (requestedTrial && !state.pendingCheckoutDone && isActiveSession(myEpoch, myWallet)) {
          state.pendingCheckoutDone = true;
          await claimProTrial();
        } else if (requestedCheckout && !state.pendingCheckoutDone && isActiveSession(myEpoch, myWallet)) {
          state.pendingCheckoutDone = true;
          await buyWithSolflare(requestedTier);
        }
        return;
      }
      if (!isActiveSession(myEpoch, myWallet)) return;
      if (requestedTrial && !state.pendingCheckoutDone) {
        state.pendingCheckoutDone = true;
        await claimProTrial();
      } else if (requestedCheckout && !state.pendingCheckoutDone) {
        state.pendingCheckoutDone = true;
        await buyWithSolflare(requestedTier);
      }
    } catch (err) {
      if (myAuthOp === state.authOpSeq) {
        const rawMsg = (err && err.message) || 'Solflare sign-in cancelled or failed.';
        const msg = /failed to fetch|networkerror|load failed/i.test(rawMsg)
          ? 'Could not reach the console API — check your connection or backend deployment, then retry sign-in.'
          : rawMsg;
        setMsg('#auth-msg', msg, true);
      }
    } finally {
      if (state.activeAuthOp === myAuthOp) {
        state.activeAuthOp = 0;
        setAuthBtnsDisabled(false);
      }
    }
  }

  async function claimProTrial(opts) {
    if (state.checkoutInFlight) return;
    const myEpoch = state.sessionEpoch;
    const myWallet = state.wallet;
    if (!myWallet) return;
    const recover = Boolean(opts && opts.recover);
    const checkoutOp = beginCheckoutBusy();
    const label = ($('#paid-label').value || '').trim() || 'Pro 14-Day Trial';
    setPayMsg('');
    let refreshCreatedKeys = false;
    try {
      const [st, data] = await api('/api/keys', {
        method: 'POST',
        body: { label, tier: 'pro_trial', recover },
      });
      if (!isActiveSession(myEpoch, myWallet)) return;
      if ((st === 201 || st === 200) && data && data.ok && data.api_key) {
        state.rawKeys[data.record.id] = data.api_key;
        showSecretBanner(data.api_key);
        $('#paid-label').value = '';
        setPayMsg('Pro 14-Day Free Trial active (50,000 req/day · 300 RPM).', false);
        invalidateKeysReads();
        refreshCreatedKeys = true;
      } else if (st === 409) {
        const hasActiveTrial = state.keys.some((k) => k.tier === 'pro_trial' && isKeyActive(k));
        setPayMsg(
          hasActiveTrial
            ? 'Pro 14-Day Trial already active for this wallet. Click Rotate Secret on your Pro Trial key below to reveal a fresh key.'
            : ((data && data.detail) || 'Trial already used for this wallet.'),
          true,
        );
      } else {
        setPayMsg((data && data.detail) || 'Trial unavailable.', true);
      }
    } catch (_) {
      if (!isActiveSession(myEpoch, myWallet)) return;
      setPayMsg(
        'Trial request failed before receiving a response — refreshing your keys list so you can rotate if activated.',
        true,
      );
      await loadKeys().catch(() => {});
    } finally {
      endCheckoutBusy(checkoutOp);
    }
    if (refreshCreatedKeys) {
      await loadKeys().catch(() => {});
    }
  }

  function u64LE(amountAtomic) {
    const buf = new Uint8Array(8);
    let v = BigInt(amountAtomic);
    for (let i = 0; i < 8; i++) {
      buf[i] = Number(v & 0xffn);
      v >>= 8n;
    }
    return buf;
  }

  function findAssociatedTokenAddress(ownerAddr, mintAddr) {
    const sol = window.solanaWeb3;
    if (!sol) throw new Error('Solana Web3 library failed to load');
    const { PublicKey } = sol;
    const owner = new PublicKey(ownerAddr);
    const mint = new PublicKey(mintAddr);
    const tokenProg = new PublicKey(TOKEN_PROGRAM_ID);
    const atokenProg = new PublicKey(ATOKEN_PROGRAM_ID);
    return PublicKey.findProgramAddressSync(
      [owner.toBuffer(), tokenProg.toBuffer(), mint.toBuffer()],
      atokenProg,
    )[0];
  }

  function buildUsdcPaymentTx(intent, blockhash) {
    const sol = window.solanaWeb3;
    if (!sol) throw new Error('Solana Web3 library failed to load');
    const { PublicKey, Transaction, TransactionInstruction, SystemProgram } = sol;

    const owner = new PublicKey(state.wallet);
    const treasury = new PublicKey(intent.treasury);
    const mint = new PublicKey(intent.usdc_mint);
    const tokenProg = new PublicKey(TOKEN_PROGRAM_ID);
    const atokenProg = new PublicKey(ATOKEN_PROGRAM_ID);
    const memoProg = new PublicKey(MEMO_PROGRAM_ID);

    const findAta = (who) =>
      PublicKey.findProgramAddressSync(
        [who.toBuffer(), tokenProg.toBuffer(), mint.toBuffer()],
        atokenProg
      )[0];

    const senderAta = findAta(owner);
    const treasuryAta = findAta(treasury);

    // 1. Idempotently ensure treasury USDC ATA exists
    const createAtaIx = new TransactionInstruction({
      programId: atokenProg,
      keys: [
        { pubkey: owner, isSigner: true, isWritable: true },
        { pubkey: treasuryAta, isSigner: false, isWritable: true },
        { pubkey: treasury, isSigner: false, isWritable: false },
        { pubkey: mint, isSigner: false, isWritable: false },
        { pubkey: SystemProgram.programId, isSigner: false, isWritable: false },
        { pubkey: tokenProg, isSigner: false, isWritable: false },
      ],
      data: Uint8Array.of(1), // CreateIdempotent
    });

    // 2. SPL Token TransferChecked (instruction 12 + u64 LE amount + u8 decimals)
    const amtBytes = u64LE(intent.amount_atomic);
    const transferData = new Uint8Array(10);
    transferData[0] = 12;
    transferData.set(amtBytes, 1);
    transferData[9] = Number(intent.decimals || 6);

    const transferIx = new TransactionInstruction({
      programId: tokenProg,
      keys: [
        { pubkey: senderAta, isSigner: false, isWritable: true },
        { pubkey: mint, isSigner: false, isWritable: false },
        { pubkey: treasuryAta, isSigner: false, isWritable: true },
        { pubkey: owner, isSigner: true, isWritable: false },
      ],
      data: transferData,
    });

    // 3. Order memo for replay protection
    const memoIx = new TransactionInstruction({
      programId: memoProg,
      keys: [{ pubkey: owner, isSigner: true, isWritable: false }],
      data: new TextEncoder().encode(intent.memo),
    });

    const tx = new Transaction({
      feePayer: owner,
      recentBlockhash: blockhash,
    });
    tx.add(createAtaIx, transferIx, memoIx);
    return tx;
  }

  function bytesToBase64(u8) {
    let bin = '';
    for (let i = 0; i < u8.length; i++) bin += String.fromCharCode(u8[i]);
    return btoa(bin);
  }

  function isDefinitivePaymentError(detail) {
    const msg = String(detail || '').toLowerCase();
    return msg.includes('unknown_intent')
      || msg.includes('signature_already_used')
      || msg.includes('bad_signature')
      || msg.includes('key_revoked')
      || msg.includes('already_confirmed')
      || msg.includes('transaction_expired_unlanded')
      || msg.includes('signature_failed_on_chain')
      || msg.includes('insufficient_payment:')
      || msg.includes('on-chain transaction failed:')
      || msg.includes('treasury did not receive usdc in this transaction')
      || msg.includes('connected wallet did not sign this transaction')
      || msg.includes('payment memo does not match this billing intent');
  }

  async function cancelReservationBounded(intentId, token, extraBody, timeoutMs) {
    if (!intentId || !token) return { status: 0, released: false };
    const waitMs = Number(timeoutMs) > 0 ? Number(timeoutMs) : 8000;
    const ctl = typeof AbortController === 'function' ? new AbortController() : null;
    const timer = ctl ? setTimeout(() => {
      try { ctl.abort(); } catch (_) {}
    }, waitMs) : null;
    try {
      const r = await fetch('/api/billing/cancel', {
        method: 'POST',
        headers: {
          Accept: 'application/json',
          'Content-Type': 'application/json',
          'X-Session-Token': token,
        },
        body: JSON.stringify(Object.assign({ intent_id: intentId }, extraBody || {})),
        signal: ctl ? ctl.signal : undefined,
      });
      const data = await r.json().catch(() => null);
      return { status: r.status, released: Boolean(r.ok && data && data.ok && data.released), data };
    } catch (_) {
      return { status: 0, released: false, data: null };
    } finally {
      if (timer) clearTimeout(timer);
    }
  }

  async function confirmBillingWithRecovery(intentId, txSig, myEpoch, myWallet, opts) {
    const o = opts || {};
    setPayMsg('4/4 Verifying USDC settlement on Solana Mainnet…', false);
    const body = {
      intent_id: intentId,
      tx_signature: txSig,
      rotate: Boolean(o.rotate),
    };
    const [cst, cdata] = await api('/api/billing/confirm', {
      method: 'POST',
      body,
    });
    if (!isActiveSession(myEpoch, myWallet)) return false;
    if (cst === 200 && cdata && cdata.ok && cdata.api_key) {
      state.confirmEpoch += 1;
      if (state.prunedPending && state.prunedPending.intent_id === intentId) {
        state.prunedPending = null;
      }
      clearPendingPayment(myWallet, intentId);
      state.rawKeys[cdata.record.id] = cdata.api_key;
      showSecretBanner(cdata.api_key);
      $('#paid-label').value = '';
      applyRequestedPlan();
      setPayMsg(
        `Confirmed on Mainnet! Key "${cdata.record.label}" (${cdata.record.tier_name}) activated.`,
        false,
      );
      invalidateKeysReads();
      try {
        await Promise.all([loadContext(), loadKeys()]);
      } catch (_) {
        if (!isActiveSession(myEpoch, myWallet)) return false;
        setPayMsg(
          `Confirmed on Mainnet! Key "${cdata.record.label}" (${cdata.record.tier_name}) activated (telemetry refresh delayed — click Refresh shortly).`,
          false,
        );
      }
      return true;
    }
    const detail = (cdata && cdata.detail) || '';
    const lowDetail = String(detail).toLowerCase();
    if (cst >= 400 && cst < 500 && isDefinitivePaymentError(detail)) {
      state.confirmEpoch += 1;
      if (state.prunedPending && state.prunedPending.intent_id === intentId) {
        state.prunedPending = null;
      }
      clearPendingPayment(myWallet, intentId);
      applyRequestedPlan();
      if (lowDetail.includes('transaction_expired_unlanded')) {
        throw new Error('Transaction blockhash expired before landing (no USDC transferred). Click Buy again to submit a fresh transaction.');
      }
      if (lowDetail.includes('signature_failed_on_chain') || lowDetail.includes('on-chain transaction failed:')) {
        throw new Error('Transaction landed on Solana Mainnet but failed on-chain (network fees may apply; no USDC moved). Click Buy again to start a new order.');
      }
      if (lowDetail.includes('already_confirmed')) {
        await loadKeys();
        throw new Error('This payment was already confirmed. Click Rotate Secret on your activated key below to generate a fresh API secret.');
      }
      throw new Error(detail || `Payment rejected (tx ${txSig})`);
    }
    if (lowDetail.includes('history_pruned_unverified')) {
      state.prunedPending = { intent_id: intentId, tx_signature: txSig };
      applyRequestedPlan();
      throw new Error(
        `Configured Solana RPCs pruned history before confirmation (${shortAddr(txSig)}). Check Solscan/Solflare first; if no USDC left your wallet, click Release Unverified Order above.`,
      );
    }
    if (cst === 400 && lowDetail.includes('checkout_expired_or_cancelled')) {
      const stored = readPendingPayment(myWallet, intentId);
      const mayHaveBroadcast = Boolean(stored && stored.relayed);
      await loadKeys().catch(() => {});
      if (!isActiveSession(myEpoch, myWallet)) return false;
      const serverStillBound = (state.serverPending || []).some((p) => p && p.intent_id === intentId);
      if (!mayHaveBroadcast && !serverStillBound) {
        state.confirmEpoch += 1;
        if (state.prunedPending && state.prunedPending.intent_id === intentId) {
          state.prunedPending = null;
        }
        clearPendingPayment(myWallet, intentId);
        applyRequestedPlan();
        throw new Error('Checkout reservation expired or cancelled before broadcast. Click Buy again to start a new order.');
      }
    }
    applyRequestedPlan();
    throw new Error(
      (detail ? `${detail} — ` : '')
      + `Transaction sent (${shortAddr(txSig)}). Click Retry Confirmation without paying again.`,
    );
  }

  async function retryPendingPayment(pendingRec) {
    if (state.checkoutInFlight || !pendingRec) return;
    const myEpoch = state.sessionEpoch;
    const myWallet = state.wallet;
    if (!myWallet) return;
    const checkoutOp = beginCheckoutBusy();
    try {
      let txSig = pendingRec.tx_signature;
      if (pendingRec.tx_base64) {
        setPayMsg('Resubmitting signed transaction to Solana Mainnet…', false);
        try {
          const [sst, sdata] = await api('/api/solana/send', {
            method: 'POST',
            body: { tx_base64: pendingRec.tx_base64, intent_id: pendingRec.intent_id },
          });
          if (!isActiveSession(myEpoch, myWallet)) return;
          if (sst === 200 && sdata && sdata.ok && sdata.signature) {
            txSig = sdata.signature;
            savePendingPayment({
              wallet: myWallet,
              tier: pendingRec.tier,
              intent_id: pendingRec.intent_id,
              tx_signature: txSig,
              tx_base64: pendingRec.tx_base64,
              relayed: true,
              label: pendingRec.label,
              saved_at: pendingRec.saved_at || new Date().toISOString(),
            });
            applyRequestedPlan();
          }
        } catch (_) {
          // Relay acknowledgment is separate from settlement: check on-chain confirmation
          // with the original signature (and let server distinguish failed vs unlanded) while
          // preserving tx_base64 until resolved.
          if (!isActiveSession(myEpoch, myWallet)) return;
        }
      }
      await confirmBillingWithRecovery(
        pendingRec.intent_id,
        txSig,
        myEpoch,
        myWallet,
        { rotate: false },
      );
    } catch (err) {
      if (isActiveSession(myEpoch, myWallet)) {
        setPayMsg(err.message || 'Confirmation pending.', true);
      }
    } finally {
      endCheckoutBusy(checkoutOp);
    }
  }

  async function buyWithSolflare(tier) {
    if (state.checkoutInFlight) return;
    const myEpoch = state.sessionEpoch;
    const myWallet = state.wallet;
    if (!myWallet) return;

    const existingPending = readPendingPayment(myWallet);
    if (existingPending) {
      if (tier && existingPending.tier !== tier) {
        const pname = (PLAN_META[existingPending.tier] && PLAN_META[existingPending.tier].name) || existingPending.tier;
        setPayMsg(
          `Pending ${pname} confirmation (${shortAddr(existingPending.tx_signature)}). Retry or clear that confirmation before starting another tier.`,
          true,
        );
        return;
      }
      await retryPendingPayment(existingPending);
      return;
    }

    if (state.unreleasedIntentId) {
      setPayMsg(
        'Reservation release could not be confirmed yet — click Refresh (or wait 3 minutes for auto-recheck) before retrying.',
        true,
      );
      return;
    }

    const provider = getSolflareProvider();
    if (!provider) {
      setPayMsg('Solflare extension not detected in this browser.', true);
      return;
    }
    if (typeof provider.signTransaction !== 'function') {
      setPayMsg(
        'Connected wallet does not support signTransaction required to record a recoverable receipt before broadcast.',
        true,
      );
      return;
    }
    const checkoutOp = beginCheckoutBusy();
    let reservedIntentId = '';
    const capturedToken = state.token;
    let signedOrBroadcast = false;
    let cleanupAttempted = false;
    const opId = (state.pendingCreateOp && state.pendingCreateOp.tier === tier)
      ? state.pendingCreateOp.opId
      : genOpId();
    state.pendingCreateOp = { tier, opId };
    try {
      if (!provider.publicKey || provider.publicKey.toString() !== myWallet) {
        await provider.connect();
      }
      if (!isActiveSession(myEpoch, myWallet)) return;
      if (typeof provider.signTransaction !== 'function') {
        throw new Error('Connected wallet does not support signTransaction required for recoverable checkout.');
      }

      setPayMsg('1/4 Preparing Mainnet USDC order…', false);
      const label = ($('#paid-label').value || '').trim();
      const [ist, intent] = await api('/api/billing/intent', {
        method: 'POST',
        body: { tier, label, client_op_id: opId },
      });
      if ((ist === 201 || ist === 200) && intent && intent.ok && intent.intent_id) {
        reservedIntentId = intent.intent_id;
      }
      if (!isActiveSession(myEpoch, myWallet)) return;
      if (ist >= 400 && ist < 500 && state.pendingCreateOp && state.pendingCreateOp.opId === opId) {
        state.pendingCreateOp = null;
      }
      if (ist === 409 && intent) {
        if (intent.pending_intent) {
          state.serverPending = [intent.pending_intent];
          applyRequestedPlan();
        }
        throw new Error(intent.detail || 'Another tab already holds an active checkout for this wallet.');
      }
      if ((ist !== 201 && ist !== 200) || !intent || !intent.ok) {
        throw new Error((intent && intent.detail) || 'Failed to create billing intent');
      }

      const senderAta = findAssociatedTokenAddress(myWallet, intent.usdc_mint).toBase58();
      const ctx = await loadContext(senderAta, { fresh: true });
      if (!isActiveSession(myEpoch, myWallet)) return;
      if (!ctx || !ctx.blockhash) {
        throw new Error('Could not fetch fresh Solana Mainnet blockhash & balance. Please wait a moment and try again.');
      }
      const ataBal = ctx.usdc_ata_atomic != null ? ctx.usdc_ata_atomic : ctx.usdc_atomic;
      if (ataBal != null && ataBal < intent.amount_atomic) {
        const bal = (ataBal / 1e6).toFixed(2);
        const totalNote = (ctx.usdc_atomic != null && ctx.usdc_atomic > ataBal)
          ? ` Wallet holds ${(ctx.usdc_atomic / 1e6).toFixed(2)} USDC across non-ATA token accounts; transfer USDC to your primary ATA (${shortAddr(senderAta)}) before checkout.`
          : '';
        throw new Error(
          `Insufficient Mainnet USDC balance in checkout ATA (${bal} USDC available, ${intent.price_usdc} USDC required).${totalNote}`,
        );
      }

      setPayMsg(`2/4 Approve ${intent.price_usdc} Mainnet USDC transfer in Solflare…`, false);
      const tx = buildUsdcPaymentTx(intent, ctx.blockhash);

      const signedTx = await provider.signTransaction(tx);
      if (!isActiveSession(myEpoch, myWallet)) return;
      const primarySig = signedTx.signatures && signedTx.signatures[0] && signedTx.signatures[0].signature;
      const preSig = primarySig ? b58encode(primarySig) : '';
      if (!preSig) {
        throw new Error('Wallet signature was not attached to transaction.');
      }
      const rawB64 = bytesToBase64(signedTx.serialize());
      const savedPre = savePendingPayment({
        wallet: myWallet,
        tier,
        intent_id: intent.intent_id,
        tx_signature: preSig,
        tx_base64: rawB64,
        relayed: false,
        label,
        saved_at: new Date().toISOString(),
      });
      if (!savedPre) {
        throw new Error('Browser storage unavailable to record your recovery receipt before broadcast. Enable storage and try again.');
      }
      signedOrBroadcast = true;
      state.pendingCreateOp = null;
      applyRequestedPlan();

      setPayMsg('3/4 Broadcasting transaction to Solana Mainnet…', false);
      const [sst, sdata] = await api('/api/solana/send', {
        method: 'POST',
        body: { tx_base64: rawB64, intent_id: intent.intent_id },
      });
      if (!isActiveSession(myEpoch, myWallet)) return;
      if (sst !== 200 || !sdata || !sdata.ok || !sdata.signature) {
        throw new Error((sdata && sdata.detail) || 'Failed to broadcast transaction');
      }
      const txSig = sdata.signature;
      savePendingPayment({
        wallet: myWallet,
        tier,
        intent_id: intent.intent_id,
        tx_signature: txSig,
        tx_base64: rawB64,
        relayed: true,
        label,
        saved_at: new Date().toISOString(),
      });
      applyRequestedPlan();
      await confirmBillingWithRecovery(intent.intent_id, txSig, myEpoch, myWallet, {
        rotate: false,
      });
    } catch (err) {
      let releaseWarn = '';
      if (reservedIntentId && !signedOrBroadcast && capturedToken) {
        cleanupAttempted = true;
        const cancelRes = await cancelReservationBounded(reservedIntentId, capturedToken);
        if (isActiveSession(myEpoch, myWallet)) {
          if (state.pendingCreateOp && state.pendingCreateOp.opId === opId) {
            state.pendingCreateOp = null;
          }
          if (cancelRes.released) {
            state.unreleasedIntentId = '';
            state.unreleasedAt = 0;
          } else {
            state.unreleasedIntentId = reservedIntentId;
            state.unreleasedAt = Date.now();
            syncCheckoutButtons();
            const holdId = reservedIntentId;
            setTimeout(async () => {
              if (!isActiveSession(myEpoch, myWallet) || state.unreleasedIntentId !== holdId || !state.token) return;
              const recheck = await cancelReservationBounded(holdId, state.token);
              if (!isActiveSession(myEpoch, myWallet) || state.unreleasedIntentId !== holdId) return;
              const expiredAfterWait = recheck.status === 200
                && (Date.now() - state.unreleasedAt) >= 180000
                && !readPendingPayment(myWallet);
              if (recheck.released || expiredAfterWait) {
                state.unreleasedIntentId = '';
                state.unreleasedAt = 0;
                syncCheckoutButtons();
                setPayMsg('Previous checkout reservation expired and released. Click Buy when ready.', false);
              }
            }, 181000);
            releaseWarn = ' (Reservation release could not be confirmed yet — wait 3 minutes for auto-recheck or click Refresh before retrying.)';
          }
        }
      }
      if (isActiveSession(myEpoch, myWallet)) {
        setPayMsg((err.message || 'USDC checkout failed or cancelled.') + releaseWarn, true);
      }
    } finally {
      if (reservedIntentId && !signedOrBroadcast && capturedToken && !cleanupAttempted) {
        const cancelRes = await cancelReservationBounded(reservedIntentId, capturedToken);
        if (isActiveSession(myEpoch, myWallet)) {
          if (state.pendingCreateOp && state.pendingCreateOp.opId === opId) {
            state.pendingCreateOp = null;
          }
          if (cancelRes.released) {
            state.unreleasedIntentId = '';
            state.unreleasedAt = 0;
          } else {
            state.unreleasedIntentId = reservedIntentId;
            state.unreleasedAt = Date.now();
          }
        }
      }
      endCheckoutBusy(checkoutOp);
    }
  }

  // Wiring
  $('#btn-connect-solflare').addEventListener('click', connectAndSignIn);
  $('#hdr-wallet-btn').addEventListener('click', () => {
    if (!state.wallet) connectAndSignIn();
  });

  $('#btn-disconnect').addEventListener('click', async () => {
    const oldToken = state.token;
    state.authOpSeq += 1;
    state.activeAuthOp = 0;
    setAuthBtnsDisabled(false);
    saveSession('', '');
    showAuth();
    if (oldToken) {
      fetch('/api/auth/session', {
        method: 'DELETE',
        keepalive: true,
        headers: {
          Accept: 'application/json',
          'X-Session-Token': oldToken,
        },
      }).catch(() => {});
    }
    const provider = getSolflareProvider();
    try { if (provider && provider.disconnect) await provider.disconnect(); } catch (_) {}
  });

  window.addEventListener('storage', (ev) => {
    if (ev.key !== SESSION_KEY && ev.key !== null) return;
    let parsed = null;
    try { parsed = JSON.parse(ev.newValue || 'null'); } catch (_) {}
    const nextToken = (parsed && parsed.token) || '';
    const nextWallet = (parsed && parsed.wallet) || '';
    if (state.token && (!nextToken || nextToken !== state.token || nextWallet !== state.wallet)) {
      state.authOpSeq += 1;
      state.activeAuthOp = 0;
      setAuthBtnsDisabled(false);
      saveSession('', '', { skipStorage: true });
      showAuth('Signed out in another browser tab.');
    }
  });

  $('#btn-refresh-all').addEventListener('click', async () => {
    const myEpoch = state.sessionEpoch;
    const myWallet = state.wallet;
    const b = $('#btn-refresh-all');
    b.disabled = true;
    try {
      if (state.unreleasedIntentId && state.token) {
        const cancelRes = await cancelReservationBounded(state.unreleasedIntentId, state.token);
        if (!isActiveSession(myEpoch, myWallet)) return;
        const staleExpired = cancelRes.status === 200
          && (Date.now() - state.unreleasedAt) >= 180000
          && !readPendingPayment(myWallet);
        if (cancelRes.released || staleExpired) {
          state.unreleasedIntentId = '';
          state.unreleasedAt = 0;
          syncCheckoutButtons();
          setPayMsg('Previous checkout reservation released.', false);
        }
      }
      await Promise.all([loadContext(), loadKeys()]);
    } catch (_) {
      if (isActiveSession(myEpoch, myWallet)) {
        setMsg('#pay-msg', 'Refresh failed — check connection and try again.', true);
      }
    } finally {
      b.disabled = false;
    }
  });

  $('#free-key-form').addEventListener('submit', async (e) => {
    e.preventDefault();
    const myEpoch = state.sessionEpoch;
    const myWallet = state.wallet;
    if (!myWallet) return;
    const btn = $('#btn-create-free');
    const label = ($('#free-label').value || '').trim() || 'Free Sandbox Key';
    btn.disabled = true;
    setMsg('#free-msg', '');
    let refreshFreeKeys = false;
    try {
      const [st, data] = await api('/api/keys', { method: 'POST', body: { label } });
      if (!isActiveSession(myEpoch, myWallet)) return;
      if ((st === 201 || st === 200) && data && data.ok && data.api_key) {
        state.rawKeys[data.record.id] = data.api_key;
        showSecretBanner(data.api_key);
        $('#free-label').value = '';
        setMsg('#free-msg', 'Free Sandbox key issued.', false);
        invalidateKeysReads();
        refreshFreeKeys = true;
      } else {
        setMsg('#free-msg', (data && data.detail) || 'Could not issue key.', true);
      }
    } catch (_) {
      if (!isActiveSession(myEpoch, myWallet)) return;
      setMsg(
        '#free-msg',
        'Request failed before receiving a response — refreshing your keys list before retrying.',
        true,
      );
      await loadKeys().catch(() => {});
    } finally {
      btn.disabled = false;
    }
    if (refreshFreeKeys) {
      await loadKeys().catch(() => {});
    }
  });

  document.querySelectorAll('.btn-buy-usdc').forEach((btn) => {
    btn.addEventListener('click', () => {
      setPayMsgTarget('#pay-msg');
      const pending = readPendingPayment(state.wallet);
      if (pending && pending.tier === btn.dataset.tier) {
        retryPendingPayment(pending);
        return;
      }
      buyWithSolflare(btn.dataset.tier);
    });
  });

  const proTrialBtn = $('#btn-pro-trial');
  if (proTrialBtn) {
    proTrialBtn.addEventListener('click', () => {
      setPayMsgTarget('#pay-msg');
      claimProTrial();
    });
  }

  const checkoutNowBtn = $('#btn-checkout-now');
  if (checkoutNowBtn) {
    checkoutNowBtn.addEventListener('click', async () => {
      setPayMsgTarget('#checkout-msg');
      const mode = checkoutNowBtn.dataset.mode || '';
      if (mode === 'retry') {
        const intentId = checkoutNowBtn.dataset.pendingIntent || '';
        const pending = readPendingPayment(state.wallet, intentId);
        if (!pending) {
          try {
            await Promise.all([loadContext(), loadKeys()]);
            applyRequestedPlan();
            setPayMsg('Payment already settled or cleared in another tab — refreshed keys.', false);
          } catch (_) {
            setPayMsg('Refresh failed — check connection and try again.', true);
          }
          return;
        }
        await retryPendingPayment(pending);
        return;
      }
      const pending = readPendingPayment(state.wallet);
      if (pending) {
        await retryPendingPayment(pending);
      } else if (requestedTrial) {
        await claimProTrial();
      } else if (requestedTier === 'pro' || requestedTier === 'enterprise') {
        await buyWithSolflare(requestedTier);
      }
    });
  }

  const releasePrunedBtn = $('#btn-release-pruned');
  if (releasePrunedBtn) {
    releasePrunedBtn.addEventListener('click', async () => {
      const pp = state.prunedPending;
      if (!pp || state.checkoutInFlight || !state.token) return;
      if (
        typeof window.confirm === 'function'
        && !window.confirm(
          `Confirm that you checked Solscan/Solflare for tx ${pp.tx_signature} and verified no USDC left your wallet? ` +
          'This releases your blocked checkout reservation without sending another transfer.',
        )
      ) {
        return;
      }
      const myEpoch = state.sessionEpoch;
      const myWallet = state.wallet;
      const op = beginCheckoutBusy();
      setPayMsgTarget('#checkout-msg');
      try {
        setPayMsg('Verifying RPC history pruning before releasing order…', false);
        const res = await cancelReservationBounded(
          pp.intent_id,
          state.token,
          { abandon_pruned: true, tx_signature: pp.tx_signature },
          25000,
        );
        if (!isActiveSession(myEpoch, myWallet)) return;
        if (res.released) {
          state.confirmEpoch += 1;
          state.prunedPending = null;
          clearPendingPayment(myWallet, pp.intent_id);
          applyRequestedPlan();
          setPayMsg('Unverified order released cleanly. Click Pay/Buy when ready to start a fresh checkout.', false);
          invalidateKeysReads();
          await Promise.all([loadContext(), loadKeys()]).catch(() => {});
        } else if (res.status === 0 || res.status === 503 || res.status === 504) {
          setPayMsg(
            'Release verification timed out or connection dropped — click Release Unverified Order again to finish checking safely without paying again.',
            true,
          );
        } else {
          const msg = (res.data && (res.data.detail || res.data.error)) || 'Could not release order yet.';
          setPayMsg(`Could not release order: ${msg}`, true);
        }
      } finally {
        endCheckoutBusy(op);
      }
    });
  }

  function selectElementText(el) {
    if (!el || !window.getSelection || !document.createRange) return;
    try {
      const range = document.createRange();
      range.selectNodeContents(el);
      const sel = window.getSelection();
      if (sel) {
        sel.removeAllRanges();
        sel.addRange(range);
      }
    } catch (_) {}
  }

  $('#btn-copy-secret').addEventListener('click', () => {
    if (!state.latestSecret) return;
    const onFail = () => {
      selectElementText($('#secret-val'));
      flashBtn($('#btn-copy-secret'), 'Select & Copy');
      setMsg('#pay-msg', 'Browser blocked clipboard copy — the key has been selected above to copy manually.', true);
    };
    if (!navigator.clipboard || !navigator.clipboard.writeText) {
      onFail();
      return;
    }
    navigator.clipboard.writeText(state.latestSecret).then(
      () => flashBtn($('#btn-copy-secret'), 'Copied!'),
      onFail,
    );
  });

  $('#btn-copy-curl').addEventListener('click', () => {
    if (!state.latestSecret) return;
    const myEpoch = state.sessionEpoch;
    const myWallet = state.wallet;
    const cmd = `curl -H "X-API-Key: ${state.latestSecret}" "${location.origin}/api/featured"`;
    const onFail = () => {
      if (!isActiveSession(myEpoch, myWallet)) return;
      selectElementText($('#secret-val'));
      flashBtn($('#btn-copy-curl'), 'Copy Blocked');
      setMsg('#pay-msg', 'Clipboard blocked — the latest API key has been selected above to copy manually into curl.', true);
    };
    if (!navigator.clipboard || !navigator.clipboard.writeText) {
      onFail();
      return;
    }
    navigator.clipboard.writeText(cmd).then(
      () => { if (isActiveSession(myEpoch, myWallet)) flashBtn($('#btn-copy-curl'), 'Copied curl!'); },
      onFail,
    );
  });

  $('#keys-list').addEventListener('click', async (e) => {
    const myEpoch = state.sessionEpoch;
    const myWallet = state.wallet;
    const rotBtn = e.target.closest('.btn-rotate-key');
    if (rotBtn) {
      const id = rotBtn.dataset.id;
      if (state.rotatingKeys[id]) return;
      state.rotatingKeys[id] = true;
      rotBtn.disabled = true;
      rotBtn.textContent = 'Rotating…';
      let rotated = false;
      try {
        const [st, data] = await api('/api/keys/rotate', {
          method: 'POST',
          body: { id },
        });
        if (!isActiveSession(myEpoch, myWallet)) return;
        delete state.rotatingKeys[id];
        if (st === 200 && data && data.ok && data.api_key) {
          rotated = true;
          state.rawKeys[id] = data.api_key;
          showSecretBanner(data.api_key);
          renderKeys();
          invalidateKeysReads();
          try {
            await loadKeys();
          } catch (_) {
            if (isActiveSession(myEpoch, myWallet)) {
              setMsg('#pay-msg', 'API key rotated and shown above, but telemetry refresh failed — click Refresh shortly.', true);
            }
          }
        } else {
          setMsg('#pay-msg', (data && data.detail) || 'Could not rotate API key secret.', true);
          renderKeys();
        }
      } catch (_) {
        delete state.rotatingKeys[id];
        if (!rotated && isActiveSession(myEpoch, myWallet)) {
          setMsg('#pay-msg', 'Rotate request failed — check your connection and try again.', true);
          renderKeys();
        }
      }
      return;
    }

    const revBtn = e.target.closest('.btn-revoke-key');
    if (revBtn) {
      const id = revBtn.dataset.id;
      revBtn.disabled = true;
      try {
        const [st, data] = await api(`/api/keys?id=${encodeURIComponent(id)}`, { method: 'DELETE' });
        if (!isActiveSession(myEpoch, myWallet)) return;
        if (st === 200) {
          invalidateKeysReads();
          await loadKeys();
        } else {
          setMsg('#pay-msg', (data && data.detail) || 'Could not revoke API key.', true);
          revBtn.disabled = false;
        }
      } catch (_) {
        if (!isActiveSession(myEpoch, myWallet)) return;
        setMsg('#pay-msg', 'Revoke request failed — refreshing key status…', true);
        revBtn.disabled = false;
        await loadKeys().catch(() => {});
      }
      return;
    }

    const testBtn = e.target.closest('.btn-test-key');
    if (testBtn) {
      const id = testBtn.dataset.id;
      const raw = state.rawKeys[id];
      const row = testBtn.closest('.key-row');
      const out = row && row.querySelector('.kr-test-out');
      if (!raw || !out) return;
      testBtn.disabled = true;
      out.hidden = false;
      out.classList.remove('is-error');
      out.textContent = 'Testing live API call…';
      const t0 = performance.now();
      try {
        const r = await fetch('/api/ask?q=' + encodeURIComponent('compare launchpads by worst dead@7d'), {
          headers: { Accept: 'application/json', 'X-API-Key': raw },
        });
        const ms = Math.round(performance.now() - t0);
        const rem = r.headers.get('X-RateLimit-Remaining');
        const body = await r.json().catch(() => null);
        try {
          await loadKeys();
        } catch (_) {}
        if (!isActiveSession(myEpoch, myWallet) || state.rawKeys[id] !== raw) return;
        const refreshedOut = document.querySelector(`[data-key-id="${CSS.escape(id)}"] .kr-test-out`) || out;
        const refreshedBtn = document.querySelector(`.btn-test-key[data-id="${CSS.escape(id)}"]`) || testBtn;
        if (refreshedBtn) refreshedBtn.disabled = false;
        if (refreshedOut) {
          refreshedOut.hidden = false;
          if (r.ok) {
            refreshedOut.classList.remove('is-error');
            refreshedOut.textContent = `${r.status} OK · ${ms}ms` + (rem != null ? ` · ${rem} remaining` : '');
          } else {
            refreshedOut.classList.add('is-error');
            const detail = (body && (body.detail || body.error)) || r.statusText || 'Failed';
            refreshedOut.textContent = `${r.status} Error · ${detail} · ${ms}ms`;
          }
        }
      } catch (_) {
        if (!isActiveSession(myEpoch, myWallet) || state.rawKeys[id] !== raw) return;
        const curOut = document.querySelector(`[data-key-id="${CSS.escape(id)}"] .kr-test-out`) || out;
        const curBtn = document.querySelector(`.btn-test-key[data-id="${CSS.escape(id)}"]`) || testBtn;
        curOut.hidden = false;
        curOut.classList.add('is-error');
        curOut.textContent = 'Request failed';
        curBtn.disabled = false;
      }
    }
  });

  async function boot() {
    const bootOp = state.authOpSeq;
    try {
      await loadContext();
    } catch (_) {}
    if (bootOp !== state.authOpSeq) return;
    let saved = null;
    try { saved = JSON.parse(localStorage.getItem(SESSION_KEY) || 'null'); } catch (_) {}
    if (saved && saved.token && saved.wallet) {
      try {
        const r = await fetch('/api/auth/session', {
          headers: {
            Accept: 'application/json',
            Authorization: `Bearer ${saved.token}`,
          },
        });
        const data = await r.json().catch(() => null);
        if (bootOp !== state.authOpSeq) return;
        if (r.status === 200 && data && data.ok && data.wallet) {
          let latest = null;
          try { latest = JSON.parse(localStorage.getItem(SESSION_KEY) || 'null'); } catch (_) {}
          if (!latest || latest.token !== saved.token || latest.wallet !== data.wallet) {
            showAuth('Signed out in another browser tab.');
            return;
          }
          saveSession(saved.token, data.wallet);
          const bootSessionEpoch = state.sessionEpoch;
          const bootWallet = data.wallet;
          showConsole();
          Promise.all([loadContext(), loadKeys()]).catch(() => {
            if (isActiveSession(bootSessionEpoch, bootWallet)) {
              setMsg('#pay-msg', 'Session restored, but telemetry refresh failed — click Refresh shortly.', true);
            }
          });
          return;
        }
        if (r.status === 401 || r.status === 403) {
          let latest = null;
          try { latest = JSON.parse(localStorage.getItem(SESSION_KEY) || 'null'); } catch (_) {}
          if (latest && latest.token === saved.token && latest.wallet === saved.wallet) {
            saveSession('', '');
          } else {
            showAuth('Saved session changed in another browser tab. Connect Solflare to sign in here.');
            return;
          }
        } else {
          showAuth(`Session validation temporarily unavailable (HTTP ${r.status}). Reload to retry or reconnect.`);
          return;
        }
      } catch (_) {
        if (bootOp !== state.authOpSeq) return;
        showAuth('Could not reach session server — reload to retry your saved session or reconnect.');
        return;
      }
    }
    if (bootOp !== state.authOpSeq) return;
    showAuth();
  }

  boot();
})();

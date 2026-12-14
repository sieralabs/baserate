#!/usr/bin/env python3
"""Base Rate web: the product card and its JSON API.

    python3 web/server.py --port 3000

Routes
    GET /                     the card (static/index.html)
    GET /fonts/*, /app.*      static assets
    GET /api/score?address=<pool>[&age=6.5][&fresh=1]
                              one pool's card payload (the product)
    GET /api/ask?q=<question> deterministic cohort answer, with the SQL run
    GET /api/featured         six live pools the card can open with
    GET /api/health           liveness + dataset counts
    GET /actions.json         Solana Actions mapping rules
    GET/POST /api/blink       Solana Action metadata and odds action

Stdlib only. No framework: one file of glue around web/service.py.
See docs/web.md for the payload and the caching rules.
"""

import argparse
from datetime import datetime, timedelta, timezone
import gzip
import io
import ipaddress
import json
import math
import mimetypes
import os
import re
import sqlite3
import ssl
import sys
import tempfile
import threading
import time
import traceback
import urllib.error
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, unquote, urlparse

HERE = os.path.dirname(os.path.abspath(__file__))
STATIC = os.path.join(HERE, "static")
sys.path.insert(0, HERE)


def _load_dotenv(path):
    """Load simple KEY=VALUE lines from `.env` without overriding explicit env vars."""
    if not os.path.isfile(path):
        return
    try:
        with open(path, "r", encoding="utf-8") as f:
            for raw in f:
                line = raw.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                k = k.strip()
                if k.startswith("export "):
                    k = k[7:].strip()
                v = v.strip().strip('"').strip("'")
                if k and k not in os.environ:
                    os.environ[k] = v
    except OSError:
        pass


_load_dotenv(os.path.join(os.path.dirname(HERE), ".env"))


def default_state_dir():
    """Persistent operator-owned state directory (never the cache directory)."""
    configured = (os.environ.get("BASERATE_STATE_DIR") or "").strip()
    if configured:
        return configured
    xdg_state = (os.environ.get("XDG_STATE_HOME") or "").strip() or os.path.join(
        os.path.expanduser("~"), ".local", "state")
    return os.path.join(xdg_state, "baserate")


def _copy_sqlite_db(src, dst):
    """Copy a possibly-WAL SQLite database through SQLite's consistent backup API."""
    fd, tmp = tempfile.mkstemp(prefix=".api_keys-migrate-", suffix=".db",
                               dir=os.path.dirname(os.path.abspath(dst)))
    os.close(fd)
    src_conn = None
    dst_conn = None
    try:
        src_uri = "file:" + urllib.parse.quote(os.path.abspath(src), safe="/") + "?mode=ro"
        src_conn = sqlite3.connect(src_uri, timeout=10, uri=True)
        dst_conn = sqlite3.connect(tmp, timeout=10)
        src_conn.backup(dst_conn)
        dst_conn.close()
        dst_conn = None
        src_conn.close()
        src_conn = None
        try:
            # Hard-link publication is atomic and fails instead of replacing a
            # database concurrently created by another first-starting process.
            os.link(tmp, dst)
            published = True
        except FileExistsError:
            published = False
        try:
            os.remove(tmp)
        except OSError:
            pass
        return published
    except Exception:
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise
    finally:
        if dst_conn is not None:
            dst_conn.close()
        if src_conn is not None:
            src_conn.close()


def keystore_db_path(cache_dir=None, state_dir=None):
    """Return the persistent key-store path, preserving a legacy cache-dir database.

    Early PR builds placed `api_keys.db` in the CoinGecko cache. Copy that
    legacy database with SQLite backup semantics before opening the new path;
    the copy is crash-safe and includes committed WAL contents. The legacy
    file is left in place as a backup, while all new reads and writes use the
    persistent state path.
    """
    state = os.path.realpath(os.path.abspath(state_dir or default_state_dir()))
    if cache_dir:
        cache_real = os.path.realpath(os.path.abspath(cache_dir))
        try:
            inside_cache = os.path.commonpath((cache_real, state)) == cache_real
        except ValueError:
            inside_cache = False
        if inside_cache:
            raise ValueError("key state directory must not be inside the cache directory")
    os.makedirs(state, exist_ok=True)
    dst = os.path.join(state, "api_keys.db")
    if cache_dir:
        src = os.path.abspath(os.path.join(cache_dir, "api_keys.db"))
        if src != os.path.abspath(dst) and os.path.isfile(src) and not os.path.exists(dst):
            _copy_sqlite_db(src, dst)
    return dst


import blink                                       # noqa: E402
import keys                                        # noqa: E402
import openapi                                     # noqa: E402
from service import FEATURED_REFRESH_S, CardService   # noqa: E402

REFRESH_S = FEATURED_REFRESH_S
BUCKET_PER_MIN = 60
KEY_BUCKET_PER_MIN = 120
KEY_BODY_LIMIT = 4096
KEY_CORS = [
    ("Access-Control-Allow-Origin", "*"),
    ("Access-Control-Allow-Methods", "GET, HEAD, POST, DELETE, OPTIONS"),
    ("Access-Control-Allow-Headers",
     "Content-Type, X-API-Key, X-Session-Token, Authorization"),
]
KEY_ROUTE_METHODS = {
    "/api/keys": "GET, HEAD, POST, DELETE, OPTIONS",
    "/api/keys/rotate": "POST, OPTIONS",
    "/api/auth/challenge": "POST, OPTIONS",
    "/api/auth/verify": "POST, OPTIONS",
    "/api/auth/session": "GET, HEAD, DELETE, OPTIONS",
    "/api/billing/intent": "POST, OPTIONS",
    "/api/billing/cancel": "POST, OPTIONS",
    "/api/billing/confirm": "POST, OPTIONS",
    "/api/solana/context": "GET, HEAD, OPTIONS",
    "/api/solana/send": "POST, OPTIONS",
}
DATA_KEY_CORS = [
    ("Access-Control-Allow-Origin", "*"),
    ("Access-Control-Allow-Methods", "GET, HEAD, OPTIONS"),
    ("Access-Control-Allow-Headers",
     "Content-Type, X-API-Key, Authorization"),
]
RETRY_AFTER = {429: "60", 503: "60"}
BLINK_BODY_LIMIT = 16384
HOST_RE = re.compile(r"^[A-Za-z0-9.:\[\]-]+$")

# Cloudflare's published ranges (https://www.cloudflare.com/ips/). When the
# hop the proxy appended is one of these, the request came through
# Cloudflare and CF-Connecting-IP names the visitor the edge saw.
CLOUDFLARE_NETS = tuple(ipaddress.ip_network(n) for n in (
    "173.245.48.0/20", "103.21.244.0/22", "103.22.200.0/22",
    "103.31.4.0/22", "141.101.64.0/18", "108.162.192.0/18",
    "190.93.240.0/20", "188.114.96.0/20", "197.234.240.0/22",
    "198.41.128.0/17", "162.158.0.0/15", "104.16.0.0/13",
    "104.24.0.0/14", "172.64.0.0/13", "131.0.72.0/22",
    "2400:cb00::/32", "2606:4700::/32", "2803:f800::/32",
    "2c0f:f248::/32", "2a06:98c0::/29",
    "2405:b500::/32", "2405:8100::/32",
))


def _cloudflare_hop(addr):
    """True when addr is one of Cloudflare's published addresses."""
    try:
        ip = ipaddress.ip_address(addr)
    except ValueError:
        return False
    return any(ip in net for net in CLOUDFLARE_NETS)


class RateBook:
    """Token bucket per client address."""

    MAX_KEYS = 10000

    def __init__(self, per_min):
        self.rate = per_min / 60.0
        self.cap = float(per_min)
        self._lock = threading.Lock()
        self._state = {}

    def allow(self, key, per_min=None):
        now = time.monotonic()
        cap = float(per_min if per_min is not None and per_min > 0 else self.cap)
        rate = cap / 60.0
        with self._lock:
            if len(self._state) > self.MAX_KEYS:
                # a bucket idle for a full refill period is full again:
                # forgetting it changes nothing; if every bucket is busy,
                # start over rather than rebuild on every request
                self._state = {k: v for k, v in self._state.items()
                               if now - v[1] < 60.0}
                if len(self._state) > self.MAX_KEYS // 2:
                    self._state = {}
            tokens, last = self._state.get(key, (cap, now))
            tokens = min(cap, tokens + (now - last) * rate)
            if tokens < 1.0:
                self._state[key] = (tokens, now)
                return False
            self._state[key] = (tokens - 1.0, now)
            return True


class Handler(BaseHTTPRequestHandler):
    server_version = "baserate/1.0"
    service = None
    book = None
    keys = None
    key_book = None
    keys_state_dir = None
    keys_db_path = None
    _keys_lock = threading.Lock()
    _rpc_ctx_sem = threading.BoundedSemaphore(4)
    _rpc_send_sem = threading.BoundedSemaphore(4)
    _send_tx_lock = threading.Lock()
    _send_tx_entries = {}
    _billing_confirm_sem = threading.BoundedSemaphore(4)
    _abandon_probe_sem = threading.BoundedSemaphore(2)
    _rpc_ctx_lock = threading.Lock()
    _confirm_inflight_lock = threading.Lock()
    _abandon_inflight_lock = threading.Lock()
    _abandon_inflight = {}
    _reconciled_keys = {}
    _confirm_inflight = {}
    BILLING_CONFIRM_MAX_WORKERS = 16
    _confirm_worker_sem = threading.BoundedSemaphore(BILLING_CONFIRM_MAX_WORKERS)
    BILLING_CONFIRM_BUDGET_S = 25.0
    BILLING_RECONCILE_BUDGET_S = 90.0
    _rpc_ctx_cache = {}
    _treasury_ata_cache = {}
    CTX_CACHE_TTL_S = 3.0
    listen_scheme = "http"
    trust_proxy = False
    status = None
    timeout = 10            # per read: idle sockets are dropped (front a
                            # public deployment with a buffering proxy)

    def log_request(self, code="-", size="-"):
        """One access line per request comes from log_request_line."""

    # -- helpers ---------------------------------------------------------
    def _send(self, status, body, ctype, cache="no-store", extra=None):
        if isinstance(body, str):
            body = body.encode()
        enc = self.headers.get("Accept-Encoding", "")
        headers = [("Content-Type", ctype),
                   ("Cache-Control", cache),
                   ("X-Content-Type-Options", "nosniff"),
                   ("Referrer-Policy", "strict-origin-when-cross-origin")]
        if len(body) > 512 and not ctype.startswith(("font/", "image/png")):
            headers.append(("Vary", "Accept-Encoding"))
            if "gzip" in enc:
                buf = io.BytesIO()
                with gzip.GzipFile(fileobj=buf, mode="wb",
                                   compresslevel=6) as g:
                    g.write(body)
                body = buf.getvalue()
                headers.append(("Content-Encoding", "gzip"))
        headers.append(("Content-Length", str(len(body))))
        extra = list(extra or [])
        if status in RETRY_AFTER and not any(k == "Retry-After"
                                             for k, _ in extra):
            headers.append(("Retry-After", RETRY_AFTER[status]))
        headers.extend(extra)
        self.status = status
        self.send_response(status)
        for k, v in headers:
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def client(self):
        """The caller's address: the socket peer, or with --trust-proxy
        the address the proxy appended to X-Forwarded-For. Behind
        Cloudflare that appended hop is the shared edge address, not the
        visitor; then CF-Connecting-IP (set by the edge the visitor hit,
        and only honored when that edge is the appended hop) names it."""
        if self.trust_proxy:
            # every header line, in order: a proxy may add its own line
            # after the one the client sent, and only its hop is trusted
            lines = self.headers.get_all("X-Forwarded-For") or []
            last = lines[-1].rsplit(",", 1)[-1].strip() if lines else ""
            if last:
                if _cloudflare_hop(last):
                    cf = (self.headers.get("CF-Connecting-IP") or "").strip()
                    if cf:
                        return cf
                return last
        return self.client_address[0]

    def _json(self, status, obj, extra=None):
        self._send(status, json.dumps(obj, separators=(",", ":"),
                                      default=str),
                   "application/json; charset=utf-8", extra=extra)

    def _error(self, status, code, detail, extra=None):
        headers = list(extra or [])
        if not any(k.lower() == "access-control-allow-origin" for k, _ in headers):
            headers.insert(0, ("Access-Control-Allow-Origin", "*"))
        self._json(status, {"ok": False, "error": code, "detail": detail},
                   extra=headers)

    # -- Solana Actions (blinks) -------------------------------------------
    def _blink_error(self, status, message, retry_after=None, allow=None):
        extra = blink.ACTION_HEADERS
        if retry_after is not None:
            extra = extra + [("Retry-After", str(retry_after))]
        if allow is not None:
            extra = extra + [("Allow", allow)]
        self._json(status, blink.error_body(message), extra=extra)

    def _forwarded_proto(self):
        """Scheme added by the trusted proxy, preferring explicit headers."""
        proto_lines = self.headers.get_all("X-Forwarded-Proto") or []
        proto = proto_lines[-1] if proto_lines else ""
        proto = proto.rsplit(",", 1)[-1].strip().lower()
        if proto in ("http", "https"):
            return proto
        forwarded_lines = self.headers.get_all("Forwarded") or []
        forwarded = (forwarded_lines[-1].rsplit(",", 1)[-1]
                     if forwarded_lines else "")
        for part in forwarded.split(";"):
            key, _, value = part.strip().partition("=")
            if key.lower() == "proto":
                proto = value.strip('"').lower()
                if proto in ("http", "https"):
                    return proto
        if (self.headers.get("X-Forwarded-Ssl") or "").strip().lower() == "on":
            return "https"
        return "https"

    def _action_base(self):
        """External origin for absolute icon and action URLs."""
        host = (self.headers.get("Host") or "").strip()
        if not HOST_RE.match(host):
            host = f"{self.server.server_address[0]}:{self.server.server_address[1]}"
        base_scheme = getattr(self.server, "listen_scheme", self.listen_scheme)
        proto = self._forwarded_proto() if self.trust_proxy else base_scheme
        return f"{proto}://{host}"

    @staticmethod
    def _is_blink_path(path):
        return path == "/api/blink" or path.startswith("/api/blink/")

    def _blink_mint(self, path, q):
        mint = (q.get("mint") or [""])[0].strip()
        if path.startswith("/api/blink/"):
            tail = unquote(path[len("/api/blink/"):]).strip().strip("/")
            if tail:
                mint = tail
        return mint

    def _blink_card(self, mint):
        """Resolve a mint and build the existing card, or return an error."""
        if not blink.valid_address(mint):
            return None, 400, "mint is a 32-44 character base58 Solana address", None
        pool, _count = blink.resolve_mint(self.service.registry, mint)
        if pool is None:
            return None, 404, "this mint is not in the Base Rate registry", None
        payload, status = self.service.card(pool["address"],
                                            client=self.client())
        if status != 200 or not payload.get("ok"):
            detail = payload.get("detail") or "the odds card is unavailable"
            return None, status, detail, payload.get("retry_after_s")
        if "reason" in payload.get("score", {}):
            reason = payload["score"]["reason"].replace("_", " ")
            return (None, 409,
                    f"the cohort cannot score this pool yet: {reason}", None)
        return payload, 200, None, None

    def _blink_get(self, path, q):
        mint = self._blink_mint(path, q)
        base = self._action_base()
        if not mint:
            return self._json(200, blink.metadata(base),
                              extra=blink.ACTION_HEADERS)
        payload, status, error, retry_after = self._blink_card(mint)
        if error:
            return self._blink_error(status, error, retry_after)
        return self._json(
            200, blink.metadata(base, mint=mint,
                                summary=blink.card_summary(payload)),
            extra=blink.ACTION_HEADERS)

    def _blink_post(self, path, q):
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        if length < 0 or length > BLINK_BODY_LIMIT:
            return self._blink_error(413, "the action request body is too large")
        raw = self.rfile.read(length) if length else b"{}"
        try:
            request = json.loads(raw)
        except (UnicodeDecodeError, json.JSONDecodeError):
            return self._blink_error(400, "the action request body must be JSON")
        if not isinstance(request, dict):
            return self._blink_error(400, "the action request body must be an object")
        account = request.get("account")
        if not blink.valid_address(account):
            return self._blink_error(
                400, "account is required and must be a base58 Solana address")
        data = request.get("data") if isinstance(request.get("data"), dict) else {}
        mint = self._blink_mint(path, q) or str(data.get("mint") or "").strip()
        payload, status, error, retry_after = self._blink_card(mint)
        if error:
            return self._blink_error(status, error, retry_after)
        return self._json(200, blink.post_response(self._action_base(), payload),
                          extra=blink.ACTION_HEADERS)

    # -- static files ------------------------------------------------------
    def _redirect(self, location):
        self._send(302, b"", "text/plain; charset=utf-8",
                   extra=[("Location", location)])

    def _blink_share(self, path, q):
        """Browser fallback for share URLs; blink clients use /api/blink."""
        mint = (q.get("mint") or [""])[0].strip()
        if path.startswith("/blink/"):
            tail = unquote(path[len("/blink/"):]).strip().strip("/")
            if tail:
                mint = tail
        if not mint:
            return self._redirect("/")
        if not blink.valid_address(mint):
            return self._error(400, "bad_mint",
                               "mint is a base58 Solana address")
        pool, _count = blink.resolve_mint(self.service.registry, mint)
        if pool is None:
            return self._error(404, "unknown_mint",
                               "this mint is not in the Base Rate registry")
        return self._redirect(f"/?pool={pool['address']}")

    def _keystore(self):
        if Handler.keys is None:
            with Handler._keys_lock:
                if Handler.keys is None:
                    cdir = (getattr(self.service, "cache_dir", None)
                            or os.path.join(HERE, "cache"))
                    Handler.keys_db_path = keystore_db_path(
                        cdir, Handler.keys_state_dir)
                    Handler.keys = keys.KeyStore(Handler.keys_db_path)
        if Handler.key_book is None:
            with Handler._keys_lock:
                if Handler.key_book is None:
                    Handler.key_book = RateBook(KEY_BUCKET_PER_MIN)
        return Handler.keys, Handler.key_book

    def _raw_api_key(self):
        hdr = (self.headers.get("X-API-Key") or "").strip()
        if hdr:
            return hdr
        auth = (self.headers.get("Authorization") or "").strip()
        if auth.lower().startswith("bearer "):
            tok = auth[7:].strip()
            if tok.startswith("br_live_"):
                return tok
        return None

    def _session_token(self):
        tok = (self.headers.get("X-Session-Token") or "").strip()
        if not tok:
            auth = (self.headers.get("Authorization") or "").strip()
            if auth.lower().startswith("bearer "):
                cand = auth[7:].strip()
                if cand.startswith("br_sess_"):
                    tok = cand
        return tok or None

    def _session_wallet(self):
        tok = self._session_token()
        if not tok:
            return None
        ks, _ = self._keystore()
        return ks.authenticate_session(tok)

    def _read_json_body(self, limit):
        if (self.headers.get("Transfer-Encoding") or "").strip():
            return None, "unsupported_transfer_encoding"
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            return None, "bad_content_length"
        if length < 0 or length > limit:
            return None, "payload_too_large"
        raw = self.rfile.read(length) if length else b"{}"
        try:
            data = json.loads(raw)
        except (UnicodeDecodeError, json.JSONDecodeError):
            return None, "bad_json"
        if not isinstance(data, dict):
            return None, "bad_json"
        return data, None

    # -- Wallet SIWS Auth --------------------------------------------------
    def _auth_challenge(self):
        data, err = self._read_json_body(KEY_BODY_LIMIT)
        if err:
            return self._error(400, err, "JSON object expected")
        wallet = str(data.get("wallet") or "").strip()
        ks, _ = self._keystore()
        out, cerr = ks.create_challenge(wallet)
        if cerr:
            return self._error(400, cerr, "valid Solana wallet address required")
        return self._json(200, {"ok": True, **out}, extra=KEY_CORS)

    def _auth_verify(self):
        data, err = self._read_json_body(KEY_BODY_LIMIT)
        if err:
            return self._error(400, err, "JSON object expected")
        wallet = str(data.get("wallet") or "").strip()
        nonce = str(data.get("nonce") or "").strip()
        sig = str(data.get("signature") or "").strip()
        ks, _ = self._keystore()
        out, verr = ks.verify_challenge(wallet, nonce, sig)
        if verr:
            return self._error(401, verr, "wallet signature verification failed")
        return self._json(200, {"ok": True, **out}, extra=KEY_CORS)

    def _auth_session(self):
        wallet = self._session_wallet()
        if not wallet:
            return self._error(401, "unauthorized", "connect Solflare and sign in")
        return self._json(200, {"ok": True, "wallet": wallet}, extra=KEY_CORS)

    def _auth_session_delete(self):
        tok = self._session_token()
        if not tok:
            return self._error(401, "unauthorized", "session token required", extra=KEY_CORS)
        ks, _ = self._keystore()
        revoked = ks.revoke_session(tok)
        return self._json(200, {"ok": True, "revoked": bool(revoked)}, extra=KEY_CORS)

    # -- Keys & Usage ------------------------------------------------------
    def _keys_get(self, q):
        del q
        wallet = self._session_wallet()
        ks, _ = self._keystore()
        if wallet:
            return self._json(200, {"ok": True, "wallet": wallet,
                                    "keys": ks.list_for_wallet(wallet),
                                    "pending_intents": ks.list_pending_intents(wallet)},
                              extra=KEY_CORS)
        raw_key = self._raw_api_key()
        if not raw_key:
            return self._error(401, "unauthorized",
                               "sign in with Solflare or provide X-API-Key")
        rec = ks.lookup(raw_key)
        if rec is None:
            return self._error(401, "invalid_api_key", "API key was not found")
        return self._json(200, {"ok": True, "record": rec}, extra=KEY_CORS)

    def _keys_post(self):
        wallet = self._session_wallet()
        if not wallet:
            return self._error(401, "unauthorized",
                               "sign in with Solflare to create an API key")
        data, err = self._read_json_body(KEY_BODY_LIMIT)
        if err:
            code = 413 if err == "payload_too_large" else 400
            return self._error(code, err, "JSON object expected")
        ks, _ = self._keystore()
        req_tier = str(data.get("tier") or "free").strip().lower()
        tier = "pro_trial" if req_tier == "pro_trial" else "free"
        recover_value = data.get("recover", False)
        if not isinstance(recover_value, bool):
            return self._error(400, "bad_recover", "recover must be a JSON boolean")
        recover = recover_value
        default_label = "Pro 14-Day Trial" if tier == "pro_trial" else "Free Sandbox Key"
        out, err = ks.create(label=data.get("label") or default_label,
                             client_ip=self.client(),
                             wallet=wallet, tier=tier, recover=recover)
        if err == "max_free_keys":
            return self._error(400, "max_free_keys",
                               "maximum 3 active free keys per wallet")
        if err == "trial_used":
            return self._error(409, "trial_used",
                               "14-day Pro trial already claimed for this wallet; upgrade with 10 USDC")
        if err == "rate_limited":
            return self._error(429, "rate_limited",
                               "too many keys created from this IP")
        code = 200 if out.get("recovered") else 201
        return self._json(code, {"ok": True, **out}, extra=KEY_CORS)

    def _keys_rotate(self):
        wallet = self._session_wallet()
        if not wallet:
            return self._error(401, "unauthorized",
                               "sign in with Solflare to rotate a key")
        data, err = self._read_json_body(KEY_BODY_LIMIT)
        if err:
            code = 413 if err == "payload_too_large" else 400
            return self._error(code, err, "JSON object expected")
        key_id = str(data.get("key_id") or data.get("id") or "").strip()
        ks, _ = self._keystore()
        out, rerr = ks.rotate_key(wallet, key_id)
        if rerr == "not_found":
            return self._error(404, "not_found", "key not found for this wallet")
        if rerr in ("key_revoked", "trial_expired", "bad_request"):
            return self._error(400, rerr, "cannot rotate inactive or expired key")
        return self._json(200, {"ok": True, **out}, extra=KEY_CORS)

    def _keys_delete(self, q):
        wallet = self._session_wallet()
        ks, _ = self._keystore()
        key_id = (q.get("id") or [""])[0].strip()
        if wallet and key_id:
            rec = ks.revoke_by_id(wallet, key_id)
            if rec is None:
                return self._error(404, "not_found", "key not found for this wallet")
            return self._json(200, {"ok": True, "record": rec}, extra=KEY_CORS)
        raw_key = self._raw_api_key()
        if not raw_key:
            return self._error(401, "unauthorized",
                               "provide X-Session-Token + id or X-API-Key")
        rec = ks.revoke(raw_key)
        if rec is None:
            return self._error(401, "invalid_api_key", "API key was not found")
        return self._json(200, {"ok": True, "record": rec}, extra=KEY_CORS)

    # -- Solana Mainnet USDC Billing & RPC Relay ---------------------------
    def _solana_context(self, q):
        ks, _ = self._keystore()
        out = {
            "ok": True,
            "network": "mainnet-beta",
            "usdc_mint": keys.USDC_MINT_MAINNET,
            "usdc_decimals": keys.USDC_DECIMALS,
            "treasury": ks.treasury,
            "tiers": keys.TIERS,
        }
        wallet = (q.get("wallet") or [""])[0].strip()
        sender_ata = (q.get("ata") or [""])[0].strip()
        if wallet and keys.valid_solana_address(wallet):
            sess_wallet = self._session_wallet()
            if sess_wallet != wallet:
                return self._json(200, out, extra=KEY_CORS)
            fresh = (q.get("fresh") or [""])[0].strip() == "1"
            ckey = (ks.rpc_url, wallet, sender_ata)
            now_mono = time.monotonic()
            ttl = 1.0 if fresh else self.CTX_CACHE_TTL_S
            cached_payload = None
            with Handler._rpc_ctx_lock:
                cached = Handler._rpc_ctx_cache.get(ckey)
                if cached and (now_mono - cached[0]) < ttl:
                    cached_payload = dict(cached[1])
            if cached_payload is not None:
                return self._json(200, cached_payload, extra=KEY_CORS)

            if not Handler._rpc_ctx_sem.acquire(timeout=0.5):
                return self._error(503, "rpc_busy",
                                   "Solana RPC relay busy; retry in a moment",
                                   extra=KEY_CORS + [("Retry-After", "2")])
            lease_failed = False
            try:
                balances_known = True
                blockhash_ready = False
                try:
                    bal = keys.rpc_call(ks.rpc_url, "getBalance", [wallet])
                    bal_val = bal.get("value") if isinstance(bal, dict) else None
                    if isinstance(bal_val, int) and not isinstance(bal_val, bool):
                        out["sol_lamports"] = bal_val
                    else:
                        out["sol_lamports"] = None
                        balances_known = False
                except Exception:
                    out["sol_lamports"] = None
                    balances_known = False
                try:
                    tok = keys.rpc_call(
                        ks.rpc_url,
                        "getTokenAccountsByOwner",
                        [wallet, {"mint": keys.USDC_MINT_MAINNET}, {"encoding": "jsonParsed"}],
                    )
                    token_rows = tok.get("value") if isinstance(tok, dict) else None
                    if not isinstance(token_rows, list):
                        raise ValueError("token account list unavailable")
                    usdc_atomic = 0
                    ata_atomic = 0 if sender_ata else None
                    amounts_complete = True
                    for item in token_rows:
                        amt = (((item.get("account") or {}).get("data") or {})
                               .get("parsed") or {}).get("info", {}).get("tokenAmount", {}).get("amount")
                        try:
                            val = int(amt)
                        except (TypeError, ValueError):
                            amounts_complete = False
                            break
                        usdc_atomic += val
                        if sender_ata and item.get("pubkey") == sender_ata:
                            ata_atomic += val
                    if not amounts_complete:
                        raise ValueError("token account amount unavailable")
                    out["usdc_atomic"] = usdc_atomic
                    out["usdc_balance"] = usdc_atomic / (10**keys.USDC_DECIMALS)
                    if sender_ata:
                        out["usdc_ata_atomic"] = ata_atomic
                except Exception:
                    out["usdc_atomic"] = None
                    out["usdc_balance"] = None
                    balances_known = False
                    if sender_ata:
                        out["usdc_ata_atomic"] = None
                if sender_ata:
                    treasury_ata = keys.find_associated_token_address(
                        ks.treasury, keys.USDC_MINT_MAINNET,
                    )
                    tkey = (ks.rpc_url, ks.treasury, treasury_ata)
                    with Handler._rpc_ctx_lock:
                        t_cached = Handler._treasury_ata_cache.get(tkey)
                    if t_cached and (time.monotonic() - t_cached[0]) < 60.0:
                        out["treasury_ata_exists"] = t_cached[1]
                    elif treasury_ata:
                        try:
                            acct = keys.rpc_call(
                                ks.rpc_url,
                                "getAccountInfo",
                                [treasury_ata, {"encoding": "base64"}],
                            )
                            if isinstance(acct, dict) and "value" in acct:
                                t_exists = acct.get("value") is not None
                                out["treasury_ata_exists"] = t_exists
                                with Handler._rpc_ctx_lock:
                                    if len(Handler._treasury_ata_cache) > 256:
                                        Handler._treasury_ata_cache.clear()
                                    Handler._treasury_ata_cache[tkey] = (time.monotonic(), t_exists)
                            else:
                                out["treasury_ata_exists"] = None
                        except Exception:
                            out["treasury_ata_exists"] = None
                    else:
                        out["treasury_ata_exists"] = None
                try:
                    bh = keys.rpc_call(ks.rpc_url, "getLatestBlockhash",
                                       [{"commitment": "confirmed"}])
                    val = (bh or {}).get("value") or {}
                    ctx_slot = (bh or {}).get("context", {}).get("slot") if isinstance(bh, dict) else None
                    bh_hash = val.get("blockhash")
                    bh_height = val.get("lastValidBlockHeight")
                except Exception:
                    bh_hash, bh_height, ctx_slot = None, None, None
                if bh_hash and bh_height is not None:
                    try:
                        ks.record_blockhash_height(bh_hash, bh_height, ctx_slot)
                        out["blockhash"] = bh_hash
                        out["last_valid_block_height"] = bh_height
                        blockhash_ready = True
                    except Exception:
                        lease_failed = True
            finally:
                Handler._rpc_ctx_sem.release()

            if lease_failed:
                return self._error(503, "lease_store_unavailable",
                                   "Checkout lease storage temporarily unavailable; retry shortly",
                                   extra=KEY_CORS + [("Retry-After", "2")])

            if (balances_known and blockhash_ready
                    and ("treasury_ata_exists" not in out or out["treasury_ata_exists"] is not None)):
                with Handler._rpc_ctx_lock:
                    if len(Handler._rpc_ctx_cache) > 512:
                        stale = [
                            k for k, v in Handler._rpc_ctx_cache.items()
                            if (now_mono - v[0]) >= self.CTX_CACHE_TTL_S
                        ]
                        for k in stale:
                            del Handler._rpc_ctx_cache[k]
                        if len(Handler._rpc_ctx_cache) > 512:
                            for k in list(Handler._rpc_ctx_cache.keys())[:256]:
                                del Handler._rpc_ctx_cache[k]
                    Handler._rpc_ctx_cache[ckey] = (time.monotonic(), dict(out))
        return self._json(200, out, extra=KEY_CORS)

    def _solana_send(self):
        wallet = self._session_wallet()
        if not wallet:
            return self._error(401, "unauthorized", "sign in with Solflare")
        data, err = self._read_json_body(65536)
        if err:
            return self._error(400, err, "JSON object expected")
        tx_b64 = str(data.get("tx_base64") or "").strip()
        if not tx_b64:
            return self._error(400, "bad_request", "tx_base64 required")
        intent_id = str(data.get("intent_id") or "").strip()
        if not intent_id:
            return self._error(400, "bad_request", "intent_id required", extra=KEY_CORS)
        ks, _ = self._keystore()
        intent = ks.get_billing_intent(wallet, intent_id)
        if intent is None:
            return self._error(400, "unknown_intent", "unknown billing intent for wallet", extra=KEY_CORS)
        if intent["status"] == "confirmed":
            return self._error(400, "already_confirmed", "billing intent already confirmed", extra=KEY_CORS)
        if intent["status"] != "pending":
            return self._error(400, "checkout_expired_or_cancelled", "checkout reservation is no longer active", extra=KEY_CORS)
        try:
            pre_sig, tx_blockhash = keys.validate_checkout_tx(tx_b64, wallet, intent)
        except Exception as exc:
            return self._error(400, "bad_transaction", str(exc), extra=KEY_CORS)
        # Share one in-flight relay attempt among overlapping retries for the
        # same signed transaction. Followers use a bounded wait instead of
        # issuing duplicate RPC submissions or consuming shared relay slots.
        send_key = (id(ks), wallet, intent_id, pre_sig)
        with Handler._send_tx_lock:
            entry = Handler._send_tx_entries.get(send_key)
            if entry is None:
                entry = {"event": threading.Event(), "result": None, "count": 0}
                Handler._send_tx_entries[send_key] = entry
            entry["count"] += 1
            leader = entry["count"] == 1 and not entry["event"].is_set()

        def _result_error(status, code, detail, extra=None):
            return ("error", status, code, detail, list(extra or KEY_CORS))

        def _emit_result(result):
            if result[0] == "json":
                return self._json(result[1], result[2], extra=result[4])
            return self._error(result[1], result[2], result[3], extra=result[4])

        def _relay_once():
            if not Handler._rpc_send_sem.acquire(timeout=0.5):
                return _result_error(
                    503,
                    "rpc_busy",
                    "Solana transaction relay busy; retry submitting this signed transaction shortly without starting a new checkout.",
                    KEY_CORS + [("Retry-After", "2")],
                )
            try:
                try:
                    rec, rerr = ks.record_pending_tx(wallet, intent_id, pre_sig, tx_blockhash)
                    if rerr:
                        return _result_error(400, rerr, "cannot record pending payment for intent")
                    first_relay_attempt = bool(rec and not rec.get("resubmitted"))
                    try:
                        sig = keys.rpc_call(
                            ks.rpc_url,
                            "sendTransaction",
                            [tx_b64, {"encoding": "base64", "skipPreflight": False,
                                      "preflightCommitment": "confirmed"}],
                            timeout=15,
                        )
                    except keys.RPCError as exc:
                        detail = str(exc)
                        if first_relay_attempt and keys.is_definitive_send_rejection(exc):
                            if ks.release_pending_tx(wallet, intent_id, pre_sig):
                                detail = (
                                    f"{detail}; rejected during preflight before broadcast, "
                                    "so this checkout reservation was released for a corrected replacement"
                                )
                        return _result_error(400, "rpc_send_failed", detail)
                    except keys.RPCConnectTimeoutError as exc:
                        # The connect worker cannot write the request after the
                        # caller abandons it, so this binding is known unsubmitted.
                        if first_relay_attempt:
                            ks.release_pending_tx(wallet, intent_id, pre_sig)
                        return _result_error(
                            502,
                            "rpc_send_not_submitted",
                            f"Solana RPC connection setup timed out before the transaction could be submitted ({exc}); retry this same signed transaction.",
                        )
                    except (TimeoutError, urllib.error.URLError, OSError, EOFError, UnicodeDecodeError, keys.RPCResponseTooLargeError, json.JSONDecodeError) as exc:
                        return _result_error(
                            502,
                            "rpc_send_ambiguous",
                            f"Solana RPC connection timed out or dropped after transaction submission ({exc}); confirm status safely without paying again.",
                        )
                    if not isinstance(sig, str) or sig.strip() != pre_sig:
                        return _result_error(
                            502,
                            "rpc_send_ambiguous",
                            "Solana RPC did not acknowledge the expected transaction signature; retry safely without paying again.",
                        )
                    return ("json", 200, {"ok": True, "signature": pre_sig}, None, KEY_CORS)
                except Exception as exc:
                    return _result_error(400, "rpc_send_failed", str(exc))
            finally:
                Handler._rpc_send_sem.release()

        try:
            if leader:
                result = _relay_once()
                with Handler._send_tx_lock:
                    entry["result"] = result
                    entry["event"].set()
            else:
                if entry["event"].wait(timeout=20.0):
                    result = entry["result"]
                else:
                    result = _result_error(
                        503,
                        "rpc_busy",
                        "Solana relay is still submitting this signed transaction; retry shortly without starting a new checkout.",
                        KEY_CORS + [("Retry-After", "2")],
                    )
            if result is None:
                result = _result_error(
                    503,
                    "rpc_busy",
                    "Solana relay result was unavailable; retry this signed transaction shortly.",
                    KEY_CORS + [("Retry-After", "2")],
                )
            return _emit_result(result)
        finally:
            with Handler._send_tx_lock:
                entry["count"] -= 1
                if entry["count"] <= 0:
                    Handler._send_tx_entries.pop(send_key, None)

    def _billing_intent(self):
        wallet = self._session_wallet()
        if not wallet:
            return self._error(401, "unauthorized", "sign in with Solflare first")
        data, err = self._read_json_body(KEY_BODY_LIMIT)
        if err:
            return self._error(400, err, "JSON object expected")
        tier = str(data.get("tier") or "").strip().lower()
        label = str(data.get("label") or "").strip()
        client_op_id = str(data.get("client_op_id") or "").strip()[:80]
        ks, _ = self._keystore()
        intent, berr = ks.create_billing_intent(wallet, tier, label, client_op_id=client_op_id)
        if berr in ("pending_payment_exists", "checkout_in_progress"):
            detail = (
                "An unresolved transaction already exists for this wallet."
                if berr == "pending_payment_exists"
                else "Another tab or session already has an active checkout reservation."
            )
            return self._json(
                409,
                {"ok": False, "error": berr, "detail": detail, **(intent or {})},
                extra=KEY_CORS,
            )
        if berr:
            return self._error(400, berr, "valid paid tier ('pro' or 'enterprise') required")
        recovered = bool(intent.pop("recovered_reservation", False))
        return self._json(200 if recovered else 201, {"ok": True, **intent}, extra=KEY_CORS)

    def _billing_cancel(self):
        wallet = self._session_wallet()
        if not wallet:
            return self._error(401, "unauthorized", "sign in with Solflare first")
        data, err = self._read_json_body(KEY_BODY_LIMIT)
        if err:
            return self._error(400, err, "JSON object expected")
        intent_id = str(data.get("intent_id") or "").strip()
        ks, _ = self._keystore()
        abandon_value = data.get("abandon_pruned", False)
        if not isinstance(abandon_value, bool):
            return self._error(400, "bad_abandon_pruned", "abandon_pruned must be a JSON boolean")
        if abandon_value:
            tx_sig = str(data.get("tx_signature") or "").strip()
            akey = (id(ks), wallet, intent_id, tx_sig)
            while True:
                leader = False
                with Handler._abandon_inflight_lock:
                    entry = Handler._abandon_inflight.get(akey)
                    if entry is None:
                        entry = {"event": threading.Event(), "result": None, "busy": False}
                        Handler._abandon_inflight[akey] = entry
                        leader = True
                if leader:
                    if not Handler._abandon_probe_sem.acquire(timeout=0.25):
                        entry["busy"] = True
                        with Handler._abandon_inflight_lock:
                            if Handler._abandon_inflight.get(akey) is entry:
                                Handler._abandon_inflight.pop(akey, None)
                        entry["event"].set()
                        return self._error(
                            503,
                            "rpc_busy",
                            "Recovery verification busy; retry shortly",
                            extra=KEY_CORS + [("Retry-After", "2")],
                        )
                    keys._set_confirm_deadline({"deadline": time.monotonic() + 20.0})
                    try:
                        released, aerr = ks.abandon_pruned_intent(wallet, intent_id, tx_sig)
                        res = (released, aerr)
                    except Exception:
                        traceback.print_exc()
                        res = (False, "abandon_check_failed")
                    finally:
                        keys._set_confirm_deadline(None)
                        Handler._abandon_probe_sem.release()
                        with Handler._abandon_inflight_lock:
                            entry["result"] = res
                            if Handler._abandon_inflight.get(akey) is entry:
                                Handler._abandon_inflight.pop(akey, None)
                        entry["event"].set()
                    break
                if not entry["event"].wait(timeout=22.0):
                    return self._error(
                        503,
                        "rpc_busy",
                        "Recovery verification in progress; retry shortly",
                        extra=KEY_CORS + [("Retry-After", "2")],
                    )
                if entry.get("busy"):
                    return self._error(
                        503,
                        "rpc_busy",
                        "Recovery verification busy; retry shortly",
                        extra=KEY_CORS + [("Retry-After", "2")],
                    )
                if entry.get("result") is not None:
                    released, aerr = entry["result"]
                    break
            if aerr:
                status = 504 if aerr == "verification_timed_out" else 400
                return self._error(status, aerr, aerr, extra=KEY_CORS)
            return self._json(200, {"ok": True, "released": bool(released), "abandoned": True}, extra=KEY_CORS)
        released = ks.cancel_billing_intent(wallet, intent_id)
        return self._json(200, {"ok": True, "released": released}, extra=KEY_CORS)

    def _billing_confirm(self):
        wallet = self._session_wallet()
        if not wallet:
            return self._error(401, "unauthorized", "sign in with Solflare first")
        data, err = self._read_json_body(KEY_BODY_LIMIT)
        if err:
            return self._error(400, err, "JSON object expected")
        intent_id = str(data.get("intent_id") or "").strip()
        tx_sig = str(data.get("tx_signature") or "").strip()
        rotate_value = data.get("rotate", False)
        if not isinstance(rotate_value, bool):
            return self._error(400, "bad_rotate", "rotate must be a JSON boolean")
        rotate = rotate_value
        ks, _ = self._keystore()
        ckey = (id(ks), wallet, intent_id, tx_sig)

        def _reconciled_current(hit):
            """A cached recovery secret is valid only while it is still the active generation."""
            if hit is None or hit[1] <= time.monotonic():
                return False
            rec_out = hit[0]
            if not isinstance(rec_out, dict):
                return False
            rec = rec_out.get("record") if isinstance(rec_out.get("record"), dict) else {}
            key_id = str(rec.get("id") or "")
            raw_key = str(rec_out.get("api_key") or "")
            return ks.key_secret_active(wallet, key_id, raw_key)

        if not rotate:
            now_m = time.monotonic()
            with Handler._confirm_inflight_lock:
                stale_rc = [k for k, v in Handler._reconciled_keys.items() if v[1] <= now_m]
                for k in stale_rc:
                    del Handler._reconciled_keys[k]
                rc_hit = Handler._reconciled_keys.get(ckey)
            if _reconciled_current(rc_hit):
                return self._json(200, {"ok": True, **rc_hit[0]}, extra=KEY_CORS)

        def _store_reconciled_locked(rec_out):
            now_m = time.monotonic()
            if len(Handler._reconciled_keys) >= 256:
                stale_rc = [k for k, v in Handler._reconciled_keys.items() if v[1] <= now_m]
                for k in stale_rc:
                    del Handler._reconciled_keys[k]
                if len(Handler._reconciled_keys) >= 256:
                    for k in list(Handler._reconciled_keys.keys())[:64]:
                        del Handler._reconciled_keys[k]
            Handler._reconciled_keys[ckey] = (dict(rec_out), now_m + 300.0)

        def _store_reconciled(rec_out):
            if not isinstance(rec_out, dict) or not rec_out.get("api_key"):
                return
            with Handler._confirm_inflight_lock:
                _store_reconciled_locked(rec_out)
        while True:
            leader = False
            rc_hit = None
            with Handler._confirm_inflight_lock:
                if not rotate:
                    rc_hit = Handler._reconciled_keys.get(ckey)
                entry = None if rc_hit is not None else Handler._confirm_inflight.get(ckey)
                if rc_hit is None and entry is None:
                    entry = {
                        "event": threading.Event(),
                        "joined": threading.Event(),
                        "result": None,
                        "busy": False,
                        "rotate": rotate,
                    }
                    Handler._confirm_inflight[ckey] = entry
                    leader = True
            if rc_hit is not None:
                if _reconciled_current(rc_hit):
                    return self._json(200, {"ok": True, **rc_hit[0]}, extra=KEY_CORS)
                with Handler._confirm_inflight_lock:
                    if Handler._reconciled_keys.get(ckey) == rc_hit:
                        Handler._reconciled_keys.pop(ckey, None)
                continue
            if leader:
                confirm_sem = Handler._billing_confirm_sem
                if not confirm_sem.acquire(timeout=0.5):
                    entry["busy"] = True
                    with Handler._confirm_inflight_lock:
                        if Handler._confirm_inflight.get(ckey) is entry:
                            Handler._confirm_inflight.pop(ckey, None)
                    entry["event"].set()
                    return self._error(503, "rpc_busy",
                                       "Billing verification busy; retry confirmation shortly",
                                       extra=KEY_CORS + [("Retry-After", "2")])
                worker_sem = Handler._confirm_worker_sem
                worker_acquired = False
                worker_started = False
                try:
                    if not worker_sem.acquire(blocking=False):
                        entry["busy"] = True
                        with Handler._confirm_inflight_lock:
                            if Handler._confirm_inflight.get(ckey) is entry:
                                Handler._confirm_inflight.pop(ckey, None)
                        entry["event"].set()
                        return self._error(503, "rpc_busy",
                                           "Billing verification workers busy; retry confirmation shortly",
                                           extra=KEY_CORS + [("Retry-After", "2")])
                    worker_acquired = True
                    budget_s = float(Handler.BILLING_CONFIRM_BUDGET_S)
                    budget_box = {"deadline": time.monotonic() + budget_s}
                    pending_evt = threading.Event()

                    def _run_confirm():
                        keys._set_confirm_deadline(budget_box)
                        try:
                            res = ks.confirm_billing_intent(
                                wallet, intent_id, tx_sig,
                                rotate=rotate,
                            )
                            if res == (None, "verification_timed_out"):
                                with Handler._confirm_inflight_lock:
                                    if entry["result"] is None:
                                        entry["result"] = (None, "confirmation_pending")
                                entry["event"].set()
                                pending_evt.set()
                                budget_box["deadline"] = (
                                    time.monotonic() + float(Handler.BILLING_RECONCILE_BUDGET_S)
                                )
                                rec_res = ks.confirm_billing_intent(
                                    wallet, intent_id, tx_sig, rotate=False,
                                )
                                if rec_res and rec_res[0] and not rec_res[1]:
                                    _store_reconciled(rec_res[0])
                            else:
                                timed_out_waiter = False
                                with Handler._confirm_inflight_lock:
                                    if entry["result"] is None:
                                        entry["result"] = res
                                    else:
                                        timed_out_waiter = True
                                    if timed_out_waiter and res and res[0] and not res[1]:
                                        _store_reconciled_locked(res[0])
                                    if Handler._confirm_inflight.get(ckey) is entry:
                                        Handler._confirm_inflight.pop(ckey, None)
                                entry["event"].set()
                                pending_evt.set()
                        except Exception:
                            traceback.print_exc()
                            with Handler._confirm_inflight_lock:
                                if entry["result"] is None:
                                    entry["result"] = (None, "verification_failed")
                                if Handler._confirm_inflight.get(ckey) is entry:
                                    Handler._confirm_inflight.pop(ckey, None)
                            entry["event"].set()
                            pending_evt.set()
                        finally:
                            keys._set_confirm_deadline(None)
                            with Handler._confirm_inflight_lock:
                                if Handler._confirm_inflight.get(ckey) is entry:
                                    Handler._confirm_inflight.pop(ckey, None)
                            entry["event"].set()
                            pending_evt.set()
                            worker_sem.release()

                    th = threading.Thread(target=_run_confirm, daemon=True)
                    th.start()
                    worker_started = True
                    pending_evt.wait(timeout=budget_s)
                    with Handler._confirm_inflight_lock:
                        res = entry["result"]
                        if res is None:
                            budget_box["deadline"] = (
                                time.monotonic() + float(Handler.BILLING_RECONCILE_BUDGET_S)
                            )
                            res = (None, "confirmation_pending")
                            entry["result"] = res
                    entry["event"].set()
                    out, cerr = res
                    break
                finally:
                    if worker_acquired and not worker_started:
                        Handler._confirm_inflight_lock.acquire()
                        try:
                            if Handler._confirm_inflight.get(ckey) is entry:
                                Handler._confirm_inflight.pop(ckey, None)
                        finally:
                            Handler._confirm_inflight_lock.release()
                        entry["event"].set()
                        worker_sem.release()
                    confirm_sem.release()
            else:
                entry["joined"].set()
                wait_s = max(20.0, float(Handler.BILLING_CONFIRM_BUDGET_S) + 2.0)
                if not entry["event"].wait(timeout=wait_s) or entry["busy"]:
                    return self._error(503, "rpc_busy",
                                       "Billing verification busy; retry confirmation shortly",
                                       extra=KEY_CORS + [("Retry-After", "2")])
                res = entry["result"]
                if res is not None:
                    if not rotate or entry["rotate"] or res[0] is not None or res[1] != "already_confirmed":
                        out, cerr = res
                        break
                    # Leader returned already_confirmed without rotating;
                    # retry leadership once for rotate=True.
                    continue
                return self._error(500, "verification_failed",
                                   "Billing verification failed unexpectedly",
                                   extra=KEY_CORS)
        if cerr == "confirmation_pending":
            return self._json(202, {
                "ok": False,
                "pending": True,
                "error": "confirmation_pending",
                "recovery_rotate": True,
                "detail": "Verification taking longer than expected; continuing background reconciliation. Retry confirmation shortly (or with rotate: true if confirmed after timeout) without paying again.",
            }, extra=KEY_CORS + [("Retry-After", "3")])
        if cerr:
            return self._error(400, "payment_not_verified", cerr, extra=KEY_CORS)
        return self._json(200, {"ok": True, **out}, extra=KEY_CORS)

    def _static(self, path):
        if "\x00" in path:
            return self._error(404, "not_found", "no such asset")
        if path in ("/dashboard", "/dashboard/"):
            rel = "dashboard.html"
        elif path in ("/docs", "/docs/"):
            rel = "docs.html"
        elif path in ("/pitch", "/pitch/"):
            rel = "pitch.html"
        elif path in ("/sdk-mcp", "/sdk-mcp/"):
            rel = "sdk-mcp.html"
        else:
            rel = path.lstrip("/") or "index.html"
        full = os.path.realpath(os.path.join(STATIC, rel))
        if not full.startswith(os.path.realpath(STATIC) + os.sep):
            return self._error(403, "forbidden", "outside the static root")
        if not os.path.isfile(full):
            return self._error(404, "not_found", "no such asset")
        ctype = mimetypes.guess_type(full)[0] or "application/octet-stream"
        if full.endswith(".html"):
            ctype = "text/html; charset=utf-8"
        elif full.endswith(".svg"):
            ctype = "image/svg+xml"
        elif full.endswith(".woff2"):
            ctype = "font/woff2"
        cache = ("public, max-age=31536000, immutable"
                 if full.endswith(".woff2") else "no-cache")
        with open(full, "rb") as f:
            self._send(200, f.read(), ctype, cache=cache)

    # -- routing -----------------------------------------------------------
    def _url(self):
        """(path, query) of the request line; a malformed absolute URL
        reads as an unknown path, never as an exception."""
        try:
            url = urlparse(self.path)
            return url.path, url.query
        except ValueError:
            return self.path.split("?", 1)[0], ""

    def _health_payload(self):
        return {"ok": True, "model": "lookalike-v1", **self.service.stats()}

    def do_GET(self):
        started = time.time()
        self.status = None
        path, query = self._url()
        try:
            if path == "/actions.json":
                self._json(200, blink.actions_json(), extra=blink.ACTION_HEADERS)
            elif path == "/blink" or path.startswith("/blink/"):
                if not self.book.allow(self.client()):
                    self._error(429, "rate_limited",
                                f"slow down: {BUCKET_PER_MIN} requests a minute")
                else:
                    self._blink_share(path, parse_qs(query))
            elif path in ("/api/keys", "/api/auth/session", "/api/solana/context"):
                q = parse_qs(query)
                if not self.book.allow(self.client()):
                    self._error(429, "rate_limited",
                                f"slow down: {BUCKET_PER_MIN} requests a minute")
                elif path == "/api/keys":
                    self._keys_get(q)
                elif path == "/api/auth/session":
                    self._auth_session()
                else:
                    self._solana_context(q)
            elif path in KEY_ROUTE_METHODS:
                allow = self._allow_for_path(path)
                self._error(405, "method_not_allowed", f"{allow} only",
                            extra=[("Allow", allow)])
            elif path != "/health" and not path.startswith("/api/"):
                self._static(path)
            else:
                q = parse_qs(query)
                raw_key = (self._raw_api_key()
                           if path in ("/api/score", "/api/pool", "/api/ask", "/api/featured")
                           else None)
                if raw_key:
                    ks, kbook = self._keystore()
                    st, rec = ks.check_access(raw_key)
                    if st in ("invalid", "revoked"):
                        self._error(401, "invalid_api_key",
                                    "API key is invalid or revoked")
                    elif st == "expired":
                        self._error(403, "trial_expired",
                                    "14-day Pro trial expired; purchase a Pro pass with 10 USDC")
                    elif st == "quota":
                        self._error(429, "key_quota_exceeded",
                                    f"daily quota ({rec['daily_limit']}) reached",
                                    extra=[("Retry-After", str(self._utc_midnight_retry_s(rec.get("day") if isinstance(rec, dict) else None)))])
                    elif not kbook.allow(rec["id"], per_min=rec["rpm_limit"]):
                        self._error(429, "rate_limited",
                                    f"slow down: {rec['rpm_limit']} requests a minute")
                    else:
                        self._api(path, q, charge=(ks, raw_key, rec))
                elif not self.book.allow(self.client()):
                    if self._is_blink_path(path):
                        self._blink_error(
                            429, f"slow down: {BUCKET_PER_MIN} requests a minute")
                    else:
                        self._error(429, "rate_limited",
                                    f"slow down: {BUCKET_PER_MIN} requests a minute")
                else:
                    self._api(path, q)
        except (BrokenPipeError, ConnectionResetError):
            return
        except Exception:
            traceback.print_exc()
            if self.status is None:
                self._error(500, "internal", "the request failed")
        self.log_request_line(path, self.status, started)

    @staticmethod
    def _allow_for_path(path):
        if path == "/actions.json":
            return "GET, HEAD, OPTIONS"
        if path == "/api/blink" or path.startswith("/api/blink/"):
            return "GET, HEAD, POST, OPTIONS"
        if path in ("/api/score", "/api/pool", "/api/ask", "/api/featured",
                    "/api/docs", "/api/docs/json"):
            return "GET, HEAD, OPTIONS"
        if path in KEY_ROUTE_METHODS:
            return KEY_ROUTE_METHODS[path]
        return "GET, HEAD"

    def do_HEAD(self):
        self.do_GET()

    def do_POST(self):
        started = time.time()
        self.status = None
        path, query = self._url()
        try:
            if self._is_blink_path(path):
                if not self.book.allow(self.client()):
                    self._blink_error(
                        429, f"slow down: {BUCKET_PER_MIN} requests a minute")
                else:
                    self._blink_post(path, parse_qs(query))
            elif path in ("/api/keys", "/api/keys/rotate", "/api/auth/challenge",
                          "/api/auth/verify", "/api/billing/intent",
                          "/api/billing/cancel", "/api/billing/confirm",
                          "/api/solana/send"):
                if not self.book.allow(self.client()):
                    self._error(429, "rate_limited",
                                f"slow down: {BUCKET_PER_MIN} requests a minute")
                elif path == "/api/keys":
                    self._keys_post()
                elif path == "/api/keys/rotate":
                    self._keys_rotate()
                elif path == "/api/auth/challenge":
                    self._auth_challenge()
                elif path == "/api/auth/verify":
                    self._auth_verify()
                elif path == "/api/billing/intent":
                    self._billing_intent()
                elif path == "/api/billing/cancel":
                    self._billing_cancel()
                elif path == "/api/billing/confirm":
                    self._billing_confirm()
                else:
                    self._solana_send()
            else:
                allow = self._allow_for_path(path)
                self._error(405, "method_not_allowed", f"{allow} only",
                            extra=[("Allow", allow)])
        except (BrokenPipeError, ConnectionResetError):
            return
        except Exception:
            traceback.print_exc()
            if self.status is None:
                if self._is_blink_path(path):
                    self._blink_error(500, "the action could not be built")
                else:
                    self._error(500, "internal", "the request failed")
        self.log_request_line(path, self.status, started)

    def do_DELETE(self):
        started = time.time()
        self.status = None
        path, query = self._url()
        try:
            if path in ("/api/keys", "/api/auth/session"):
                if not self.book.allow(self.client()):
                    self._error(429, "rate_limited",
                                f"slow down: {BUCKET_PER_MIN} requests a minute")
                elif path == "/api/keys":
                    self._keys_delete(parse_qs(query))
                else:
                    self._auth_session_delete()
            elif self._is_blink_path(path):
                self._blink_error(405, "blinks use GET, HEAD, POST and OPTIONS", allow=self._allow_for_path(path))
            else:
                allow = self._allow_for_path(path)
                self._error(405, "method_not_allowed", f"{allow} only",
                            extra=[("Allow", allow)])
        except (BrokenPipeError, ConnectionResetError):
            return
        except Exception:
            traceback.print_exc()
            if self.status is None:
                self._error(500, "internal", "the request failed")
        self.log_request_line(path, self.status, started)

    def do_OPTIONS(self):
        started = time.time()
        self.status = None
        path, _query = self._url()
        if path == "/actions.json" or self._is_blink_path(path):
            self._send(204, b"", "application/json",
                       extra=blink.ACTION_HEADERS + [
                           ("Allow", self._allow_for_path(path))])
        elif path in ("/api/score", "/api/pool", "/api/ask", "/api/featured",
                      "/api/docs", "/api/docs/json"):
            self._send(204, b"", "application/json",
                       extra=DATA_KEY_CORS + [("Allow", self._allow_for_path(path))])
        elif path in KEY_ROUTE_METHODS:
            allow = self._allow_for_path(path)
            cors = [
                ("Access-Control-Allow-Origin", "*"),
                ("Access-Control-Allow-Methods", allow),
                ("Access-Control-Allow-Headers",
                 "Content-Type, X-API-Key, X-Session-Token, Authorization"),
                ("Allow", allow),
            ]
            self._send(204, b"", "application/json", extra=cors)
        else:
            allow = self._allow_for_path(path)
            self._error(405, "method_not_allowed", f"{allow} only",
                        extra=[("Allow", allow)])
        self.log_request_line(path, self.status, started)

    def _write_method_not_allowed(self):
        started = time.time()
        self.status = None
        path = self._url()[0]
        if self._is_blink_path(path):
            self._blink_error(405, "blinks use GET, HEAD, POST and OPTIONS", allow=self._allow_for_path(path))
        else:
            allow = self._allow_for_path(path)
            self._error(405, "method_not_allowed", f"{allow} only",
                        extra=[("Allow", allow)])
        self.log_request_line(path, self.status, started)

    do_PUT = do_PATCH = _write_method_not_allowed

    def log_request_line(self, path, status, started):
        ms = (time.time() - started) * 1000
        shown = "".join(c if c.isprintable() else "?" for c in path[:200])
        sys.stderr.write(f"{self.command} {shown} {status} {ms:.0f}ms\n")

    @staticmethod
    def _utc_midnight_retry_s(day=None):
        now = datetime.now(timezone.utc)
        if day:
            try:
                quota_day = datetime.strptime(str(day), "%Y-%m-%d").replace(tzinfo=timezone.utc)
                reset = quota_day + timedelta(days=1)
                return max(1, int((reset - now).total_seconds()))
            except ValueError:
                pass
        nxt = (now + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
        return max(1, int((nxt - now).total_seconds()))

    def _charge_key_headers(self, path, charge, skip_charge=False):
        if not charge:
            return None, None
        ks, raw_key, pre_rec = charge
        if skip_charge:
            return None, True
        else:
            st, rec = ks.record_use(raw_key, path)
            if st in ("invalid", "revoked"):
                self._error(401, "invalid_api_key", "API key is invalid or revoked")
                return None, False
            if st == "expired":
                self._error(403, "trial_expired",
                            "14-day Pro trial expired; purchase a Pro pass with 10 USDC")
                return None, False
            if st == "quota":
                self._error(429, "key_quota_exceeded",
                            f"daily quota ({rec['daily_limit']}) reached",
                            extra=[("Retry-After", str(self._utc_midnight_retry_s(rec.get("day") if isinstance(rec, dict) else None)))])
                return None, False
        return [
            ("X-RateLimit-Limit", str(rec["daily_limit"])),
            ("X-RateLimit-Remaining", str(rec["remaining_today"])),
            ("Access-Control-Expose-Headers",
             "X-RateLimit-Limit, X-RateLimit-Remaining"),
        ], True

    def _api(self, path, q, key_headers=None, charge=None):
        cors = [("Access-Control-Allow-Origin", "*")] + list(key_headers or [])
        try:
            if self._is_blink_path(path):
                return self._blink_get(path, q)
            if path in ("/health", "/api/health"):
                return self._json(200, self._health_payload(), extra=cors)
            if path == "/api/docs":
                return self._send(
                    200,
                    openapi.render_swagger_html().encode("utf-8"),
                    "text/html; charset=utf-8",
                    cache="no-cache",
                )
            if path == "/api/docs/json":
                return self._json(200, openapi.OPENAPI_SPEC, extra=DATA_KEY_CORS)
            if path == "/api/featured":
                items, stale = self.service.featured()
                kh, ok = self._charge_key_headers(path, charge)
                if ok is False:
                    return
                return self._json(200, {"ok": True, "items": items,
                                        "stale": stale}, extra=cors + list(kh or []))
            if path == "/api/ask":
                question = (q.get("q") or q.get("question") or [""])[0]
                if self.command == "HEAD":
                    payload, status = self.service.ask_head(question)
                else:
                    payload, status = self.service.ask(question)
                kh, ok = self._charge_key_headers(path, charge)
                if ok is False:
                    return
                return self._json(status, payload, extra=cors + list(kh or []))
            if path in ("/api/score", "/api/pool"):
                address = (q.get("address") or [""])[0]
                age = None
                if q.get("age"):
                    try:
                        age = float(q["age"][0])
                    except ValueError:
                        age = math.nan
                    if not math.isfinite(age) or age < 0:
                        kh, ok = self._charge_key_headers(path, charge)
                        if ok is False:
                            return
                        return self._error(400, "bad_age",
                                           "age is a number of hours >= 0",
                                           extra=list(key_headers or []) + list(kh or []))
                fresh = ((q.get("fresh") or ["0"])[0].lower()
                         not in ("0", "false", "no"))
                payload, status = self.service.card(
                    address, age, fresh=fresh, client=self.client())
                budget_refused = (
                    status == 429
                    and isinstance(payload, dict)
                    and payload.get("error") in ("rate_limited", "daily_limit")
                )
                kh, ok = self._charge_key_headers(path, charge, skip_charge=budget_refused)
                if ok is False:
                    return
                retry = payload.get("retry_after_s")
                return self._json(status, payload, extra=cors + list(kh or []) + (
                    [("Retry-After", str(retry))] if retry else []))
            return self._error(404, "not_found", "unknown API route",
                               extra=key_headers)
        except (BrokenPipeError, ConnectionResetError):
            raise
        except Exception:
            # never a dropped connection: log the trace, answer in JSON
            traceback.print_exc()
            if self.status is None:
                if self._is_blink_path(path):
                    self._blink_error(500, "the action could not be built")
                else:
                    self._error(500, "internal",
                                "the card could not be built; retry in a minute",
                                extra=key_headers)


class Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True
    tls_context = None
    listen_scheme = "http"

    def process_request_thread(self, request, client_address):
        if self.tls_context is not None:
            try:
                request.settimeout(Handler.timeout)
                request = self.tls_context.wrap_socket(request, server_side=True)
            except Exception:
                self.shutdown_request(request)
                return
        super().process_request_thread(request, client_address)


def refresh_loop(service, first_delay):
    delay = first_delay
    while True:
        time.sleep(delay)
        delay = REFRESH_S
        try:
            service.build_featured()
            pruned = service.live.prune()
            sys.stderr.write(f"featured refreshed, {pruned} old cache "
                             "files pruned\n")
        except Exception as e:  # a refresh must never kill the server
            sys.stderr.write(f"featured refresh failed: {e!r}\n")


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=3000,
                    help="0 picks a free port (printed at startup)")
    ap.add_argument("--registry", default="/root/long-tail/data/registry.db")
    ap.add_argument("--cache-dir", default=os.path.join(HERE, "cache"))
    ap.add_argument("--state-dir", default=default_state_dir(),
                    help="persistent key/billing state directory "
                         "(default: BASERATE_STATE_DIR or XDG state home)")
    ap.add_argument("--key-file", default="/root/long-tail/coingecko-api-key")
    ap.add_argument("--no-warm", action="store_true",
                    help="serve at once and build the featured set in the "
                         "background instead of before serving")
    ap.add_argument("--max-calls-per-day", type=int, default=5000,
                    help="CoinGecko calls this server may make per UTC day; "
                         "past it every card falls back to cached data")
    ap.add_argument("--trust-proxy", action="store_true",
                    help="behind one reverse proxy: rate-limit by the last "
                         "X-Forwarded-For address instead of the socket "
                         "peer (never without the proxy: clients could "
                         "then pick their own address)")
    ap.add_argument("--tls-cert", default="",
                    help="path to PEM certificate chain to serve HTTPS directly")
    ap.add_argument("--tls-key", default="",
                    help="path to PEM private key paired with --tls-cert")
    args = ap.parse_args()
    if bool(args.tls_cert) != bool(args.tls_key):
        ap.error("--tls-cert and --tls-key must be provided together")

    t0 = time.time()
    service = CardService(args.registry, args.cache_dir, args.key_file,
                          calls_per_day=args.max_calls_per_day)
    service.engine()
    sys.stderr.write(f"engine loaded in {time.time() - t0:.2f}s: "
                     f"{len(service.engine().pools)} labelled pools\n")
    Handler.service = service
    Handler.book = RateBook(BUCKET_PER_MIN)
    Handler.keys_state_dir = args.state_dir
    Handler.keys_db_path = keystore_db_path(args.cache_dir, args.state_dir)
    Handler.keys = keys.KeyStore(Handler.keys_db_path)
    Handler.key_book = RateBook(KEY_BUCKET_PER_MIN)
    Handler.trust_proxy = args.trust_proxy
    # bind before the warm-up: a busy port fails fast, before any API call
    httpd = Server((args.host, args.port), Handler)
    scheme = "http"
    if args.tls_cert and args.tls_key:
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(certfile=args.tls_cert, keyfile=args.tls_key)
        httpd.tls_context = ctx
        httpd.listen_scheme = "https"
        scheme = "https"
    if not args.no_warm:
        items = service.build_featured()
        sys.stderr.write(f"featured: {len(items)} pools "
                         f"in {time.time() - t0:.2f}s\n")
    threading.Thread(target=refresh_loop,
                     args=(service, 0 if args.no_warm else REFRESH_S),
                     daemon=True).start()
    sys.stderr.write(f"serving {scheme}://{args.host}:{httpd.server_address[1]}\n")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()


if __name__ == "__main__":
    main()

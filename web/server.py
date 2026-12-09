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
import gzip
import io
import ipaddress
import json
import math
import mimetypes
import os
import re
import sys
import threading
import time
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, unquote, urlparse

HERE = os.path.dirname(os.path.abspath(__file__))
STATIC = os.path.join(HERE, "static")
sys.path.insert(0, HERE)

import blink                                       # noqa: E402
from service import FEATURED_REFRESH_S, CardService   # noqa: E402

REFRESH_S = FEATURED_REFRESH_S
BUCKET_PER_MIN = 60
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
    "240f:c000::/32", "2c0f:f248::/32", "2a06:98c0::/29",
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

    def allow(self, key):
        now = time.monotonic()
        with self._lock:
            if len(self._state) > self.MAX_KEYS:
                # a bucket idle for a full refill period is full again:
                # forgetting it changes nothing; if every bucket is busy,
                # start over rather than rebuild on every request
                refill = self.cap / self.rate
                self._state = {k: v for k, v in self._state.items()
                               if now - v[1] < refill}
                if len(self._state) > self.MAX_KEYS // 2:
                    self._state = {}
            tokens, last = self._state.get(key, (self.cap, now))
            tokens = min(self.cap, tokens + (now - last) * self.rate)
            if tokens < 1.0:
                self._state[key] = (tokens, now)
                return False
            self._state[key] = (tokens - 1.0, now)
            return True


class Handler(BaseHTTPRequestHandler):
    server_version = "baserate/1.0"
    service = None
    book = None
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
        self._json(status, {"ok": False, "error": code, "detail": detail},
                   extra=[("Access-Control-Allow-Origin", "*")]
                   + (extra or []))

    # -- Solana Actions (blinks) -------------------------------------------
    def _blink_error(self, status, message, retry_after=None):
        extra = blink.ACTION_HEADERS
        if retry_after is not None:
            extra = extra + [("Retry-After", str(retry_after))]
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
        proto = self._forwarded_proto() if self.trust_proxy else "http"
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

    def _static(self, path):
        if "\x00" in path:
            return self._error(404, "not_found", "no such asset")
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
            elif not path.startswith("/api/"):
                self._static(path)
            elif not self.book.allow(self.client()):
                if self._is_blink_path(path):
                    self._blink_error(
                        429, f"slow down: {BUCKET_PER_MIN} requests a minute")
                else:
                    self._error(429, "rate_limited",
                                f"slow down: {BUCKET_PER_MIN} requests a minute")
            else:
                self._api(path, parse_qs(query))
        except (BrokenPipeError, ConnectionResetError):
            return
        except Exception:
            traceback.print_exc()
            if self.status is None:
                self._error(500, "internal", "the request failed")
        self.log_request_line(path, self.status, started)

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
            else:
                self._error(405, "method_not_allowed", "GET only",
                            extra=[("Allow", "GET, HEAD")])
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

    def do_OPTIONS(self):
        started = time.time()
        self.status = None
        path, _query = self._url()
        if path == "/actions.json" or self._is_blink_path(path):
            self._send(204, b"", "application/json",
                       extra=blink.ACTION_HEADERS + [
                           ("Allow", "GET, POST, OPTIONS")])
        else:
            self._error(405, "method_not_allowed", "GET only",
                        extra=[("Allow", "GET, HEAD")])
        self.log_request_line(path, self.status, started)

    def _write_method_not_allowed(self):
        started = time.time()
        self.status = None
        path = self._url()[0]
        if self._is_blink_path(path):
            self._blink_error(405, "blinks use GET, POST and OPTIONS")
        else:
            self._error(405, "method_not_allowed", "GET only",
                        extra=[("Allow", "GET, HEAD")])
        self.log_request_line(path, self.status, started)

    do_PUT = do_DELETE = do_PATCH = _write_method_not_allowed

    def log_request_line(self, path, status, started):
        ms = (time.time() - started) * 1000
        shown = "".join(c if c.isprintable() else "?" for c in path[:200])
        sys.stderr.write(f"{self.command} {shown} {status} {ms:.0f}ms\n")

    def _api(self, path, q):
        cors = [("Access-Control-Allow-Origin", "*")]
        try:
            if self._is_blink_path(path):
                return self._blink_get(path, q)
            if path == "/api/health":
                payload = {"ok": True, "model": "lookalike-v1",
                           **self.service.stats()}
                return self._json(200, payload, extra=cors)
            if path == "/api/featured":
                items, stale = self.service.featured()
                return self._json(200, {"ok": True, "items": items,
                                        "stale": stale}, extra=cors)
            if path == "/api/ask":
                question = (q.get("q") or q.get("question") or [""])[0]
                if self.command == "HEAD":
                    payload, status = self.service.ask_head(question)
                    return self._json(status, payload, extra=cors)
                payload, status = self.service.ask(question)
                return self._json(status, payload, extra=cors)
            if path in ("/api/score", "/api/pool"):
                address = (q.get("address") or [""])[0]
                age = None
                if q.get("age"):
                    try:
                        age = float(q["age"][0])
                    except ValueError:
                        age = math.nan
                    if not math.isfinite(age) or age < 0:
                        return self._error(400, "bad_age",
                                           "age is a number of hours >= 0")
                fresh = ((q.get("fresh") or ["0"])[0].lower()
                         not in ("0", "false", "no"))
                payload, status = self.service.card(
                    address, age, fresh=fresh, client=self.client())
                retry = payload.get("retry_after_s")
                return self._json(status, payload, extra=cors + (
                    [("Retry-After", str(retry))] if retry else []))
            return self._error(404, "not_found", "unknown API route")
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
                                "the card could not be built; retry in a minute")


class Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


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
    args = ap.parse_args()

    t0 = time.time()
    service = CardService(args.registry, args.cache_dir, args.key_file,
                          calls_per_day=args.max_calls_per_day)
    service.engine()
    sys.stderr.write(f"engine loaded in {time.time() - t0:.2f}s: "
                     f"{len(service.engine().pools)} labelled pools\n")
    Handler.service = service
    Handler.book = RateBook(BUCKET_PER_MIN)
    Handler.trust_proxy = args.trust_proxy
    # bind before the warm-up: a busy port fails fast, before any API call
    httpd = Server((args.host, args.port), Handler)
    if not args.no_warm:
        items = service.build_featured()
        sys.stderr.write(f"featured: {len(items)} pools "
                         f"in {time.time() - t0:.2f}s\n")
    threading.Thread(target=refresh_loop,
                     args=(service, 0 if args.no_warm else REFRESH_S),
                     daemon=True).start()
    sys.stderr.write(f"serving http://{args.host}:{httpd.server_address[1]}\n")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()


if __name__ == "__main__":
    main()

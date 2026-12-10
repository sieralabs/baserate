"""Wallet auth (Ed25519), self-serve API keys, usage metering, and Solana Mainnet USDC billing."""

import base64
import hashlib
import hmac
import http.client
import inspect
import json
import os
import secrets
import sqlite3
import threading

_CONNECT_WORKER_SEM = threading.BoundedSemaphore(16)
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone

from nacl.exceptions import BadSignatureError
from nacl.signing import VerifyKey

USDC_MINT_MAINNET = "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v"
USDC_DECIMALS = 6
DEFAULT_TREASURY = "283KaftTNJVVi1SX8JzGhK61L6e5AiUGXvdzte4mafsK"
DEFAULT_SIWS_DOMAIN = "baserate.sieralabs.com"
MEMO_PROGRAM_IDS = frozenset({
    "MemoSq4gqABAXKb96qnH8TysNcWxMyWCqXgDLGmfcHr",
    "Memo1UhkJRfHyvLMcVucJwxXeuD728EqVDDwQDxFMNo",
})
TOKEN_PROGRAM_ID = "TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA"
ATOKEN_PROGRAM_ID = "ATokenGPvbdGVxr1b2hvZbsiqW5xWH25efTNsLJA8knL"
COMPUTE_BUDGET_PROGRAM_ID = "ComputeBudget111111111111111111111111111111"


_ED25519_P = (1 << 255) - 19
_ED25519_D = (-121665 * pow(121666, _ED25519_P - 2, _ED25519_P)) % _ED25519_P
_ED25519_SQRT_M1 = pow(2, (_ED25519_P - 1) // 4, _ED25519_P)


def _ed25519_decompresses(point_bytes):
    """Return True iff 32-byte candidate decompresses under curve25519-dalek's Ed25519 rule."""
    if len(point_bytes) != 32:
        return False
    s = int.from_bytes(point_bytes, "little")
    y = (s & ((1 << 255) - 1)) % _ED25519_P
    sign = (point_bytes[31] >> 7) & 1
    y2 = (y * y) % _ED25519_P
    u = (y2 - 1) % _ED25519_P
    v = (_ED25519_D * y2 + 1) % _ED25519_P
    v3 = (v * v * v) % _ED25519_P
    v7 = (v3 * v3 * v) % _ED25519_P
    r = (u * v3 * pow((u * v7) % _ED25519_P, (_ED25519_P - 5) // 8, _ED25519_P)) % _ED25519_P
    chk = (v * r * r) % _ED25519_P
    if chk == u:
        x = r
    elif chk == (-u) % _ED25519_P:
        x = (r * _ED25519_SQRT_M1) % _ED25519_P
    else:
        return False
    if x == 0 and sign == 1:
        return False
    return True


def find_associated_token_address(owner_b58, mint_b58, token_program_b58=TOKEN_PROGRAM_ID):
    """Derive canonical SPL Associated Token Account PDA matching Solana findProgramAddressSync."""
    try:
        owner_bytes = b58decode(owner_b58)
        mint_bytes = b58decode(mint_b58)
        tok_bytes = b58decode(token_program_b58)
        atok_bytes = b58decode(ATOKEN_PROGRAM_ID)
    except Exception:
        return None
    if len(owner_bytes) != 32 or len(mint_bytes) != 32:
        return None
    for nonce in range(255, -1, -1):
        cand = hashlib.sha256(
            owner_bytes + tok_bytes + mint_bytes + bytes([nonce]) + atok_bytes + b"ProgramDerivedAddress"
        ).digest()
        if not _ed25519_decompresses(cand):
            return b58encode(cand)
    return None

TIERS = {
    "free": {
        "name": "Free Sandbox",
        "price_usdc": 0,
        "amount_atomic": 0,
        "daily_limit": 500,
        "rpm_limit": 60,
    },
    "pro_trial": {
        "name": "Pro 14-Day Trial",
        "price_usdc": 0,
        "amount_atomic": 0,
        "daily_limit": 50000,
        "rpm_limit": 300,
        "trial_days": 14,
    },
    "pro": {
        "name": "Pro Agent API",
        "price_usdc": 10,
        "amount_atomic": 10 * 10**USDC_DECIMALS,
        "daily_limit": 50000,
        "rpm_limit": 300,
    },
    "enterprise": {
        "name": "Enterprise & Quant",
        "price_usdc": 50,
        "amount_atomic": 50 * 10**USDC_DECIMALS,
        "daily_limit": 500000,
        "rpm_limit": 1200,
    },
}

DEFAULT_DAILY_LIMIT = TIERS["free"]["daily_limit"]
DEFAULT_RPM_LIMIT = TIERS["free"]["rpm_limit"]
CREATE_PER_HOUR_LIMIT = 15
MAX_LABEL_LEN = 64
CHALLENGE_TTL_S = 300
SESSION_TTL_S = 7 * 86400

_B58_ALPHABET = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"
_B58_MAP = {ch: idx for idx, ch in enumerate(_B58_ALPHABET)}


def b58decode(s):
    if not s or not isinstance(s, str):
        raise ValueError("empty base58 string")
    num = 0
    for ch in s:
        v = _B58_MAP.get(ch)
        if v is None:
            raise ValueError(f"invalid base58 char: {ch!r}")
        num = num * 58 + v
    raw = num.to_bytes((num.bit_length() + 7) // 8, "big") if num else b""
    pad = len(s) - len(s.lstrip("1"))
    return b"\x00" * pad + raw


def b58encode(b):
    num = int.from_bytes(b, "big")
    out = []
    while num > 0:
        num, rem = divmod(num, 58)
        out.append(_B58_ALPHABET[rem])
    for byte in b:
        if byte == 0:
            out.append("1")
        else:
            break
    return "".join(reversed(out))


def valid_solana_address(addr):
    if not addr or not isinstance(addr, str) or not (32 <= len(addr) <= 44):
        return False
    try:
        return len(b58decode(addr)) == 32
    except ValueError:
        return False


def verify_ed25519(wallet_b58, message_text, signature_b58):
    try:
        pub = b58decode(wallet_b58)
        sig = b58decode(signature_b58)
        if len(pub) != 32 or len(sig) != 64:
            return False
        VerifyKey(pub).verify(message_text.encode("utf-8"), sig)
        return True
    except (ValueError, BadSignatureError):
        return False


def _utc_now():
    return datetime.now(timezone.utc)


def _utc_day():
    return _utc_now().strftime("%Y-%m-%d")


def _utc_iso(ts=None):
    dt = datetime.fromtimestamp(ts, tz=timezone.utc) if ts is not None else _utc_now()
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def hash_secret(raw):
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _preview(raw_key):
    if len(raw_key) <= 14:
        return raw_key[:4] + "…"
    return f"{raw_key[:12]}…{raw_key[-4:]}"


def default_treasury():
    return (os.environ.get("BASERATE_TREASURY") or DEFAULT_TREASURY).strip()


def default_siws_domain():
    raw = (os.environ.get("BASERATE_SIWS_DOMAIN") or DEFAULT_SIWS_DOMAIN).strip()
    if "://" in raw:
        raw = urllib.parse.urlparse(raw).netloc or raw
    return raw.split("/", 1)[0].lower() or DEFAULT_SIWS_DOMAIN


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise urllib.error.HTTPError(
            req.full_url, code, f"RPC redirect refused", headers, fp
        )


class RPCError(RuntimeError):
    """JSON-RPC application error with its structured payload preserved."""

    def __init__(self, method, error):
        self.method = method
        self.error = error
        super().__init__(f"RPC {method} error: {error}")


class RPCConnectTimeoutError(TimeoutError):
    """Connection setup timed out before the RPC request could be written."""


class RPCResponseTooLargeError(RuntimeError):
    """The RPC acknowledgement exceeded the configured response-size limit."""


def is_definitive_send_rejection(exc):
    """True only for Solana sendTransaction preflight rejections before relay.

    Simulation/signature/precompile failures are returned before the node
    forwards the transaction. `AlreadyProcessed` is deliberately excluded:
    that response proves the original signature may already be on-chain.
    """
    if not isinstance(exc, RPCError) or exc.method != "sendTransaction":
        return False
    err = exc.error if isinstance(exc.error, dict) else {}
    try:
        code = int(err.get("code"))
    except (TypeError, ValueError):
        return False
    if code not in (-32002, -32003, -32006):
        return False
    text = json.dumps(err, sort_keys=True, default=str).lower()
    return "alreadyprocessed" not in text and "already processed" not in text


def validate_rpc_url(rpc_url):
    """Require HTTPS for remote or credentialed RPC endpoints."""
    url = str(rpc_url or "").strip()
    parsed = urllib.parse.urlparse(url)
    scheme = (parsed.scheme or "").lower()
    host = (parsed.hostname or "").lower()
    is_loopback = host in ("127.0.0.1", "localhost", "::1")
    has_creds = bool(parsed.username or parsed.password or parsed.query)
    if scheme == "https":
        if not host:
            raise ValueError("RPC URL missing hostname")
        return url
    if scheme == "http" and is_loopback and not has_creds:
        return url
    raise ValueError("RPC URL must use HTTPS for remote or credentialed endpoints")


def default_mainnet_rpc():
    env_url = (os.environ.get("BASERATE_MAINNET_RPC") or "").strip()
    if env_url:
        return validate_rpc_url(env_url)
    return "https://api.mainnet-beta.solana.com"


def default_archive_rpc():
    env_url = (os.environ.get("BASERATE_ARCHIVE_RPC") or "").strip()
    if env_url:
        return validate_rpc_url(env_url)
    return None


_TLS = threading.local()


def _set_confirm_deadline(deadline_box):
    _TLS.confirm_deadline = deadline_box


def _remaining_budget(deadline_mono=None):
    eff = deadline_mono
    if eff is None:
        box = getattr(_TLS, "confirm_deadline", None)
        eff = box.get("deadline") if isinstance(box, dict) else box
    if eff is None:
        return None
    return float(eff) - time.monotonic()


def _bounded_timeout(default_to, deadline_mono=None):
    rem = _remaining_budget(deadline_mono)
    if rem is None:
        return default_to
    if rem <= 0:
        raise TimeoutError("verification_timed_out")
    return min(float(default_to), rem)


def _parse_content_length(resp):
    headers = getattr(resp, "headers", None)
    if headers is None:
        return None
    val = None
    if hasattr(headers, "get"):
        val = headers.get("Content-Length") or headers.get("content-length")
    if val is None:
        return None
    s = str(val).strip()
    if not s:
        return None
    try:
        n = int(s)
    except ValueError:
        return None
    return n if n >= 0 else None


def _read_resp_bounded(resp, deadline_mono, max_bytes=16 * 1024 * 1024):
    """Read HTTP response body while enforcing an overall wall-clock deadline."""
    expected_len = _parse_content_length(resp)
    if expected_len is not None and expected_len > max_bytes:
        raise RPCResponseTooLargeError("RPC response exceeded maximum allowed size")
    read1_fn = getattr(resp, "read1", None)
    raw_sock = getattr(getattr(getattr(resp, "fp", None), "raw", None), "_sock", None)
    use_read1 = callable(read1_fn)
    takes_amt = False
    if not use_read1:
        try:
            params = list(inspect.signature(resp.read).parameters.values())
            takes_amt = any(
                p.kind in (
                    inspect.Parameter.POSITIONAL_ONLY,
                    inspect.Parameter.POSITIONAL_OR_KEYWORD,
                    inspect.Parameter.VAR_POSITIONAL,
                )
                for p in params
            )
        except (TypeError, ValueError):
            takes_amt = False

    if not use_read1 and not takes_amt:
        raw_bytes = resp.read()
        if time.monotonic() >= deadline_mono:
            raise TimeoutError("verification_timed_out")
        if len(raw_bytes) > max_bytes:
            raise RPCResponseTooLargeError("RPC response exceeded maximum allowed size")
        if expected_len is not None and len(raw_bytes) < expected_len:
            raise EOFError("RPC response body truncated before Content-Length")
        return raw_bytes

    chunks = []
    total = 0
    while True:
        left = deadline_mono - time.monotonic()
        if left <= 0:
            raise TimeoutError("verification_timed_out")
        if raw_sock is not None and hasattr(raw_sock, "settimeout"):
            try:
                raw_sock.settimeout(max(0.01, left))
            except Exception:
                pass
        chunk = read1_fn(16384) if use_read1 else resp.read(16384)
        if not chunk:
            break
        total += len(chunk)
        if total > max_bytes:
            raise RPCResponseTooLargeError("RPC response exceeded maximum allowed size")
        chunks.append(chunk)
        if time.monotonic() >= deadline_mono:
            raise TimeoutError("verification_timed_out")
    if expected_len is not None and total < expected_len:
        raise EOFError("RPC response body truncated before Content-Length")
    return b"".join(chunks)


def rpc_call(rpc_url, method, params, timeout=12):
    safe_url = validate_rpc_url(rpc_url)
    parsed = urllib.parse.urlparse(safe_url)
    is_loopback_http = (
        (parsed.scheme or "").lower() == "http"
        and (parsed.hostname or "").lower() in ("127.0.0.1", "localhost", "::1")
    )
    eff_timeout = _bounded_timeout(timeout)
    deadline_mono = time.monotonic() + max(0.01, float(eff_timeout))
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params}).encode()
    req = urllib.request.Request(
        safe_url,
        data=body,
        headers={"Content-Type": "application/json", "User-Agent": "baserate/1.0"},
        method="POST",
    )

    class _DeadlineResponse(http.client.HTTPResponse):
        def begin(self):
            orig_fp = self.fp
            raw_obj = getattr(orig_fp, "raw", None)
            real_sock = getattr(raw_obj, "_sock", None)
            sock = real_sock if real_sock is not None else raw_obj

            class _DeadlineSocketProxy:
                def __init__(self, inner):
                    self._inner = inner

                def __getattr__(self, name):
                    return getattr(self._inner, name)

                def _clamp(self):
                    left = deadline_mono - time.monotonic()
                    if left <= 0:
                        raise TimeoutError("verification_timed_out")
                    if hasattr(self._inner, "settimeout"):
                        try:
                            self._inner.settimeout(max(0.01, left))
                        except Exception:
                            pass

                def recv(self, *args, **kwargs):
                    self._clamp()
                    return self._inner.recv(*args, **kwargs)

                def recv_into(self, *args, **kwargs):
                    self._clamp()
                    return self._inner.recv_into(*args, **kwargs)

                def send(self, *args, **kwargs):
                    self._clamp()
                    return self._inner.send(*args, **kwargs)

                def sendall(self, *args, **kwargs):
                    self._clamp()
                    return self._inner.sendall(*args, **kwargs)

            if raw_obj is not None and real_sock is not None:
                proxied_sock = _DeadlineSocketProxy(real_sock)
                try:
                    raw_obj._sock = proxied_sock
                    sock = proxied_sock
                except Exception:
                    pass

            class _FPProxy:
                def __getattr__(self, name):
                    return getattr(orig_fp, name)

                def _clamp(self):
                    left = deadline_mono - time.monotonic()
                    if left <= 0:
                        raise TimeoutError("verification_timed_out")
                    if sock is not None and hasattr(sock, "settimeout"):
                        try:
                            sock.settimeout(max(0.01, left))
                        except Exception:
                            pass

                def readline(self, *args, **kwargs):
                    self._clamp()
                    res = orig_fp.readline(*args, **kwargs)
                    if time.monotonic() >= deadline_mono:
                        raise TimeoutError("verification_timed_out")
                    return res

                def read(self, *args, **kwargs):
                    self._clamp()
                    return orig_fp.read(*args, **kwargs)

                def read1(self, *args, **kwargs):
                    self._clamp()
                    return orig_fp.read1(*args, **kwargs)

            self.fp = _FPProxy()
            try:
                return super().begin()
            finally:
                self.fp = orig_fp

    def _clamp_conn_connect(conn, base_connect):
        left = deadline_mono - time.monotonic()
        if left <= 0:
            raise RPCConnectTimeoutError("verification_timed_out")
        conn.timeout = max(0.01, left)
        box = {"abandoned": False}
        if not _CONNECT_WORKER_SEM.acquire(timeout=left):
            raise RPCConnectTimeoutError("verification_timed_out")
        left = deadline_mono - time.monotonic()
        if left <= 0:
            _CONNECT_WORKER_SEM.release()
            raise RPCConnectTimeoutError("verification_timed_out")
        conn.timeout = max(0.01, left)
        def _connect():
            try:
                base_connect()
                if box.get("abandoned"):
                    try:
                        conn.close()
                    except Exception:
                        pass
            except BaseException as exc:
                box["error"] = exc
            finally:
                _CONNECT_WORKER_SEM.release()
        th = threading.Thread(target=_connect, daemon=True)
        try:
            th.start()
        except Exception:
            _CONNECT_WORKER_SEM.release()
            raise
        th.join(left)
        if th.is_alive():
            box["abandoned"] = True
            raise RPCConnectTimeoutError("verification_timed_out")
        if "error" in box:
            err = box["error"]
            if isinstance(err, TimeoutError):
                raise RPCConnectTimeoutError("verification_timed_out") from err
            raise err
        left_after = deadline_mono - time.monotonic()
        if left_after <= 0:
            try:
                conn.close()
            except Exception:
                pass
            raise RPCConnectTimeoutError("verification_timed_out")
        if getattr(conn, "sock", None) is not None:
            try:
                conn.sock.settimeout(max(0.01, left_after))
            except Exception:
                pass

    class _DeadlineHTTPConn(http.client.HTTPConnection):
        response_class = _DeadlineResponse

        def connect(self):
            _clamp_conn_connect(self, super().connect)

    class _DeadlineHTTPSConn(http.client.HTTPSConnection):
        response_class = _DeadlineResponse

        def connect(self):
            _clamp_conn_connect(self, super().connect)

    class _DeadlineHTTPHandler(urllib.request.HTTPHandler):
        def http_open(self, r):
            return self.do_open(_DeadlineHTTPConn, r)

    class _DeadlineHTTPSHandler(urllib.request.HTTPSHandler):
        def https_open(self, r):
            return self.do_open(_DeadlineHTTPSConn, r, context=self._context)

    handlers = (
        [urllib.request.ProxyHandler({}), _NoRedirectHandler, _DeadlineHTTPHandler(), _DeadlineHTTPSHandler()]
        if is_loopback_http
        else [_NoRedirectHandler, _DeadlineHTTPHandler(), _DeadlineHTTPSHandler()]
    )
    opener = urllib.request.build_opener(*handlers)
    try:
        open_to = max(0.01, deadline_mono - time.monotonic())
        with opener.open(req, timeout=open_to) as resp:
            raw_bytes = _read_resp_bounded(resp, deadline_mono)
            data = json.loads(raw_bytes.decode("utf-8"))
    except urllib.error.URLError as exc:
        if isinstance(exc.reason, RPCConnectTimeoutError):
            raise exc.reason from exc
        if isinstance(exc.reason, TimeoutError):
            raise TimeoutError("verification_timed_out") from exc
        raise
    if isinstance(data, dict) and data.get("error"):
        raise RPCError(method, data["error"])
    return data.get("result") if isinstance(data, dict) else None


def _read_compact_u16(buf, pos):
    val = 0
    shift = 0
    for _ in range(3):
        if pos >= len(buf):
            raise ValueError("truncated compact-u16")
        b = buf[pos]
        pos += 1
        val |= (b & 0x7F) << shift
        if (b & 0x80) == 0:
            return val, pos
        shift += 7
    raise ValueError("invalid compact-u16")


def inspect_signed_tx(tx_b64):
    """Parse signatures, keys, blockhash, and compiled instructions from a serialized tx."""
    raw = base64.b64decode(str(tx_b64 or "").strip(), validate=True)
    sig_count, pos = _read_compact_u16(raw, 0)
    if sig_count < 1 or sig_count > 16 or pos + sig_count * 64 + 4 > len(raw):
        raise ValueError("invalid transaction signature table")
    first_sig = raw[pos : pos + 64]
    if first_sig == b"\x00" * 64:
        raise ValueError("transaction is unsigned")
    pos += sig_count * 64
    msg_start = pos
    message_bytes = raw[msg_start:]
    is_versioned = bool(raw[pos] & 0x80)
    if is_versioned:
        if (raw[pos] & 0x7F) != 0:
            raise ValueError("unsupported transaction version")
        pos += 1
    if pos + 3 > len(raw):
        raise ValueError("truncated message header")
    num_required_sigs = raw[pos]
    pos += 3
    if num_required_sigs < 1 or num_required_sigs != sig_count:
        raise ValueError("invalid message signature header")
    key_count, pos = _read_compact_u16(raw, pos)
    if key_count < num_required_sigs or key_count > 256 or pos + key_count * 32 + 32 > len(raw):
        raise ValueError("invalid message account keys")
    account_keys = [
        b58encode(raw[pos + idx * 32 : pos + (idx + 1) * 32])
        for idx in range(key_count)
    ]
    pos += key_count * 32
    blockhash_bytes = raw[pos : pos + 32]
    pos += 32
    ix_count, pos = _read_compact_u16(raw, pos)
    if ix_count > 64:
        raise ValueError("too many transaction instructions")
    instructions = []
    for _ in range(ix_count):
        if pos >= len(raw):
            raise ValueError("truncated instruction program index")
        prog_idx = raw[pos]
        pos += 1
        if prog_idx >= key_count:
            raise ValueError("instruction program index out of range")
        acct_count, pos = _read_compact_u16(raw, pos)
        if acct_count > 64 or pos + acct_count > len(raw):
            raise ValueError("invalid instruction accounts")
        acct_indices = raw[pos : pos + acct_count]
        pos += acct_count
        if any(idx >= key_count for idx in acct_indices):
            raise ValueError("instruction account index out of range")
        data_len, pos = _read_compact_u16(raw, pos)
        if pos + data_len > len(raw):
            raise ValueError("truncated instruction data")
        ix_data = raw[pos : pos + data_len]
        pos += data_len
        instructions.append({
            "program_id": account_keys[prog_idx],
            "accounts": [account_keys[idx] for idx in acct_indices],
            "data": ix_data,
        })
    has_alt = False
    if is_versioned:
        alt_count, pos = _read_compact_u16(raw, pos)
        has_alt = alt_count > 0
    if not has_alt and pos != len(raw):
        raise ValueError("trailing bytes in transaction message")
    return {
        "signature": b58encode(first_sig),
        "first_sig_bytes": first_sig,
        "message_bytes": message_bytes,
        "blockhash": b58encode(blockhash_bytes),
        "num_required_sigs": num_required_sigs,
        "account_keys": account_keys,
        "instructions": instructions,
        "has_alt": has_alt,
    }


def parse_signed_tx(tx_b64):
    """Extract primary base58 signature and message recentBlockhash from a serialized tx."""
    parsed = inspect_signed_tx(tx_b64)
    return parsed["signature"], parsed["blockhash"]


def validate_checkout_tx(tx_b64, expected_wallet, intent):
    """Verify wallet signature and ensure tx only performs the authorized USDC checkout."""
    parsed = inspect_signed_tx(tx_b64)
    if parsed["has_alt"]:
        raise ValueError("address lookup tables not permitted in checkout transaction")
    keys_list = parsed["account_keys"]
    if parsed["num_required_sigs"] != 1 or not keys_list or keys_list[0] != expected_wallet:
        raise ValueError("transaction fee payer and sole signer must match authenticated wallet")
    try:
        VerifyKey(b58decode(expected_wallet)).verify(
            parsed["message_bytes"], parsed["first_sig_bytes"]
        )
    except (ValueError, BadSignatureError) as exc:
        raise ValueError("invalid transaction signature for authenticated wallet") from exc

    treasury = intent["treasury"]
    mint = intent["usdc_mint"]
    treasury_ata = find_associated_token_address(treasury, mint)
    if not treasury_ata:
        raise ValueError("could not derive treasury token account")
    expected_memo = f"baserate:{intent['id']}"
    min_atomic = int(intent["amount_atomic"])

    saw_transfer = False
    saw_memo = False
    for ix in parsed["instructions"]:
        pid = ix["program_id"]
        accts = ix["accounts"]
        data = ix["data"]
        if pid == COMPUTE_BUDGET_PROGRAM_ID:
            if len(data) > 32:
                raise ValueError("invalid compute budget instruction")
            continue
        if pid == ATOKEN_PROGRAM_ID:
            if (
                len(accts) < 6
                or accts[0] != expected_wallet
                or accts[1] != treasury_ata
                or accts[2] != treasury
                or accts[3] != mint
                or data not in (b"", b"\x00", b"\x01")
            ):
                raise ValueError("associated token account instruction does not match treasury USDC ATA")
            continue
        if pid == TOKEN_PROGRAM_ID:
            if len(data) == 10 and data[0] == 12:
                if saw_transfer:
                    raise ValueError("transaction contains multiple USDC payment transfers")
                if (
                    len(accts) < 4
                    or accts[0] == treasury_ata
                    or accts[1] != mint
                    or accts[2] != treasury_ata
                    or accts[3] != expected_wallet
                    or data[9] != USDC_DECIMALS
                    or int.from_bytes(data[1:9], "little") < min_atomic
                ):
                    raise ValueError("USDC TransferChecked instruction does not match checkout intent")
                saw_transfer = True
            elif len(data) == 9 and data[0] == 3:
                if saw_transfer:
                    raise ValueError("transaction contains multiple USDC payment transfers")
                if (
                    len(accts) < 3
                    or accts[0] == treasury_ata
                    or accts[1] != treasury_ata
                    or accts[2] != expected_wallet
                    or int.from_bytes(data[1:9], "little") < min_atomic
                ):
                    raise ValueError("USDC Transfer instruction does not match checkout intent")
                saw_transfer = True
            else:
                raise ValueError("unsupported SPL Token instruction in checkout transaction")
            continue
        if pid in MEMO_PROGRAM_IDS:
            try:
                memo_txt = data.decode("utf-8")
            except UnicodeDecodeError as exc:
                raise ValueError("checkout memo must be valid UTF-8") from exc
            if memo_txt != expected_memo:
                raise ValueError("payment memo does not match checkout intent")
            saw_memo = True
            continue
        raise ValueError("transaction contains instructions outside checkout scope")

    if not saw_transfer or not saw_memo:
        raise ValueError("transaction missing required USDC transfer or checkout memo")
    return parsed["signature"], parsed["blockhash"]


def _extract_memos(tx_res):
    memos = []
    tx = tx_res.get("transaction") or {}
    msg = tx.get("message") or {}
    meta = tx_res.get("meta") or {}
    ixs = list(msg.get("instructions") or [])
    for inner in meta.get("innerInstructions") or []:
        if isinstance(inner, dict):
            ixs.extend(inner.get("instructions") or [])
    for ix in ixs:
        if not isinstance(ix, dict):
            continue
        if ix.get("program") != "spl-memo" and ix.get("programId") not in MEMO_PROGRAM_IDS:
            continue
        parsed = ix.get("parsed")
        if isinstance(parsed, str):
            memos.append(parsed)
        elif isinstance(ix.get("data"), str):
            try:
                memos.append(b58decode(ix["data"]).decode("utf-8", errors="ignore"))
            except Exception:
                pass
    return memos


def _is_terminal_non_payment(err):
    msg = str(err or "")
    return (
        msg == "transaction_expired_unlanded"
        or msg.startswith("on-chain transaction failed")
        or msg == "connected wallet did not sign this transaction"
        or msg == "payment memo does not match this billing intent"
        or msg == "treasury did not receive USDC in this transaction"
        or msg.startswith("insufficient_payment:")
    )


def _verify_tx_payload(res, treasury, mint, min_atomic,
                       expected_sender=None, expected_memo=None):
    """Validate an individual getTransaction response payload for USDC credit and memo."""
    meta = res.get("meta")
    if not isinstance(meta, dict):
        raise RuntimeError("transaction metadata unavailable; retrying")
    if meta.get("err") is not None:
        return False, f"on-chain transaction failed: {meta.get('err')}", None
    pre_bals = meta.get("preTokenBalances")
    post_bals = meta.get("postTokenBalances")
    if not isinstance(pre_bals, list) or not isinstance(post_bals, list):
        raise RuntimeError("token balance metadata unavailable; retrying")
    msg = (res.get("transaction") or {}).get("message") or {}
    raw_keys = msg.get("accountKeys") or []
    if not raw_keys:
        raise RuntimeError("transaction accountKeys metadata unavailable; retrying")
    account_keys = []
    signers = []
    for ak in raw_keys:
        if isinstance(ak, dict):
            account_keys.append(ak.get("pubkey"))
            if ak.get("signer"):
                signers.append(ak.get("pubkey"))
        elif isinstance(ak, str):
            account_keys.append(ak)
            signers.append(ak)
    loaded = meta.get("loadedAddresses") or {}
    account_keys.extend(loaded.get("writable") or [])
    account_keys.extend(loaded.get("readonly") or [])

    if expected_sender and expected_sender not in signers:
        return False, "connected wallet did not sign this transaction", None

    if expected_memo:
        memos = _extract_memos(res)
        if expected_memo not in memos:
            return False, "payment memo does not match this billing intent", None

    treasury_ata = find_associated_token_address(treasury, mint)
    idx_owner = {}
    for grp in (pre_bals, post_bals):
        for b in grp:
            if b.get("mint") == mint and b.get("owner") and b.get("accountIndex") is not None:
                idx_owner[b.get("accountIndex")] = b.get("owner")

    def _classify_balance(b):
        if b.get("mint") != mint:
            return "other"
        idx = b.get("accountIndex")
        owner = b.get("owner") or idx_owner.get(idx)
        if owner == treasury:
            return "treasury"
        if not owner and treasury_ata and isinstance(idx, int) and 0 <= idx < len(account_keys):
            if account_keys[idx] == treasury_ata:
                return "treasury"
        if not owner:
            return "unknown_owner"
        return "other"

    pre_total = 0
    post_total = 0
    found_post = False
    has_unowned_mint = False
    for b in pre_bals:
        kind = _classify_balance(b)
        if kind == "treasury":
            pre_total += int(((b.get("uiTokenAmount") or {}).get("amount")) or 0)
        elif kind == "unknown_owner":
            has_unowned_mint = True

    for b in post_bals:
        kind = _classify_balance(b)
        if kind == "treasury":
            found_post = True
            post_total += int(((b.get("uiTokenAmount") or {}).get("amount")) or 0)
        elif kind == "unknown_owner":
            has_unowned_mint = True

    delta_total = post_total - pre_total
    if has_unowned_mint and (not found_post or delta_total < min_atomic):
        raise RuntimeError("token balance owner metadata incomplete; retrying")

    if not found_post and pre_total == 0:
        return False, "treasury did not receive USDC in this transaction", None
    if delta_total < min_atomic:
        need = min_atomic / (10**USDC_DECIMALS)
        got = max(0, delta_total) / (10**USDC_DECIMALS)
        return False, f"insufficient_payment: received {got:.2f} USDC, need {need:.2f} USDC", None
    return True, None, {"received_atomic": delta_total, "slot": res.get("slot")}


def _find_expiry_slot(query_url, issued_slot, fin_slot, fin_height,
                      blockhash_valid_height, deadline_mono=None):
    """Narrow a large post-expiry span to the first finalized slot past blockhash_valid_height."""
    lo = int(issued_slot)
    hi = int(fin_slot)
    if hi - lo <= 512:
        return hi
    if int(fin_height) <= int(blockhash_valid_height):
        return None
    for _ in range(24):
        if hi - lo <= 64:
            break
        mid = (lo + hi) // 2
        w_end = min(mid + 31, hi - 1)
        blocks = (
            rpc_call(
                query_url,
                "getBlocks",
                [mid, w_end, {"commitment": "finalized"}],
                timeout=_bounded_timeout(8, deadline_mono),
            )
            if mid <= w_end
            else []
        )
        if not isinstance(blocks, list) or not blocks:
            blocks = (
                rpc_call(
                    query_url,
                    "getBlocks",
                    [max(lo, mid - 64), min(hi - 1, mid + 64), {"commitment": "finalized"}],
                    timeout=_bounded_timeout(8, deadline_mono),
                )
                if hi > lo
                else []
            )
            if not isinstance(blocks, list) or not blocks:
                break
        probe_slot = int(blocks[0])
        blk = rpc_call(
            query_url,
            "getBlock",
            [probe_slot, {
                "commitment": "finalized",
                "transactionDetails": "none",
                "rewards": False,
                "maxSupportedTransactionVersion": 1,
            }],
            timeout=_bounded_timeout(8, deadline_mono),
        )
        bh_val = blk.get("blockHeight") if isinstance(blk, dict) else None
        if bh_val is None:
            return None
        if int(bh_val) > int(blockhash_valid_height):
            hi = probe_slot
        else:
            if probe_slot >= hi:
                break
            lo = probe_slot + 1
    return hi


def _probe_rpc_unlanded_expiry(query_url, tx_sig, blockhash_valid_height,
                               issued_slot, deadline_mono=None, scan_store=None):
    """Return (complete_history, proven_unlanded) by verifying ledger range and signature coverage."""
    first_avail = rpc_call(
        query_url, "getFirstAvailableBlock", [],
        timeout=_bounded_timeout(8, deadline_mono),
    )
    fin_slot = rpc_call(
        query_url, "getSlot", [{"commitment": "finalized"}],
        timeout=_bounded_timeout(8, deadline_mono),
    )
    complete_history = first_avail is not None and int(first_avail) <= int(issued_slot)
    if not complete_history or fin_slot is None:
        return complete_history, False, None
    fin_blk = rpc_call(
        query_url,
        "getBlock",
        [int(fin_slot), {
            "commitment": "finalized",
            "transactionDetails": "none",
            "rewards": False,
            "maxSupportedTransactionVersion": 1,
        }],
        timeout=_bounded_timeout(8, deadline_mono),
    )
    fin_height = fin_blk.get("blockHeight") if isinstance(fin_blk, dict) else None
    if fin_height is None or int(fin_height) <= int(blockhash_valid_height):
        return complete_history, False, None
    try:
        final_res = rpc_call(
            query_url,
            "getTransaction",
            [tx_sig, {"encoding": "jsonParsed", "commitment": "finalized",
                      "maxSupportedTransactionVersion": 1}],
            timeout=_bounded_timeout(10, deadline_mono),
        )
    except TimeoutError:
        if (_remaining_budget(deadline_mono) or 0) <= 0:
            raise
        # The independent finalized-block scan below is still authoritative;
        # signature status may also reveal the landed slot without the index.
        final_res = None
    sig_statuses = rpc_call(
        query_url,
        "getSignatureStatuses",
        [[tx_sig], {"searchTransactionHistory": True}],
        timeout=_bounded_timeout(10, deadline_mono),
    )
    vals = (sig_statuses or {}).get("value") if isinstance(sig_statuses, dict) else None
    status_slot = (
        (sig_statuses.get("context") or {}).get("slot")
        if isinstance(sig_statuses, dict) and isinstance(sig_statuses.get("context"), dict)
        else None
    )
    st0 = vals[0] if isinstance(vals, list) and len(vals) == 1 else None
    if final_res is not None:
        slot_val = final_res.get("slot") if isinstance(final_res, dict) else None
        return complete_history, False, int(slot_val) if slot_val is not None else None
    if (
        isinstance(st0, dict)
        and st0.get("slot") is not None
        and status_slot is not None
        and int(status_slot) >= int(fin_slot)
    ):
        return complete_history, False, int(st0["slot"])
    if (
        not isinstance(vals, list)
        or vals != [None]
        or status_slot is None
        or int(status_slot) < int(fin_slot)
    ):
        return complete_history, False, None
    check_slot = _find_expiry_slot(
        query_url, issued_slot, fin_slot, fin_height,
        blockhash_valid_height, deadline_mono=deadline_mono,
    )
    if check_slot is None:
        return False, False, None
    span = int(check_slot) - int(issued_slot)
    if span < 0 or span > 512:
        return False, False, None
    start_slot = int(issued_slot)
    probe_sigs = []
    prev_block_slot = None
    if scan_store is not None:
        saved = scan_store.get_expiry_scan_progress(tx_sig, query_url, int(issued_slot))
        if saved is not None:
            saved_through, saved_probes, saved_last_block = saved
            if (
                int(issued_slot) <= int(saved_through) < int(check_slot)
                or (
                    int(saved_through) == int(check_slot)
                    and saved_last_block is not None
                    and int(saved_last_block) == int(check_slot)
                )
            ):
                start_slot = int(saved_through) + 1
                probe_sigs = list(saved_probes)
                prev_block_slot = saved_last_block
    for w_start in range(start_slot, int(check_slot) + 1, 32):
        rem = _remaining_budget(deadline_mono)
        if rem is not None and rem <= 0:
            raise TimeoutError("verification_timed_out")
        w_end = min(w_start + 31, int(check_slot))
        blocks = rpc_call(
            query_url,
            "getBlocks",
            [w_start, w_end, {"commitment": "finalized"}],
            timeout=_bounded_timeout(8, deadline_mono),
        )
        if not isinstance(blocks, list):
            return False, False, None
        if not blocks:
            # Verify skipped-slot continuity via the next finalized block's parentSlot
            next_end = min(int(fin_slot), w_end + 128)
            next_blocks = (
                rpc_call(
                    query_url,
                    "getBlocks",
                    [w_end + 1, next_end, {"commitment": "finalized"}],
                    timeout=_bounded_timeout(8, deadline_mono),
                )
                if w_end < next_end
                else []
            )
            if not isinstance(next_blocks, list) or not next_blocks:
                return False, False, None
            nblk = rpc_call(
                query_url,
                "getBlock",
                [int(next_blocks[0]), {
                    "commitment": "finalized",
                    "transactionDetails": "none",
                    "rewards": False,
                    "maxSupportedTransactionVersion": 1,
                }],
                timeout=_bounded_timeout(8, deadline_mono),
            )
            parent_slot = nblk.get("parentSlot") if isinstance(nblk, dict) else None
            if not isinstance(parent_slot, int) or isinstance(parent_slot, bool):
                return False, False, None
            if prev_block_slot is not None:
                if int(parent_slot) != int(prev_block_slot):
                    return False, False, None
            elif int(parent_slot) >= int(issued_slot):
                return False, False, None
            if scan_store is not None:
                scan_store.save_expiry_scan_progress(
                    tx_sig, query_url, int(issued_slot), w_end, probe_sigs,
                    last_block_slot=prev_block_slot,
                )
            continue
        if any(not isinstance(b, int) or isinstance(b, bool) for b in blocks):
            return False, False, None
        if blocks != sorted(set(blocks)) or blocks[0] < w_start or blocks[-1] > w_end:
            return False, False, None
        window_probe_added = False
        for bslot in blocks:
            rem_blk = _remaining_budget(deadline_mono)
            if rem_blk is not None and rem_blk <= 0:
                raise TimeoutError("verification_timed_out")
            sblk = rpc_call(
                query_url,
                "getBlock",
                [int(bslot), {
                    "commitment": "finalized",
                    "transactionDetails": "signatures",
                    "rewards": False,
                    "maxSupportedTransactionVersion": 1,
                }],
                timeout=_bounded_timeout(8, deadline_mono),
            )
            sigs = sblk.get("signatures") if isinstance(sblk, dict) else None
            parent_slot = sblk.get("parentSlot") if isinstance(sblk, dict) else None
            if (
                not isinstance(sigs, list)
                or not isinstance(parent_slot, int)
                or isinstance(parent_slot, bool)
            ):
                return False, False, None
            if prev_block_slot is None:
                if int(parent_slot) >= int(issued_slot):
                    return False, False, None
            elif int(parent_slot) != int(prev_block_slot):
                return False, False, None
            if tx_sig in sigs:
                return True, False, int(bslot)
            prev_block_slot = int(bslot)
            if not window_probe_added and sigs:
                if sigs[0] not in probe_sigs and len(probe_sigs) < 256:
                    probe_sigs.append(sigs[0])
                window_probe_added = True
            if scan_store is not None:
                scan_store.save_expiry_scan_progress(
                    tx_sig, query_url, int(issued_slot), int(bslot), probe_sigs,
                    last_block_slot=prev_block_slot,
                )
    if prev_block_slot is None or int(prev_block_slot) != int(check_slot):
        return False, False, None
    if probe_sigs:
        probe_st = rpc_call(
            query_url,
            "getSignatureStatuses",
            [probe_sigs, {"searchTransactionHistory": True}],
            timeout=_bounded_timeout(8, deadline_mono),
        )
        pvals = (probe_st or {}).get("value") if isinstance(probe_st, dict) else None
        covered = (
            isinstance(pvals, list)
            and len(pvals) == len(probe_sigs)
            and all(isinstance(v, dict) for v in pvals)
        )
        if covered and scan_store is not None:
            scan_store.clear_expiry_scan_progress(tx_sig, query_url, int(issued_slot))
        return covered, covered, None
    if scan_store is not None:
        scan_store.clear_expiry_scan_progress(tx_sig, query_url, int(issued_slot))
    return True, True, None


def _probe_pruned_unverified(hist_url, rpc_url, tx_sig, blockhash_valid_height,
                             issued_slot, deadline_mono=None):
    """Confirm whether all configured RPCs pruned past issued_slot after blockhash expiry."""
    urls = [hist_url, rpc_url] if hist_url and hist_url != rpc_url else [rpc_url]
    for qurl in urls:
        first_avail = rpc_call(
            qurl, "getFirstAvailableBlock", [],
            timeout=_bounded_timeout(8, deadline_mono),
        )
        fin_slot = rpc_call(
            qurl, "getSlot", [{"commitment": "finalized"}],
            timeout=_bounded_timeout(8, deadline_mono),
        )
        if first_avail is None or int(first_avail) <= int(issued_slot) or fin_slot is None:
            return "not_pruned", None
        fin_blk = rpc_call(
            qurl,
            "getBlock",
            [int(fin_slot), {
                "commitment": "finalized",
                "transactionDetails": "none",
                "rewards": False,
                "maxSupportedTransactionVersion": 1,
            }],
            timeout=_bounded_timeout(8, deadline_mono),
        )
        fin_height = fin_blk.get("blockHeight") if isinstance(fin_blk, dict) else None
        if fin_height is None or int(fin_height) <= int(blockhash_valid_height):
            return "not_expired", None
        final_res = rpc_call(
            qurl,
            "getTransaction",
            [tx_sig, {"encoding": "jsonParsed", "commitment": "finalized",
                      "maxSupportedTransactionVersion": 1}],
            timeout=_bounded_timeout(10, deadline_mono),
        )
        if final_res is not None:
            slot_val = final_res.get("slot") if isinstance(final_res, dict) else None
            return "found", (qurl, int(slot_val) if slot_val is not None else None, final_res)
        sig_statuses = rpc_call(
            qurl,
            "getSignatureStatuses",
            [[tx_sig], {"searchTransactionHistory": True}],
            timeout=_bounded_timeout(10, deadline_mono),
        )
        vals = (sig_statuses or {}).get("value") if isinstance(sig_statuses, dict) else None
        status_slot = (
            (sig_statuses.get("context") or {}).get("slot")
            if isinstance(sig_statuses, dict) and isinstance(sig_statuses.get("context"), dict)
            else None
        )
        st0 = vals[0] if isinstance(vals, list) and len(vals) == 1 else None
        if (
            isinstance(st0, dict)
            and st0.get("slot") is not None
            and status_slot is not None
            and int(status_slot) >= int(fin_slot)
        ):
            return "found", (qurl, int(st0["slot"]), None)
        if (
            not isinstance(vals, list)
            or vals != [None]
            or status_slot is None
            or int(status_slot) < int(fin_slot)
        ):
            return "inconclusive", None
    return "pruned_unverified", None


def _fetch_landed_from_slot(query_url, tx_sig, landed_slot, treasury, mint, min_atomic,
                            expected_sender=None, expected_memo=None, deadline_mono=None):
    """Fetch a transaction found in finalized block contents and verify USDC credit."""
    try:
        res = rpc_call(
            query_url,
            "getTransaction",
            [tx_sig, {"encoding": "jsonParsed", "commitment": "finalized",
                      "maxSupportedTransactionVersion": 1}],
            timeout=_bounded_timeout(12, deadline_mono),
        )
        if isinstance(res, dict) and isinstance(res.get("meta"), dict):
            return _verify_tx_payload(
                res, treasury, mint, min_atomic,
                expected_sender=expected_sender,
                expected_memo=expected_memo,
            )
    except TimeoutError:
        rem = _remaining_budget(deadline_mono)
        if rem is not None and rem <= 0:
            raise
    except Exception:
        pass
    fblk = rpc_call(
        query_url,
        "getBlock",
        [int(landed_slot), {
            "commitment": "finalized",
            "encoding": "jsonParsed",
            "transactionDetails": "full",
            "rewards": False,
            "maxSupportedTransactionVersion": 1,
        }],
        timeout=_bounded_timeout(12, deadline_mono),
    )
    for item in ((fblk or {}).get("transactions") or []) if isinstance(fblk, dict) else []:
        sigs = ((item.get("transaction") or {}).get("signatures") or []) if isinstance(item, dict) else []
        if tx_sig in sigs:
            payload = {
                "slot": int(landed_slot),
                "meta": item.get("meta"),
                "transaction": item.get("transaction"),
            }
            return _verify_tx_payload(
                payload, treasury, mint, min_atomic,
                expected_sender=expected_sender,
                expected_memo=expected_memo,
            )
    raise RuntimeError("transaction metadata unavailable in finalized block; retrying")


def verify_usdc_transfer(rpc_url, tx_sig, treasury, mint, min_atomic,
                         expected_sender=None, expected_memo=None,
                         retries=6, delay_s=1.2,
                         last_valid_block_height=None, tx_blockhash=None,
                         blockhash_valid_height=None, issued_slot=None,
                         archive_rpc_url=None, deadline_mono=None, scan_store=None):
    """Fetch a Mainnet transaction and verify net USDC credit to treasury and order memo."""
    del last_valid_block_height  # Never trust unverified browser-supplied height
    last_err = "transaction not found on Solana Mainnet yet"
    tx_seen_on_chain = False
    fallback_slot = None
    for attempt in range(max(1, retries)):
        try:
            res = rpc_call(
                rpc_url,
                "getTransaction",
                [tx_sig, {"encoding": "jsonParsed", "commitment": "finalized",
                          "maxSupportedTransactionVersion": 1}],
                timeout=_bounded_timeout(12, deadline_mono),
            )
            if res is not None:
                tx_seen_on_chain = True
                if isinstance(res, dict) and res.get("slot") is not None:
                    fallback_slot = int(res["slot"])
                return _verify_tx_payload(
                    res, treasury, mint, min_atomic,
                    expected_sender=expected_sender,
                    expected_memo=expected_memo,
                )
        except Exception as exc:
            last_err = str(exc)
        rem = _remaining_budget(deadline_mono)
        if rem is not None and rem <= 0:
            break
        if attempt < retries - 1:
            wait_s = min(delay_s, rem) if rem is not None else delay_s
            if wait_s > 0:
                time.sleep(wait_s)

    rem = _remaining_budget(deadline_mono)
    if rem is not None and rem <= 0:
        return False, "verification_timed_out", None

    hist_url = archive_rpc_url if archive_rpc_url is not None else default_archive_rpc()
    if hist_url and hist_url != rpc_url:
        try:
            arch_res = rpc_call(
                hist_url,
                "getTransaction",
                [tx_sig, {"encoding": "jsonParsed", "commitment": "finalized",
                          "maxSupportedTransactionVersion": 1}],
                timeout=_bounded_timeout(12, deadline_mono),
            )
            if arch_res is not None:
                tx_seen_on_chain = True
                if fallback_slot is None and isinstance(arch_res, dict) and arch_res.get("slot") is not None:
                    fallback_slot = int(arch_res["slot"])
                return _verify_tx_payload(
                    arch_res, treasury, mint, min_atomic,
                    expected_sender=expected_sender,
                    expected_memo=expected_memo,
                )
        except Exception as exc:
            last_err = str(exc)

    rem = _remaining_budget(deadline_mono)
    if rem is not None and rem <= 0:
        return False, "verification_timed_out", None

    if fallback_slot is not None:
        for slot_url in ([hist_url, rpc_url] if hist_url and hist_url != rpc_url else [rpc_url]):
            try:
                return _fetch_landed_from_slot(
                    slot_url, tx_sig, fallback_slot, treasury, mint, min_atomic,
                    expected_sender=expected_sender, expected_memo=expected_memo,
                    deadline_mono=deadline_mono,
                )
            except TimeoutError as exc:
                rem = _remaining_budget(deadline_mono)
                if rem is not None and rem <= 0:
                    return False, "verification_timed_out", None
                last_err = str(exc)
            except Exception as exc:
                if last_err == "transaction not found on Solana Mainnet yet":
                    last_err = str(exc)

    if not tx_seen_on_chain and tx_blockhash and blockhash_valid_height is not None and issued_slot is not None:
        arch_pruned = not (hist_url and hist_url != rpc_url)
        prim_pruned = False
        if hist_url and hist_url != rpc_url:
            try:
                arch_complete, arch_expired, arch_landed = _probe_rpc_unlanded_expiry(
                    hist_url, tx_sig, blockhash_valid_height, issued_slot,
                    deadline_mono=deadline_mono, scan_store=scan_store,
                )
                if arch_landed is not None:
                    return _fetch_landed_from_slot(
                        hist_url, tx_sig, arch_landed, treasury, mint, min_atomic,
                        expected_sender=expected_sender, expected_memo=expected_memo,
                        deadline_mono=deadline_mono,
                    )
                if arch_expired:
                    return False, "transaction_expired_unlanded", None
                if not arch_complete:
                    arch_pruned = True
            except TimeoutError as exc:
                rem = _remaining_budget(deadline_mono)
                if rem is not None and rem <= 0:
                    return False, "verification_timed_out", None
                last_err = str(exc)
            except Exception as exc:
                if last_err == "transaction not found on Solana Mainnet yet":
                    last_err = str(exc)
            rem = _remaining_budget(deadline_mono)
            if rem is not None and rem <= 0:
                return False, "verification_timed_out", None
        try:
            prim_complete, expired, landed_slot = _probe_rpc_unlanded_expiry(
                rpc_url, tx_sig, blockhash_valid_height, issued_slot,
                deadline_mono=deadline_mono, scan_store=scan_store,
            )
            if landed_slot is not None:
                return _fetch_landed_from_slot(
                    rpc_url, tx_sig, landed_slot, treasury, mint, min_atomic,
                    expected_sender=expected_sender, expected_memo=expected_memo,
                    deadline_mono=deadline_mono,
                )
            if expired:
                return False, "transaction_expired_unlanded", None
            if not prim_complete:
                prim_pruned = True
        except TimeoutError:
            return False, "verification_timed_out", None
        except Exception as exc:
            last_err = str(exc)
        if arch_pruned and prim_pruned:
            try:
                pst, pinfo = _probe_pruned_unverified(
                    hist_url, rpc_url, tx_sig, blockhash_valid_height, issued_slot,
                    deadline_mono=deadline_mono,
                )
                if pst == "found" and pinfo is not None:
                    qurl, slot_val, final_res = pinfo
                    if final_res is not None and isinstance(final_res.get("meta"), dict):
                        try:
                            return _verify_tx_payload(
                                final_res, treasury, mint, min_atomic,
                                expected_sender=expected_sender, expected_memo=expected_memo,
                            )
                        except TimeoutError:
                            raise
                        except Exception:
                            pass
                    if slot_val is not None:
                        return _fetch_landed_from_slot(
                            qurl, tx_sig, slot_val, treasury, mint, min_atomic,
                            expected_sender=expected_sender, expected_memo=expected_memo,
                            deadline_mono=deadline_mono,
                        )
                if pst == "pruned_unverified":
                    return False, "history_pruned_unverified", None
            except TimeoutError:
                return False, "verification_timed_out", None
            except Exception as exc:
                if last_err == "transaction not found on Solana Mainnet yet":
                    last_err = str(exc)
    return False, last_err, None


class KeyStore:
    """Thread-safe SQLite store for wallet sessions, API keys, usage, and Mainnet USDC intents."""

    def __init__(self, db_path, daily_limit=DEFAULT_DAILY_LIMIT,
                 rpm_limit=DEFAULT_RPM_LIMIT, rpc_url=None, treasury=None,
                 domain=None, archive_rpc_url=None):
        os.makedirs(os.path.dirname(os.path.abspath(db_path)), exist_ok=True)
        self.db_path = db_path
        self.daily_limit = int(daily_limit)
        self.rpm_limit = int(rpm_limit)
        self.rpc_url = rpc_url or default_mainnet_rpc()
        self.archive_rpc_url = (
            validate_rpc_url(archive_rpc_url) if archive_rpc_url else default_archive_rpc()
        )
        self.treasury = treasury or default_treasury()
        self.domain = (domain or default_siws_domain()).strip().lower() or DEFAULT_SIWS_DOMAIN
        self._lock = threading.Lock()
        self._creates = {}
        self._init_db()

    def _connect(self):
        conn = sqlite3.connect(self.db_path, timeout=10,
                               check_same_thread=False)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_db(self):
        with self._lock:
            with self._connect() as conn:
                conn.execute("PRAGMA journal_mode=WAL")
                conn.execute("BEGIN IMMEDIATE")
                conn.execute("""
                    CREATE TABLE IF NOT EXISTS api_keys (
                        id TEXT PRIMARY KEY,
                        key_hash TEXT UNIQUE NOT NULL,
                        preview TEXT NOT NULL,
                        label TEXT NOT NULL,
                        wallet TEXT,
                        tier TEXT NOT NULL DEFAULT 'free',
                        daily_limit INTEGER NOT NULL,
                        rpm_limit INTEGER NOT NULL,
                        tx_signature TEXT,
                        expires_at TEXT,
                        created_at TEXT NOT NULL,
                        revoked INTEGER NOT NULL DEFAULT 0
                    )
                """)
                # Migrate legacy table columns if missing
                cols = {r["name"] for r in conn.execute("PRAGMA table_info(api_keys)").fetchall()}
                for name, ddl in (
                    ("wallet", "ALTER TABLE api_keys ADD COLUMN wallet TEXT"),
                    ("tier", "ALTER TABLE api_keys ADD COLUMN tier TEXT NOT NULL DEFAULT 'free'"),
                    ("tx_signature", "ALTER TABLE api_keys ADD COLUMN tx_signature TEXT"),
                    ("expires_at", "ALTER TABLE api_keys ADD COLUMN expires_at TEXT"),
                ):
                    if name not in cols:
                        try:
                            conn.execute(ddl)
                        except sqlite3.OperationalError as exc:
                            if "duplicate column name" not in str(exc).lower():
                                raise

                conn.execute("""
                    CREATE TABLE IF NOT EXISTS api_usage_daily (
                        key_id TEXT NOT NULL,
                        day TEXT NOT NULL,
                        requests INTEGER NOT NULL DEFAULT 0,
                        score_calls INTEGER NOT NULL DEFAULT 0,
                        ask_calls INTEGER NOT NULL DEFAULT 0,
                        last_endpoint TEXT,
                        last_used_at TEXT,
                        PRIMARY KEY (key_id, day),
                        FOREIGN KEY (key_id) REFERENCES api_keys(id)
                    )
                """)
                conn.execute("""
                    CREATE TABLE IF NOT EXISTS auth_challenges (
                        nonce TEXT PRIMARY KEY,
                        wallet TEXT NOT NULL,
                        domain TEXT NOT NULL DEFAULT '',
                        message TEXT NOT NULL,
                        expires_at REAL NOT NULL,
                        used INTEGER NOT NULL DEFAULT 0
                    )
                """)
                acols = {r["name"] for r in conn.execute("PRAGMA table_info(auth_challenges)").fetchall()}
                if "domain" not in acols:
                    conn.execute("ALTER TABLE auth_challenges ADD COLUMN domain TEXT NOT NULL DEFAULT ''")
                conn.execute("""
                    CREATE TABLE IF NOT EXISTS wallet_sessions (
                        token_hash TEXT PRIMARY KEY,
                        wallet TEXT NOT NULL,
                        created_at TEXT NOT NULL,
                        expires_at REAL NOT NULL
                    )
                """)
                conn.execute("""
                    CREATE TABLE IF NOT EXISTS billing_intents (
                        id TEXT PRIMARY KEY,
                        wallet TEXT NOT NULL,
                        tier TEXT NOT NULL,
                        label TEXT NOT NULL,
                        amount_atomic INTEGER NOT NULL,
                        usdc_mint TEXT NOT NULL,
                        treasury TEXT NOT NULL,
                        status TEXT NOT NULL DEFAULT 'pending',
                        pending_sig TEXT,
                        tx_blockhash TEXT,
                        last_valid_block_height INTEGER,
                        issued_slot INTEGER,
                        failed_sig TEXT,
                        expired_sig TEXT,
                        abandoned_sig TEXT,
                        client_op_id TEXT,
                        tx_signature TEXT UNIQUE,
                        key_id TEXT,
                        created_at TEXT NOT NULL,
                        confirmed_at TEXT
                    )
                """)
                bcols = {r["name"] for r in conn.execute("PRAGMA table_info(billing_intents)").fetchall()}
                for name, ddl in (
                    ("pending_sig", "ALTER TABLE billing_intents ADD COLUMN pending_sig TEXT"),
                    ("tx_blockhash", "ALTER TABLE billing_intents ADD COLUMN tx_blockhash TEXT"),
                    ("last_valid_block_height", "ALTER TABLE billing_intents ADD COLUMN last_valid_block_height INTEGER"),
                    ("issued_slot", "ALTER TABLE billing_intents ADD COLUMN issued_slot INTEGER"),
                    ("failed_sig", "ALTER TABLE billing_intents ADD COLUMN failed_sig TEXT"),
                    ("expired_sig", "ALTER TABLE billing_intents ADD COLUMN expired_sig TEXT"),
                    ("abandoned_sig", "ALTER TABLE billing_intents ADD COLUMN abandoned_sig TEXT"),
                    ("client_op_id", "ALTER TABLE billing_intents ADD COLUMN client_op_id TEXT"),
                ):
                    if name not in bcols:
                        conn.execute(ddl)
                conn.execute("""
                    CREATE TABLE IF NOT EXISTS blockhash_leases (
                        blockhash TEXT PRIMARY KEY,
                        last_valid_block_height INTEGER NOT NULL,
                        issued_slot INTEGER,
                        recorded_at TEXT NOT NULL
                    )
                """)
                conn.execute("""
                    CREATE TABLE IF NOT EXISTS expiry_scan_progress (
                        tx_sig TEXT NOT NULL,
                        rpc_url TEXT NOT NULL,
                        issued_slot INTEGER NOT NULL,
                        verified_through INTEGER NOT NULL,
                        last_block_slot INTEGER,
                        format_version INTEGER NOT NULL DEFAULT 2,
                        probe_sigs_json TEXT NOT NULL,
                        updated_at TEXT NOT NULL,
                        PRIMARY KEY (tx_sig, rpc_url, issued_slot)
                    )
                """)
                ecols = {r["name"] for r in conn.execute("PRAGMA table_info(expiry_scan_progress)").fetchall()}
                if "last_block_slot" not in ecols:
                    conn.execute("ALTER TABLE expiry_scan_progress ADD COLUMN last_block_slot INTEGER")
                    conn.execute("DELETE FROM expiry_scan_progress")
                if "format_version" not in ecols:
                    conn.execute("ALTER TABLE expiry_scan_progress ADD COLUMN format_version INTEGER NOT NULL DEFAULT 1")
                conn.execute("DELETE FROM expiry_scan_progress WHERE format_version < 2")
                lcols = {r["name"] for r in conn.execute("PRAGMA table_info(blockhash_leases)").fetchall()}
                if "issued_slot" not in lcols:
                    conn.execute("ALTER TABLE blockhash_leases ADD COLUMN issued_slot INTEGER")

    def _allow_create(self, client_ip):
        now = time.monotonic()
        cutoff = now - 3600.0
        hist = [ts for ts in self._creates.get(client_ip, []) if ts > cutoff]
        if len(hist) >= CREATE_PER_HOUR_LIMIT:
            self._creates[client_ip] = hist
            return False
        hist.append(now)
        self._creates[client_ip] = hist
        if len(self._creates) > 2048:
            self._creates = {
                k: v for k, v in self._creates.items()
                if any(t > cutoff for t in v)
            }
        return True

    def _record_dict(self, conn, row, day=None):
        day = day or _utc_day()
        today_row = conn.execute(
            "SELECT requests, score_calls, ask_calls, last_endpoint, last_used_at "
            "FROM api_usage_daily WHERE key_id = ? AND day = ?",
            (row["id"], day),
        ).fetchone()
        totals = conn.execute(
            "SELECT COALESCE(SUM(requests), 0) AS total_requests, "
            "MAX(last_used_at) AS any_last_used "
            "FROM api_usage_daily WHERE key_id = ?",
            (row["id"],),
        ).fetchone()
        req_today = int(today_row["requests"]) if today_row else 0
        limit = int(row["daily_limit"])
        tier_id = (row["tier"] or "free").lower()
        tier_meta = TIERS.get(tier_id, TIERS["free"])
        return {
            "id": row["id"],
            "preview": row["preview"],
            "label": row["label"],
            "wallet": row["wallet"],
            "tier": tier_id,
            "tier_name": tier_meta["name"],
            "daily_limit": limit,
            "rpm_limit": int(row["rpm_limit"]),
            "requests_today": req_today,
            "remaining_today": max(0, limit - req_today),
            "requests_total": int(totals["total_requests"]) if totals else 0,
            "score_calls_today": int(today_row["score_calls"]) if today_row else 0,
            "ask_calls_today": int(today_row["ask_calls"]) if today_row else 0,
            "last_endpoint": today_row["last_endpoint"] if today_row else None,
            "last_used_at": (today_row["last_used_at"] if today_row else None)
                            or (totals["any_last_used"] if totals else None),
            "tx_signature": row["tx_signature"],
            "expires_at": row["expires_at"] if "expires_at" in row.keys() else None,
            "created_at": row["created_at"],
            "revoked": bool(row["revoked"]),
            "day": day,
        }

    # -- wallet SIWS auth -------------------------------------------------
    def create_challenge(self, wallet):
        if not valid_solana_address(wallet):
            return None, "bad_wallet"
        nonce = secrets.token_hex(16)
        issued = _utc_iso()
        expires = time.time() + CHALLENGE_TTL_S
        msg = (
            f"{self.domain} wants you to sign in with your Solana account:\n"
            f"{wallet}\n\n"
            "Sign in to Base Rate Developer Dashboard\n"
            f"Domain: {self.domain}\n"
            f"Nonce: {nonce}\n"
            f"Issued At: {issued}"
        )
        with self._lock:
            with self._connect() as conn:
                conn.execute("DELETE FROM auth_challenges WHERE expires_at < ?",
                             (time.time(),))
                conn.execute(
                    "INSERT INTO auth_challenges (nonce, wallet, domain, message, expires_at, used) "
                    "VALUES (?, ?, ?, ?, ?, 0)",
                    (nonce, wallet, self.domain, msg, expires),
                )
        return {"nonce": nonce, "domain": self.domain, "message": msg, "expires_at": _utc_iso(expires)}, None

    def verify_challenge(self, wallet, nonce, signature_b58):
        if not valid_solana_address(wallet) or not nonce or not signature_b58:
            return None, "bad_request"
        with self._lock:
            with self._connect() as conn:
                row = conn.execute(
                    "SELECT * FROM auth_challenges WHERE nonce = ? AND wallet = ?",
                    (nonce, wallet),
                ).fetchone()
                if row is None or row["used"]:
                    return None, "invalid_challenge"
                row_domain = row["domain"] if "domain" in row.keys() else ""
                lines = row["message"].splitlines()
                if (
                    row_domain != self.domain
                    or not row["message"].startswith(f"{self.domain} wants you to sign in with your Solana account:\n")
                    or f"Domain: {self.domain}" not in lines
                ):
                    return None, "invalid_challenge"
                if time.time() > float(row["expires_at"]):
                    return None, "expired_challenge"
                if not verify_ed25519(wallet, row["message"], signature_b58):
                    return None, "invalid_signature"
                upd = conn.execute(
                    "UPDATE auth_challenges SET used = 1 WHERE nonce = ? AND wallet = ? AND used = 0",
                    (nonce, wallet),
                )
                if upd.rowcount != 1:
                    return None, "invalid_challenge"
                token = "br_sess_" + secrets.token_urlsafe(30)
                th = hash_secret(token)
                now_iso = _utc_iso()
                exp = time.time() + SESSION_TTL_S
                conn.execute("DELETE FROM wallet_sessions WHERE expires_at < ?",
                             (time.time(),))
                conn.execute(
                    "INSERT INTO wallet_sessions (token_hash, wallet, created_at, expires_at) "
                    "VALUES (?, ?, ?, ?)",
                    (th, wallet, now_iso, exp),
                )
        return {"token": token, "wallet": wallet, "expires_at": _utc_iso(exp)}, None

    def authenticate_session(self, token):
        if not token or not isinstance(token, str):
            return None
        th = hash_secret(token.strip())
        with self._lock:
            with self._connect() as conn:
                row = conn.execute(
                    "SELECT wallet, expires_at FROM wallet_sessions WHERE token_hash = ?",
                    (th,),
                ).fetchone()
                if row is None or time.time() > float(row["expires_at"]):
                    return None
                return row["wallet"]

    def revoke_session(self, token):
        if not token or not isinstance(token, str):
            return False
        th = hash_secret(token.strip())
        with self._lock:
            with self._connect() as conn:
                cur = conn.execute(
                    "DELETE FROM wallet_sessions WHERE token_hash = ?",
                    (th,),
                )
                return cur.rowcount > 0

    def _rotate_key_conn(self, conn, wallet, key_id):
        row = conn.execute(
            "SELECT * FROM api_keys WHERE id = ? AND wallet = ?",
            (key_id, wallet),
        ).fetchone()
        if row is None:
            return None, "not_found"
        if row["revoked"]:
            return None, "key_revoked"
        exp = row["expires_at"] if "expires_at" in row.keys() else None
        if exp and exp < _utc_iso():
            return None, "trial_expired"
        raw_key = "br_live_" + secrets.token_urlsafe(24)
        kh = hash_secret(raw_key)
        prev = _preview(raw_key)
        conn.execute(
            "UPDATE api_keys SET key_hash = ?, preview = ? WHERE id = ? AND wallet = ? AND revoked = 0",
            (kh, prev, key_id, wallet),
        )
        updated = conn.execute("SELECT * FROM api_keys WHERE id = ?", (key_id,)).fetchone()
        return {"api_key": raw_key, "record": self._record_dict(conn, updated), "recovered": True}, None

    def rotate_key(self, wallet, key_id):
        """Explicitly rotate an active key's secret for the owning wallet."""
        if not wallet or not key_id:
            return None, "bad_request"
        with self._lock:
            with self._connect() as conn:
                return self._rotate_key_conn(conn, wallet, key_id)

    # -- key CRUD & usage -------------------------------------------------
    def create(self, label="Developer Key", client_ip="local",
               wallet=None, tier="free", tx_signature=None,
               enforce_limit=True, recover=False):
        clean = " ".join(str(label or "").split())[:MAX_LABEL_LEN] or "Developer Key"
        tier_id = tier if tier in TIERS else "free"
        meta = TIERS[tier_id]
        daily = meta["daily_limit"] if wallet or tier_id != "free" else self.daily_limit
        rpm = meta["rpm_limit"] if wallet or tier_id != "free" else self.rpm_limit
        with self._lock:
            if enforce_limit and not self._allow_create(client_ip):
                return None, "rate_limited"
            if wallet and tier_id == "free":
                with self._connect() as conn:
                    active_free = conn.execute(
                        "SELECT COUNT(*) AS n FROM api_keys WHERE wallet = ? AND tier = 'free' AND revoked = 0",
                        (wallet,),
                    ).fetchone()["n"]
                    if active_free >= 3:
                        return None, "max_free_keys"
            if wallet and tier_id == "pro_trial":
                with self._connect() as conn:
                    existing = conn.execute(
                        "SELECT * FROM api_keys WHERE wallet = ? AND tier = 'pro_trial' ORDER BY created_at DESC LIMIT 1",
                        (wallet,),
                    ).fetchone()
                    if existing is not None:
                        if recover and not existing["revoked"]:
                            exp = existing["expires_at"] if "expires_at" in existing.keys() else None
                            if not exp or exp >= _utc_iso():
                                return self._rotate_key_conn(conn, wallet, existing["id"])
                        return None, "trial_used"
            trial_days = meta.get("trial_days")
            expires_iso = _utc_iso(time.time() + int(trial_days) * 86400) if trial_days else None
            raw_key = "br_live_" + secrets.token_urlsafe(24)
            key_id = "key_" + secrets.token_hex(6)
            kh = hash_secret(raw_key)
            prev = _preview(raw_key)
            now_iso = _utc_iso()
            with self._connect() as conn:
                conn.execute(
                    "INSERT INTO api_keys (id, key_hash, preview, label, wallet, tier, "
                    "daily_limit, rpm_limit, tx_signature, expires_at, created_at, revoked) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0)",
                    (key_id, kh, prev, clean, wallet, tier_id, daily, rpm,
                     tx_signature, expires_iso, now_iso),
                )
                row = conn.execute(
                    "SELECT * FROM api_keys WHERE id = ?", (key_id,)
                ).fetchone()
                rec = self._record_dict(conn, row)
            return {"api_key": raw_key, "record": rec}, None

    def list_for_wallet(self, wallet):
        with self._lock:
            with self._connect() as conn:
                rows = conn.execute(
                    "SELECT * FROM api_keys WHERE wallet = ? ORDER BY created_at DESC",
                    (wallet,),
                ).fetchall()
                day = _utc_day()
                return [self._record_dict(conn, r, day) for r in rows]

    def lookup(self, raw_key):
        if not raw_key or not isinstance(raw_key, str):
            return None
        kh = hash_secret(raw_key.strip())
        with self._lock:
            with self._connect() as conn:
                row = conn.execute(
                    "SELECT * FROM api_keys WHERE key_hash = ? AND revoked = 0", (kh,)
                ).fetchone()
                if row is None:
                    return None
                return self._record_dict(conn, row)

    def key_secret_active(self, wallet, key_id, raw_key):
        """True while key_id still uses exactly this secret and remains active."""
        if not wallet or not key_id or not raw_key:
            return False
        kh = hash_secret(str(raw_key).strip())
        with self._lock:
            with self._connect() as conn:
                row = conn.execute(
                    "SELECT key_hash, revoked, expires_at FROM api_keys WHERE id = ? AND wallet = ?",
                    (key_id, wallet),
                ).fetchone()
        if row is None or row["revoked"]:
            return False
        exp = row["expires_at"] if "expires_at" in row.keys() else None
        if exp and exp < _utc_iso():
            return False
        return hmac.compare_digest(str(row["key_hash"]), kh)

    def revoke_by_id(self, wallet, key_id):
        with self._lock:
            with self._connect() as conn:
                row = conn.execute(
                    "SELECT * FROM api_keys WHERE id = ? AND wallet = ?",
                    (key_id, wallet),
                ).fetchone()
                if row is None:
                    return None
                conn.execute(
                    "UPDATE api_keys SET revoked = 1 WHERE id = ?", (row["id"],)
                )
                row = conn.execute(
                    "SELECT * FROM api_keys WHERE id = ?", (row["id"],)
                ).fetchone()
                return self._record_dict(conn, row)

    def revoke(self, raw_key):
        if not raw_key or not isinstance(raw_key, str):
            return None
        kh = hash_secret(raw_key.strip())
        with self._lock:
            with self._connect() as conn:
                row = conn.execute(
                    "SELECT * FROM api_keys WHERE key_hash = ?", (kh,)
                ).fetchone()
                if row is None:
                    return None
                conn.execute(
                    "UPDATE api_keys SET revoked = 1 WHERE id = ?", (row["id"],)
                )
                row = conn.execute(
                    "SELECT * FROM api_keys WHERE id = ?", (row["id"],)
                ).fetchone()
                return self._record_dict(conn, row)

    def _validate_row(self, conn, kh, day, now_iso):
        row = conn.execute(
            "SELECT * FROM api_keys WHERE key_hash = ?", (kh,)
        ).fetchone()
        if row is None:
            return "invalid", None, None
        if row["revoked"]:
            return "revoked", row, self._record_dict(conn, row, day)
        exp = row["expires_at"] if "expires_at" in row.keys() else None
        if exp and exp < now_iso:
            return "expired", row, self._record_dict(conn, row, day)
        cur = conn.execute(
            "SELECT requests FROM api_usage_daily WHERE key_id = ? AND day = ?",
            (row["id"], day),
        ).fetchone()
        used = int(cur["requests"]) if cur else 0
        if used >= int(row["daily_limit"]):
            return "quota", row, self._record_dict(conn, row, day)
        return "ok", row, self._record_dict(conn, row, day)

    def check_access(self, raw_key):
        """Read-only admission check for an API key before consuming minute/daily quota."""
        if not raw_key or not isinstance(raw_key, str):
            return "invalid", None
        kh = hash_secret(raw_key.strip())
        with self._lock:
            now_dt = _utc_now()
            day = now_dt.strftime("%Y-%m-%d")
            now_iso = now_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
            with self._connect() as conn:
                st, _row, rec = self._validate_row(conn, kh, day, now_iso)
                return st, rec

    def record_use(self, raw_key, endpoint):
        if not raw_key or not isinstance(raw_key, str):
            return "invalid", None
        kh = hash_secret(raw_key.strip())
        ep = str(endpoint or "")[:64]
        is_score = 1 if ep in ("/api/score", "/api/pool") else 0
        is_ask = 1 if ep == "/api/ask" else 0
        with self._lock:
            now_dt = _utc_now()
            day = now_dt.strftime("%Y-%m-%d")
            now_iso = now_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
            conn = self._connect()
            try:
                # Serialize admission plus debit in one SQLite write transaction. Separate
                # KeyStore instances (or server processes) sharing this database do not
                # share self._lock, so the write lock is what makes the quota atomic.
                conn.execute("BEGIN IMMEDIATE")
                st, row, rec = self._validate_row(conn, kh, day, now_iso)
                if st != "ok":
                    conn.rollback()
                    return st, rec
                conn.execute(
                    """
                    INSERT INTO api_usage_daily
                        (key_id, day, requests, score_calls, ask_calls, last_endpoint, last_used_at)
                    VALUES (?, ?, 1, ?, ?, ?, ?)
                    ON CONFLICT(key_id, day) DO UPDATE SET
                        requests = requests + 1,
                        score_calls = score_calls + excluded.score_calls,
                        ask_calls = ask_calls + excluded.ask_calls,
                        last_endpoint = excluded.last_endpoint,
                        last_used_at = excluded.last_used_at
                    """,
                    (row["id"], day, is_score, is_ask, ep, now_iso),
                )
                rec = self._record_dict(conn, row, day)
                conn.commit()
                return "ok", rec
            except Exception:
                conn.rollback()
                raise
            finally:
                conn.close()

    # -- Solana Mainnet USDC billing --------------------------------------
    def get_billing_intent(self, wallet, intent_id):
        if not wallet or not intent_id:
            return None
        with self._lock:
            with self._connect() as conn:
                row = conn.execute(
                    "SELECT * FROM billing_intents WHERE id = ? AND wallet = ?",
                    (intent_id, wallet),
                ).fetchone()
                return dict(row) if row is not None else None

    def create_billing_intent(self, wallet, tier, label="Pro Bot Key", client_op_id=None):
        if tier not in ("pro", "enterprise"):
            return None, "bad_tier"
        meta = TIERS[tier]
        clean = " ".join(str(label or "").split())[:MAX_LABEL_LEN] or meta["name"]
        op_id = str(client_op_id or "").strip()[:80] or None
        intent_id = "ord_" + secrets.token_hex(6)
        now_ts = time.time()
        now_iso = _utc_iso(now_ts)
        stale_iso = _utc_iso(now_ts - 180.0)
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                # Release abandoned unsigned checkout reservations older than 3 minutes
                conn.execute(
                    "UPDATE billing_intents SET status = 'expired' "
                    "WHERE wallet = ? AND status = 'pending' AND pending_sig IS NULL AND created_at < ?",
                    (wallet, stale_iso),
                )
                active = conn.execute(
                    "SELECT * FROM billing_intents WHERE wallet = ? AND status = 'pending' "
                    "ORDER BY created_at DESC LIMIT 1",
                    (wallet,),
                ).fetchone()
                if active is not None:
                    conn.commit()
                    if active["pending_sig"]:
                        return {
                            "pending_intent": {
                                "wallet": active["wallet"],
                                "intent_id": active["id"],
                                "tier": active["tier"],
                                "label": active["label"],
                                "tx_signature": active["pending_sig"],
                                "saved_at": active["created_at"],
                            }
                        }, "pending_payment_exists"
                    active_op = active["client_op_id"] if "client_op_id" in active.keys() else None
                    if op_id and active_op and active_op == op_id and active["tier"] == tier:
                        return {
                            "intent_id": active["id"],
                            "wallet": active["wallet"],
                            "tier": active["tier"],
                            "tier_name": meta["name"],
                            "price_usdc": meta["price_usdc"],
                            "amount_atomic": int(active["amount_atomic"]),
                            "usdc_mint": active["usdc_mint"],
                            "decimals": USDC_DECIMALS,
                            "treasury": active["treasury"],
                            "memo": f"baserate:{active['id']}",
                            "daily_limit": meta["daily_limit"],
                            "rpm_limit": meta["rpm_limit"],
                            "recovered_reservation": True,
                        }, None
                    return {
                        "active_intent": {
                            "intent_id": active["id"],
                            "tier": active["tier"],
                            "label": active["label"],
                            "created_at": active["created_at"],
                        }
                    }, "checkout_in_progress"
                conn.execute(
                    "INSERT INTO billing_intents (id, wallet, tier, label, amount_atomic, "
                    "usdc_mint, treasury, status, client_op_id, created_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, 'pending', ?, ?)",
                    (intent_id, wallet, tier, clean, meta["amount_atomic"],
                     USDC_MINT_MAINNET, self.treasury, op_id, now_iso),
                )
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            finally:
                conn.close()
        return {
            "intent_id": intent_id,
            "wallet": wallet,
            "tier": tier,
            "tier_name": meta["name"],
            "price_usdc": meta["price_usdc"],
            "amount_atomic": meta["amount_atomic"],
            "usdc_mint": USDC_MINT_MAINNET,
            "decimals": USDC_DECIMALS,
            "treasury": self.treasury,
            "memo": f"baserate:{intent_id}",
            "daily_limit": meta["daily_limit"],
            "rpm_limit": meta["rpm_limit"],
        }, None

    def cancel_billing_intent(self, wallet, intent_id):
        """Release an unpaid checkout reservation only if no tx signature was bound yet."""
        if not wallet or not intent_id:
            return False
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                res = conn.execute(
                    "UPDATE billing_intents SET status = 'cancelled' "
                    "WHERE id = ? AND wallet = ? AND status = 'pending' "
                    "AND pending_sig IS NULL",
                    (intent_id, wallet),
                )
                conn.commit()
                return res.rowcount > 0
            except Exception:
                conn.rollback()
                raise
            finally:
                conn.close()

    def abandon_pruned_intent(self, wallet, intent_id, tx_signature):
        """Release a bound intent only after proving all RPCs pruned past issued_slot post-expiry."""
        sig = (tx_signature or "").strip()
        if not wallet or not intent_id or not sig:
            return False, "bad_request"
        with self._lock:
            with self._connect() as conn:
                intent = conn.execute(
                    "SELECT * FROM billing_intents WHERE id = ? AND wallet = ?",
                    (intent_id, wallet),
                ).fetchone()
        if intent is None:
            return False, "cannot_abandon"
        abandoned_sig = intent["abandoned_sig"] if "abandoned_sig" in intent.keys() else None
        if intent["status"] == "abandoned" and (abandoned_sig or "") == sig:
            return True, None
        if intent["status"] != "pending" or (intent["pending_sig"] or "") != sig:
            return False, "cannot_abandon"
        bound_height = intent["last_valid_block_height"]
        bound_slot = intent["issued_slot"] if "issued_slot" in intent.keys() else None
        if bound_height is None or bound_slot is None:
            return False, "abandon_not_eligible"
        try:
            pst, _ = _probe_pruned_unverified(
                self.archive_rpc_url, self.rpc_url, sig,
                int(bound_height), int(bound_slot),
            )
        except TimeoutError:
            return False, "verification_timed_out"
        except Exception as exc:
            return False, str(exc) or "abandon_check_failed"
        if pst == "found":
            return False, "transaction_found_confirm_instead"
        if pst != "pruned_unverified":
            return False, "abandon_not_eligible"
        budget = _remaining_budget()
        if budget is not None and budget <= 0:
            return False, "verification_timed_out"
        if budget is None:
            self._lock.acquire()
            lock_timeout = 10
        elif not self._lock.acquire(timeout=budget):
            return False, "verification_timed_out"
        else:
            lock_timeout = max(0.01, min(10, budget))
        try:
            conn = sqlite3.connect(self.db_path, timeout=lock_timeout, check_same_thread=False)
            conn.row_factory = sqlite3.Row
            try:
                conn.execute("BEGIN IMMEDIATE")
                res = conn.execute(
                    "UPDATE billing_intents SET status = 'abandoned', abandoned_sig = ?, "
                    "pending_sig = NULL "
                    "WHERE id = ? AND wallet = ? AND status = 'pending' AND pending_sig = ?",
                    (sig, intent_id, wallet, sig),
                )
                conn.commit()
                if res.rowcount != 1:
                    return False, "cannot_abandon"
                return True, None
            except sqlite3.OperationalError as exc:
                conn.rollback()
                if "locked" in str(exc).lower() and budget is not None:
                    return False, "verification_timed_out"
                raise
            except Exception:
                conn.rollback()
                raise
            finally:
                conn.close()
        finally:
            self._lock.release()

    def _recover_confirmed_intent(self, conn, wallet, intent, sig, info=None):
        """Rotate and return a fresh secret for an already-confirmed intent on retry."""
        if (intent["tx_signature"] or "") != sig:
            return None, "already_confirmed"
        key_id = intent["key_id"]
        row = conn.execute(
            "SELECT * FROM api_keys WHERE id = ? AND wallet = ?",
            (key_id, wallet),
        ).fetchone()
        if row is None:
            return None, "already_confirmed"
        if row["revoked"]:
            return None, "key_revoked"
        raw_key = "br_live_" + secrets.token_urlsafe(24)
        kh = hash_secret(raw_key)
        prev = _preview(raw_key)
        conn.execute(
            "UPDATE api_keys SET key_hash = ?, preview = ? WHERE id = ? AND wallet = ? AND revoked = 0",
            (kh, prev, key_id, wallet),
        )
        updated = conn.execute("SELECT * FROM api_keys WHERE id = ?", (key_id,)).fetchone()
        return {
            "api_key": raw_key,
            "record": self._record_dict(conn, updated),
            "tx_signature": sig,
            "on_chain": info,
            "recovered": True,
        }, None

    def record_blockhash_height(self, blockhash, last_valid_block_height, issued_slot=None):
        """Record the Solana RPC-issued validity height and slot for a server-issued blockhash."""
        if not blockhash or last_valid_block_height is None or issued_slot is None:
            raise ValueError("blockhash lease requires blockhash, validity height, and issued slot")
        with self._lock:
            with self._connect() as conn:
                conn.execute(
                    "INSERT INTO blockhash_leases (blockhash, last_valid_block_height, issued_slot, recorded_at) "
                    "VALUES (?, ?, ?, ?) "
                    "ON CONFLICT(blockhash) DO UPDATE SET "
                    "last_valid_block_height = excluded.last_valid_block_height, "
                    "issued_slot = CASE WHEN issued_slot IS NULL THEN excluded.issued_slot "
                    "ELSE MIN(issued_slot, excluded.issued_slot) END, "
                    "recorded_at = excluded.recorded_at",
                    (str(blockhash), int(last_valid_block_height), int(issued_slot), _utc_iso()),
                )
                cutoff = _utc_iso(time.time() - 86400)
                conn.execute(
                    "DELETE FROM blockhash_leases WHERE blockhash IN ("
                    "SELECT blockhash FROM blockhash_leases WHERE recorded_at < ? LIMIT 200"
                    ")",
                    (cutoff,),
                )

    def record_pending_tx(self, wallet, intent_id, tx_sig, tx_blockhash):
        """Durably bind one unresolved signed transaction signature and tracked blockhash to a pending intent."""
        if not wallet or not intent_id or not tx_sig or not tx_blockhash:
            return None, "bad_request"
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                intent = conn.execute(
                    "SELECT * FROM billing_intents WHERE id = ? AND wallet = ?",
                    (intent_id, wallet),
                ).fetchone()
                if intent is None:
                    conn.rollback()
                    return None, "unknown_intent"
                if intent["status"] == "confirmed":
                    conn.rollback()
                    return None, "already_confirmed"
                if intent["status"] != "pending":
                    conn.rollback()
                    return None, "checkout_expired_or_cancelled"
                replay = conn.execute(
                    "SELECT id FROM billing_intents WHERE tx_signature = ?", (tx_sig,)
                ).fetchone()
                if replay is not None:
                    conn.rollback()
                    return None, "signature_already_used"
                if (intent["failed_sig"] or "") == tx_sig:
                    conn.rollback()
                    return None, "signature_failed_on_chain"
                existing_sig = intent["pending_sig"] or ""
                if existing_sig:
                    if existing_sig == tx_sig:
                        conn.commit()
                        return {
                            "intent_id": intent_id,
                            "tier": intent["tier"],
                            "tx_signature": tx_sig,
                            "label": intent["label"],
                            "saved_at": intent["created_at"],
                            "resubmitted": True,
                        }, None
                    conn.rollback()
                    return None, "pending_signature_exists"
                lease = conn.execute(
                    "SELECT last_valid_block_height, issued_slot FROM blockhash_leases WHERE blockhash = ?",
                    (tx_blockhash,),
                ).fetchone()
                if lease is None or lease["last_valid_block_height"] is None or lease["issued_slot"] is None:
                    conn.rollback()
                    return None, "unknown_blockhash"
                lvbh = int(lease["last_valid_block_height"])
                islot = int(lease["issued_slot"])
                upd = conn.execute(
                    "UPDATE billing_intents SET pending_sig = ?, tx_blockhash = ?, "
                    "last_valid_block_height = ?, issued_slot = ? "
                    "WHERE id = ? AND wallet = ? AND status = 'pending' AND pending_sig IS NULL",
                    (tx_sig, tx_blockhash, lvbh, islot, intent_id, wallet),
                )
                if upd.rowcount != 1:
                    conn.rollback()
                    return None, "checkout_expired_or_conflict"
                conn.commit()
                return {
                    "intent_id": intent_id,
                    "tier": intent["tier"],
                    "tx_signature": tx_sig,
                    "label": intent["label"],
                    "saved_at": intent["created_at"],
                }, None
            except Exception:
                conn.rollback()
                raise
            finally:
                conn.close()

    def release_pending_tx(self, wallet, intent_id, tx_sig):
        """Clear a pre-broadcast binding after a definitive preflight rejection."""
        sig = (tx_sig or "").strip()
        if not wallet or not intent_id or not sig:
            return False
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                upd = conn.execute(
                    "UPDATE billing_intents SET pending_sig = NULL, tx_blockhash = NULL, "
                    "last_valid_block_height = NULL, issued_slot = NULL "
                    "WHERE id = ? AND wallet = ? AND status = 'pending' AND pending_sig = ?",
                    (intent_id, wallet, sig),
                )
                conn.commit()
                return upd.rowcount == 1
            except Exception:
                conn.rollback()
                raise
            finally:
                conn.close()

    @staticmethod
    def _rpc_checkpoint_id(rpc_url):
        return hash_secret(str(rpc_url or ""))[:24]

    def get_expiry_scan_progress(self, tx_sig, rpc_url, issued_slot):
        rpc_id = self._rpc_checkpoint_id(rpc_url)
        with self._lock:
            with self._connect() as conn:
                row = conn.execute(
                    "SELECT verified_through, last_block_slot, format_version, probe_sigs_json "
                    "FROM expiry_scan_progress "
                    "WHERE tx_sig = ? AND rpc_url = ? AND issued_slot = ?",
                    (tx_sig, rpc_id, int(issued_slot)),
                ).fetchone()
        if row is None or int(row["format_version"] or 0) < 2:
            return None
        try:
            probes = json.loads(row["probe_sigs_json"] or "[]")
        except Exception:
            probes = []
        lbs = row["last_block_slot"] if "last_block_slot" in row.keys() else None
        return (
            int(row["verified_through"]),
            [str(p) for p in probes if p],
            int(lbs) if lbs is not None else None,
        )

    def save_expiry_scan_progress(self, tx_sig, rpc_url, issued_slot, verified_through,
                                  probe_sigs, last_block_slot=None):
        rpc_id = self._rpc_checkpoint_id(rpc_url)
        with self._lock:
            with self._connect() as conn:
                conn.execute(
                    "INSERT OR REPLACE INTO expiry_scan_progress "
                    "(tx_sig, rpc_url, issued_slot, verified_through, last_block_slot, format_version, probe_sigs_json, updated_at) "
                    "VALUES (?, ?, ?, ?, ?, 2, ?, ?)",
                    (
                        tx_sig,
                        rpc_id,
                        int(issued_slot),
                        int(verified_through),
                        int(last_block_slot) if last_block_slot is not None else None,
                        json.dumps(list(probe_sigs)),
                        _utc_iso(),
                    ),
                )

    def clear_expiry_scan_progress(self, tx_sig, rpc_url, issued_slot):
        rpc_id = self._rpc_checkpoint_id(rpc_url)
        with self._lock:
            with self._connect() as conn:
                conn.execute(
                    "DELETE FROM expiry_scan_progress "
                    "WHERE tx_sig = ? AND rpc_url = ? AND issued_slot = ?",
                    (tx_sig, rpc_id, int(issued_slot)),
                )

    def list_pending_intents(self, wallet):
        if not wallet:
            return []
        with self._lock:
            with self._connect() as conn:
                rows = conn.execute(
                    "SELECT id, wallet, tier, label, pending_sig, created_at "
                    "FROM billing_intents "
                    "WHERE wallet = ? AND status = 'pending' AND pending_sig IS NOT NULL "
                    "ORDER BY created_at DESC LIMIT 10",
                    (wallet,),
                ).fetchall()
        return [
            {
                "wallet": r["wallet"],
                "intent_id": r["id"],
                "tier": r["tier"],
                "label": r["label"],
                "tx_signature": r["pending_sig"],
                "saved_at": r["created_at"],
            }
            for r in rows
        ]

    def confirm_billing_intent(self, wallet, intent_id, tx_signature,
                               rotate=False, last_valid_block_height=None):
        del last_valid_block_height  # Always use server-recorded tx_blockhash instead
        sig = (tx_signature or "").strip()
        if not sig or len(sig) < 40 or len(sig) > 100:
            return None, "bad_signature"
        with self._lock:
            with self._connect() as conn:
                intent = conn.execute(
                    "SELECT * FROM billing_intents WHERE id = ? AND wallet = ?",
                    (intent_id, wallet),
                ).fetchone()
                if intent is None:
                    return None, "unknown_intent"
                if intent["status"] == "confirmed":
                    if rotate:
                        return self._recover_confirmed_intent(conn, wallet, intent, sig)
                    return None, "already_confirmed"
                exp_sig = intent["expired_sig"] if "expired_sig" in intent.keys() else None
                failed_sig = intent["failed_sig"] if "failed_sig" in intent.keys() else None
                status = intent["status"]
                released_unsigned = (
                    status in ("cancelled", "expired")
                    and not (intent["pending_sig"] or "")
                    and not exp_sig
                    and not (intent["tx_signature"] or "")
                )
                if failed_sig and failed_sig == sig:
                    return None, "signature_failed_on_chain"
                if status == "expired":
                    if exp_sig and exp_sig == sig:
                        return None, "transaction_expired_unlanded"
                    if not released_unsigned:
                        return None, "checkout_expired_or_cancelled"
                elif status == "cancelled":
                    if not released_unsigned:
                        return None, "checkout_expired_or_cancelled"
                abandoned_sig = intent["abandoned_sig"] if "abandoned_sig" in intent.keys() else None
                if status == "abandoned":
                    if (abandoned_sig or "") != sig:
                        return None, "checkout_expired_or_cancelled"
                elif status not in ("pending", "cancelled", "expired"):
                    return None, "checkout_expired_or_cancelled"
                replay = conn.execute(
                    "SELECT id FROM billing_intents WHERE tx_signature = ?", (sig,)
                ).fetchone()
                if replay is not None:
                    return None, "signature_already_used"
                if intent["pending_sig"] and intent["pending_sig"] != sig:
                    return None, "pending_signature_exists"

        bound_bh = None
        bound_height = None
        bound_slot = None
        bound_sig = intent["pending_sig"] or (intent["abandoned_sig"] if "abandoned_sig" in intent.keys() else None)
        if (bound_sig or "") == sig and intent["tx_blockhash"]:
            bound_bh = intent["tx_blockhash"]
            bound_height = intent["last_valid_block_height"]
            bound_slot = intent["issued_slot"] if "issued_slot" in intent.keys() else None

        # Verify on-chain outside SQLite lock
        ok, err, info = verify_usdc_transfer(
            self.rpc_url,
            sig,
            intent["treasury"],
            intent["usdc_mint"],
            int(intent["amount_atomic"]),
            expected_sender=wallet,
            expected_memo=f"baserate:{intent_id}",
            tx_blockhash=bound_bh,
            blockhash_valid_height=bound_height,
            issued_slot=bound_slot,
            archive_rpc_url=self.archive_rpc_url,
            scan_store=self,
        )
        if not ok:
            if _is_terminal_non_payment(err):
                with self._lock:
                    with self._connect() as conn:
                        if err == "transaction_expired_unlanded":
                            conn.execute(
                                "UPDATE billing_intents SET status = 'expired', expired_sig = ?, "
                                "pending_sig = NULL, tx_blockhash = NULL, "
                                "last_valid_block_height = NULL, issued_slot = NULL "
                                "WHERE id = ? AND wallet = ? "
                                "AND ((status = 'pending' AND pending_sig = ?) OR (status = 'abandoned' AND abandoned_sig = ?))",
                                (sig, intent_id, wallet, sig, sig),
                            )
                        else:
                            conn.execute(
                                "UPDATE billing_intents SET failed_sig = ?, "
                                "status = CASE WHEN pending_sig = ? OR abandoned_sig = ? THEN 'failed' ELSE status END, "
                                "pending_sig = CASE WHEN pending_sig = ? THEN NULL ELSE pending_sig END, "
                                "tx_blockhash = CASE WHEN pending_sig = ? OR abandoned_sig = ? THEN NULL ELSE tx_blockhash END, "
                                "last_valid_block_height = CASE WHEN pending_sig = ? OR abandoned_sig = ? THEN NULL ELSE last_valid_block_height END, "
                                "issued_slot = CASE WHEN pending_sig = ? OR abandoned_sig = ? THEN NULL ELSE issued_slot END "
                                "WHERE id = ? AND wallet = ? AND status IN ('pending', 'abandoned')",
                                (sig, sig, sig, sig, sig, sig, sig, sig, sig, sig, intent_id, wallet),
                            )
            return None, err or "verification_failed"

        tier_id = intent["tier"] if intent["tier"] in TIERS else "pro"
        meta = TIERS[tier_id]
        clean_label = " ".join(str(intent["label"] or "").split())[:MAX_LABEL_LEN] or meta["name"]
        raw_key = "br_live_" + secrets.token_urlsafe(24)
        key_id = "key_" + secrets.token_hex(6)
        kh = hash_secret(raw_key)
        prev = _preview(raw_key)
        now_iso = _utc_iso()

        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                cur_intent = conn.execute(
                    "SELECT * FROM billing_intents WHERE id = ? AND wallet = ?",
                    (intent_id, wallet),
                ).fetchone()
                if cur_intent is None:
                    conn.rollback()
                    return None, "unknown_intent"
                if cur_intent["status"] == "confirmed":
                    # A concurrent confirmation already committed this intent; do not rotate
                    # or invalidate the secret returned to the winning request.
                    conn.rollback()
                    return None, "already_confirmed"
                if cur_intent["pending_sig"] and cur_intent["pending_sig"] != sig:
                    conn.rollback()
                    return None, "pending_signature_exists"
                claim = conn.execute(
                    "UPDATE billing_intents SET status = 'confirmed', "
                    "tx_signature = ?, key_id = ?, confirmed_at = ? "
                    "WHERE id = ? AND wallet = ? AND ("
                    "(status = 'pending' AND (pending_sig IS NULL OR pending_sig = ?)) "
                    "OR (status = 'abandoned' AND abandoned_sig = ? AND tx_signature IS NULL) "
                    "OR (status IN ('cancelled', 'expired') AND pending_sig IS NULL "
                    "AND expired_sig IS NULL AND (failed_sig IS NULL OR failed_sig != ?) "
                    "AND tx_signature IS NULL)"
                    ")",
                    (sig, key_id, now_iso, intent_id, wallet, sig, sig, sig),
                )
                if claim.rowcount != 1:
                    conn.rollback()
                    again = conn.execute(
                        "SELECT status, pending_sig FROM billing_intents WHERE id = ? AND wallet = ?",
                        (intent_id, wallet),
                    ).fetchone()
                    if again and again["pending_sig"] and again["pending_sig"] != sig and again["status"] == "pending":
                        return None, "pending_signature_exists"
                    return None, "already_confirmed"
                conn.execute(
                    "INSERT INTO api_keys (id, key_hash, preview, label, wallet, tier, "
                    "daily_limit, rpm_limit, tx_signature, expires_at, created_at, revoked) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?, 0)",
                    (key_id, kh, prev, clean_label, wallet, tier_id,
                     meta["daily_limit"], meta["rpm_limit"], sig, now_iso),
                )
                row = conn.execute("SELECT * FROM api_keys WHERE id = ?", (key_id,)).fetchone()
                rec = self._record_dict(conn, row)
                conn.commit()
                return {"api_key": raw_key, "record": rec, "tx_signature": sig, "on_chain": info}, None
            except sqlite3.IntegrityError:
                conn.rollback()
                return None, "signature_already_used"
            except Exception:
                conn.rollback()
                raise
            finally:
                conn.close()

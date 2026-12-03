#!/usr/bin/env python3
"""Solana devnet Memo sender for the Base Rate forward logger.

Builds, signs, and submits a transaction whose only instruction is a Memo
program write, using the `solders` library and the public devnet JSON-RPC.
The memo content is "baserate:<model>:<sha256-hex>" - the SHA-256 of the
canonical prediction JSON, committed before the outcomes exist.

Key handling: the keypair is read from a local JSON file (never printed,
never committed). Requires `solders` (pip install solders).
"""

import base64
import json
import time
import urllib.request

from solders.instruction import Instruction
from solders.hash import Hash
from solders.keypair import Keypair
from solders.pubkey import Pubkey
from solders.transaction import Transaction

MEMO_PROGRAM = Pubkey.from_string("MemoSq4gqABAXKb96qnH8TysNcWxMyWCqXgDLGmfcHr")
DEVNET_RPC = "https://api.devnet.solana.com"


def rpc(method: str, params: list, url: str = DEVNET_RPC, retries: int = 3):
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": method,
                       "params": params}).encode()
    last = None
    for attempt in range(retries):
        req = urllib.request.Request(url, data=body,
                                     headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                return json.loads(r.read())
        except Exception as e:  # transient RPC errors / rate limits
            last = e
            time.sleep(3 * (attempt + 1))
    raise RuntimeError(f"rpc {method} failed: {last}")


def load_keypair(path: str) -> Keypair:
    with open(path) as f:
        return Keypair.from_json(f.read())


def send_memo(keypair: Keypair, text: str) -> str:
    """Send one memo. Returns the transaction signature (base58)."""
    blockhash_resp = rpc("getLatestBlockhash", [{"commitment": "finalized"}])
    bh = Hash.from_string(blockhash_resp["result"]["value"]["blockhash"])
    ix = Instruction(MEMO_PROGRAM, text.encode("utf-8"), [])
    tx = Transaction.new_signed_with_payer([ix], keypair.pubkey(), [keypair], bh)
    tx_b64 = base64.b64encode(bytes(tx)).decode()
    resp = rpc("sendTransaction", [tx_b64, {"encoding": "base64",
                                             "skipPreflight": False,
                                             "maxRetries": 3}])
    if "error" in resp:
        raise RuntimeError(f"sendTransaction error: {resp['error']}")
    return resp["result"]


def confirm(signature: str, tries: int = 20, delay: float = 3.0) -> bool:
    for _ in range(tries):
        r = rpc("getSignatureStatuses", [[signature]])
        val = r["result"]["value"][0]
        if val is not None:
            if val.get("confirmationStatus") in ("confirmed", "finalized"):
                return True
            if val.get("err") is not None:
                return False
        time.sleep(delay)
    return False


def memo_content_from_tx(signature: str) -> str | None:
    """Verify a signature on devnet: return the memo text it carried."""
    r = rpc("getTransaction", [signature, {"encoding": "json",
                                            "commitment": "confirmed",
                                            "maxSupportedTransactionVersion": 0}])
    tx = r.get("result")
    if not tx:
        return None
    keys = tx["transaction"]["message"]["accountKeys"]
    for ix in tx["transaction"]["message"]["instructions"]:
        pid = keys[ix["programIdIndex"]]
        if pid == str(MEMO_PROGRAM):
            data = ix.get("data", "")
            try:
                return base64.b64decode(data).decode("utf-8")
            except Exception:
                return data
    return None


def fund_if_needed(keypair: Keypair, min_lamports: int = 100000,
                   from_keypair_path: str | None = None,
                   amount: int = 500000000) -> int:
    """Fund the logger keypair from another local devnet wallet if it is empty.

    The public devnet RPC faucet is closed (HTTP 410) and the web faucets
    require a human captcha, so an existing project devnet wallet on the same
    host is the documented fallback funding source.
    """
    bal = rpc("getBalance", [str(keypair.pubkey())])["result"]["value"]
    if bal >= min_lamports:
        return bal
    if not from_keypair_path:
        raise RuntimeError("logger keypair is unfunded and no source wallet given")
    with open(from_keypair_path) as f:
        raw = json.load(f)
    src = Keypair.from_bytes(bytes(raw))
    from solders.system_program import transfer as sys_transfer, TransferParams
    ix = sys_transfer(TransferParams(from_pubkey=src.pubkey(), to_pubkey=keypair.pubkey(), lamports=amount))
    bh = Hash.from_string(rpc("getLatestBlockhash", [{"commitment": "finalized"}])["result"]["value"]["blockhash"])
    tx = Transaction.new_signed_with_payer([ix], src.pubkey(), [src], bh)
    tx_b64 = base64.b64encode(bytes(tx)).decode()
    resp = rpc("sendTransaction", [tx_b64, {"encoding": "base64",
                                             "skipPreflight": False}])
    if "error" in resp:
        raise RuntimeError(f"fund transfer failed: {resp['error']}")
    sig = resp["result"]
    for _ in range(20):
        time.sleep(3)
        r = rpc("getSignatureStatuses", [[sig]])["result"]["value"][0]
        if r and r.get("confirmationStatus") in ("confirmed", "finalized"):
            return rpc("getBalance", [str(keypair.pubkey())])["result"]["value"]
    raise RuntimeError("fund transfer did not confirm in time")

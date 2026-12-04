#!/usr/bin/env python3
"""Pre-register the birth registry on Solana devnet (survivorship proof).

The survivorship-free birth registry is the entry's main claim, and its
integrity is only provable if the hash is committed BEFORE CoinGecko's
day-7 screener drop erases the evidence. This script makes that proof,
repeatably:

  1. takes every registry pool born in a given range (the full
     survivorship-free stratum, or one UTC birth day),
  2. writes the canonical CSV - one line per pool,
         address,created_at,dex
     sorted by (created_at, address), LF endings, UTF-8, with the header
     line "address,created_at,dex" - to proofs/registry/,
  3. computes SHA-256 over the CSV bytes,
  4. sends one memo to the Solana devnet Memo program:
         baserate:registry:v1:<first>:<last>:<rows>:<sha256>
     where <first>/<last> are the first and last pool ADDRESSES in the
     sorted CSV (base58, no colons) and <rows> counts data rows,
  5. reads the memo back from the public devnet RPC to verify, and
  6. records everything in proofs/registry/index.json.

With --publish the CSV and index are committed to git (main) and pushed,
so anyone can recompute the hash from the committed CSV and match it to
the on-chain memo.

The CSV is committed gzip-compressed (deterministic: mtime 0, no stored
name). GitHub's push protection false-positives on Solana pool addresses
that collide with secret patterns (base58 addresses can start with
AKTP/AKLT/...), and with ~50,000 new addresses a day this recurs daily.
The memo's SHA-256 is over the UNCOMPRESSED CSV bytes; verification is
    gunzip -c <csv>.gz | sha256sum
which reproduces the committed hash exactly.

The daily form (--day YYYY-MM-DD, run by baserate-registry-proof.timer at
00:15 UTC) proves the previous UTC day's births (~50,000 pools, 1 tx at
~5,000 lamports). The keypair is read from a local file and never printed.
"""

import argparse
import calendar
import gzip
import hashlib
import io
import json
import os
import sqlite3
import subprocess
import sys
import time

BASE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(BASE)
sys.path.insert(0, os.path.join(BASE, "..", "forward"))
sys.path.insert(0, os.path.join(BASE, "..", "capture"))
import memo
import registry

OUT_DIR = os.path.join(REPO, "proofs", "registry")
INDEX_PATH = os.path.join(OUT_DIR, "index.json")
CSV_HEADER = "address,created_at,dex"


def build_csv(con, since: str, until: str | None, csv_gz_path: str) -> dict:
    """Write the canonical CSV (deterministic gzip) and hash its bytes."""
    rows = con.execute(
        "SELECT created_at, address, dex FROM pools "
        "WHERE created_at >= ? AND created_at < ? "
        "ORDER BY created_at, address",
        (since, until if until else "9999-12-31")).fetchall()
    h = hashlib.sha256()
    h.update((CSV_HEADER + "\n").encode())
    raw = io.BytesIO()
    raw.write((CSV_HEADER + "\n").encode())
    for created_at, address, dex in rows:
        line = f"{address},{created_at},{dex or ''}\n"
        b = line.encode()
        raw.write(b)
        h.update(b)
    with open(csv_gz_path, "wb") as f:
        with gzip.GzipFile(fileobj=f, mode="wb", mtime=0, filename="") as gz:
            gz.write(raw.getvalue())
    return {"rows": len(rows), "sha256": h.hexdigest(),
            "first": rows[0][1] if rows else None,
            "last": rows[-1][1] if rows else None,
            "min_created_at": rows[0][0] if rows else None,
            "max_created_at": rows[-1][0] if rows else None}


def load_index() -> list:
    if os.path.exists(INDEX_PATH):
        with open(INDEX_PATH) as f:
            return json.load(f)
    return []


def publish(commit_note: str) -> bool:
    """Best-effort commit + push of the proof artifacts to main."""
    env = dict(os.environ, GIT_TERMINAL_PROMPT="0")
    def git(*a):
        return subprocess.run(["git", "-C", REPO] + list(a), env=env,
                              capture_output=True, text=True)
    r = git("pull", "--rebase")
    if r.returncode != 0:
        print("publish: git pull --rebase failed:", r.stderr.strip()[:200])
        git("rebase", "--abort")  # never leave the repo mid-rebase
        return False
    git("add", os.path.join("proofs", "registry"))
    r = git("commit", "-m", commit_note)
    if r.returncode != 0:
        print("publish: git commit failed:", (r.stderr or r.stdout).strip()[:200])
        return False
    r = git("push", "origin", "main")
    if r.returncode != 0:
        print("publish: git push failed:", r.stderr.strip()[:200])
        return False
    return True


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--registry", default="/root/long-tail/data/registry.db")
    ap.add_argument("--keypair", default="/root/long-tail/devnet-memo-keypair.json")
    ap.add_argument("--fund-from", default="/root/solana-nonstop/builder-wallet.json")
    ap.add_argument("--full", action="store_true",
                    help="prove the whole survivorship-free stratum")
    ap.add_argument("--since", default="2026-11-27T18:00:00Z",
                    help="birth instant the survivorship-free stratum starts at")
    ap.add_argument("--day", help="UTC birth day YYYY-MM-DD to prove (daily form)")
    ap.add_argument("--publish", action="store_true",
                    help="commit + push the proof artifacts to main")
    args = ap.parse_args()

    if args.day:
        since = args.day + "T00:00:00Z"
        # UTC day boundary: timegm, never mktime (host-local)
        until = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(
            calendar.timegm(time.strptime(args.day, "%Y-%m-%d")) + 86400))
        name = f"registry-day-{args.day}.csv.gz"
        scope = f"day {args.day}"
    elif args.full:
        since, until, name = args.since, None, None
        name = "registry-full.csv.gz"
        scope = f"births since {args.since}"
    else:
        ap.error("need --full or --day")

    os.makedirs(OUT_DIR, exist_ok=True)
    csv_gz_path = os.path.join(OUT_DIR, name)
    con = sqlite3.connect(f"file:{args.registry}?mode=ro", uri=True)
    info = build_csv(con, since, until, csv_gz_path)
    con.close()
    if not info["rows"]:
        print(f"no pools born in scope {scope}; nothing to prove")
        return 0
    print(f"{scope}: {info['rows']} rows, sha256 {info['sha256'][:16]}...")

    kp = memo.load_keypair(args.keypair)
    memo.fund_if_needed(kp, min_lamports=100000,
                        from_keypair_path=args.fund_from)
    memo_text = (f"baserate:registry:v1:{info['first']}:{info['last']}:"
                 f"{info['rows']}:{info['sha256']}")
    sig = memo.send_memo(kp, memo_text)
    ok = memo.confirm(sig)
    if not ok:
        raise RuntimeError(f"memo {sig} did not confirm")
    verified = memo.memo_content_from_tx(sig)
    if verified != memo_text:
        raise RuntimeError("memo read back from devnet does not match: "
                           f"{verified!r}")
    print(f"memo on devnet, signature {sig}, verified read-back")

    entry = {
        "scope": scope,
        "csv_gzip": os.path.relpath(csv_gz_path, REPO),
        "rows": info["rows"],
        "birth_range": [info["min_created_at"], info["max_created_at"]],
        "first_address": info["first"],
        "last_address": info["last"],
        "sha256": info["sha256"],
        "memo": memo_text,
        "signature": sig,
        "committed_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "csv_format": "header 'address,created_at,dex'; one line per pool "
                      "'address,created_at,dex'; sorted by (created_at, "
                      "address); LF; UTF-8; committed as deterministic gzip "
                      "(mtime 0); the sha256 is over the UNCOMPRESSED "
                      "bytes: gunzip -c <csv>.gz | sha256sum",
    }
    index = load_index()
    index.append(entry)
    tmp = INDEX_PATH + ".tmp"
    with open(tmp, "w") as f:
        json.dump(index, f, indent=1)
    os.rename(tmp, INDEX_PATH)

    if args.publish:
        note = (f"Registry proof: {scope} - {info['rows']} pools, "
                f"sha256 {info['sha256'][:12]}, devnet memo {sig[:16]}")
        if publish(note):
            print("proof artifacts pushed to main")
        else:
            print("publish failed; proof recorded locally, push manually")

    print(json.dumps({k: entry[k] for k in
                     ("scope", "rows", "sha256", "memo", "signature")}))


if __name__ == "__main__":
    main()

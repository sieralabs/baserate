#!/usr/bin/env python3
"""Solana Actions (blinks) for the Base Rate card.

This module only formats the existing web card in the Solana Actions
contract and resolves a token mint to the pool the card already scores.
The odds themselves still come from CardService and the lookalike engine.
"""

import sqlite3

from live import ADDRESS_RE

ACTION_VERSION = "2.4"
CHAIN_ID = "solana:5eykt4UsFv8P8NJdTREpY1vzqKqZKvdp"
MINT_PATTERN = r"^[1-9A-HJ-NP-Za-km-z]{32,44}$"
TOKEN_PREFIXES = ("solana_", "solana:")

ACTION_HEADERS = [
    ("Access-Control-Allow-Origin", "*"),
    ("Access-Control-Allow-Methods", "GET, POST, OPTIONS"),
    ("Access-Control-Allow-Headers",
     "Content-Type, x-blockchain-ids, x-action-version"),
    ("Access-Control-Expose-Headers", "x-blockchain-ids, x-action-version, Retry-After"),
    ("x-blockchain-ids", CHAIN_ID),
    ("x-action-version", ACTION_VERSION),
]


def actions_json():
    """Map shareable /blink URLs and their API form for blink clients."""
    return {"rules": [
        {"pathPattern": "/blink", "apiPath": "/api/blink"},
        {"pathPattern": "/blink/*", "apiPath": "/api/blink/*"},
        {"pathPattern": "/blink/**", "apiPath": "/api/blink/**"},
        {"pathPattern": "/api/blink", "apiPath": "/api/blink"},
        {"pathPattern": "/api/blink/**", "apiPath": "/api/blink/**"},
    ]}


def valid_address(value):
    return isinstance(value, str) and bool(ADDRESS_RE.match(value.strip()))


def error_body(message):
    """HTTP errors follow the spec's ActionError shape directly."""
    return {"message": message}


def _mint_parameter():
    return {
        "type": "text",
        "name": "mint",
        "label": "Paste the token mint address",
        "required": True,
        "pattern": MINT_PATTERN,
        "patternDescription":
            "A Solana mint address is 32-44 base58 characters",
    }


def metadata(base, mint=None, summary=None):
    """Action GET metadata. A prefilled mint also gets a one-click action."""
    base = base.rstrip("/")
    api = f"{base}/api/blink"
    actions = []
    if mint:
        actions.append({
            "type": "post",
            "href": f"{api}?mint={mint}",
            "label": "Refresh cohort odds",
        })
    actions.append({
        "type": "post",
        "href": f"{api}?mint={{mint}}",
        "label": "Get cohort odds",
        "parameters": [_mint_parameter()],
    })
    return {
        "type": "action",
        "icon": f"{base}/favicon.svg",
        "title": "Base Rate token odds",
        "description": summary or (
            "Paste a Solana token mint. Base Rate resolves the token's "
            "canonical registered pool and reports what happened to the "
            "nearest labelled pools at the same age: dead@24h and 2x odds, "
            "each with N and a Wilson 95% interval. Odds stay hidden below "
            "N=300."),
        "label": "Get cohort odds",
        "links": {"actions": actions},
    }


def normalize_token_id(value):
    """GeckoTerminal token relationship ids are usually solana_<mint>."""
    value = (value or "").strip()
    for prefix in TOKEN_PREFIXES:
        if value.startswith(prefix):
            return value[len(prefix):]
    return value


def _token_variants(mint):
    return (mint, "solana_" + mint, "solana:" + mint)


def token_matches(stored, mint):
    return normalize_token_id(stored) == mint


def resolve_mint(registry, mint):
    """Return ({pool row}, candidate_count) for a mint, or (None, 0).

    Base-token pools are preferred because the card's market fields are
    denominated in the base token. A migrated pool recorded in the registry
    is canonical when present; otherwise the pool with the strongest birth
    liquidity, then volume, then the newest pool is used. This is only pool
    selection: no odds logic lives here.
    """
    variants = _token_variants(mint)
    marks = ",".join("?" for _ in variants)
    con = sqlite3.connect(f"file:{registry}?mode=ro", uri=True)
    try:
        have = {row[1] for row in con.execute("PRAGMA table_info(pools)")}
        wanted = ("address", "name", "created_at", "dex", "base_token",
                  "quote_token", "reserve_usd", "vol_h24_usd",
                  "migrated_pool_address")
        cols_sql = ", ".join(col if col in have else f"NULL AS {col}"
                              for col in wanted)
        rows = con.execute(
            f"SELECT {cols_sql} FROM pools"
            f" WHERE base_token IN ({marks}) OR quote_token IN ({marks})",
            variants + variants).fetchall()
    finally:
        con.close()
    cols = ("address", "name", "created_at", "launchpad", "base_token",
            "quote_token", "reserve_usd", "vol_h24_usd",
            "migrated_pool_address")
    pools = [dict(zip(cols, row)) for row in rows]
    if not pools:
        return None, 0
    by_address = {p["address"]: p for p in pools}
    base_matches = [p for p in pools if token_matches(p["base_token"], mint)]
    candidates = base_matches or pools
    candidate_addresses = {p["address"] for p in candidates}
    for pool in candidates:
        migrated = pool.get("migrated_pool_address")
        if migrated in candidate_addresses:
            return by_address[migrated], len(pools)

    def rank(pool):
        return (pool.get("reserve_usd") or 0.0,
                pool.get("vol_h24_usd") or 0.0,
                pool.get("created_at") or "",
                pool["address"])

    return max(candidates, key=rank), len(pools)


def _percent(x):
    return f"{x * 100:.1f}%"


def odd_line(label, odd):
    """One odds line, obeying the public N>=300 display rule."""
    n = odd.get("n", 0) or 0
    p, ci = odd.get("p"), odd.get("ci95")
    if odd.get("odds_display_hidden") or p is None or not ci:
        return f"{label}: hidden (N={n} lookalikes, below 300)"
    return (f"{label}: {_percent(p)} "
            f"(95% CI {_percent(ci[0])} to {_percent(ci[1])}, N={n})")


def card_summary(payload):
    """The cohort odds card as compact blink text."""
    pool = payload["pool"]
    score = payload["score"]
    odds = score.get("odds") or {}
    token = pool.get("symbol") or pool.get("name") or "This token"
    data_label = {"live": "live", "cached": "cached copy",
                  "cohort_snapshot": "cohort snapshot"}.get(
                      pool.get("data"), pool.get("data") or "unknown")
    lines = [
        f"{token} on {pool.get('launchpad') or 'unknown'}, "
        f"{pool.get('age_hours', 0):.1f}h old when scored",
        f"Data: {data_label}, scored {pool.get('scored_at') or 'unknown'}",
        odd_line("dead@24h", odds.get("dead_next24h") or {}),
        odd_line("2x by 7d", odds.get("reached_2x_7d") or {}),
        "N is the number of nearest labelled pools observable for that outcome.",
        f"Pool: {pool.get('address')}",
    ]
    return "\n".join(lines)


def headline(payload):
    odds = (payload.get("score") or {}).get("odds") or {}
    dead = odds.get("dead_next24h") or {}
    if dead.get("p") is not None:
        return (f"Base Rate: {_percent(dead['p'])} of lookalikes were dead "
                "24 hours later")
    return (f"Base Rate: dead@24h odds hidden below N=300 "
            f"(N={dead.get('n', 0) or 0})")


def post_response(base, payload):
    """A no-signature action response carrying the completed odds card."""
    base = base.rstrip("/")
    summary = card_summary(payload)
    pool = payload["pool"]
    token = pool.get("symbol") or pool.get("name") or "token"
    return {
        "type": "post",
        "message": headline(payload),
        "links": {"next": {
            "type": "inline",
            "action": {
                "type": "completed",
                "icon": f"{base}/favicon.svg",
                "title": f"Base Rate: {token}",
                "description": summary,
                "label": "Cohort odds loaded",
            },
        }},
    }

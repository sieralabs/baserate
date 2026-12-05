#!/usr/bin/env python3
"""Reply building for the Base Rate Telegram bot: no network, no odds of
its own.

  * address extraction - the first base58 token in a message,
  * mint -> pool resolution through the registry's base_token column
    (CoinGecko stores mints as "solana_<mint>"; a token that migrated
    launchpads has several pools - the newest one is the live pool),
  * the /start text and the card reply, formatted from a CardService
    payload: dead-at-24h and 2x odds with N and the Wilson 95%
    interval, hidden below N=300 exactly like the web card, plus the
    median path summary and the 24-hour exit check when available.

Every error the card layer can produce maps to one short message; a
traceback never reaches a user.
"""

import re
import sqlite3

# base58 words (a name, a paste of "mint: xxx", a URL) may contain an
# address; the lookarounds take it only from non-base58 context, so a
# longer base58 blob doesn't match mid-string
B58 = "[1-9A-HJ-NP-Za-km-z]"
_TOKEN_RE = re.compile(
    f"(?<!{B58}){B58}{{32,44}}(?!{B58})")


def extract_address(text):
    """The first standalone 32-44 base58 token in a message, or None."""
    m = _TOKEN_RE.search(text or "")
    return m.group(0) if m else None


def resolve_pool(registry, address):
    """Map one address (pool or mint) to the pool address to score.

    A pool address wins as-is; otherwise the address is read as a mint
    (base_token = "solana_<mint>") and the newest pool holding it is
    the live one. Returns None when the registry knows neither.
    """
    con = sqlite3.connect(f"file:{registry}?mode=ro", uri=True)
    try:
        row = con.execute(
            "SELECT created_at, address FROM pools WHERE address = ?",
            (address,)).fetchone()
        if row:
            return address
        row = con.execute(
            "SELECT address FROM pools WHERE base_token = ? "
            "ORDER BY created_at DESC LIMIT 1",
            ("solana_" + address,)).fetchone()
    finally:
        con.close()
    return row[0] if row else None


# ---- the /start text --------------------------------------------------

INTRO = """Base Rate - pre-trade risk check for new Solana tokens.

Paste a Solana mint address (or a pool address) and I'll reply with
calibrated cohort odds: of the pools most like it on the same launchpad
at the same age, how many were dead 24 hours later and how many
reached 2x - with the lookalike count, a Wilson 95% interval and, when
available, the median price path and a 24-hour exit check.

Odds are hidden when fewer than 300 comparable pools exist (the same
rule as the web card). Every Solana pool is recorded at birth, dead
ones included - this is the true cohort, not the survivors.

Commands
/start or /help - this message
<anything> containing an address - the odds card"""

HINT = ("Send a Solana mint address (32-44 base58 characters) and "
        "I'll reply with its cohort odds - or /help for how this works.")


# ---- odds formatting --------------------------------------------------

def _pct(x):
    return f"{round(x * 100)}%"


def _ci(ci):
    lo, hi = ci
    return f"95% CI {_pct(lo)}-{_pct(hi)}"


def _odd_line(label, odd):
    n = odd.get("n") or 0
    if odd.get("p") is None or odd.get("ci95") is None:
        if n == 0:
            return (f"{label}: no comparable pools with a fully "
                    f"elapsed outcome window")
        return (f"{label}: hidden - only {n} comparable pools "
                f"(shown at N=300)")
    return f"{label}: {_pct(odd['p'])} ({_ci(odd['ci95'])}, N={odd['n']})"


def _path_lines(path, age_hours):
    """The median path summary and the exit check, each one line."""
    out = []
    points = ((path or {}).get("price") or {}).get("points") or []
    at = None
    for p in points:                       # last point at or before the age
        if p["h"] <= max(1, age_hours):
            at = p
    if at:
        out.append(
            f"Median path: at {at['h']}h the median comparable pool "
            f"still trading sat at {at['p50']:.2f}x its first-trade "
            f"price (of {at['n']} trading).")
    block = (path or {}).get("exit") or {}
    if block.get("query_traded") is False:
        out.append("Exit check: this pool printed no trade in the last "
                   "hour, so the exit comparison would not describe it.")
    elif block.get("exit"):
        ex = block["exit"]
        out.append(
            f"Exit check (next {ex['horizon_h']}h): of {block['n_entry']} "
            f"comparable pools that traded at this age, "
            f"{_pct(ex['share_trading'])} still traded a day later, "
            f"{_pct(ex['share_below_50pct'])} sat below half the entry "
            f"price and {_pct(ex['share_below_10pct'])} below a tenth.")
    return out


def format_card(payload):
    """A card payload (web/service.py CardService.card) as reply text."""
    pool = payload.get("pool") or {}
    score = payload.get("score") or {}
    head = pool.get("name") or pool.get("symbol") or pool.get("address")
    lines = [f"Base Rate - {head}"]
    lines.append(f"{pool.get('launchpad') or 'unknown'} launchpad, "
                 f"{pool.get('age_hours', 0):.1f}h old")
    odds = score.get("odds") or {}
    if score.get("reason"):
        lines.append("no cohort score for this pool "
                     f"({score['reason']}).")
    else:
        n = ((score.get("n_neighbors_per_outcome") or {})
             .get("dead_next24h"))
        who = (f"of the {n} most similar pools at this age"
               if n else "of the most similar pools at this age")
        lines.append(f"{who}:")
        lines.append(_odd_line("dead within 24h",
                               odds.get("dead_next24h") or {}))
        lines.append(_odd_line("reached 2x within 7d",
                               odds.get("reached_2x_7d") or {}))
    lines += _path_lines(payload.get("path"), pool.get("age_hours") or 0)
    data = pool.get("data")
    if data:
        source = {"live": "live candles",
                  "cached": "recently cached candles",
                  "cohort_snapshot": "the stored cohort candles"}.get(
                      data, data)
        lines.append(f"Scored on {source}, as of {pool.get('as_of')}.")
    return "\n".join(lines)


# ---- card errors -> short messages ------------------------------------

ERROR_TEXT = {
    "bad_address": "That doesn't look like a Solana address - send a "
                   "mint address (32-44 base58 characters).",
    "unknown_pool": "I don't know this address - no pool or mint match "
                    "in the registry and CoinGecko has never heard of "
                    "it. The registry covers every Solana pool born "
                    "since 26 Nov 2026; check the address.",
    "no_birth": "The pool's creation time is unknown, so its age - and "
                "therefore its cohort - cannot be pinned down.",
    "history_truncated": "This pool's earliest candles have fallen off "
                         "CoinGecko's 1,000-bucket window, so its birth "
                         "features can't be replayed.",
    "candles_unavailable": "CoinGecko didn't answer for this pool just "
                           "now - try again in a minute.",
    "pool_unavailable": "CoinGecko didn't answer for this pool just now "
                        "- try again in a minute.",
    "rate_limited": "Too many fresh cards from this chat - try again in "
                    "a minute.",
    "daily_limit": "This chat has used today's allowance of fresh "
                   "cards; it resets at 00:00 UTC.",
}

FAILED = ("Something failed while building this card - try again in a "
          "minute.")


def error_text(error):
    return ERROR_TEXT.get(error, FAILED)

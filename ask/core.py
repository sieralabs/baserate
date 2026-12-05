#!/usr/bin/env python3
"""Deterministic natural-language questions over the labelled cohort.

The parser is deliberately small and rule-based. It recognizes a fixed set of
cohort questions, turns them into parameterized SQLite reads over the existing
registry tables, and leaves every statistic to the stored outcome labels built
by features/builder.py. There is no generative model in the loop: unsupported
questions fail closed, and zero observable rows produce an honest no-data
answer rather than an estimate.
"""

import math
import os
import re
import sqlite3
import sys
import time
from datetime import datetime, timedelta, timezone

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "features"))
sys.path.insert(0, os.path.join(ROOT, "engine"))

import features  # noqa: E402
import lookalike  # noqa: E402

ISO = "%Y-%m-%dT%H:%M:%SZ"
MAX_FILTERS = 8

OUTCOMES = {
    "dead_24h": {
        "label": "dead at 24h",
        "past": "were dead at 24h",
        "short": "dead@24h",
        "kind": "dead",
    },
    "dead_48h": {
        "label": "dead at 48h",
        "past": "were dead at 48h",
        "short": "dead@48h",
        "kind": "dead",
    },
    "dead_7d": {
        "label": "dead at 7d",
        "past": "were dead at 7d",
        "short": "dead@7d",
        "kind": "dead",
    },
    "reached_2x_24h": {
        "label": "reached 2x by 24h",
        "past": "reached 2x by 24h",
        "short": "2x@24h",
        "kind": "multiple",
    },
    "reached_2x_7d": {
        "label": "reached 2x by 7d",
        "past": "reached 2x by 7d",
        "short": "2x@7d",
        "kind": "multiple",
    },
    "reached_5x_7d": {
        "label": "reached 5x by 7d",
        "past": "reached 5x by 7d",
        "short": "5x@7d",
        "kind": "multiple",
    },
}

METRICS = {
    "mcap": ("mcap_usd", "birth market cap"),
    "market cap": ("mcap_usd", "birth market cap"),
    "fdv": ("fdv_usd", "birth FDV"),
    "fully diluted valuation": ("fdv_usd", "birth FDV"),
    "24h volume": ("vol_h24_usd", "birth 24h volume"),
    "volume": ("vol_h24_usd", "birth 24h volume"),
    "price": ("price_usd", "birth price"),
    "liquidity": ("reserve_usd", "birth liquidity"),
    "reserve": ("reserve_usd", "birth liquidity"),
}

LAUNCHPAD_ALIASES = {
    "pump.fun": "pump-fun",
    "pumpfun": "pump-fun",
    "pump fun": "pump-fun",
    "pump-fun": "pump-fun",
    "pump.swap": "pumpswap",
    "pumpswap": "pumpswap",
    "pump swap": "pumpswap",
    "pump-swap": "pumpswap",
    "raydium": "raydium",
    "raydium launchlab": "raydium-launchlab",
    "raydium-launchlab": "raydium-launchlab",
    "meteora damm v2": "meteora-damm-v2",
    "meteora-damm-v2": "meteora-damm-v2",
    "meteora": "meteora",
    "orca": "orca",
    "jupiter": "jupiter",
}

MONTHS = {
    "jan": 1, "january": 1,
    "feb": 2, "february": 2,
    "mar": 3, "march": 3,
    "apr": 4, "april": 4,
    "may": 5,
    "jun": 6, "june": 6,
    "jul": 7, "july": 7,
    "aug": 8, "august": 8,
    "sep": 9, "sept": 9, "september": 9,
    "oct": 10, "october": 10,
    "nov": 11, "november": 11,
    "dec": 12, "december": 12,
}


class UnsupportedQuestion(ValueError):
    """The fixed grammar cannot ground this question."""


class DataUnavailable(RuntimeError):
    """The registry cannot supply the cohort tables the grammar needs."""


def _iso(dt):
    return time.strftime(ISO, dt.timetuple())


def _utcnow(now=None):
    if now is None:
        return datetime.now(timezone.utc).replace(tzinfo=None)
    if isinstance(now, (int, float)):
        return datetime.fromtimestamp(now, timezone.utc).replace(tzinfo=None)
    if isinstance(now, datetime):
        if now.tzinfo:
            return now.astimezone(timezone.utc).replace(tzinfo=None)
        return now
    raise TypeError("now must be a datetime or POSIX timestamp")


_NUMBER_WORDS = {
    "one": 1, "two": 2, "three": 3, "four": 4, "five": 5,
    "six": 6, "seven": 7, "eight": 8, "nine": 9, "ten": 10,
}


def _normalize(question):
    q = " ".join(str(question or "").strip().split())
    q = q.replace("’", "'")
    for word, number in _NUMBER_WORDS.items():
        q = re.sub(
            rf"\b{word}\s+(?=(?:h|hrs?|hours?|d|days?|weeks?|months?)\b)",
            str(number) + " ", q, flags=re.IGNORECASE)
    q = re.sub(r"(?<=\d)–(?=\d)", "-", q)

    def en_dash(match):
        left, right = match.group(1), match.group(2)
        if (left.lower() in {"tokens", "pools", "coins"} or
                right.lower() in {"today", "yesterday"}):
            return f"{left} - {right}"
        return f"{left}-{right}"

    while True:
        folded = re.sub(r"\b([a-z][a-z0-9_.]*)–([a-z][a-z0-9_.]*)\b",
                        en_dash, q, flags=re.IGNORECASE)
        if folded == q:
            break
        q = folded
    q = (q.replace("–", " - ").replace("—", " - ")
         .replace("‑", "-"))
    q = re.sub(r"\.(?=[?!]*$)", "", q)
    return q


def _blank_spans(text, spans):
    for start, end in spans:
        text = text[:start] + " " * (end - start) + text[end:]
    return text


def _multiple_horizon(q, multiple):
    """Explicit horizon attached to a multiple, or None when unspecified."""
    m = re.search(
        rf"\b{multiple}x\s*(?:(?:rate|odds|share|chance|probability)\s*)?"
        rf"(?:(?:token|tokens|pool|pools|coin|coins)\s*)?"
        rf"(?:(?:for\s+(?:the\s+)?(?:token|tokens|pool|pools|coin|coins))\s*)?(?:@|at|by|within|in)\s*"
        rf"(?:the\s+)?(?:first\s+)?(?:exactly\s+)?(\d+)\s*(h|hrs?|hours?|d|days?|weeks?|months?)\b(?!\s+volume\b)", q)
    if not m:
        m = re.search(
            rf"\b(?<!last )(?<!past )(?:exactly\s+)?(\d+)\s*(h|hrs?|hours?|d|days?|weeks?|months?)\s+{multiple}x\s*"
            rf"(?:rate|odds|share|chance|probability)?\b", q)
    if not m:
        m = re.search(
            rf"\b{multiple}x\s*(?:(?:rate|odds|share|chance|probability)\s*)?"
            rf"(\d+)\s*(h|hrs?|hours?|d|days?|weeks?|months?)\s+after\s+launch\b", q)
    if not m:
        return None
    n = int(m.group(1))
    unit = m.group(2)
    if unit.startswith("w"):
        return n * 168
    if unit.startswith("m"):
        return -1
    return n * (24 if unit.startswith("d") else 1)


def _parse_outcome(q, launchpad_span=None):
    if launchpad_span:
        start, end = launchpad_span
        q = q[:start] + " " * (end - start) + q[end:]
    if re.search(
            r"\b(?:dead|death(?:\s+rate)?|die(?:d)?|mortality(?:\s+rate)?)"
            r"(?:\s+(?:pool|pools|token|tokens|coin|coins))?\s*"
            r"(?:for\s+(?:the\s+)?(?:pool|pools|token|tokens|coin|coins)\s*)?@?\s*"
            r"(?:within|by|in)\s+(?:the\s+)?(?:first\s+)?(?:exactly\s+)?"
            r"(?:\d+\s*(?:h|hrs?|hours?|d|days?|weeks?|months?)(?!\s+volume\b)|seven\s+days|"
            r"a\s+week|one\s+week|a\s+month|one\s+month)\b", q):
        raise UnsupportedQuestion(
            "death outcomes are point-in-time checks; use at 24h, 48h, or 7d")
    death_mentioned = re.search(
        r"\b(?:dead|death(?:\s+rate)?|die(?:d)?|mortality(?:\s+rate)?)\b", q)
    multiple_mentioned = re.search(r"\b\d+x\b", q)
    if death_mentioned and multiple_mentioned:
        raise UnsupportedQuestion(
            "compound outcomes are not stored; ask for one outcome at a time")
    if death_mentioned:
        unit = r"(?:h|hrs?|hours?|d|days?|weeks?|months?)"
        horizon = rf"(?:\d+\s*{unit}\b(?!\s+volume\b)|seven\s+days|a\s+week|one\s+week)"
        horizon_tokens = []
        for token in re.finditer(horizon, q):
            before = q[max(0, token.start() - 10):token.start()]
            if not re.search(r"(?:last|past)\s*$", before):
                horizon_tokens.append(token.group(0))
        if len(horizon_tokens) > 1 and re.search(r"\b(?:both|and)\b", q):
            raise UnsupportedQuestion(
                "compound death horizons are not stored; ask for one outcome at a time")
    dead = re.search(
        r"\b(?:dead|death(?:\s+rate)?|die(?:d)?|mortality(?:\s+rate)?)"
        r"(?:\s+(?:pool|pools|token|tokens|coin|coins))?\s*"
        r"(?:for\s+(?:the\s+)?(?:pool|pools|token|tokens|coin|coins)\s*)?@?\s*"
        r"(?:at\s+|within\s+|by\s+|in\s+)?(?:exactly\s+)?(\d+)\s*(h|hrs?|hours?|d|days?)\b"
        r"(?!\s+volume\b)", q)
    if not dead:
        dead = re.search(
            r"\b(?<!last )(?<!past )(?:exactly\s+)?(\d+)\s*(h|hrs?|hours?|d|days?|weeks?|months?)\s+"
            r"(?:dead|death(?:\s+rate)?|die(?:d)?|mortality(?:\s+rate)?)\b", q)
    if not dead:
        dead = re.search(
            r"\b(?:dead|death(?:\s+rate)?|die(?:d)?|mortality(?:\s+rate)?)"
            r"(?:\s+(?:pool|pools|token|tokens|coin|coins))?\s*@?\s*"
            r"(?:at\s+|within\s+|by\s+|in\s+)?(?:exactly\s+)?(\d+)\s*(weeks?|months?)\b"
            r"(?!\s+volume\b)", q)
    if dead:
        unit = dead.group(2)
        if unit.startswith("w"):
            hours = int(dead.group(1)) * 168
        elif unit.startswith("m"):
            hours = -1
        else:
            hours = int(dead.group(1)) * (24 if unit.startswith("d") else 1)
        if hours == 24:
            return "dead_24h"
        if hours == 48:
            return "dead_48h"
        if hours == 168:
            return "dead_7d"
        raise UnsupportedQuestion(
            "death outcomes are supported only at 24h, 48h, and 7d")
    if re.search(
            r"\b(?:dead|death(?:\s+rate)?|die(?:d)?|mortality(?:\s+rate)?)\s*@?\s*"
            r"(?:at\s+|within\s+|by\s+|in\s+)?(?:seven\s+days|a\s+week|one\s+week)\b", q):
        return "dead_7d"
    if re.search(
            r"\b(?:dead|death(?:\s+rate)?|die(?:d)?|mortality(?:\s+rate)?)\s*@?\s*"
            r"(?:at\s+|within\s+|by\s+|in\s+)?(?:a\s+month|one\s+month|weeks?|months?)\b", q):
        raise UnsupportedQuestion(
            "death outcomes are supported only at 24h, 48h, and 7d")

    if re.search(r"\bfirst\s+(?:reach(?:ed|es)?|hit|make|made)\s+(?:a\s*)?[25]x\b", q):
        raise UnsupportedQuestion(
            "exact first-hit timing is not stored; ask for reaching a multiple by a horizon")
    mentioned_multiples = [str(m) for m in (2, 5) if re.search(rf"\b{m}x\b", q)]
    if len(mentioned_multiples) > 1:
        raise UnsupportedQuestion(
            "compound multiple outcomes are not stored; ask for one multiple at a time")
    for multiple, supported in ((2, {24: "reached_2x_24h", 168: "reached_2x_7d"}),
                                (5, {168: "reached_5x_7d"})):
        if not re.search(rf"\b{multiple}x\b", q):
            continue
        hours = _multiple_horizon(q, multiple)
        if hours is None:
            return supported[168]
        if hours in supported:
            return supported[hours]
        supported_text = " or ".join(
            "24h" if h == 24 else "7d" for h in sorted(supported))
        raise UnsupportedQuestion(
            f"{multiple}x outcomes are supported only at {supported_text}")
    if re.search(r"\b(?:3x|4x|10x|\d+x)\b", q):
        raise UnsupportedQuestion("multiple outcomes are supported only for 2x and 5x")
    if re.search(r"\b(?:rug|rugged|rugpull|zero|worthless)\b", q):
        raise UnsupportedQuestion("that outcome is not in the labelled cohort tables")
    if re.search(r"\bsurvival\s+(?:rate|odds|share|chance|probability)\b", q):
        raise UnsupportedQuestion(
            "survival rates are not a stored outcome; ask for a death outcome instead")
    if re.search(
            r"\b(?:liquidity[- ]lock|locked liquidity|migration|graduation|sniper|wallet|volume|price|liquidity)"
            r"\s+(?:rate|odds|share|chance|probability)\b", q):
        raise UnsupportedQuestion(
            "that outcome is not in the labelled cohort tables")
    # The product's headline base-rate question is death at the 24h check.
    return "dead_24h"


def _noun_pattern():
    return r"(?<![a-z0-9_-])(?:tokens|token|pools|pool|coins|coin)(?![a-z0-9_-])"


def _single_launchpad_name():
    return r"[a-z0-9][a-z0-9_.-]{0,40}"


def _parse_launchpad(q):
    if re.search(
            r"(?<![a-z0-9_-])(?:for|on)\s+\d+\s*(?:h|hrs?|hours?|d|days?)\s+"
            r"(?:dead|death|died|mortality)\s+", q):
        raise UnsupportedQuestion("outcome and time wording must stay outside the launchpad name")
    if re.search(
            r"\b\d+\s*(?:h|hrs?|hours?|d|days?)\s+old\b", q):
        raise UnsupportedQuestion("token-age constraints are not stored in the cohort tables")

    name = _single_launchpad_name()
    post_launch = re.search(r"\blaunched\s+on\s+", q)
    if post_launch:
        rest_start = post_launch.end()
        rest = q[rest_start:]
        month_names = "|".join(sorted(MONTHS, key=len, reverse=True))
        starts_time = re.match(
            rf"(?:\d|today\b|yesterday\b|(?:{month_names})\b)", rest)
        if not starts_time:
            for alias in sorted(LAUNCHPAD_ALIASES, key=len, reverse=True):
                if rest.startswith(alias) and (
                        len(rest) == len(alias) or
                        not re.match(r"[a-z0-9_.-]", rest[len(alias):])):
                    end_pos = rest_start + len(alias)
                    return LAUNCHPAD_ALIASES[alias], (rest_start, end_pos)
            custom = re.match(name, rest)
            if custom:
                raw = custom.group(0).strip(" .-")
                normalized = _normalize_launchpad_name(raw)
                if normalized is None:
                    raise UnsupportedQuestion(
                        "launchpads after launched on must be complete known aliases or single-token custom names")
                following = rest[custom.end():].lstrip()
                next_word = re.match(r"[a-z][a-z0-9_.-]*", following)
                structural = {
                    "yesterday", "today", "under", "below", "less", "at", "over",
                    "above", "greater", "more", "with", "and", "launched", "born",
                    "dead", "death", "died", "mortality", "reached", "reach",
                    "mcap", "market", "fdv", "fully", "volume", "price", "liquidity",
                    "reserve",
                }
                if next_word and next_word.group(0) not in structural:
                    raise UnsupportedQuestion(
                        "launchpads after launched on must be complete known aliases or single-token custom names")
                return normalized, (rest_start, rest_start + custom.end())

    noun = _noun_pattern()
    for alias in sorted(LAUNCHPAD_ALIASES, key=len, reverse=True):
        match = re.search(
            rf"(?<![a-z0-9_.-]){re.escape(alias)}(?:-launched(?:-on|-by)?)?(?![a-z0-9_.-])", q)
        if match:
            extra = re.match(
                rf"\s+((?:(?!(?:tokens|token|pools|pool|coins|coin)\b)"
                rf"[a-z][a-z0-9_.-]*\s+)+){noun}", q[match.end():])
            if extra:
                words = extra.group(1).split()
                if any(word not in {"meme", "memecoin", "for"} for word in words):
                    raise UnsupportedQuestion(
                        "launchpad names must be complete known aliases or single-token custom names")
            return LAUNCHPAD_ALIASES[alias], match.span()
    filler = r"(?:(?:the|a|an|all|any|some|new|live)\s+)?"
    m = re.search(
        rf"(?<![a-z0-9_-])(?:for|on)\s+{filler}({name}-launched-on)\s+"
        rf"\d{{4}}-\d{{2}}-\d{{2}}\s+{noun}", q)
    if not m:
        m = re.search(
            rf"(?<![a-z0-9_-])(?:for|on)\s+{filler}({name})\s+{noun}", q)
    if not m:
        m = re.search(
            rf"\bhow\s+many\s+({name})\s+{noun}", q)
    if m:
        normalized = _normalize_launchpad_name(m.group(1))
        if normalized is not None:
            return normalized, m.span(1)
    broad = re.search(
        rf"\b(?:for|on)\s+([a-z0-9][a-z0-9_. -]{{1,40}}?)\s+{noun}", q)
    if broad and _normalize_launchpad_name(broad.group(1)) is not None:
        raise UnsupportedQuestion(
            "launchpad names must be known aliases or single-token custom names")
    return None, None


def _normalize_launchpad_name(raw):
    raw = raw.strip(" .-")
    for suffix in ("-launched-on", "-launched-by", "-launched"):
        if raw.endswith(suffix):
            raw = raw[:-len(suffix)]
            break
    if (not raw or re.fullmatch(r"\d+x", raw) or
            raw in {"tokens", "pools", "the", "a", "an", "all", "any", "some",
                    "solana", "meme", "memecoin", "new", "live", "dead",
                    "death", "die", "died", "mortality", "reach", "reached", "hit",
                    "today", "yesterday", "tomorrow", "under", "below", "above",
                    "over", "with", "and", "or", "launched", "born"}):
        return None
    normalized = re.sub(r"[-\s_.]+", "-", raw).strip("-")
    normalized = LAUNCHPAD_ALIASES.get(normalized, normalized)
    if normalized in {"liquidity-lock", "liquidity-locked", "locked-liquidity"}:
        raise UnsupportedQuestion("liquidity-lock constraints are not stored in the cohort tables")
    return normalized


def _launchpad_candidates(text):
    """Distinct canonical launchpad names explicitly mentioned in the question."""
    candidates = set()
    alias_mentions = []
    for alias in LAUNCHPAD_ALIASES:
        alias_pattern = re.compile(
            rf"(?<![a-z0-9_.-]){re.escape(alias)}(?:-launched(?:-on|-by)?)?(?![a-z0-9_.-])")
        for match in alias_pattern.finditer(text):
            alias_mentions.append((match.start(), match.end(), LAUNCHPAD_ALIASES[alias]))
    for start, end, canonical in alias_mentions:
        contained = any(
            (other_start, other_end) != (start, end) and
            other_start <= start and end <= other_end
            for other_start, other_end, _ in alias_mentions)
        if not contained:
            candidates.add(canonical)
    noun = _noun_pattern()
    name = _single_launchpad_name()
    filler = r"(?:(?:the|a|an|all|any|some|new|live)\s+)?"
    patterns = [
        re.compile(rf"(?<![a-z0-9_-])(?:for|on)\s+{filler}({name})\s+{noun}"),
        re.compile(rf"\bhow\s+many\s+({name})\s+{noun}"),
        re.compile(rf"\b(?:and|or)\s+{filler}({name})\s+{noun}"),
    ]
    shared_noun = re.compile(rf"\b({name})\s+and\s+({name})\s+{noun}")
    for match in shared_noun.finditer(text):
        for group in (1, 2):
            normalized = _normalize_launchpad_name(match.group(group))
            if normalized:
                candidates.add(normalized)
    for pattern in patterns:
        for match in pattern.finditer(text):
            normalized = _normalize_launchpad_name(match.group(1))
            if normalized:
                candidates.add(normalized)
    post_launch = re.search(r"\blaunched\s+on\s+", text)
    if post_launch:
        rest = text[post_launch.end():]
        month_names = "|".join(sorted(MONTHS, key=len, reverse=True))
        if re.match(rf"(?:\d|today\b|yesterday\b|(?:{month_names})\b)", rest):
            post_launch = None
    if post_launch:
        rest = text[post_launch.end():]
        for alias in sorted(LAUNCHPAD_ALIASES, key=len, reverse=True):
            if rest.startswith(alias) and (
                    len(rest) == len(alias) or
                    not re.match(r"[a-z0-9_.-]", rest[len(alias):])):
                candidates.add(LAUNCHPAD_ALIASES[alias])
                break
        else:
            custom = re.match(name, rest)
            if custom:
                normalized = _normalize_launchpad_name(custom.group(0).strip(" .-"))
                if normalized:
                    candidates.add(normalized)
    return candidates


def _amount(number, suffix):
    value = float(number.replace(",", ""))
    scale = {None: 1, "k": 1_000, "m": 1_000_000, "b": 1_000_000_000}
    amount = value * scale[(suffix or "").lower() or None]
    if not math.isfinite(amount):
        raise UnsupportedQuestion("numeric filters must be finite dollar amounts")
    return amount


def _metric_key(metric):
    metric = " ".join(metric.lower().split())
    return METRICS.get(metric, (None, None))[0] is not None and metric or None


def _parse_metric_filters(q):
    if re.search(r"\b(?:liquidity[- ]lock|liquidity[- ]locked|locked liquidity)\b", q):
        raise UnsupportedQuestion("liquidity-lock constraints are not stored in the cohort tables")
    if re.search(
            r"\b(?:exactly|equal(?:s|\s+to)?|around|approximately)\s*\d+\s*"
            r"(?:h|hrs?|hours?|d|days?|weeks?|months?)\s+(?:of\s+)?(?:trading\s+)?history\b", q):
        raise UnsupportedQuestion("trading-history constraints are not stored as metric filters")
    if re.search(r"\b\d\s*(?:sol|solana|eth|btc|usdc|usdt)\b", q):
        raise UnsupportedQuestion("metric filters are USD-denominated; token-currency prices are not stored")
    if re.search(r"\b\d[\d,]*(?:\.\d+)?\s*(?:k|m|b)?\s*[€£¥]", q):
        raise UnsupportedQuestion("metric filters are USD-denominated; non-USD currency symbols are not stored")
    confidence = re.search(
        r"\b(\d{1,3})(?:\s*%|\s+percent)\s*(?:confidence\s+interval|confidence|ci)\b", q)
    if confidence and int(confidence.group(1)) != 95:
        raise UnsupportedQuestion("rate answers include a fixed 95% confidence interval")
    if re.search(r"\b\d[\d,]*(?:\.\d+)?\s*%(?!\s*(?:confidence|ci)\b)", q):
        raise UnsupportedQuestion("percentage and ratio metric constraints are not stored as dollar fields")
    month_names = "|".join(sorted(MONTHS, key=len, reverse=True))
    date_commas = [m.span() for m in re.finditer(
        rf"\b(?:{month_names})\s+\d{{1,2}}(?:st|nd|rd|th)?,\s+\d{{4}}\b", q)]
    for comma in re.finditer(r"\d,\s+\d{3,}(?:[kmb])?\b", q):
        if not any(start <= comma.start() and comma.end() <= end
                   for start, end in date_commas):
            raise UnsupportedQuestion("thousands separators must not be followed by spaces")
    if re.search(r"\b[a-z][a-z0-9 -]{0,30}\s*(?:>=|<=|≥|≤|>|<|=)\s*\$?\s*\d", q):
        raise UnsupportedQuestion("metric comparisons use words such as above, below, at most, or at least")
    if re.search(r"\bbetween\s*\$?\s*\d", q):
        raise UnsupportedQuestion("range filters are not supported; ask one bound at a time")
    amount = r"\d[\d,]*(?:\.\d+)?\s*[kmb]?"
    if re.search(
            rf"(?:\$\s*{amount}|{amount}\s*[kmb])\s*[-–—]\s*\$?\s*"
            rf"\d[\d,]*(?:\.\d+)?(?![\d,])\s*(?:[kmb])?(?!\s*(?:h|hrs?|hours?|d|days?)\b)",
            q):
        raise UnsupportedQuestion("range filters are not supported; ask one bound at a time")
    equality = re.compile(
        r"\b(exactly|equal(?:s|\s+to)?|around|approximately)\s*\$?\s*"
        r"\d[\d,]*(?:\.\d+)?\s*(?:[kmb]\s*)?(h|hrs?|hours?|d|days?|weeks?|months?)?\b")
    for m in equality.finditer(q):
        if m.group(1) in ("around", "approximately"):
            raise UnsupportedQuestion("outcome and metric filters need exact supported bounds")
        if not m.group(2):
            raise UnsupportedQuestion("metric filters support only lower and upper bounds")
    for m in re.finditer(r"\b(\d+)\s*(h|hrs?|hours?|d|days?|weeks?|months?)\s+volume\b", q):
        unit = m.group(2)
        if unit.startswith(("w", "m")):
            hours = -1
        else:
            hours = int(m.group(1)) * (24 if unit.startswith("d") else 1)
        if hours != 24:
            raise UnsupportedQuestion("only birth 24h volume is available as a metric filter")
    metric_alt = "|".join(re.escape(k) for k in sorted(METRICS, key=len, reverse=True))
    number = r"((?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?)\s*([kmb])?"
    found = []
    matched_spans = []
    duration = r"(\d+\s*(?:h|hrs?|hours?|d|days?)\s+)?"
    forward = re.compile(
        rf"\b(under|below|less than|at most|no more than|over|above|greater than|more than|at least)\s*"
        rf"\$?\s*{number}\s*(?:usd\s*)?{duration}({metric_alt})\b")
    reverse = re.compile(
        rf"\b{duration}({metric_alt})\s*(?:is\s*)?(under|below|less than|at most|no more than|over|above|greater than|more than|at least)\s*"
        rf"\$?\s*{number}(?![\d.])(?:\s*usd)?"
        rf"(?![+*/=]|[-–—](?!\s*\d+\s*(?:h|hrs?|hours?|d|days?)\s+(?:volume|death)))"
        rf"(?=\s|$|[^\w,]|,(?!\d))")
    for regex, reverse_order in ((forward, False), (reverse, True)):
        for m in regex.finditer(q):
            if reverse_order:
                duration_text, metric, op_text, number_text, suffix = m.groups()
            else:
                op_text, number_text, suffix, duration_text, metric = m.groups()
            key = _metric_key(metric)
            if key is None:
                continue
            column, label = METRICS[key]
            if duration_text:
                duration_match = re.match(
                    r"(\d+)\s*(h|hrs?|hours?|d|days?)\s*$", duration_text)
                amount_n = int(duration_match.group(1))
                unit = duration_match.group(2)
                hours = amount_n * (24 if unit.startswith("d") else 1)
                if key != "volume" or hours != 24:
                    raise UnsupportedQuestion(
                        "time-qualified metric filters are stored only as birth 24h volume")
            low = op_text.lower()
            if low in ("under", "below", "less than"):
                op = "<"
                op_label = "below"
            elif low in ("at most", "no more than"):
                op = "<="
                op_label = "at most"
            elif low in ("over", "above", "greater than", "more than"):
                op = ">"
                op_label = "above"
            else:
                op = ">="
                op_label = "at least"
            value = _amount(number_text, suffix)
            item = {"metric": key, "column": column, "op": op,
                    "op_label": op_label, "value": value, "label": label}
            if item not in found:
                found.append(item)
            matched_spans.append(m.span())
    if len(found) > MAX_FILTERS:
        raise UnsupportedQuestion("too many numeric filters; ask a simpler question")
    ops = (r"under|below|less than|at most|no more than|over|above|"
           r"greater than|more than|at least")
    candidates = re.compile(rf"\b(?:{ops})\s*\$?\s*{number}\b")
    for m in candidates.finditer(q):
        if not any(start < m.end() and end > m.start()
                   for start, end in matched_spans):
            raise UnsupportedQuestion(
                "that numeric constraint is not one of the supported market fields")
    return found, matched_spans


def _explicit_date(q):
    iso = re.search(r"\bon\s+(\d{4})-(\d{2})-(\d{2})\b", q)
    if iso:
        try:
            d = datetime(int(iso.group(1)), int(iso.group(2)), int(iso.group(3)))
            return d, d.strftime("%Y-%m-%d")
        except ValueError:
            raise UnsupportedQuestion("the date in the question is not a real calendar date")
    month_names = "|".join(sorted(MONTHS, key=len, reverse=True))
    m = re.search(rf"\bon\s+(\d{{1,2}})(?:st|nd|rd|th)?\s+({month_names})\s+(\d{{4}})\b", q)
    if m:
        day, mon, year = int(m.group(1)), MONTHS[m.group(2)], int(m.group(3))
        try:
            d = datetime(year, mon, day)
            return d, d.strftime("%Y-%m-%d")
        except ValueError:
            raise UnsupportedQuestion("the date in the question is not a real calendar date")
    m = re.search(rf"\bon\s+({month_names})\s+(\d{{1,2}})(?:st|nd|rd|th)?,?\s+(\d{{4}})\b", q)
    if m:
        mon, day, year = MONTHS[m.group(1)], int(m.group(2)), int(m.group(3))
        try:
            d = datetime(year, mon, day)
            return d, d.strftime("%Y-%m-%d")
        except ValueError:
            raise UnsupportedQuestion("the date in the question is not a real calendar date")
    return None


def _rolling_birth_matches(q):
    matches = []
    pattern = re.compile(
        r"\b(?:last|past)\s+\d+\s*(?:h|hrs?|hours?|d|days?)\b(?!\s+volume\b)|"
        r"\b(?:last|past)\s+\d+\s*(?:h|hrs?|hours?|d|days?)\b(?=\s+volume\b)")
    for m in pattern.finditer(q):
        if not re.match(r"\s*volume\b", q[m.end():]):
            matches.append(m)
            continue
        before = q[:m.start()]
        if re.search(r"\b(?:launched|born)(?:\s+in)?(?:\s+the)?\s*$", before):
            matches.append(m)
    return matches


def _birth_time_constraint_count(q):
    month_names = "|".join(sorted(MONTHS, key=len, reverse=True))
    count = len(re.findall(r"\bon\s+\d{4}-\d{2}-\d{2}\b", q))
    count += len(re.findall(
        rf"\bon\s+\d{{1,2}}(?:st|nd|rd|th)?\s+(?:{month_names})\s+\d{{4}}\b", q))
    count += len(re.findall(
        rf"\bon\s+(?:{month_names})\s+\d{{1,2}}(?:st|nd|rd|th)?,?\s+\d{{4}}\b", q))
    count += len(re.findall(r"\byesterday\b", q))
    count += len(re.findall(r"\btoday\b", q))
    count += len(_rolling_birth_matches(q))
    return count


def _parse_time_filter(q, now):
    if _birth_time_constraint_count(q) > 1:
        raise UnsupportedQuestion(
            "birth-time filters cannot be combined; ask for one window at a time")
    explicit = _explicit_date(q)
    if explicit:
        day, label = explicit
        try:
            end = day + timedelta(days=1)
        except OverflowError:
            raise UnsupportedQuestion("the birth date must have a representable following UTC day")
        return {"kind": "date", "start": _iso(day), "end": _iso(end),
                "label": f"born on {label} (UTC)"}
    midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
    if re.search(r"\byesterday\b", q):
        start = midnight - timedelta(days=1)
        return {"kind": "date", "start": _iso(start), "end": _iso(midnight),
                "label": "born yesterday (UTC)"}
    if re.search(r"\btoday\b", q):
        return {"kind": "date", "start": _iso(midnight),
                "end": _iso(midnight + timedelta(days=1)),
                "label": "born today (UTC)"}
    rolling = _rolling_birth_matches(q)
    if rolling:
        m = re.match(
            r"(?:last|past)\s+(\d+)\s*(h|hrs?|hours?|d|days?)\b",
            q[rolling[0].start():])
        n = int(m.group(1))
        if n <= 0 or n > 365:
            raise UnsupportedQuestion("the time window must be between 1 and 365 units")
        unit = m.group(2)
        delta = timedelta(hours=n) if unit.startswith("h") else timedelta(days=n)
        return {"kind": "rolling", "start": _iso(now - delta), "end": _iso(now),
                "label": f"born in the last {n} {unit} (UTC)"}
    return None


def _reject_unsupported_time_constraint(q, time_filter):
    """Fail closed when the words clearly constrain birth time unsupportedly."""
    error = ("birth-time filters support yesterday, today, last N hours/days, "
             "or an exact date")
    for m in re.finditer(r"\b(?:before|after|since|until)\b", q):
        if m.group(0) == "after" and re.match(r"after\s+launch\b", q[m.start():]):
            continue
        raise UnsupportedQuestion(error)
    if re.search(r"\b(?:last|past|this|previous)\s+(?:week|month|year)\b", q):
        raise UnsupportedQuestion(error)
    if re.search(r"\b(?:last|past)\s+\d+\s+(?:weeks?|months?|years?)\b", q):
        raise UnsupportedQuestion(error)
    number_word = r"(?:\d+|one|two|three|four|five|six|seven|eight|nine|ten)"
    if re.search(
            rf"\b(?:last|past)\s+{number_word}\s+(?:to|through|and)\s+{number_word}\s*"
            r"(?:h|hrs?|hours?|d|days?|weeks?|months?)\b", q):
        raise UnsupportedQuestion("birth-time ranges are not supported; ask one window at a time")
    duration_unit = r"(?:h|hrs?|hours?|d|days?)"
    if re.search(
            rf"\b(?:last|past)\s+\d+\s*{duration_unit}\s+"
            rf"\d+\s*{duration_unit}\s+(?:dead|death|died|mortality)(?:\s+rate)?\b"
            rf"\s+(?:at|by|within|in)\s+\d+\s*{duration_unit}\b", q):
        raise UnsupportedQuestion("compound birth-time and death windows are not supported; ask one duration at a time")
    if re.search(
            r"\b(?:last|past)\s+\d+\s*(?:h|hrs?|hours?|d|days?)\s+"
            r"\d+\s*(?:h|hrs?|hours?|d|days?)\b"
            r"(?!\s+(?:dead|death|died|mortality)\b)", q):
        raise UnsupportedQuestion("compound birth-time windows are not supported; ask one unit at a time")
    if re.search(r"\b\d+\s*(?:hours?|days?|weeks?|months?)\s+ago\b", q):
        raise UnsupportedQuestion(
            "relative birth-time filters use the form last N hours or last N days")
    month_names = "|".join(sorted(MONTHS, key=len, reverse=True))
    if re.search(rf"\bin\s+(?:{month_names})\b", q):
        raise UnsupportedQuestion("month filters need an exact calendar date")
    if re.search(
            rf"\bon\s+(?:{month_names})\b"
            rf"(?!\s+\d{{1,2}}(?:st|nd|rd|th)?,?\s+\d{{4}}\b)", q):
        raise UnsupportedQuestion("month filters need an exact calendar date with a year")
    if re.search(
            rf"\bon\s+\d{{1,2}}(?:st|nd|rd|th)?\s+(?:{month_names})\b"
            rf"(?!\s+\d{{4}}\b)", q):
        raise UnsupportedQuestion("month filters need an exact calendar date with a year")
    if re.search(r"\bon\s+\d{4}-\d{2}\b(?!-\d{2}\b)", q):
        raise UnsupportedQuestion("ISO birth-date filters need a full YYYY-MM-DD date")


def _comparison_word(q):
    """The ranking word, excluding 'most/least' inside metric operators."""
    for m in re.finditer(
            r"\b(lowest|smallest|least|highest|largest|most|best|worst)\b", q):
        before = q[:m.start()].rstrip()
        if m.group(1) in ("least", "most") and before.split() and before.split()[-1] == "at":
            continue
        return m.group(1)
    return None


_RESIDUE_WORDS = {
    "what", "whats", "are", "is", "was", "were", "the", "a", "an", "of", "for",
    "has", "that", "after",
    "in", "on", "at", "by", "within", "to", "from", "with", "and", "or",
    "how", "many", "do", "does", "did", "happened", "happen", "often",
    "odds", "rate", "share", "chance", "probability",
    "token", "tokens", "pool", "pools", "coin", "coins", "meme", "memecoin",
    "launch", "launched", "launching", "born", "birth", "yesterday", "today",
    "last", "past", "hour", "hours", "hr", "hrs", "day", "days", "week", "weeks",
    "month", "months", "first", "exactly", "around", "approximately",
    "one", "seven", "h", "d",
    "dead", "death", "die", "died", "mortality", "survival", "reach", "reached",
    "reaches", "hit", "make", "made", "multiple", "x",
    "mcap", "market", "cap", "fdv", "fully", "diluted", "valuation", "volume",
    "price", "liquidity", "reserve", "under", "below", "less", "than", "most",
    "no", "more", "over", "above", "greater", "least", "equal", "equals",
    "which", "launchpad", "launchpads", "dex", "dexes", "platform", "platforms",
    "compare", "lowest", "highest", "best", "worst", "smallest", "largest",
    "confidence", "interval", "ci", "percent", "usd",
    "all", "any", "some", "new", "live", "old",
} | set(MONTHS)


def _reject_unknown_words(q, launchpad_span, metric_spans):
    """Fail closed when alphabetic words outside the fixed grammar remain."""
    scan = q
    spans = list(metric_spans)
    if launchpad_span:
        spans.append(launchpad_span)
    scan = _blank_spans(scan, spans)
    unknown = []
    for m in re.finditer(r"(?<![a-z0-9])[a-z]+(?:'[a-z]+)?", scan):
        word = m.group(0)
        if word not in _RESIDUE_WORDS and not re.fullmatch(r"[kmb]", word):
            unknown.append(word)
    if unknown:
        raise UnsupportedQuestion(
            f"unsupported wording in the question: {' '.join(sorted(set(unknown)))}")


def parse_question(question, now=None):
    """Parse a question into a deterministic query plan.

    Raises UnsupportedQuestion when the fixed grammar cannot ground the words.
    The returned plan is JSON-serializable and is echoed in API responses.
    """
    original = _normalize(question)
    q = original.lower()
    if not q:
        raise UnsupportedQuestion("ask a question about the cohort")
    if len(q) > 500:
        raise UnsupportedQuestion("questions are limited to 500 characters")
    now = _utcnow(now)
    if re.search(r"\bor\b", q):
        raise UnsupportedQuestion(
            "boolean OR constraints are not supported; ask one constraint at a time")
    chain_qualifiers = {"solana", "solana-based", "solana-only", "solana-chain", "solana-native"}
    for token in re.finditer(r"(?<![a-z0-9_.-])([a-z0-9][a-z0-9_.-]*)(?![a-z0-9_.-])", q):
        if token.group(1) in chain_qualifiers:
            raise UnsupportedQuestion(
                "Solana asset/chain wording is not a stored cohort filter")
    launchpad, launchpad_span = _parse_launchpad(q)
    outcome_scan = q
    if launchpad_span:
        start, end = launchpad_span
        if q[start:end].endswith("-launched-on"):
            end -= 3
        outcome_scan = q[:start] + " " * (end - start) + q[end:]
    metric_filters, metric_spans = _parse_metric_filters(outcome_scan)
    filter_scan = _blank_spans(q, metric_spans)
    if len(_launchpad_candidates(filter_scan)) > 1:
        raise UnsupportedQuestion(
            "launchpad filters cannot be combined; ask for one launchpad at a time")
    outcome = _parse_outcome(q, launchpad_span)
    time_filter = _parse_time_filter(outcome_scan, now)
    _reject_unsupported_time_constraint(outcome_scan, time_filter)
    _reject_unknown_words(q, launchpad_span, metric_spans)

    comparison = re.search(r"\b(?:which|what)\s+(?:launchpad|dex|platform)\b", q)
    compare_word = _comparison_word(q)
    if comparison or re.search(r"\bcompare\s+(?:launchpads|dexes|platforms)\b", q):
        if not compare_word:
            raise UnsupportedQuestion(
                "launchpad comparisons need lowest, highest, best, or worst")
        word = compare_word
        if word in ("lowest", "smallest", "least"):
            direction = "asc"
        elif word in ("highest", "largest", "most"):
            direction = "desc"
        else:
            dead_kind = OUTCOMES[outcome]["kind"] == "dead"
            direction = "asc" if (word == "best") == dead_kind else "desc"
        if launchpad:
            raise UnsupportedQuestion(
                "launchpad comparisons cannot also restrict the cohort to one launchpad")
        kind = "launchpad_comparison"
    elif compare_word:
        raise UnsupportedQuestion(
            "ranked answers need a launchpad comparison question such as which launchpad")
    elif re.search(r"\bhow\s+many\b", q):
        kind = "cohort_count"
    elif re.search(
            r"\b(odds|rate|share|chance|probability|often|what\s+happened|what\s+are|what\s+is|how\s+do)\b", q):
        kind = "cohort_rate"
    else:
        raise UnsupportedQuestion(
            "supported questions ask for a cohort rate, a cohort count, or the "
            "lowest/highest launchpad for a supported outcome")

    outcome_explicit = bool(re.search(
        r"\b(?:dead|death(?:\s+rate)?|die(?:d)?|mortality(?:\s+rate)?)\b|\b[25]x\b", outcome_scan))
    return {
        "kind": kind,
        "question": original,
        "outcome": outcome,
        "outcome_explicit": outcome_explicit,
        "outcome_label": OUTCOMES[outcome]["label"],
        "outcome_short": OUTCOMES[outcome]["short"],
        "direction": direction if kind == "launchpad_comparison" else None,
        "launchpad": launchpad,
        "time": time_filter,
        "metric_filters": metric_filters,
        "cohort": "unbiased survivorship-free labelled cohort",
    }


def _money(v):
    if v >= 1_000_000_000:
        return f"${v / 1_000_000_000:.1f}B"
    if v >= 1_000_000:
        return f"${v / 1_000_000:.1f}M"
    if v >= 1_000:
        return f"${v / 1_000:.1f}k"
    return f"${v:.2f}"


def _where(plan):
    clauses = ["c.candle_count > 0", "c.unbiased = 1"]
    params = []
    if plan.get("launchpad"):
        clauses.append("c.dex = ?")
        params.append(plan["launchpad"])
    tf = plan.get("time")
    if tf:
        clauses.append("c.created_at >= ?")
        params.append(tf["start"])
        clauses.append("c.created_at < ?")
        params.append(tf["end"])
    allowed_columns = {v[0] for v in METRICS.values()}
    for flt in plan.get("metric_filters", []):
        column = flt["column"]
        if column not in allowed_columns or flt["op"] not in ("<", "<=", ">", ">="):
            raise UnsupportedQuestion("unsupported metric filter")
        clauses.append(f"p.{column} {flt['op']} ?")
        params.append(flt["value"])
    return clauses, params


def _base_from(outcome=None):
    outcome_join = ""
    if outcome:
        outcome_join = ("LEFT JOIN pool_outcomes o ON o.address = c.address "
                        "AND o.outcome = ?")
    return (f"FROM pool_cohort c {outcome_join} "
            "LEFT JOIN pools p ON p.address = c.address")


def _one_line(sql):
    return " ".join(sql.split())


def execute_plan(registry_path, plan):
    """Run a parsed plan against the registry, read-only.

    Returns rows and the exact parameterized SQL. Values are never interpolated
    into the SQL text, so question text cannot change the query shape.
    """
    if not os.path.exists(registry_path):
        raise DataUnavailable(f"registry database not found: {registry_path}")
    clauses, params = _where(plan)
    where = " AND ".join(clauses)
    kind = plan["kind"]
    try:
        con = sqlite3.connect(f"file:{registry_path}?mode=ro", uri=True)
        try:
            if kind == "cohort_count" and plan.get("outcome_explicit"):
                sql = ("SELECT COUNT(*) AS matched, "
                       "COALESCE(SUM(CASE WHEN o.observable = 1 AND o.value IS NOT NULL "
                       "THEN 1 ELSE 0 END), 0) AS observable, "
                       "COALESCE(SUM(CASE WHEN o.observable = 1 AND o.value = 1 "
                       "THEN 1 ELSE 0 END), 0) AS successes, "
                       "COALESCE(SUM(CASE WHEN o.address IS NULL "
                       "THEN 1 ELSE 0 END), 0) AS missing "
                       f"{_base_from(plan['outcome'])} WHERE {where}")
                row = con.execute(sql, [plan["outcome"]] + params).fetchone()
                matched, observable, successes, missing = (
                    int(row[0] or 0), int(row[1] or 0), int(row[2] or 0),
                    int(row[3] or 0))
                result = _rate_result(kind, plan["outcome"], matched, observable,
                                      successes, missing)
            elif kind == "cohort_count":
                sql = (f"SELECT COUNT(*) AS matched {_base_from()} WHERE {where}")
                row = con.execute(sql, params).fetchone()
                matched = row[0] or 0
                result = {"kind": kind, "matched": matched,
                          "n": matched, "lookalike_count": matched}
            elif kind == "cohort_rate":
                sql = ("SELECT COUNT(*) AS matched, "
                       "COALESCE(SUM(CASE WHEN o.observable = 1 AND o.value IS NOT NULL "
                       "THEN 1 ELSE 0 END), 0) AS observable, "
                       "COALESCE(SUM(CASE WHEN o.observable = 1 AND o.value = 1 "
                       "THEN 1 ELSE 0 END), 0) AS successes, "
                       "COALESCE(SUM(CASE WHEN o.address IS NULL "
                       "THEN 1 ELSE 0 END), 0) AS missing "
                       f"{_base_from(plan['outcome'])} WHERE {where}")
                row = con.execute(sql, [plan["outcome"]] + params).fetchone()
                matched, observable, successes, missing = (
                    int(row[0] or 0), int(row[1] or 0), int(row[2] or 0),
                    int(row[3] or 0))
                result = _rate_result(kind, plan["outcome"], matched, observable,
                                      successes, missing)
            elif kind == "launchpad_comparison":
                sql = ("SELECT c.dex AS launchpad, COUNT(*) AS matched, "
                       "COALESCE(SUM(CASE WHEN o.observable = 1 AND o.value IS NOT NULL "
                       "THEN 1 ELSE 0 END), 0) AS observable, "
                       "COALESCE(SUM(CASE WHEN o.observable = 1 AND o.value = 1 "
                       "THEN 1 ELSE 0 END), 0) AS successes, "
                       "COALESCE(SUM(CASE WHEN o.address IS NULL "
                       "THEN 1 ELSE 0 END), 0) AS missing "
                       f"{_base_from(plan['outcome'])} WHERE {where} "
                       "GROUP BY c.dex ORDER BY c.dex")
                rows = []
                for launchpad, matched, observable, successes, missing in con.execute(
                        sql, [plan["outcome"]] + params):
                    r = _rate_result("launchpad_row", plan["outcome"],
                                     int(matched or 0), int(observable or 0),
                                     int(successes or 0), int(missing or 0))
                    r["launchpad"] = launchpad or "unknown"
                    rows.append(r)
                ranked = _rank_rows(rows, plan["direction"])
                result = {"kind": kind, "rows": rows,
                          "winner": dict(ranked[0]) if ranked else None}
                params = [plan["outcome"]] + params
            else:
                raise UnsupportedQuestion(f"unsupported query kind: {kind}")
        finally:
            con.close()
    except sqlite3.Error as e:
        raise DataUnavailable(f"the registry cohort tables could not be read: {e}")
    outcome_joined = (kind == "cohort_rate" or
                      (kind == "cohort_count" and plan.get("outcome_explicit")))
    if outcome_joined:
        params = [plan["outcome"]] + params
    result["query"] = {
        "sql": _one_line(sql),
        "params": params,
        "source_tables": (["pool_cohort", "pool_outcomes", "pools"] if outcome_joined
                          else ["pool_cohort", "pools"]),
        "read_only": True,
    }
    return result


def _rank_rows(rows, direction):
    observable = [r for r in rows if r["n"]]
    if direction == "desc":
        return sorted(observable, key=lambda r: (-r["p"], r["launchpad"]))
    return sorted(observable, key=lambda r: (r["p"], r["launchpad"]))


def _rate_result(kind, outcome, matched, observable, successes, missing=0):
    n = observable
    censored = max(0, matched - observable - missing)
    out = {"kind": kind, "outcome": outcome, "matched": matched,
           "n": n, "lookalike_count": n, "successes": successes,
           "censored": censored, "missing_labels": missing}
    if n:
        lo, hi = features.wilson(successes, n)
        out.update({"p": round(successes / n, 6),
                    "ci95": [round(lo, 6), round(hi, 6)]})
    else:
        out.update({"p": None, "ci95": None})
    return out


def _pct(p):
    return f"{p * 100:.1f}%"


def _scope(plan):
    bits = []
    if plan.get("launchpad"):
        bits.append(f"{plan['launchpad']} pools")
    else:
        bits.append("pools")
    if plan.get("time"):
        bits.append(plan["time"]["label"])
    for flt in plan.get("metric_filters", []):
        bits.append(f"with {flt['label']} {flt['op_label']} {_money(flt['value'])}")
    return " ".join(bits)


def _availability_note(result):
    parts = []
    if result.get("censored"):
        parts.append(f"{result['censored']:,} matching pools are censored for this outcome")
    if result.get("missing_labels"):
        parts.append(f"{result['missing_labels']:,} matching pools have no stored outcome label (rebuild pending)")
    return "; ".join(parts)


def format_answer(plan, result):
    """Render only numbers present in the executed result."""
    outcome = OUTCOMES[plan["outcome"]]
    scope = _scope(plan)
    if result["kind"] == "cohort_count":
        matched = result["matched"]
        if not plan.get("outcome_explicit"):
            return (f"The cohort has {matched:,} matching {scope}. "
                    f"N={matched:,} matched survivorship-free labelled pools.")
        n, successes = result["n"], result["successes"]
        if not n:
            if matched:
                answer = ("This cannot be answered from the cohort yet: "
                          f"{matched:,} {scope} match, but none has an observable "
                          f"{outcome['label']} outcome, so N=0 and no count is computed.")
                note = _availability_note(result)
                return answer + (f" Availability: {note}." if note else "")
            return ("This cannot be answered from the cohort: no survivorship-free "
                    f"labelled {scope} match, so N=0 and no count is computed.")
        answer = (f"{successes:,} of {n:,} observable {scope} {outcome['past']}. "
                  f"N={n:,} observable pools.")
        if result["censored"]:
            answer += f" {result['censored']:,} matching pools are censored for this outcome."
        if result["missing_labels"]:
            answer += (f" {result['missing_labels']:,} matching pools have no stored "
                       "outcome label (rebuild pending).")
        return answer
    if result["kind"] == "cohort_rate":
        n, successes, matched = result["n"], result["successes"], result["matched"]
        if not n:
            if matched:
                answer = ("This cannot be answered from the cohort yet: "
                          f"{matched:,} {scope} match, but none has an observable "
                          f"{outcome['label']} outcome, so N=0 and no rate is computed.")
                note = _availability_note(result)
                return answer + (f" Availability: {note}." if note else "")
            return ("This cannot be answered from the cohort: no survivorship-free "
                    f"labelled {scope} match, so N=0 and no rate is computed.")
        base = (f"Among {n:,} {scope} with an observable outcome, "
                f"{_pct(result['p'])} {outcome['past']} "
                f"({successes:,}/{n:,}; Wilson 95% CI "
                f"{_pct(result['ci95'][0])}-{_pct(result['ci95'][1])}). "
                f"N={n:,}.")
        extras = []
        if result["censored"]:
            extras.append(f"{result['censored']:,} matching pools are censored for this outcome.")
        if result["missing_labels"]:
            extras.append(f"{result['missing_labels']:,} matching pools have no stored outcome label (rebuild pending).")
        if n < lookalike.ODDS_HIDDEN_BELOW_N:
            extras.append(f"Because N is below {lookalike.ODDS_HIDDEN_BELOW_N}, this is a descriptive cohort statistic rather than product-card odds.")
        return " ".join([base] + extras)
    if result["kind"] == "launchpad_comparison":
        rows = [r for r in result["rows"] if r["n"]]
        if not rows:
            answer = ("This cannot be answered from the cohort: no launchpad has an "
                      f"observable {outcome['label']} outcome for {scope}, so no "
                      "comparison is computed.")
            availability = {
                "censored": sum(r.get("censored", 0) for r in result["rows"]),
                "missing_labels": sum(r.get("missing_labels", 0) for r in result["rows"]),
            }
            note = _availability_note(availability)
            return answer + (f" Availability: {note}." if note else "")
        reverse = plan["direction"] == "desc"
        rows = _rank_rows(rows, plan["direction"])
        winner = rows[0]
        direction = "highest" if reverse else "lowest"
        lead = (f"{winner['launchpad']} has the {direction} observed {outcome['label']} "
                f"rate for {scope}: {_pct(winner['p'])} "
                f"({winner['successes']:,}/{winner['n']:,}; Wilson 95% CI "
                f"{_pct(winner['ci95'][0])}-{_pct(winner['ci95'][1])}). "
                f"N={winner['n']:,}.")
        others = []
        for r in rows[1:6]:
            others.append(f"{r['launchpad']} {_pct(r['p'])} N={r['n']:,}")
        if others:
            lead += " Other launchpads: " + "; ".join(others) + "."
        missing = sum(r.get("missing_labels", 0) for r in result["rows"])
        if missing:
            lead += (f" {missing:,} matching pools have no stored outcome label "
                     "(rebuild pending).")
        small = [r for r in rows if r["n"] < lookalike.ODDS_HIDDEN_BELOW_N]
        if small:
            lead += (f" Rows with N below {lookalike.ODDS_HIDDEN_BELOW_N} are descriptive cohort statistics, "
                     "not product-card odds.")
        return lead
    raise UnsupportedQuestion("unsupported result kind")


def answer_question(registry_path, question, now=None, provenance=None):
    """Parse, execute, and format one cohort question."""
    plan = parse_question(question, now=now)
    result = execute_plan(registry_path, plan)
    answer = format_answer(plan, result)
    payload = {
        "ok": True,
        "question": plan["question"],
        "answer": answer,
        "parsed": {k: v for k, v in plan.items() if k != "question"},
        "result": result,
        "query": result["query"],
        "generated_at": time.strftime(ISO, time.gmtime()),
    }
    if provenance:
        payload["provenance"] = provenance
    return payload

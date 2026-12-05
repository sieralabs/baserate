# Base Rate Telegram bot

[@baserate_solana_bot](https://t.me/baserate_solana_bot) answers a
Solana token with its calibrated cohort odds: paste a mint address in
a private chat and the bot replies with the same card the web product
builds - dead-at-24h and 2x odds of the most similar pools on the same
launchpad at the same age, with the lookalike count and a Wilson 95%
interval, plus the median price path summary and the 24-hour exit
check when available.

The bot is thin glue. Every number comes from the same code the web
card uses - `web/service.py` `CardService` over the lookalike engine
(`engine/lookalike.py`), the path statistics (`web/pathstats.py`) and
the cached CoinGecko layer (`web/live.py`). No odds logic exists in
`bot/`, and no new polling loops or CoinGecko spend: the bot adds no
background refresh of its own, each Telegram chat is charged as one
card client (the web card's per-client allowance: 10 fresh cards a
minute, 300 pools and 600 fresh cards a day), and a repeated query for
one pool inside the 2-minute on-disk cache costs nothing. The bot's
own outbound CoinGecko budget defaults to 1,000 calls a day
(`--calls-per-day`), separate from the web server's.

## Commands

- `/start`, `/help` - the intro: what Base Rate measures, how to use
  the bot.
- Any message containing a Solana address (32-44 base58 characters) -
  the odds card for that token.

Addresses work two ways:

- **mint** (the token contract) - resolved to the newest registry pool
  holding that mint (a token that migrated launchpads has several; the
  newest one is the live pool).
- **pool** address - scored as-is; a pool too fresh for the registry
  (< 5 minutes old) is still tried against CoinGecko.

## The reply

```
Base Rate - QPAD / SOL
pump-fun launchpad, 6.1h old
of the 340 most similar pools at this age:
dead within 24h: 62% (95% CI 57%-67%, N=340)
reached 2x within 7d: 9% (95% CI 6%-12%, N=335)
Median path: at 6h the median comparable pool still trading sat at
0.53x its first-trade price (of 170 trading).
Exit check (next 24h): of 85 comparable pools that traded at this age,
82% still traded a day later, 26% sat below half the entry price and
11% below a tenth.
Scored on live candles, as of 2026-12-05T10:44:00Z.
```

Odds are hidden below N=300 exactly like the web card ("hidden - only
N comparable pools"); no percentage is ever shown for them. Errors
(unknown address, pool not in the registry, CoinGecko down, rate
limits) are one short message each - a traceback never reaches a user.

## Running

Manual:

```bash
python3 bot/bot.py --token-file /root/long-tail/telegram-bot-token
```

The token is read from a file (mode 600), never a command-line value,
and never logged, echoed or written anywhere. Long polling only - no
webhook, no listening port, no server beyond the bot process.

As a daemon (droplet):

```bash
cp bot/baserate-bot.service /etc/systemd/system/
systemctl daemon-reload
systemctl enable --now baserate-bot.service
journalctl -u baserate-bot.service -f
```

## Cost model

One user query costs at most two CoinGecko calls (one OHLCV read, one
pool read) the first time a pool is asked about, zero while the
2-minute cache holds, and nothing at all once the pool is in the
labelled cohort (stored candles). The featured-set refresh belongs to
the web card server, not the bot. Spend is bounded three deep: the
per-chat allowance, the process's own daily cap and CoinGecko's
120-calls-per-minute limiter inside `web/live.py`.

## Tests

```bash
python3 tests/test_bot.py
```

22 tests: address extraction, mint resolution (newest pool wins),
reply formatting (shown odds, hidden odds with no numbers, no-score
reasons, idle-pool exit check, error mapping) and the full message
pipeline - including `answer()` over the real `CardService` + lookalike
engine on a throwaway registry with a stubbed CoinGecko layer. No
network, no real token.

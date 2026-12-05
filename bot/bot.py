#!/usr/bin/env python3
"""Base Rate Telegram bot (@baserate_solana_bot).

    python3 bot/bot.py --token-file /root/long-tail/telegram-bot-token

Long-polls the Bot API with the standard library (no framework, no
webhook) and answers every message with a card built by the same code
the web card uses: web/service.py CardService over the lookalike engine,
the path statistics and the cached CoinGecko layer. The bot adds no
odds, no polling loops and no new CoinGecko spend of its own - each
chat is a card client with the web card's per-client allowance, and
repeated queries for one pool inside the cache TTL cost nothing.

The token is read from a file (never a flag value, never an
environment copy that could leak into logs) and is never logged,
echoed or written anywhere. All output is plain text: token names and
odds carry characters Markdown would eat.

Runs under systemd (bot/baserate-bot.service).
"""

import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
for p in (os.path.join(ROOT, "web"), os.path.join(ROOT, "engine"),
          os.path.join(ROOT, "features"), os.path.join(ROOT, "capture")):
    sys.path.insert(0, p)

import reply                                   # noqa: E402
from service import CardService                # noqa: E402

API = "https://api.telegram.org"
POLL_TIMEOUT_S = 30
RETRY_S = 5
MAX_TEXT = 3800            # Telegram's hard cap is 4096


def log(msg):
    sys.stdout.write(f"{time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())} "
                     f"{msg}\n")
    sys.stdout.flush()


class Bot:
    """The poll loop plus per-message handling; the card layer is
    injected so tests can stub it."""

    def __init__(self, token, card, resolve, api=API):
        self.base = f"{api}/bot{token}"
        self.card = card                      # (address, client) -> payload
        self.resolve = resolve                # address -> pool address | None
        self.offset = 0
        self.opener = urllib.request.build_opener()

    # ---- Bot API ------------------------------------------------------
    def _call(self, method, payload, timeout):
        """One POST; returns the parsed result or None (never raises
        for anything the loop could outlive)."""
        data = json.dumps(payload).encode()
        req = urllib.request.Request(
            self.base + "/" + method, data=data,
            headers={"Content-Type": "application/json"})
        try:
            with self.opener.open(req, timeout=timeout) as r:
                doc = json.loads(r.read().decode() or "{}")
        except (urllib.error.URLError, OSError, ValueError) as e:
            log(f"{method} failed: {e!r}")
            return None
        if not doc.get("ok"):
            log(f"{method} not ok: {doc.get('error_code')} "
                f"{doc.get('description')}")
            return None
        return doc.get("result")

    def get_updates(self, timeout=POLL_TIMEOUT_S):
        """The pending updates, or None when the poll itself failed."""
        return self._call("getUpdates",
                          {"timeout": timeout, "offset": self.offset,
                           "allowed_updates": ["message"]},
                          timeout + 10)

    def send(self, chat_id, text):
        if len(text) > MAX_TEXT:
            text = text[:MAX_TEXT - 3] + "..."
        sent = self._call("sendMessage",
                          {"chat_id": chat_id, "text": text},
                          15)
        return bool(sent)

    # ---- one message ----------------------------------------------------
    def answer(self, message):
        """The reply text for one message (test entry point)."""
        chat_id = message.get("chat", {}).get("id")
        text = message.get("text") or ""
        if not isinstance(text, str) or not text.strip():
            return None
        low = text.strip().split()[0].split("@")[0].lower()
        if low in ("/start", "/help", "start", "help"):
            return reply.INTRO
        address = reply.extract_address(text)
        if not address:
            return reply.HINT
        # a mint resolves to its (newest) pool; a pool address is
        # itself. Unknown either way: still try it as a pool address -
        # a pool born minutes ago may not be in the registry yet.
        pool = self.resolve(address) or address
        try:
            payload, status = self.card(pool, f"tg:{chat_id}")
        except Exception as e:                # the card layer, not the user
            log(f"card failed for {pool}: {e!r}")
            return reply.FAILED
        if status == 200 and payload.get("ok"):
            try:
                return reply.format_card(payload)
            except Exception as e:            # formatting is on us, not the user
                log(f"format failed for {pool}: {e!r}")
                return reply.FAILED
        err = (payload or {}).get("error") or "failed"
        return reply.error_text(err)

    def handle(self, message):
        reply_text = self.answer(message)
        if reply_text is None:
            return
        chat_id = message.get("chat", {}).get("id")
        self.send(chat_id, reply_text)

    # ---- loop ----------------------------------------------------------
    def run(self):
        log("bot up, polling")
        while True:
            try:
                updates = self.get_updates()
            except Exception as e:            # loop survives anything
                updates = None
                log(f"poll error: {e!r}")
            if updates is None:               # failed poll: back off
                time.sleep(RETRY_S)
                continue
            for u in updates:
                self.offset = max(self.offset, u["update_id"] + 1)
                try:
                    if "message" in u:
                        self.handle(u["message"])
                except Exception as e:
                    log(f"update {u['update_id']} failed: {e!r}")


def read_token(path):
    with open(path) as f:
        token = f.read().strip()
    if not token:
        raise SystemExit(f"empty token file: {path}")
    return token


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--token-file",
                    default="/root/long-tail/telegram-bot-token")
    ap.add_argument("--registry",
                    default="/root/long-tail/data/registry.db")
    ap.add_argument("--key-file",
                    default="/root/long-tail/coingecko-api-key")
    ap.add_argument("--cache-dir", default=os.path.join(ROOT, "web",
                                                        "cache"))
    ap.add_argument("--calls-per-day", type=int, default=1000,
                    help="this process's CoinGecko call budget")
    args = ap.parse_args()
    token = read_token(args.token_file)

    service = CardService(registry=args.registry, cache_dir=args.cache_dir,
                          key_file=args.key_file, ttl=120,
                          calls_per_day=args.calls_per_day)

    def card(address, client):
        return service.card(address, client=client)

    Bot(token, card, lambda a: reply.resolve_pool(args.registry, a)).run()


if __name__ == "__main__":
    main()

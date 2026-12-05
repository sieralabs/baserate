#!/usr/bin/env python3
"""CLI for Ask the cohort.

Examples:
  python3 -m ask "what are the odds for pump.fun tokens launched yesterday?"
  python3 -m ask --json 'which launchpad has the lowest dead@24h for tokens under $100k mcap?'
"""

import argparse
import json
import sys

from .core import DataUnavailable, UnsupportedQuestion, answer_question


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("question", help="plain-English cohort question")
    ap.add_argument("--registry", default="/root/long-tail/data/registry.db")
    ap.add_argument("--json", action="store_true",
                    help="print the full API-shaped JSON payload")
    args = ap.parse_args()
    try:
        payload = answer_question(args.registry, args.question)
    except UnsupportedQuestion as e:
        print(f"Unsupported question: {e}", file=sys.stderr)
        return 2
    except DataUnavailable as e:
        print(f"Cannot answer from the registry: {e}", file=sys.stderr)
        return 3
    if args.json:
        print(json.dumps(payload, indent=1, sort_keys=True))
    else:
        print(payload["answer"])
        print("\nQuery run:")
        print(payload["query"]["sql"])
        print("params:", json.dumps(payload["query"]["params"]))
    return 0


if __name__ == "__main__":
    sys.exit(main())

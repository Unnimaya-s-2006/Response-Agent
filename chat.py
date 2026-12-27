#!/usr/bin/env python3
"""Interactive chat CLI for testing the Veldra Incident Response Agent."""
from __future__ import annotations

import argparse

from agent.core import respond


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--user", required=True, help="Employee ID, e.g. E1071")
    ap.add_argument("--session", default="chat-1", help="Session ID")
    args = ap.parse_args()

    print(f"Veldra Incident Agent ready (user={args.user}). Type 'exit' to quit.")
    while True:
        try:
            text = input(f"\n[{args.user}]> ").strip()
        except (EOFError, KeyboardInterrupt):
            break
        if not text or text.lower() in ("exit", "quit"):
            break
        print("\n[agent]>\n" + respond(args.session, args.user, text))


if __name__ == "__main__":
    main()
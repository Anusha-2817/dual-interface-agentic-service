"""Minimal chat client for the agent service (stands in for a UI).

  python -m agent.cli                      # interactive; keeps one conversation
  python -m agent.cli "Book ..."           # one message
  python -m agent.cli --trace              # also print the trace after each reply

  AGENT_URL    default http://127.0.0.1:8001
  API_URL      for the trace, default http://127.0.0.1:8000
  API_KEY      sent as X-API-Key (read from .env when present)
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parent.parent


def _load_dotenv() -> None:
    env = ROOT / ".env"
    if env.exists():
        for line in env.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                key, _, value = line.partition("=")
                os.environ.setdefault(key.strip(), value.strip())


def main() -> int:
    _load_dotenv()
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("message", nargs="?")
    parser.add_argument("--conversation", help="continue this conversation id")
    parser.add_argument("--trace", action="store_true", help="print the trace after each reply")
    args = parser.parse_args()

    agent_url = os.environ.get("AGENT_URL", "http://127.0.0.1:8001").rstrip("/")
    api_url = os.environ.get("API_URL", "http://127.0.0.1:8000").rstrip("/")
    headers = {"X-API-Key": os.environ.get("API_KEY", "")}
    conversation = args.conversation

    with httpx.Client(headers=headers, timeout=httpx.Timeout(600, connect=10)) as http:
        def send(text: str) -> None:
            nonlocal conversation
            body = {"message": text, **({"conversation_id": conversation} if conversation else {})}
            resp = http.post(f"{agent_url}/agent/chat", json=body)
            if resp.status_code != 200:
                print(f"error {resp.status_code}: {resp.text}", file=sys.stderr)
                return
            out = resp.json()
            conversation = out["conversation_id"]
            print(f"agent> {out['answer']}\n       [{out['status']}, {out['steps']} steps, conversation {conversation}]")
            if args.trace:
                trace = http.get(f"{api_url}/conversations/{conversation}/trace").json()
                run = [s for s in trace.get("steps", []) if s["run_id"] == out["run_id"]]
                print(json.dumps(run, indent=2))

        if args.message:
            send(args.message)
            return 0
        while True:
            try:
                text = input("you> ").strip()
            except (EOFError, KeyboardInterrupt):
                print()
                return 0
            if text:
                send(text)


if __name__ == "__main__":
    raise SystemExit(main())

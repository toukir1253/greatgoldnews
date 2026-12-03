#!/usr/bin/env python3
"""Telegram failure alert (V2.18 incident fix, 2026-12-03).

Sends the workflow failure alert to Telegram. Deliberately uses ONLY
the standard library (urllib) — the alert must work even when
`pip install -r requirements.txt` fails, which is exactly the failure
it exists to report. The previous inline version (in signal.yml /
news.yml) used `requests` AND had a SyntaxError (an assignment inside
the requests.post() call with a missing comma), so no failure alert
ever reached Telegram.

Env:
  TELEGRAM_TOKEN, TELEGRAM_CHAT_ID — as in the workflows.
  VALIDATION_FAILED — "true" when the validate step failed.
  ALERT_WORKFLOW — "signal" or "news" (which workflow is alerting).

Exit 0 when the alert was sent, or when there is nothing to send
(no token/chat — prints a warning instead of failing). Exit 1 when
Telegram rejects the message.
"""
import json
import os
import sys
import urllib.request

MESSAGES = {
    "signal": {
        "validation": ("⚠️ Gold Signal Bot state validation failed — "
                       "কিছুই save হয়নি। GitHub Actions log দেখুন।"),
        "generic": "⚠️ Gold Signal Bot V2.18 failed. GitHub Actions log দেখুন।",
    },
    "news": {
        "validation": ("⚠️ Gold News state validation failed — "
                       "কিছুই save হয়নি। GitHub Actions log দেখুন।"),
        "generic": "⚠️ Gold News workflow failed. GitHub Actions log দেখুন।",
    },
}


def build_message(workflow, validation_failed):
    kind = "validation" if validation_failed else "generic"
    entry = MESSAGES.get(workflow)
    if entry is None:
        return ("⚠️ Gold Bot state validation failed — কিছুই save হয়নি। "
                "GitHub Actions log দেখুন।" if validation_failed else
                "⚠️ Gold Bot failed. GitHub Actions log দেখুন।")
    return entry[kind]


def send_alert(token, chat, text, urlopen=None):
    """POST one message to Telegram. Raises on transport or API failure."""
    opener = urlopen or urllib.request.urlopen
    req = urllib.request.Request(
        f"https://api.telegram.org/bot{token}/sendMessage",
        data=json.dumps({"chat_id": chat, "text": text}).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with opener(req, timeout=20) as resp:
        body = json.loads(resp.read().decode("utf-8"))
    if not body.get("ok"):
        raise RuntimeError(f"Telegram API rejected the alert: {body}")
    return body


def main():
    token = os.getenv("TELEGRAM_TOKEN", "")
    chat = os.getenv("TELEGRAM_CHAT_ID", "")
    if not token or not chat:
        print("WARNING: alert skipped — TELEGRAM_TOKEN/TELEGRAM_CHAT_ID not set",
              file=sys.stderr)
        return 0
    workflow = os.getenv("ALERT_WORKFLOW", "")
    validation_failed = os.getenv("VALIDATION_FAILED", "") == "true"
    text = build_message(workflow, validation_failed)
    try:
        send_alert(token, chat, text)
    except Exception as exc:
        print(f"ERROR: failure alert could not be sent: {exc}", file=sys.stderr)
        return 1
    print("Failure alert sent to Telegram.")
    return 0


if __name__ == "__main__":
    sys.exit(main())

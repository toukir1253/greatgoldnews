#!/usr/bin/env python3
"""Telegram failure alert (V2.18 incident fix, 2026-12-03; Phase 1 update).

Sends the workflow failure alert to Telegram. Deliberately uses ONLY
the standard library (urllib) — the alert must work even when
`pip install -r requirements.txt` fails, which is exactly the failure
it exists to report. The previous inline version (in signal.yml /
news.yml) used `requests` AND had a SyntaxError (an assignment inside
the requests.post() call with a missing comma), so no failure alert
ever reached Telegram.

Phase 1 changes (vs the V2.18 version in the repo):
  1. Retry: Telegram POST is attempted up to 3 times (5s, then 15s
     backoff) instead of once — Phase 0 found the alert was sent once
     with no retry, so a momentary Telegram outage lost the alert.
  2. Cancelled / timed_out kinds: new messages for runs that were
     cancelled or timed out (Phase 0: `if: failure()` never fires for
     those). Selected via ALERT_KIND ("cancelled" / "timed_out") or via
     ALERT_JOB_STATUS ("cancelled" / "timed_out"). Needs the workflow
     YAML edit in workflow-alert-edit-proposal.md — without it, this
     code path is never reached from the workflow.
  3. GitHub Issue fallback (OPTIONAL, off by default): if Telegram
     fails after all retries AND CREATE_ISSUE_ON_ALERT_FAILURE == "true"
     AND GITHUB_TOKEN is set, a minimal public issue is created
     (workflow + run number + conclusion + run link ONLY — no chat ID,
     no state content, no token). Needs the YAML edit adding
     `issues: write` permission + GITHUB_TOKEN env to the alert step,
     and Toukir's approval (the repo is public).

Env:
  TELEGRAM_TOKEN, TELEGRAM_CHAT_ID — as in the workflows.
  VALIDATION_FAILED — "true" when the validate step failed.
  ALERT_WORKFLOW — "signal" or "news" (which workflow is alerting).
  ALERT_KIND / ALERT_JOB_STATUS — "cancelled" or "timed_out" when the
    run did not fail normally (default: generic failure message).
  CREATE_ISSUE_ON_ALERT_FAILURE — "true" to enable the Issue fallback.
  GITHUB_TOKEN, GITHUB_REPOSITORY, GITHUB_RUN_NUMBER, GITHUB_RUN_ID —
    only used by the Issue fallback.

Exit 0 when the alert was sent (Telegram or Issue fallback), or when
there is nothing to send (no token/chat — prints a warning instead of
failing). Exit 1 when Telegram rejects the message and no fallback
delivered it.
"""
import json
import os
import sys
import time
import urllib.request

MESSAGES = {
    "signal": {
        "validation": ("⚠️ Gold Signal Bot state validation failed — "
                       "কিছুই save হয়নি। GitHub Actions log দেখুন।"),
        "generic": "⚠️ Gold Signal Bot V2.18 failed. GitHub Actions log দেখুন।",
        "cancelled": ("⚠️ Gold Signal Bot run বাতিল (cancelled) হয়েছে — "
                      "কোনো সিগন্যাল/state save হয়নি। GitHub Actions log দেখুন।"),
        "timed_out": ("⚠️ Gold Signal Bot run সময় শেষে থেমেছে (timed out, "
                      "15 মিনিট) — GitHub Actions log দেখুন।"),
    },
    "news": {
        "validation": ("⚠️ Gold News state validation failed — "
                       "কিছুই save হয়নি। GitHub Actions log দেখুন।"),
        "generic": "⚠️ Gold News workflow failed. GitHub Actions log দেখুন।",
        "cancelled": ("⚠️ Gold News run বাতিল (cancelled) হয়েছে — "
                      "কোনো নিউজ/state save হয়নি। GitHub Actions log দেখুন।"),
        "timed_out": ("⚠️ Gold News run সময় শেষে থেমেছে (timed out, "
                      "15 মিনিট) — GitHub Actions log দেখুন।"),
    },
}

MAX_ATTEMPTS = 3
RETRY_DELAYS = (5, 15)  # seconds before attempt 2 and 3
ISSUE_REPO_DEFAULT = "toukir1253/greatgoldnews"


def build_message(workflow, validation_failed, kind="generic"):
    if validation_failed:
        kind = "validation"
    if kind not in ("generic", "validation", "cancelled", "timed_out"):
        kind = "generic"
    entry = MESSAGES.get(workflow)
    if entry is None:
        if kind == "validation":
            return ("⚠️ Gold Bot state validation failed — কিছুই save হয়নি। "
                    "GitHub Actions log দেখুন।")
        if kind == "cancelled":
            return ("⚠️ Gold Bot run বাতিল (cancelled) হয়েছে। "
                    "GitHub Actions log দেখুন।")
        if kind == "timed_out":
            return ("⚠️ Gold Bot run সময় শেষে থেমেছে (timed out)। "
                    "GitHub Actions log দেখুন।")
        return "⚠️ Gold Bot failed. GitHub Actions log দেখুন।"
    return entry[kind]


def resolve_kind():
    """Map ALERT_KIND / ALERT_JOB_STATUS env to a message kind."""
    for raw in (os.getenv("ALERT_KIND", ""), os.getenv("ALERT_JOB_STATUS", "")):
        value = raw.strip().lower()
        if value in ("cancelled", "timed_out"):
            return value
        if value in ("cancel", "timeout"):
            return "cancelled" if value == "cancel" else "timed_out"
    return "generic"


def send_alert(token, chat, text, urlopen=None, attempts=MAX_ATTEMPTS,
               sleep=time.sleep):
    """POST one message to Telegram, retrying on failure.

    Raises RuntimeError only after every attempt failed. `sleep` is
    injectable so tests run without waiting.
    """
    opener = urlopen or urllib.request.urlopen
    last_exc = None
    for attempt in range(1, attempts + 1):
        req = urllib.request.Request(
            f"https://api.telegram.org/bot{token}/sendMessage",
            data=json.dumps({"chat_id": chat, "text": text}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with opener(req, timeout=20) as resp:
                body = json.loads(resp.read().decode("utf-8"))
        except Exception as exc:  # transport error — retry
            last_exc = exc
            print(f"WARNING: alert attempt {attempt}/{attempts} failed: {exc}",
                  file=sys.stderr)
        else:
            if body.get("ok"):
                return body
            last_exc = RuntimeError(
                f"Telegram API rejected the alert: {body}")
            print(f"WARNING: alert attempt {attempt}/{attempts} rejected: {body}",
                  file=sys.stderr)
        if attempt < attempts:
            sleep(RETRY_DELAYS[attempt - 1] if attempt - 1 < len(RETRY_DELAYS)
                  else RETRY_DELAYS[-1])
    raise RuntimeError(
        f"Telegram alert failed after {attempts} attempts: {last_exc}")


def create_github_issue(token, workflow, run_number, run_id, conclusion,
                        urlopen=None):
    """Fallback alert: minimal public GitHub Issue (no secrets, no chat IDs).

    Body contains ONLY the workflow name, run number, conclusion and the
    run link. Returns the created issue's HTML URL. Raises on failure.
    """
    opener = urlopen or urllib.request.urlopen
    repo = os.getenv("GITHUB_REPOSITORY", ISSUE_REPO_DEFAULT)
    server = os.getenv("GITHUB_SERVER_URL", "https://github.com")
    run_url = (f"{server}/{repo}/actions/runs/{run_id}"
               if run_id else f"{server}/{repo}/actions")
    title = f"⚠️ Gold bot workflow alert: {workflow} run #{run_number} {conclusion}"
    body = ("Automated alert fallback — the Telegram alert could not be delivered.\n\n"
            f"- Workflow: {workflow}\n"
            f"- Run: #{run_number}\n"
            f"- Conclusion: {conclusion}\n"
            f"- Run: {run_url}\n")
    req = urllib.request.Request(
        f"https://api.github.com/repos/{repo}/issues",
        data=json.dumps({"title": title, "body": body}).encode("utf-8"),
        headers={"Content-Type": "application/json",
                 "Accept": "application/vnd.github+json",
                 "Authorization": "Bearer " + token},
        method="POST",
    )
    with opener(req, timeout=20) as resp:
        result = json.loads(resp.read().decode("utf-8"))
    if "html_url" not in result:
        raise RuntimeError(f"GitHub Issue creation failed: {result}")
    return result["html_url"]


def main():
    token = os.getenv("TELEGRAM_TOKEN", "")
    chat = os.getenv("TELEGRAM_CHAT_ID", "")
    if not token or not chat:
        print("WARNING: alert skipped — TELEGRAM_TOKEN/TELEGRAM_CHAT_ID not set",
              file=sys.stderr)
        return 0
    workflow = os.getenv("ALERT_WORKFLOW", "")
    validation_failed = os.getenv("VALIDATION_FAILED", "") == "true"
    kind = resolve_kind()
    text = build_message(workflow, validation_failed, kind)
    try:
        send_alert(token, chat, text)
    except Exception as exc:
        print(f"ERROR: failure alert could not be sent: {exc}", file=sys.stderr)
        # Optional backup channel — only when explicitly enabled.
        if os.getenv("CREATE_ISSUE_ON_ALERT_FAILURE", "") == "true":
            gh_token = os.getenv("GITHUB_TOKEN", "")
            if gh_token:
                try:
                    issue_url = create_github_issue(
                        gh_token, workflow or "unknown",
                        os.getenv("GITHUB_RUN_NUMBER", "?"),
                        os.getenv("GITHUB_RUN_ID", ""),
                        kind if kind in ("cancelled", "timed_out") else "failed")
                    print(f"Fallback alert sent as GitHub Issue: {issue_url}")
                    return 0
                except Exception as issue_exc:
                    print(f"ERROR: GitHub Issue fallback also failed: {issue_exc}",
                          file=sys.stderr)
        return 1
    print("Failure alert sent to Telegram.")
    return 0


if __name__ == "__main__":
    sys.exit(main())

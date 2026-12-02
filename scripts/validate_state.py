#!/usr/bin/env python3
"""Validate bot state + journal files BEFORE a workflow save
(V2.18 Phase 4 item 6).

Usage: python3 scripts/validate_state.py <file> [<file> ...]

The file kind is decided by its name:
  state.json             -> bot state (strict schema, mirrors bot.load_state)
  news_state.json        -> news state (mirrors news.load_state)
  sent_journal.jsonl     -> sent journal (one JSON record per line)
  *_cache.json           -> calendar cache ({fetched_at, events})

Exit 0 when every file is valid; exit 1 with "VALIDATION FAILED"
lines otherwise. A missing state.json / news_state.json FAILS
(they are always committed); a missing journal or cache is
skipped with a note (they may not exist yet on a first run).

Stdlib only — this runs in the workflow before any dependency
install is assumed, and in tests without the bot's heavy imports.
"""
import json
import sys
from pathlib import Path

STATE_REQUIRED = ("date", "count", "last_ts", "last_candle",
                  "seen_candles", "open", "history", "dat",
                  "summary", "pending_report", "price_alerts")
NEWS_REQUIRED = ("pre", "now", "seen", "seen_titles", "last_status",
                 "last_calendar_date", "last_forecast_date",
                 "last_analysis_date", "last_weekly_forecast")
DAT_TYPES = {"seen": list, "open": list, "day_counts": dict,
             "stats": dict, "history": list,
             "validation_blocks": list, "last_check": str}
JOURNAL_RESULTS = {"sent", "partial", "failed", "reset"}


def _is_number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _valid_open_trade(trade):
    """Same rules as bot._valid_open_trade (duplicated here on purpose:
    this script must stay import-free of bot.py's heavy dependencies)."""
    if not isinstance(trade, dict):
        return False
    if not isinstance(trade.get("pair"), str) or not trade.get("pair"):
        return False
    if trade.get("side") not in ("BUY", "SELL"):
        return False
    for key in ("entry", "sl", "tp1", "tp2", "lot"):
        if not _is_number(trade.get(key)):
            return False
    if not isinstance(trade.get("entry_bar"), str) or not trade.get("entry_bar"):
        return False
    return True


def _load_json(path):
    """Returns (data, error-or-None)."""
    try:
        return json.loads(Path(path).read_text(encoding="utf-8")), None
    except FileNotFoundError:
        return None, "file not found"
    except (OSError, UnicodeDecodeError) as exc:
        return None, f"unreadable: {exc}"
    except json.JSONDecodeError as exc:
        return None, f"invalid JSON: {exc}"


def validate_state_json(path):
    """Strict check of state.json. Returns a list of problems (empty = OK)."""
    problems = []
    data, err = _load_json(path)
    if err:
        return [err]
    if not isinstance(data, dict):
        return ["top level is not an object"]
    for key in STATE_REQUIRED:
        if key not in data:
            problems.append(f"missing key: {key}")
    if "count" in data and (not isinstance(data["count"], int)
                            or isinstance(data["count"], bool)):
        problems.append("count is not an integer")
    for key in ("date", "last_ts", "last_candle", "summary"):
        if key in data and not isinstance(data[key], str):
            problems.append(f"{key} is not a string")
    for key in ("seen_candles",):
        if key in data:
            if not isinstance(data[key], list):
                problems.append(f"{key} is not a list")
            elif not all(isinstance(v, str) for v in data[key]):
                problems.append(f"{key} has non-string items")
    for key in ("open", "history"):
        if key in data:
            if not isinstance(data[key], list):
                problems.append(f"{key} is not a list")
            elif not all(isinstance(v, dict) for v in data[key]):
                problems.append(f"{key} has non-object items")
    if "price_alerts" in data:
        alerts = data["price_alerts"]
        if not isinstance(alerts, dict):
            problems.append("price_alerts is not an object")
        else:
            for label, entry in alerts.items():
                if not isinstance(entry, dict):
                    problems.append(f"price_alerts[{label!r}] is not an object")
                elif not isinstance(entry.get("armed"), bool):
                    problems.append(f"price_alerts[{label!r}].armed is not a boolean")
    if "dat" in data:
        dat = data["dat"]
        if not isinstance(dat, dict):
            problems.append("dat is not an object")
        else:
            for key, value in dat.items():
                if key not in DAT_TYPES:
                    continue  # unknown dat keys are preserved verbatim
                if not isinstance(value, DAT_TYPES[key]):
                    problems.append(f"dat.{key} has the wrong type")
                    continue
                if key == "open":
                    for i, trade in enumerate(value):
                        if not _valid_open_trade(trade):
                            problems.append(f"dat.open[{i}] is not a valid open trade")
                elif key == "seen":
                    if not all(isinstance(v, str) for v in value):
                        problems.append("dat.seen has non-string items")
                elif key == "history":
                    if not all(isinstance(v, dict) for v in value):
                        problems.append("dat.history has non-object items")
                elif key == "stats":
                    if not all(isinstance(v, dict) for v in value.values()):
                        problems.append("dat.stats has non-object values")
    return problems


def validate_news_state_json(path):
    """Strict check of news_state.json. Returns problems (empty = OK)."""
    problems = []
    data, err = _load_json(path)
    if err:
        return [err]
    if not isinstance(data, dict):
        return ["top level is not an object"]
    for key in NEWS_REQUIRED:
        if key not in data:
            problems.append(f"missing key: {key}")
    for key in ("pre", "now", "seen", "seen_titles"):
        if key in data:
            if not isinstance(data[key], list):
                problems.append(f"{key} is not a list")
            elif not all(isinstance(v, str) for v in data[key]):
                problems.append(f"{key} has non-string items")
    for key in ("last_status", "last_calendar_date", "last_forecast_date",
                "last_analysis_date", "last_weekly_forecast"):
        if key in data and not isinstance(data[key], str):
            problems.append(f"{key} is not a string")
    return problems


def validate_journal(path):
    """Strict check of sent_journal.jsonl. Returns problems (empty = OK)."""
    problems = []
    try:
        lines = Path(path).read_text(encoding="utf-8").splitlines()
    except FileNotFoundError:
        return ["file not found"]
    except (OSError, UnicodeDecodeError) as exc:
        return [f"unreadable: {exc}"]
    for lineno, line in enumerate(lines, 1):
        if not line.strip():
            continue
        try:
            record = json.loads(line)
        except json.JSONDecodeError as exc:
            problems.append(f"line {lineno}: invalid JSON: {exc}")
            continue
        if not isinstance(record, dict):
            problems.append(f"line {lineno}: record is not an object")
            continue
        for key in ("type", "dedup_key", "time"):
            if not isinstance(record.get(key), str) or not record.get(key):
                problems.append(f"line {lineno}: missing/invalid {key}")
        if not isinstance(record.get("chats"), dict):
            problems.append(f"line {lineno}: missing/invalid chats")
        if record.get("result") not in JOURNAL_RESULTS:
            problems.append(f"line {lineno}: missing/invalid result")
    return problems


def validate_calendar_cache(path):
    """Strict check of a calendar cache file. Returns problems (empty = OK)."""
    problems = []
    data, err = _load_json(path)
    if err:
        return [err]
    if not isinstance(data, dict):
        return ["top level is not an object"]
    if "events" not in data:
        problems.append("missing key: events")
    elif not isinstance(data["events"], list):
        problems.append("events is not a list")
    if "fetched_at" in data and not isinstance(data["fetched_at"], str):
        problems.append("fetched_at is not a string")
    if "fetched_week" in data and not isinstance(data["fetched_week"], str):
        problems.append("fetched_week is not a string")
    return problems


def validate_file(path):
    """Validate one file by name. Returns (problems, skipped-reason-or-None).

    A missing journal/cache is skipped (optional file); a missing
    state.json / news_state.json is a failure.
    """
    name = Path(path).name
    if not Path(path).exists():
        if name in ("state.json", "news_state.json"):
            return [f"{name}: file not found"], None
        return [], f"{name} missing (optional, skipped)"
    if name == "state.json":
        return validate_state_json(path), None
    if name == "news_state.json":
        return validate_news_state_json(path), None
    if name == "sent_journal.jsonl":
        return validate_journal(path), None
    if name.endswith("_cache.json"):
        return validate_calendar_cache(path), None
    return [f"unknown file kind: {name}"], None


def main(argv):
    if not argv:
        print("usage: validate_state.py <file> [<file> ...]")
        return 2
    failed = False
    for path in argv:
        problems, skipped = validate_file(path)
        if skipped:
            print(f"OK (skipped): {skipped}")
        elif problems:
            failed = True
            for problem in problems:
                print(f"VALIDATION FAILED: {path}: {problem}")
        else:
            print(f"OK: {path}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

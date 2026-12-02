"""Append-only JSONL sent journal for greatgoldnews (V2.18 Phase 4 item 2).

Why: the audit found a send-then-save duplicate window — a crash
between a Telegram send and the next state.json save made the next run
re-send the same signal. The journal closes it: every journaled send
is recorded (flushed + fsynced) immediately after delivery and BEFORE
the state save, and the next run skips anything the journal already
shows as sent — per chat, so a partial delivery retries only the
failed chats.

Persistence note (honest): in GitHub Actions each run is a fresh
checkout, so the journal only survives across runs because the
workflows commit sent_journal.jsonl (signal.yml / news.yml save steps
run even when the bot step fails). Without that commit the journal
still protects within a run and provides the audit trail, but not
cross-run dedup.

Record shape (the item-4 restore-alert records use the same fields,
kept in-memory only):
    {"type": "dat_signal" | "gold_signal" | "outcome" | "price_alert"
             | "price_alert_rearm" | "daily_report" | "news",
     "dedup_key": "<type>:<stable identity>",
     "time": "<UTC ISO>",
     "chats": {"<chat_id>": "sent" | "failed", ...},
     "result": "sent" | "partial" | "failed" | "reset",
     "error": null | "<first error>",
     "payload": {...}}   # optional, only what reconciliation needs

Rules:
- append-only: records are only ever appended (one line + flush +
  fsync). A reset (price_alert_rearm) is a NEW record with the same
  dedup_key; the LATEST record for a key decides whether it was sent.
- tolerant load: corrupt lines are skipped with a warning, never an
  exception — a damaged journal must never stop the bot run.
- compaction: above MAX_JOURNAL_RECORDS the file is rewritten
  atomically keeping the newest KEEP_AFTER_COMPACT records.
"""
import json
import os
import tempfile
from datetime import datetime, timezone
from pathlib import Path

JOURNAL_FILE = Path("sent_journal.jsonl")
MAX_JOURNAL_RECORDS = 5000
KEEP_AFTER_COMPACT = 3000

UTC = timezone.utc

_index = None        # {dedup_key: {"type", "result", "sent": set, "record"}}
_index_path = None   # JOURNAL_FILE the index was built from
_index_count = 0     # records counted in the index build
_index_bad = 0       # corrupt lines skipped in the index build


def _apply_record(entry, record):
    """Fold one record into a per-key entry.

    Sent chats ACCUMULATE across records for the same key (a retry
    record only lists the retried chats, so the latest record alone
    would forget chats sent earlier). A reset record (e.g.
    price_alert_rearm) clears the accumulated sent set.
    """
    if record.get("result") == "reset":
        return {"type": record["type"], "result": "reset",
                "sent": set(), "record": record}
    if entry is None or entry["type"] != record["type"]:
        entry = {"type": record["type"], "result": None,
                 "sent": set(), "record": None}
    entry["sent"] |= {str(c) for c, v in (record.get("chats") or {}).items()
                      if v == "sent"}
    entry["result"] = record.get("result")
    entry["record"] = record
    return entry


def load_records(path=None):
    """Read all records from *path*, skipping corrupt lines.

    Returns ``(records, bad_lines)``. Never raises for a corrupt or
    missing file — a damaged journal must never stop the bot run.
    """
    path = Path(path) if path is not None else JOURNAL_FILE
    records = []
    bad = 0
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return records, bad
    except OSError as exc:
        print(f"WARNING: sent journal unreadable ({path}): {exc}")
        return records, bad
    for line in text.splitlines():
        if not line.strip():
            continue
        try:
            record = json.loads(line)
        except ValueError:
            bad += 1
            continue
        if not isinstance(record, dict) or "type" not in record \
                or "dedup_key" not in record:
            bad += 1
            continue
        records.append(record)
    return records, bad


def _ensure_index():
    global _index, _index_path, _index_count, _index_bad
    if _index is not None and _index_path == JOURNAL_FILE:
        return
    records, bad = load_records()
    _index = {}
    for record in records:
        _index[record["dedup_key"]] = _apply_record(
            _index.get(record["dedup_key"]), record)
    _index_path = JOURNAL_FILE
    _index_count = len(records)
    _index_bad = bad
    if bad:
        print(f"WARNING: sent journal has {bad} corrupt line(s); skipped.")


def reload_index():
    """Drop the cached index (tests; the next call rebuilds it)."""
    global _index, _index_path
    _index = None
    _index_path = None


def latest_record(dedup_key):
    """Latest record for *dedup_key*, or None."""
    _ensure_index()
    entry = _index.get(dedup_key)
    return entry["record"] if entry else None


def records_by_type(record_type):
    """All records of one type, oldest first."""
    _ensure_index()
    records, _ = load_records()
    return [r for r in records if r.get("type") == record_type]


def sent_chats_for(dedup_key, record_type):
    """Chat IDs the journal shows as sent for this key (accumulated
    across all records for the key, cleared by a reset record)."""
    _ensure_index()
    entry = _index.get(dedup_key)
    if entry is None or entry["type"] != record_type:
        return set()
    return set(entry["sent"])


def pending_chats(dedup_key, record_type, chat_ids):
    """Chats in *chat_ids* not yet sent for this key (all on first try,
    only the failed ones on a retry, all again after a reset record)."""
    sent = sent_chats_for(dedup_key, record_type)
    return [c for c in chat_ids if str(c) not in sent]


def build_record(record_type, dedup_key, chats, errors=None, payload=None,
                 result=None):
    """Build a journal record from per-chat results.

    *chats*: {chat_id: "sent"|"failed"}. *result* is derived when not
    given (all sent -> "sent", some -> "partial", none -> "failed");
    pass result="reset" for reset records (e.g. price_alert_rearm).
    """
    chats = {str(c): v for c, v in (chats or {}).items()}
    if result is None:
        values = list(chats.values())
        if values and all(v == "sent" for v in values):
            result = "sent"
        elif any(v == "sent" for v in values):
            result = "partial"
        else:
            result = "failed"
    error = None
    if errors:
        error = next(iter(errors.values()), None)
        error = str(error) if error is not None else None
    record = {
        "type": record_type,
        "dedup_key": dedup_key,
        "time": datetime.now(UTC).isoformat(),
        "chats": chats,
        "result": result,
        "error": error,
    }
    if payload is not None:
        record["payload"] = payload
    return record


def append_record(record):
    """Append one record (line + flush + fsync). Never raises.

    Returns True on success, False on failure (a warning is printed;
    the send already happened, so the run continues with dedup
    degraded for that key — a loud warning, not a silent loss).
    """
    line = json.dumps(record, ensure_ascii=False) + "\n"
    try:
        with open(JOURNAL_FILE, "a", encoding="utf-8") as fh:
            fh.write(line)
            fh.flush()
            os.fsync(fh.fileno())
    except OSError as exc:
        print(f"WARNING: sent journal append failed ({JOURNAL_FILE}): {exc}")
        return False
    # If the index was already cached, this record is not in it yet, so
    # count it; if _ensure_index() rebuilds from disk instead, the new
    # record is already counted (do NOT count it twice).
    was_cached = _index is not None and _index_path == JOURNAL_FILE
    _ensure_index()
    _index[record["dedup_key"]] = _apply_record(
        _index.get(record["dedup_key"]), record)
    global _index_count
    if was_cached:
        _index_count += 1
    _maybe_compact()
    return True


def _fsync_dir(directory):
    fd = os.open(directory, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _maybe_compact():
    """Above MAX_JOURNAL_RECORDS, rewrite atomically keeping the newest
    KEEP_AFTER_COMPACT records. Never raises."""
    if _index_count <= MAX_JOURNAL_RECORDS:
        return
    try:
        records, _ = load_records()
        keep = records[-KEEP_AFTER_COMPACT:]
        fd, tmp_name = tempfile.mkstemp(prefix=".sent_journal.",
                                        suffix=".tmp",
                                        dir=str(JOURNAL_FILE.parent))
        tmp = Path(tmp_name)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                for record in keep:
                    fh.write(json.dumps(record, ensure_ascii=False) + "\n")
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, JOURNAL_FILE)
            _fsync_dir(JOURNAL_FILE.parent)
        finally:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass
        reload_index()
        _ensure_index()
        print(f"NOTE: sent journal compacted to {len(keep)} records.")
    except OSError as exc:
        print(f"WARNING: sent journal compaction failed: {exc}")

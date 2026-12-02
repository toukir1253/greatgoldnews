"""Tests for V2.18 Phase 4 item 2 — Sent Journal (sent_journal.py + bot.py).

Covers, per the item-2 instructions:
- append-only JSONL: records round-trip with type, dedup_key,
  timestamp, per-chat results; build_record derives sent/partial/
  failed; corrupt lines are skipped, never fatal;
- duplicate prevention: same dedup key sends once; a second call
  sends nothing;
- partial delivery: only the failed chat is retried; after it
  succeeds, no further send happens;
- total failure: raises (same contract as send), failed record kept,
  next call retries all chats;
- journal append failure never stops the run;
- price-alert re-arm: a reset record unblocks the next firing;
- crash simulation (the core of item 2): send + journal, then
  discard the in-memory state without saving (crash); a fresh load
  + reconcile + re-send attempt sends NOTHING again (DAT, gold and
  price-alert variants);
- startup reconciliation: journaled DAT/gold signals restore open
  trades, seen keys, count and last_ts; an outcome already reported
  never re-opens a trade; a corrupt journal warns and changes nothing;
  reconcile is idempotent;
- journal replay: re-reading the file reproduces the same dedup
  decisions as the in-memory index;
- news batch key: stable for the same batch, different otherwise.

No network, no Telegram, no live state — _send_to_chats is stubbed
and the journal lives in tmp. Run: pytest tests/test_sent_journal.py
"""
import json
from pathlib import Path

import pytest

import bot
import sent_journal


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

@pytest.fixture()
def journal(tmp_path, monkeypatch):
    monkeypatch.setattr(sent_journal, "JOURNAL_FILE",
                        tmp_path / "sent_journal.jsonl")
    sent_journal.reload_index()
    return tmp_path / "sent_journal.jsonl"


@pytest.fixture()
def sender(monkeypatch, journal):
    """Stub the Telegram transport; record every attempted delivery."""
    calls = []
    monkeypatch.setattr(bot, "TOKEN", "test-token")
    monkeypatch.setattr(bot, "CHATS", ["111", "222"])
    monkeypatch.setattr(bot, "REPLY_TO", None)

    def _fake(message, chat_ids, parse_mode=None):
        calls.append((message, list(chat_ids)))
        return {c: "sent" for c in chat_ids}, {}
    monkeypatch.setattr(bot, "_send_to_chats", _fake)
    return calls


def _read_lines(path):
    return [json.loads(line) for line in Path(path).read_text(
        encoding="utf-8").splitlines() if line.strip()]


def _dat_trade():
    return {"pair": "EURUSD", "side": "SELL", "pattern": "Bearish Engulfing",
            "entry": 1.08578, "sl": 1.08743, "tp1": 1.08329, "tp2": 1.08081,
            "risk": 0.001656, "lot": 0.06, "spread": 0.0001, "dir": -1,
            "entry_bar": "2026-12-02 17:00:00+06:00", "tp1_done": False,
            "r_banked": 0.0}


def _gold_candidate():
    return {"candle": "2026-12-02T18:45:00-05:00", "strategy": "EMA Pullback",
            "side": "BUY", "entry": 3620.0, "sl": 3610.0, "tp": 3640.0,
            "entry_spot": 3620.0, "sl_spot": 3610.0, "tp_spot": 3640.0,
            "score": 80, "rsi": 55.0, "quote_time": "2026-12-02T18:45:00Z",
            "drift": 0.1, "price_source": "স্পট", "spot_shift": 0.0,
            "category": "strong", "high_confidence": False}


def _base_state():
    return {"date": "2026-12-02", "count": 0, "last_ts": "",
            "last_candle": "", "seen_candles": [], "open": [], "history": [],
            "dat": {"seen": [], "open": [], "day_counts": {}, "stats": {},
                    "last_check": "", "history": []},
            "summary": "", "pending_report": None,
            "price_alerts": {"সাপোর্ট": {"armed": True},
                             "রেজিস্ট্যান্স": {"armed": True}}}


# ---------------------------------------------------------------------------
# Journal primitives
# ---------------------------------------------------------------------------

def test_append_and_load_round_trip(journal):
    rec = sent_journal.build_record("dat_signal", "dat_signal:X",
                                    {"111": "sent", "222": "sent"})
    assert sent_journal.append_record(rec) is True
    records, bad = sent_journal.load_records()
    assert bad == 0 and len(records) == 1
    assert records[0]["type"] == "dat_signal"
    assert records[0]["dedup_key"] == "dat_signal:X"
    assert records[0]["result"] == "sent"
    assert records[0]["chats"] == {"111": "sent", "222": "sent"}
    assert records[0]["time"].endswith("+00:00")


def test_build_record_result_derivation():
    assert sent_journal.build_record("x", "k", {"1": "sent"})["result"] == "sent"
    assert sent_journal.build_record(
        "x", "k", {"1": "sent", "2": "failed"})["result"] == "partial"
    assert sent_journal.build_record(
        "x", "k", {"1": "failed"})["result"] == "failed"
    assert sent_journal.build_record(
        "x", "k", {}, result="reset")["result"] == "reset"


def test_pending_chats_first_partial_reset(journal):
    key = "price_alert:সাপোর্ট"
    assert sent_journal.pending_chats(key, "price_alert", ["111", "222"]) == ["111", "222"]
    sent_journal.append_record(sent_journal.build_record(
        "price_alert", key, {"111": "sent", "222": "failed"}))
    assert sent_journal.pending_chats(key, "price_alert", ["111", "222"]) == ["222"]
    sent_journal.append_record(sent_journal.build_record(
        "price_alert", key, {"222": "sent"}))
    assert sent_journal.pending_chats(key, "price_alert", ["111", "222"]) == []
    sent_journal.append_record(sent_journal.build_record(
        "price_alert_rearm", key, {}, result="reset"))
    assert sent_journal.pending_chats(key, "price_alert", ["111", "222"]) == ["111", "222"]


def test_corrupt_lines_skipped_never_fatal(journal):
    journal.write_text('{"type": "dat_signal", "dedup_key": "k1", "time": "t", "chats": {}, "result": "sent", "error": null}\n'
                       'not json at all\n'
                       '{"type": "x"}\n'
                       '[1, 2]\n'
                       '{"type": "gold_signal", "dedup_key": "k2", "time": "t", "chats": {}, "result": "sent", "error": null}\n',
                       encoding="utf-8")
    sent_journal.reload_index()
    records, bad = sent_journal.load_records()
    assert bad == 3 and len(records) == 2
    assert sent_journal.latest_record("k1")["type"] == "dat_signal"
    assert sent_journal.latest_record("k2")["type"] == "gold_signal"
    assert sent_journal.pending_chats("k1", "dat_signal", ["111"]) == ["111"]


def test_missing_journal_is_empty(journal):
    records, bad = sent_journal.load_records()
    assert records == [] and bad == 0
    assert sent_journal.latest_record("nope") is None


def test_append_failure_never_raises(tmp_path, monkeypatch):
    monkeypatch.setattr(sent_journal, "JOURNAL_FILE",
                        tmp_path / "no-such-dir" / "sent_journal.jsonl")
    sent_journal.reload_index()
    rec = sent_journal.build_record("x", "k", {"1": "sent"})
    assert sent_journal.append_record(rec) is False


def test_compaction_keeps_newest(tmp_path, monkeypatch):
    monkeypatch.setattr(sent_journal, "JOURNAL_FILE",
                        tmp_path / "sent_journal.jsonl")
    monkeypatch.setattr(sent_journal, "MAX_JOURNAL_RECORDS", 5)
    monkeypatch.setattr(sent_journal, "KEEP_AFTER_COMPACT", 3)
    sent_journal.reload_index()
    for i in range(7):
        sent_journal.append_record(sent_journal.build_record(
            "dat_signal", f"k{i}", {"111": "sent"}))
    records, _ = sent_journal.load_records()
    # 6th append compacts to the newest 3 ([k3, k4, k5]); the 7th
    # appends on top of the compacted file.
    assert [r["dedup_key"] for r in records] == ["k3", "k4", "k5", "k6"]
    assert sent_journal.latest_record("k6") is not None
    assert sent_journal.latest_record("k0") is None


# ---------------------------------------------------------------------------
# send_journaled: dedup, partial retry, total failure
# ---------------------------------------------------------------------------

def test_send_once_then_suppressed(sender, journal):
    _, delivered = bot.send_journaled("dat_signal", "dat_signal:X", "hello")
    assert delivered is True and len(sender) == 1
    assert sender[0][1] == ["111", "222"]
    _, delivered = bot.send_journaled("dat_signal", "dat_signal:X", "hello")
    assert delivered is False and len(sender) == 1


def test_partial_failure_retries_only_failed_chat(sender, journal, monkeypatch):
    calls = {"n": 0}

    def _flaky(message, chat_ids, parse_mode=None):
        calls["n"] += 1
        sender.append((message, list(chat_ids)))
        if calls["n"] == 1:
            return {"111": "sent", "222": "failed"}, {"222": "timeout"}
        return {c: "sent" for c in chat_ids}, {}
    monkeypatch.setattr(bot, "_send_to_chats", _flaky)
    record, delivered = bot.send_journaled("gold_signal", "gold_signal:X", "m")
    assert delivered is True and record["result"] == "partial"
    assert sender[0][1] == ["111", "222"]
    record, delivered = bot.send_journaled("gold_signal", "gold_signal:X", "m")
    assert delivered is True and record["result"] == "sent"
    assert sender[1][1] == ["222"], "retry must go only to the failed chat"
    _, delivered = bot.send_journaled("gold_signal", "gold_signal:X", "m")
    assert delivered is False and len(sender) == 2


def test_total_failure_raises_and_retries_all(sender, journal, monkeypatch):
    def _down(message, chat_ids, parse_mode=None):
        sender.append((message, list(chat_ids)))
        return {c: "failed" for c in chat_ids}, {c: "down" for c in chat_ids}
    monkeypatch.setattr(bot, "_send_to_chats", _down)
    with pytest.raises(RuntimeError, match="all chats"):
        bot.send_journaled("outcome", "outcome:X", "m")
    records, _ = sent_journal.load_records()
    assert records[0]["result"] == "failed"
    with pytest.raises(RuntimeError, match="all chats"):
        bot.send_journaled("outcome", "outcome:X", "m")
    assert len(sender) == 2, "failed send must be retried to all chats"


def test_journal_append_failure_does_not_stop_send(sender, journal, monkeypatch):
    monkeypatch.setattr(sent_journal, "append_record", lambda r: False)
    _, delivered = bot.send_journaled("dat_signal", "dat_signal:X", "m")
    assert delivered is True and len(sender) == 1


def test_manual_then_scheduled_targets_each_get_it_once(
        sender, journal, monkeypatch):
    monkeypatch.setattr(bot, "REPLY_TO", "999")
    _, delivered = bot.send_journaled("dat_signal", "dat_signal:X", "m")
    assert delivered is True and sender[0][1] == ["999"]
    monkeypatch.setattr(bot, "REPLY_TO", None)
    _, delivered = bot.send_journaled("dat_signal", "dat_signal:X", "m")
    assert delivered is True and sender[1][1] == ["111", "222"]
    _, delivered = bot.send_journaled("dat_signal", "dat_signal:X", "m")
    assert delivered is False and len(sender) == 2


# ---------------------------------------------------------------------------
# Crash simulation: send + journal, crash before save, fresh load
# ---------------------------------------------------------------------------

def test_crash_between_send_and_save_no_duplicate_dat(
        tmp_path, monkeypatch, sender, journal):
    """Run 1 sends the DAT signal and journals it, then 'crashes'
    (in-memory state discarded, nothing saved). Run 2 loads the old
    file, reconciles, and tries to send again: nothing goes out."""
    state_file = tmp_path / "state.json"
    monkeypatch.setattr(bot, "STATE", state_file)
    state_file.write_text(json.dumps(_base_state(), ensure_ascii=False),
                          encoding="utf-8")
    # Run 1: run_dat_check already marked seen+open in memory.
    state = bot.load_state()
    trade = _dat_trade()
    state["dat"]["seen"].append("EURUSD|2026-12-02 17:00:00+06:00|SELL")
    state["dat"]["open"].append(trade)
    _, delivered = bot.send_journaled(
        "dat_signal", "dat_signal:EURUSD|2026-12-02 17:00:00+06:00|SELL",
        "DAT SELL EURUSD", payload=bot._json_safe(trade))
    assert delivered is True
    # CRASH: no save_state call — the file on disk is still the old one.
    # Run 2: fresh process, fresh load.
    sent_journal.reload_index()
    state2 = bot.load_state()
    assert state2["dat"]["open"] == []  # the crash lost the in-memory mark
    bot.reconcile_journal(state2)
    assert len(state2["dat"]["open"]) == 1  # restored from the journal
    assert state2["dat"]["open"][0]["entry"] == 1.08578
    _, delivered = bot.send_journaled(
        "dat_signal", "dat_signal:EURUSD|2026-12-02 17:00:00+06:00|SELL",
        "DAT SELL EURUSD", payload=bot._json_safe(trade))
    assert delivered is False
    assert len(sender) == 1, "the signal went out exactly once"


def test_crash_between_send_and_save_no_duplicate_gold(
        tmp_path, monkeypatch, sender, journal):
    state_file = tmp_path / "state.json"
    monkeypatch.setattr(bot, "STATE", state_file)
    state_file.write_text(json.dumps(_base_state(), ensure_ascii=False),
                          encoding="utf-8")
    cand = _gold_candidate()
    _, delivered = bot.send_journaled(
        "gold_signal", f"gold_signal:{cand['candle']}|{cand['strategy']}",
        "GOLD BUY", payload=bot._json_safe(dict(cand, number=3)))
    assert delivered is True
    # CRASH: no save.
    sent_journal.reload_index()
    state2 = bot.load_state()
    assert state2["count"] == 0 and state2["open"] == []
    bot.reconcile_journal(state2)
    assert state2["count"] == 3
    assert state2["open"][0]["entry"] == 3620.0
    assert state2["seen_candles"] == ["2026-12-02T18:45:00-05:00|EMA Pullback"]
    _, delivered = bot.send_journaled(
        "gold_signal", f"gold_signal:{cand['candle']}|{cand['strategy']}",
        "GOLD BUY", payload=bot._json_safe(dict(cand, number=3)))
    assert delivered is False
    assert len(sender) == 1


def test_crash_between_alert_and_save_no_duplicate(
        tmp_path, monkeypatch, sender, journal):
    state_file = tmp_path / "state.json"
    monkeypatch.setattr(bot, "STATE", state_file)
    state_file.write_text(json.dumps(_base_state(), ensure_ascii=False),
                          encoding="utf-8")
    monkeypatch.setattr(bot, "spot_quote", lambda *a, **k: (3560.0, None, 0))
    # Run 1: alert fires, journaled, then crash (no save).
    state = bot.load_state()
    bot.check_price_alerts(state)
    assert len(sender) == 1
    assert state["price_alerts"]["সাপোর্ট"]["armed"] is False  # memory only
    # Run 2: fresh load still shows armed=True; reconcile disarms it.
    sent_journal.reload_index()
    state2 = bot.load_state()
    assert state2["price_alerts"]["সাপোর্ট"]["armed"] is True
    bot.reconcile_journal(state2)
    assert state2["price_alerts"]["সাপোর্ট"]["armed"] is False
    bot.check_price_alerts(state2)
    assert len(sender) == 1, "the alert went out exactly once"


# ---------------------------------------------------------------------------
# Reconciliation
# ---------------------------------------------------------------------------

def test_reconcile_restores_dat_seen_and_open(journal):
    sent_journal.append_record(sent_journal.build_record(
        "dat_signal",
        "dat_signal:EURUSD|2026-12-02 17:00:00+06:00|SELL",
        {"111": "sent"}, payload=_dat_trade()))
    state = _base_state()
    bot.reconcile_journal(state)
    assert state["dat"]["seen"] == ["EURUSD|2026-12-02 17:00:00+06:00|SELL"]
    assert state["dat"]["open"][0]["entry"] == 1.08578


def test_reconcile_never_reopens_after_outcome(journal):
    sent_journal.append_record(sent_journal.build_record(
        "dat_signal",
        "dat_signal:EURUSD|2026-12-02 17:00:00+06:00|SELL",
        {"111": "sent"}, payload=_dat_trade()))
    sent_journal.append_record(sent_journal.build_record(
        "outcome",
        "outcome:EURUSD|2026-12-02 17:00:00+06:00|SELL|LOSS|2026-12-02T17:30:00+06:00",
        {"111": "sent"}, payload=dict(_dat_trade(), result="LOSS")))
    state = _base_state()
    bot.reconcile_journal(state)
    assert state["dat"]["open"] == [], "a closed trade must never re-open"
    assert state["dat"]["seen"] == ["EURUSD|2026-12-02 17:00:00+06:00|SELL"]


def test_reconcile_gold_restores_count_and_last_ts(journal):
    cand = _gold_candidate()
    sent_journal.append_record(sent_journal.build_record(
        "gold_signal",
        f"gold_signal:{cand['candle']}|{cand['strategy']}",
        {"111": "sent"}, payload=dict(cand, number=5)))
    state = _base_state()
    bot.reconcile_journal(state)
    assert state["count"] == 5
    assert state["open"][0]["side"] == "BUY"
    assert state["last_ts"] != ""


def test_reconcile_corrupt_journal_changes_nothing(journal):
    journal.write_text("garbage\nmore garbage\n", encoding="utf-8")
    sent_journal.reload_index()
    state = _base_state()
    bot.reconcile_journal(state)
    assert state == _base_state()


def test_reconcile_no_journal_is_noop(journal):
    state = _base_state()
    bot.reconcile_journal(state)
    assert state == _base_state()


def test_reconcile_is_idempotent(journal):
    sent_journal.append_record(sent_journal.build_record(
        "dat_signal",
        "dat_signal:EURUSD|2026-12-02 17:00:00+06:00|SELL",
        {"111": "sent"}, payload=_dat_trade()))
    state = _base_state()
    bot.reconcile_journal(state)
    once = json.dumps(state, ensure_ascii=False, sort_keys=True)
    bot.reconcile_journal(state)
    assert json.dumps(state, ensure_ascii=False, sort_keys=True) == once


# ---------------------------------------------------------------------------
# Journal replay + news batch key
# ---------------------------------------------------------------------------

def test_journal_replay_reproduces_dedup_decisions(journal):
    sent_journal.append_record(sent_journal.build_record(
        "dat_signal", "dat_signal:A", {"111": "sent", "222": "failed"}))
    sent_journal.append_record(sent_journal.build_record(
        "daily_report", "daily_report:2026-12-02", {"111": "sent"}))
    sent_journal.reload_index()  # simulate a fresh process re-reading it
    assert sent_journal.pending_chats("dat_signal:A", "dat_signal",
                                      ["111", "222"]) == ["222"]
    assert sent_journal.pending_chats("daily_report:2026-12-02",
                                      "daily_report", ["111", "222"]) == ["222"]
    assert sent_journal.pending_chats("dat_signal:B", "dat_signal",
                                      ["111", "222"]) == ["111", "222"]


def test_news_batch_key_stable_and_distinct():
    import news
    batch = ["হেডলাইন ১\nমূল প্রতিবেদন", "হেডলাইন ২\nমূল প্রতিবেদন"]
    assert news.news_batch_key(batch) == news.news_batch_key(list(batch))
    assert news.news_batch_key(batch) != news.news_batch_key(batch[:1])
    assert news.news_batch_key(batch).startswith("news:")


def test_news_batch_journaled_once(sender, journal):
    import news
    key = news.news_batch_key(["a", "b"])
    _, delivered = bot.send_journaled("news", key, "a\n\nb", parse_mode="HTML")
    assert delivered is True and len(sender) == 1
    _, delivered = bot.send_journaled("news", key, "a\n\nb", parse_mode="HTML")
    assert delivered is False and len(sender) == 1

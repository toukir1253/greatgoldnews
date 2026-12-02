"""Tests for V2.18 Phase 4 item 4 — Telegram Restore Alert.

Covers, per the item-4 instructions:
- corrupt file -> .bak recovery sends exactly one Bengali alert with
  file, recovery source, open-trade counts before/after, trade details;
- same run, same problem -> no second alert (dedup);
- corrupt file + corrupt .bak -> git HEAD recovery alert mentions git;
- total failure -> failure alert is attempted AND RuntimeError still
  raised; the damaged file is left untouched;
- alert failure (Telegram down) never stops the run, and never masks
  the original error on total failure;
- normal load / missing file / type-only correction -> no alert;
- news_state.json recovery alerts too (seen/pre/now counts);
- a trade dropped by validation during recovery shows in the alert;
- the alert record has the Sent-Journal-compatible shape (item 2
  will persist these records verbatim; no journal file is written
  here — item 2 is not started).

bot.send is stubbed by a recorder fixture; no real Telegram calls.
Run: pytest tests/test_restore_alert.py
"""
import json
import subprocess
from pathlib import Path

import pytest

import state_io


@pytest.fixture()
def recorder(monkeypatch):
    import bot
    calls = []
    monkeypatch.setattr(bot, "send", lambda msg, **k: calls.append(msg))
    bot._restore_alerts_sent.clear()
    bot.RESTORE_ALERT_RECORDS.clear()
    return calls


def _write(path, raw_or_text):
    if isinstance(raw_or_text, str):
        Path(path).write_text(raw_or_text, encoding="utf-8")
    else:
        Path(path).write_text(json.dumps(raw_or_text, ensure_ascii=False,
                                         indent=2), encoding="utf-8")


def _live_raw():
    return {
        "date": "2026-12-02", "count": 1, "last_ts": "", "last_candle": "",
        "seen_candles": [], "open": [],
        "history": [{"pair": "XAUUSD", "side": "BUY", "result": "WIN"}],
        "dat": {
            "seen": [], "open": [{"pair": "EURUSD", "side": "SELL",
                                  "pattern": "Bearish Engulfing",
                                  "entry": 1.08578, "sl": 1.08743,
                                  "tp1": 1.08329, "tp2": 1.08081,
                                  "risk": 0.001656, "lot": 0.06,
                                  "spread": 0.0001, "dir": -1,
                                  "entry_bar": "2026-12-02 17:00:00+06:00",
                                  "tp1_done": False, "r_banked": 0.0}],
            "day_counts": {}, "stats": {"EURUSD": {"wins": 0, "losses": 1,
                                                   "timeouts": 0,
                                                   "net_R": -1.099}},
            "last_check": "", "history": [],
        },
        "summary": "", "pending_report": None,
        "price_alerts": {"সাপোর্ট": {"armed": True},
                         "রেজিস্ট্যান্স": {"armed": True}},
    }


def _git(cmd, cwd):
    return subprocess.run(["git"] + cmd, cwd=str(cwd),
                          capture_output=True, text=True, check=True)


# ---------------------------------------------------------------------------
# .bak recovery alert
# ---------------------------------------------------------------------------

def test_bak_recovery_sends_one_bengali_alert(tmp_path, monkeypatch, recorder):
    import bot
    target = tmp_path / "state.json"
    monkeypatch.setattr(bot, "STATE", target)
    state_io.atomic_write_json(target, _live_raw())
    state_io.atomic_write_json(target, _live_raw())  # .bak now exists
    _write(target, '{"count": 1, "dat": {"open": [')  # truncated
    state = bot.load_state()
    assert state["dat"]["open"][0]["entry"] == 1.08578
    assert len(recorder) == 1
    msg = recorder[0]
    assert "state.json" in msg and ".bak" in msg
    assert "আগে" in msg and "পরে" in msg
    assert "DAT খোলা ট্রেড: আগে 1টি → পরে 1টি" in msg
    assert "EURUSD SELL 1.08578" in msg
    assert "DAT history:" in msg and "Stats:" in msg
    record = bot.RESTORE_ALERT_RECORDS[0]
    assert record["type"] == "restore_alert"
    assert record["dedup_key"] == "state.json:bak"
    assert record["source"] == "bak" and record["result"] == "sent"
    assert record["open_before"] == {"DAT খোলা ট্রেড": 1, "Gold খোলা ট্রেড": 0}
    assert record["open_after"] == {"DAT খোলা ট্রেড": 1, "Gold খোলা ট্রেড": 0}
    assert record["error"] is None


def test_dedup_same_run_same_problem(tmp_path, monkeypatch, recorder):
    import bot
    target = tmp_path / "state.json"
    monkeypatch.setattr(bot, "STATE", target)
    state_io.atomic_write_json(target, _live_raw())
    state_io.atomic_write_json(target, _live_raw())
    _write(target, "not json")
    bot.load_state()
    bot.load_state()  # same run, same problem
    assert len(recorder) == 1
    assert [r["result"] for r in bot.RESTORE_ALERT_RECORDS] == [
        "sent", "skipped-dedup"]


def test_dropped_trade_shows_in_alert(tmp_path, monkeypatch, recorder):
    import bot
    target = tmp_path / "state.json"
    monkeypatch.setattr(bot, "STATE", target)
    raw = _live_raw()
    raw["dat"]["open"].append({"pair": "EURUSD", "side": "SELL",
                               "entry": 1.08})  # malformed: no sl/tp
    state_io.atomic_write_json(target, raw)
    state_io.atomic_write_json(target, raw)
    _write(target, "{broken")
    state = bot.load_state()
    assert len(state["dat"]["open"]) == 1
    assert "DAT খোলা ট্রেড: আগে 2টি → পরে 1টি" in recorder[0]
    assert "সতর্কতা" in recorder[0]


# ---------------------------------------------------------------------------
# git recovery + total failure
# ---------------------------------------------------------------------------

def test_git_recovery_alert_mentions_git(tmp_path, monkeypatch, recorder):
    import bot
    target = tmp_path / "state.json"
    _git(["init", "-q"], tmp_path)
    _git(["config", "user.email", "test@test.local"], tmp_path)
    _git(["config", "user.name", "test"], tmp_path)
    _write(target, _live_raw())
    _git(["add", "state.json"], tmp_path)
    _git(["commit", "-qm", "good state"], tmp_path)
    state_io.atomic_write_json(target, _live_raw())
    state_io.atomic_write_json(target, _live_raw())
    _write(target, "not json")
    _write(tmp_path / "state.json.bak", "{also broken")
    monkeypatch.setattr(bot, "STATE", target)
    assert bot.load_state()["dat"]["open"][0]["entry"] == 1.08578
    assert len(recorder) == 1
    assert "git HEAD" in recorder[0]
    assert bot.RESTORE_ALERT_RECORDS[0]["source"] == "git"


def test_total_failure_alert_then_raise(tmp_path, monkeypatch, recorder):
    import bot
    target = tmp_path / "state.json"
    monkeypatch.setattr(bot, "STATE", target)
    _write(target, '{"count": 1, "dat": ')  # truncated, no .bak, no git
    before = target.read_bytes()
    with pytest.raises(RuntimeError):
        bot.load_state()
    assert len(recorder) == 1
    assert "ফেরানো যায়নি" in recorder[0]
    assert "run থামছে" in recorder[0]
    assert target.read_bytes() == before
    assert bot.RESTORE_ALERT_RECORDS[0]["result"] == "sent"


# ---------------------------------------------------------------------------
# Alert failure must never stop the run / mask the original error
# ---------------------------------------------------------------------------

def test_alert_failure_never_stops_run(tmp_path, monkeypatch, recorder):
    import bot
    monkeypatch.setattr(bot, "send",
                        lambda *a, **k: (_ for _ in ()).throw(
                            RuntimeError("Telegram down")))
    target = tmp_path / "state.json"
    monkeypatch.setattr(bot, "STATE", target)
    state_io.atomic_write_json(target, _live_raw())
    state_io.atomic_write_json(target, _live_raw())
    _write(target, "{broken")
    state = bot.load_state()  # must still return the recovered state
    assert state["dat"]["open"][0]["entry"] == 1.08578
    record = bot.RESTORE_ALERT_RECORDS[0]
    assert record["result"] == "failed"
    assert "Telegram down" in record["error"]


def test_total_failure_alert_failure_still_raises_original(
        tmp_path, monkeypatch):
    import bot
    monkeypatch.setattr(bot, "send",
                        lambda *a, **k: (_ for _ in ()).throw(
                            RuntimeError("Telegram down")))
    bot._restore_alerts_sent.clear()
    bot.RESTORE_ALERT_RECORDS.clear()
    target = tmp_path / "state.json"
    monkeypatch.setattr(bot, "STATE", target)
    _write(target, "{broken")
    with pytest.raises(RuntimeError, match="unreadable"):
        bot.load_state()
    assert bot.RESTORE_ALERT_RECORDS[0]["result"] == "failed"


# ---------------------------------------------------------------------------
# No alert on normal load / missing file / type-only correction
# ---------------------------------------------------------------------------

def test_normal_and_missing_load_no_alert(tmp_path, monkeypatch, recorder):
    import bot
    target = tmp_path / "state.json"
    monkeypatch.setattr(bot, "STATE", target)
    assert bot.load_state()["count"] == 0  # missing file
    _write(target, _live_raw())
    assert bot.load_state()["dat"]["open"][0]["entry"] == 1.08578
    assert recorder == []


def test_type_correction_no_alert(tmp_path, monkeypatch, recorder):
    import bot
    raw = _live_raw()
    raw["dat"] = "nope"  # parses fine: no recovery, only type reset
    target = tmp_path / "state.json"
    _write(target, raw)
    monkeypatch.setattr(bot, "STATE", target)
    assert bot.load_state()["dat"] == {}
    assert recorder == []


# ---------------------------------------------------------------------------
# news loader alert + record shape
# ---------------------------------------------------------------------------

def test_news_bak_recovery_alert(tmp_path, monkeypatch, recorder):
    import news
    target = tmp_path / "news_state.json"
    monkeypatch.setattr(news, "STATE_FILE", target)
    good = {"pre": ["a"], "now": [], "seen": ["h1", "h2"],
            "seen_titles": ["t1"], "last_status": "",
            "last_calendar_date": "", "last_forecast_date": "",
            "last_analysis_date": "", "last_weekly_forecast": ""}
    state_io.atomic_write_json(target, good)
    state_io.atomic_write_json(target, good)
    _write(target, '{"seen": [')  # truncated
    state = news.load_state()
    assert state["seen"] == ["h1", "h2"]
    assert len(recorder) == 1
    assert "news_state.json" in recorder[0] and ".bak" in recorder[0]
    assert "seen: আগে 2টি → পরে 2টি" in recorder[0]


def test_record_shape_is_journal_compatible(tmp_path, monkeypatch, recorder):
    import bot
    target = tmp_path / "state.json"
    monkeypatch.setattr(bot, "STATE", target)
    state_io.atomic_write_json(target, _live_raw())
    state_io.atomic_write_json(target, _live_raw())
    _write(target, "{broken")
    bot.load_state()
    record = bot.RESTORE_ALERT_RECORDS[0]
    assert set(record.keys()) == {"type", "dedup_key", "time", "file",
                                  "source", "open_before", "open_after",
                                  "result", "error"}
    assert record["time"].endswith("+00:00")
    # No journal file is created by item 4 (item 2 is not started).
    assert not list(tmp_path.glob("*journal*"))
    assert not list(tmp_path.glob("*.jsonl"))

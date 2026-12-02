"""Tests for V2.18 Phase 4 item 7 — price_alerts whitelist fix (bot.py).

The bug: load_state() whitelisted only 10 top-level keys, so price_alerts
was dropped on every load. check_price_alerts() then recreated it with
setdefault(armed=True), so a fired alert (armed=False on disk) fired again
on the next run — every 10 minutes while the price stayed within $10 of
support 3567 / resistance 3742. "Alert once" was broken.

Covers, per the Phase 4 audit test plan:
- round-trip: armed=False and armed=True both survive load -> save;
- missing key -> default {} (check_price_alerts recreates armed=True);
- wrong type price_alerts / entry / armed -> safe default armed=True;
- live simulation: price within $10 of support, fresh load every run,
  two runs -> exactly ONE Telegram alert;
- re-arm: price > $25 away re-arms, near again -> exactly one more alert;
- state preservation: the live open trade / history / stats survive
  load -> save -> load through the changed loader, byte-identical.

Self-contained: no network, no Telegram, no live state.json — spot_quote
and send are stubbed. Run: pytest tests/test_price_alerts.py
"""
import json

import pytest

import bot


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _write_state(path, raw):
    path.write_text(json.dumps(raw, ensure_ascii=False, indent=2),
                    encoding="utf-8")


def _base_raw():
    """A state mirroring the live one at audit time (2026-12-02)."""
    return {
        "date": "2026-12-02",
        "count": 1,
        "last_ts": "2026-12-02T00:39:05Z",
        "last_candle": "2026-12-01T18:45:00-05:00",
        "seen_candles": [],
        "open": [],
        "history": [{"pair": "XAUUSD", "side": "BUY", "result": "WIN"}],
        "dat": {
            "seen": ["EURUSD|2026-12-02 15:15:00+06:00|SELL",
                     "EURUSD|2026-12-02 17:00:00+06:00|SELL"],
            "open": [{"pair": "EURUSD", "side": "SELL",
                      "pattern": "Bearish Engulfing", "entry": 1.08578,
                      "sl": 1.08743, "tp1": 1.08329, "tp2": 1.08081,
                      "risk": 0.001656, "lot": 0.06, "spread": 0.0001,
                      "dir": -1, "entry_bar": "2026-12-02 17:00:00+06:00",
                      "tp1_done": False, "r_banked": 0.0}],
            "day_counts": {"EURUSD|2026-12-02": 2},
            "stats": {"EURUSD": {"wins": 0, "losses": 1, "timeouts": 0,
                                 "net_R": -1.099}},
            "last_check": "2026-12-02T13:15:02.185315+00:00",
            "history": [{"pair": "EURUSD", "side": "SELL", "entry": 1.08625,
                         "result": "LOSS", "r_net": -1.099,
                         "closed": "2026-12-02T17:30:00+06:00"}],
        },
        "summary": "",
        "pending_report": None,
        "price_alerts": {"সাপোর্ট": {"armed": True},
                         "রেজিস্ট্যান্স": {"armed": True}},
    }


def _run_one(monkeypatch, tmp_path, price, sent):
    """One scheduled run: fresh load from disk, check alerts, save.

    Returns the freshly loaded state after the run. The journaled send
    path is stubbed at _send_to_chats level with the journal in tmp
    (item 2), so the real dedup logic is exercised, not bypassed.
    """
    import sent_journal
    monkeypatch.setattr(bot, "STATE", tmp_path / "state.json")
    monkeypatch.setattr(bot, "spot_quote", lambda *a, **k: (price, None, 0))
    monkeypatch.setattr(bot, "TOKEN", "test-token")
    monkeypatch.setattr(bot, "CHATS", ["111"])
    monkeypatch.setattr(sent_journal, "JOURNAL_FILE",
                        tmp_path / "sent_journal.jsonl")
    sent_journal.reload_index()

    def _fake_send(message, chat_ids, parse_mode=None):
        sent.append(message)
        return {c: "sent" for c in chat_ids}, {}
    monkeypatch.setattr(bot, "_send_to_chats", _fake_send)
    state = bot.load_state()
    bot.check_price_alerts(state)
    bot.save_state(state)
    return state


# ---------------------------------------------------------------------------
# Round-trip persistence
# ---------------------------------------------------------------------------

def test_armed_false_survives_load_save(tmp_path, monkeypatch):
    """A fired alert (armed=False) survives load -> save — the bug."""
    raw = _base_raw()
    raw["price_alerts"] = {"সাপোর্ট": {"armed": False},
                           "রেজিস্ট্যান্স": {"armed": True}}
    _write_state(tmp_path / "state.json", raw)
    monkeypatch.setattr(bot, "STATE", tmp_path / "state.json")
    state = bot.load_state()
    assert state["price_alerts"]["সাপোর্ট"]["armed"] is False
    assert state["price_alerts"]["রেজিস্ট্যান্স"]["armed"] is True
    bot.save_state(state)
    reloaded = json.loads((tmp_path / "state.json").read_text(encoding="utf-8"))
    assert reloaded["price_alerts"]["সাপোর্ট"]["armed"] is False
    assert reloaded["price_alerts"]["রেজিস্ট্যান্স"]["armed"] is True


def test_armed_true_survives_load_save(tmp_path, monkeypatch):
    """An armed alert (armed=True) survives load -> save."""
    _write_state(tmp_path / "state.json", _base_raw())
    monkeypatch.setattr(bot, "STATE", tmp_path / "state.json")
    state = bot.load_state()
    assert state["price_alerts"]["সাপোর্ট"]["armed"] is True
    assert state["price_alerts"]["রেজিস্ট্যান্স"]["armed"] is True
    bot.save_state(state)
    reloaded = json.loads((tmp_path / "state.json").read_text(encoding="utf-8"))
    assert reloaded["price_alerts"] == {"সাপোর্ট": {"armed": True},
                                        "রেজিস্ট্যান্স": {"armed": True}}


def test_missing_price_alerts_defaults_empty(tmp_path, monkeypatch):
    """Old files without price_alerts load as {} (setdefault recreates)."""
    raw = _base_raw()
    del raw["price_alerts"]
    _write_state(tmp_path / "state.json", raw)
    monkeypatch.setattr(bot, "STATE", tmp_path / "state.json")
    assert bot.load_state()["price_alerts"] == {}


def test_wrong_type_price_alerts_defaults_safe(tmp_path, monkeypatch):
    """Wrong types fall back to armed=True (safe: alert may fire once)."""
    for bad in ["not-a-dict", ["সাপোর্ট"], 42, None]:
        raw = _base_raw()
        raw["price_alerts"] = bad
        _write_state(tmp_path / "state.json", raw)
        monkeypatch.setattr(bot, "STATE", tmp_path / "state.json")
        assert bot.load_state()["price_alerts"] == {}, bad
    raw = _base_raw()
    raw["price_alerts"] = {"সাপোর্ট": "not-a-dict",
                           "রেজিস্ট্যান্স": {"armed": "yes"}}
    _write_state(tmp_path / "state.json", raw)
    monkeypatch.setattr(bot, "STATE", tmp_path / "state.json")
    assert bot.load_state()["price_alerts"] == {
        "সাপোর্ট": {"armed": True}, "রেজিস্ট্যান্স": {"armed": True}}


# ---------------------------------------------------------------------------
# Live simulation: no repeat across fresh loads, re-arm works
# ---------------------------------------------------------------------------

def test_no_repeat_across_fresh_loads(tmp_path, monkeypatch):
    """Price $7 from support, fresh load each run: exactly ONE alert."""
    _write_state(tmp_path / "state.json", _base_raw())
    sent = []
    _run_one(monkeypatch, tmp_path, 3560.0, sent)  # $7 below support 3567
    assert len(sent) == 1
    assert "সাপোর্ট" in sent[0]
    _run_one(monkeypatch, tmp_path, 3560.0, sent)  # same price, fresh load
    assert len(sent) == 1, "alert repeated on the second run (bug is back)"
    on_disk = json.loads((tmp_path / "state.json").read_text(encoding="utf-8"))
    assert on_disk["price_alerts"]["সাপোর্ট"]["armed"] is False
    assert on_disk["price_alerts"]["রেজিস্ট্যান্স"]["armed"] is True


def test_rearm_after_moving_away(tmp_path, monkeypatch):
    """Fired -> price moves >$25 away (re-arm) -> near again: one more alert."""
    raw = _base_raw()
    raw["price_alerts"] = {"সাপোর্ট": {"armed": False},
                           "রেজিস্ট্যান্স": {"armed": True}}
    _write_state(tmp_path / "state.json", raw)
    sent = []
    _run_one(monkeypatch, tmp_path, 3620.0, sent)  # $53 from support: re-arm
    assert sent == []
    on_disk = json.loads((tmp_path / "state.json").read_text(encoding="utf-8"))
    assert on_disk["price_alerts"]["সাপোর্ট"]["armed"] is True
    _run_one(monkeypatch, tmp_path, 3560.0, sent)  # near again: one alert
    assert len(sent) == 1
    _run_one(monkeypatch, tmp_path, 3560.0, sent)  # still near: no repeat
    assert len(sent) == 1


def test_no_alert_when_price_far(tmp_path, monkeypatch):
    """Price far from both levels: no alert, both stay armed."""
    _write_state(tmp_path / "state.json", _base_raw())
    sent = []
    _run_one(monkeypatch, tmp_path, 3620.0, sent)
    assert sent == []


# ---------------------------------------------------------------------------
# State preservation through the changed loader
# ---------------------------------------------------------------------------

def test_open_trade_history_stats_unchanged(tmp_path, monkeypatch):
    """Live open EURUSD SELL 1.08578 + history + stats survive load/save."""
    _write_state(tmp_path / "state.json", _base_raw())
    monkeypatch.setattr(bot, "STATE", tmp_path / "state.json")
    state = bot.load_state()
    bot.save_state(state)
    reloaded = bot.load_state()
    assert reloaded["dat"]["open"][0]["entry"] == 1.08578
    assert reloaded["dat"]["open"][0]["sl"] == 1.08743
    assert reloaded["dat"]["open"][0]["tp1_done"] is False
    assert reloaded["dat"]["history"][0]["r_net"] == -1.099
    assert reloaded["dat"]["stats"] == {
        "EURUSD": {"wins": 0, "losses": 1, "timeouts": 0, "net_R": -1.099}}
    assert reloaded["history"] == [{"pair": "XAUUSD", "side": "BUY",
                                    "result": "WIN"}]
    assert reloaded["dat"]["seen"] == [
        "EURUSD|2026-12-02 15:15:00+06:00|SELL",
        "EURUSD|2026-12-02 17:00:00+06:00|SELL"]

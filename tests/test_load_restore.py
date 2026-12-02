"""Tests for V2.18 Phase 4 item 3 — Load/Restore (state_io + loaders).

The bugs it fixes: a truncated/corrupt state.json made load_state()
return ``{}`` silently, and a later save permanently wiped the open
trade, history and stats; ``count`` was converted with ``int()``
outside any ``try`` (``"abc"``/``None`` crashed the whole run); and
``price_alerts`` / unknown keys were dropped on load.

Covers, per the Phase 4 audit test plan and the item-3 instructions:
- good state round-trips byte-identical (load -> save -> load);
- missing file -> empty defaults, no raise;
- corrupt / truncated / non-dict JSON recovers from .bak;
- corrupt file + corrupt .bak recovers from git HEAD (temp repo);
- total failure (no .bak, no git) raises RuntimeError and the file
  on disk is left untouched — an empty state is never saved silently;
- count "abc"/None/1.5/"7" handled without crashing;
- wrong-typed keys reset to defaults with one WARNING line;
- unknown top-level keys and dat unknown keys preserved;
- validation_blocks preserved;
- malformed open trades dropped, valid ones kept;
- dat subkey type checks;
- price_alerts armed=False still survives (item 7 regression);
- news.load_state: same recovery + type checks.

Self-contained: no network, no Telegram. The git test builds a real
temp repo. Run: pytest tests/test_load_restore.py
"""
import json
import subprocess
from pathlib import Path

import pytest

import state_io


@pytest.fixture(autouse=True)
def _no_real_telegram(monkeypatch):
    """Never send real Telegram alerts from these tests (item 4 hooks
    into load_state, and several tests here trigger recovery)."""
    import bot
    monkeypatch.setattr(bot, "send", lambda *a, **k: None)
    bot._restore_alerts_sent.clear()
    bot.RESTORE_ALERT_RECORDS.clear()


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _write(path, raw_or_text):
    if isinstance(raw_or_text, str):
        Path(path).write_text(raw_or_text, encoding="utf-8")
    else:
        Path(path).write_text(json.dumps(raw_or_text, ensure_ascii=False,
                                         indent=2), encoding="utf-8")


def _read(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def _live_raw():
    """A state mirroring the live one (open EURUSD SELL 1.08578)."""
    return {
        "date": "2026-12-02",
        "count": 1,
        "last_ts": "2026-12-02T00:39:05Z",
        "last_candle": "2026-12-01T18:45:00-05:00",
        "seen_candles": ["2026-12-01T18:45:00-05:00"],
        "open": [],
        "history": [{"pair": "XAUUSD", "side": "BUY", "result": "WIN"}],
        "dat": {
            "seen": ["EURUSD|2026-12-02 17:00:00+06:00|SELL"],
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
        "price_alerts": {"সাপোর্ট": {"armed": False},
                         "রেজিস্ট্যান্স": {"armed": True}},
    }


def _git(cmd, cwd, check=True):
    return subprocess.run(["git"] + cmd, cwd=str(cwd),
                          capture_output=True, text=True, check=check)


# ---------------------------------------------------------------------------
# Good state, missing file
# ---------------------------------------------------------------------------

def test_good_state_round_trip_byte_identical(tmp_path, monkeypatch):
    """Real backup state.json: load -> save -> load, bytes identical."""
    import bot
    src = Path("/home/hatch/workspace/goals/greatgoldnews-v2-4-signal-update"
               "/hidden_files/phase4-item3-backup/state.json")
    target = tmp_path / "state.json"
    target.write_bytes(src.read_bytes())
    before = target.read_bytes()
    monkeypatch.setattr(bot, "STATE", target)
    state = bot.load_state()
    bot.save_state(state)
    assert target.read_bytes() == before
    assert bot.load_state()["dat"]["open"][0]["entry"] == 1.08578


def test_missing_file_returns_empty_no_raise(tmp_path, monkeypatch, capsys):
    import bot
    monkeypatch.setattr(bot, "STATE", tmp_path / "state.json")
    state = bot.load_state()
    assert state["count"] == 0
    assert state["dat"] == {}
    assert state["price_alerts"] == {}
    assert "NOTE" in capsys.readouterr().out


# ---------------------------------------------------------------------------
# .bak recovery
# ---------------------------------------------------------------------------

def test_truncated_file_recovers_from_bak(tmp_path, monkeypatch):
    import bot
    target = tmp_path / "state.json"
    monkeypatch.setattr(bot, "STATE", target)
    state_io.atomic_write_json(target, _live_raw())       # v1
    v2 = _live_raw()
    v2["count"] = 2
    state_io.atomic_write_json(target, v2)                # .bak is now v1
    _write(target, '{"count": 2, "dat": {"open": [')       # truncated
    state = bot.load_state()
    assert state["count"] == 1  # v1, from .bak
    assert state["dat"]["open"][0]["entry"] == 1.08578
    assert state["price_alerts"]["সাপোর্ট"]["armed"] is False


def test_non_dict_json_recovers_from_bak(tmp_path, monkeypatch):
    import bot
    target = tmp_path / "state.json"
    monkeypatch.setattr(bot, "STATE", target)
    state_io.atomic_write_json(target, _live_raw())
    state_io.atomic_write_json(target, _live_raw())
    _write(target, "[1, 2, 3]")  # valid JSON, not an object
    assert bot.load_state()["dat"]["open"][0]["entry"] == 1.08578


def test_corrupt_bak_falls_through_to_git(tmp_path, monkeypatch):
    """Corrupt file + corrupt .bak -> committed version from git HEAD."""
    import bot
    target = tmp_path / "state.json"
    _git(["init", "-q"], tmp_path)
    _git(["config", "user.email", "test@test.local"], tmp_path)
    _git(["config", "user.name", "test"], tmp_path)
    _write(target, _live_raw())
    _git(["add", "state.json"], tmp_path)
    _git(["commit", "-qm", "good state"], tmp_path)
    state_io.atomic_write_json(target, _live_raw())  # no .bak yet
    v2 = _live_raw()
    v2["count"] = 99
    state_io.atomic_write_json(target, v2)           # .bak is v1 (count 1)
    _write(target, "not json at all")                # corrupt file
    _write(tmp_path / "state.json.bak", "{also broken")  # corrupt .bak
    monkeypatch.setattr(bot, "STATE", target)
    data, source = state_io.load_json_recovered(target)
    assert source == "git"
    assert data["count"] == 1  # the committed version
    state = bot.load_state()
    assert state["dat"]["open"][0]["entry"] == 1.08578


# ---------------------------------------------------------------------------
# Total failure: raise, never silently save empty
# ---------------------------------------------------------------------------

def test_total_failure_raises_and_file_untouched(tmp_path, monkeypatch):
    import bot
    target = tmp_path / "state.json"
    monkeypatch.setattr(bot, "STATE", target)
    _write(target, '{"count": 1, "dat": ')  # truncated, no .bak, no git repo
    assert not (tmp_path / "state.json.bak").exists()
    before = target.read_bytes()
    with pytest.raises(RuntimeError):
        state_io.load_json_recovered(target)
    with pytest.raises(RuntimeError):
        bot.load_state()
    assert target.read_bytes() == before, \
        "a failed load must never overwrite the damaged file"


# ---------------------------------------------------------------------------
# count and wrong types
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("raw_count,expected", [
    ("abc", 0), (None, 0), (1.5, 1), ("7", 7), (3, 3),
])
def test_count_conversion_never_crashes(tmp_path, monkeypatch,
                                       raw_count, expected):
    import bot
    raw = _live_raw()
    raw["count"] = raw_count
    target = tmp_path / "state.json"
    _write(target, raw)
    monkeypatch.setattr(bot, "STATE", target)
    assert bot.load_state()["count"] == expected


def test_wrong_types_reset_with_warning(tmp_path, monkeypatch, capsys):
    import bot
    raw = _live_raw()
    raw.update({"seen_candles": "nope", "open": "nope", "dat": "nope",
                "summary": 42, "last_ts": None, "price_alerts": "nope"})
    target = tmp_path / "state.json"
    _write(target, raw)
    monkeypatch.setattr(bot, "STATE", target)
    state = bot.load_state()
    assert state["seen_candles"] == []
    assert state["open"] == []
    assert state["dat"] == {}
    assert state["summary"] == ""
    assert state["last_ts"] == ""
    assert state["price_alerts"] == {}
    out = capsys.readouterr().out
    assert "WARNING" in out and "dat" in out


# ---------------------------------------------------------------------------
# Preservation: unknown keys, validation_blocks, price_alerts, dat
# ---------------------------------------------------------------------------

def test_unknown_keys_preserved(tmp_path, monkeypatch):
    import bot
    raw = _live_raw()
    raw["future_key"] = {"x": 1}
    raw["last_signal"] = "abc"
    raw["dat"]["mystery"] = 5
    target = tmp_path / "state.json"
    _write(target, raw)
    monkeypatch.setattr(bot, "STATE", target)
    state = bot.load_state()
    bot.save_state(state)
    reloaded = bot.load_state()
    assert reloaded["future_key"] == {"x": 1}
    assert reloaded["last_signal"] == "abc"
    assert reloaded["dat"]["mystery"] == 5


def test_validation_blocks_preserved(tmp_path, monkeypatch):
    import bot
    raw = _live_raw()
    raw["dat"]["validation_blocks"] = [
        {"pair": "XAUUSD", "reason": "stale quote"}]
    target = tmp_path / "state.json"
    _write(target, raw)
    monkeypatch.setattr(bot, "STATE", target)
    state = bot.load_state()
    bot.save_state(state)
    assert bot.load_state()["dat"]["validation_blocks"] == [
        {"pair": "XAUUSD", "reason": "stale quote"}]


def test_price_alerts_armed_false_survives_new_loader(tmp_path, monkeypatch):
    import bot
    target = tmp_path / "state.json"
    _write(target, _live_raw())
    monkeypatch.setattr(bot, "STATE", target)
    state = bot.load_state()
    bot.save_state(state)
    assert bot.load_state()["price_alerts"]["সাপোর্ট"]["armed"] is False


def test_malformed_open_trades_dropped_valid_kept(tmp_path, monkeypatch):
    import bot
    raw = _live_raw()
    good = raw["dat"]["open"][0]
    raw["dat"]["open"] = [
        good,
        {"pair": "EURUSD", "side": "SELL", "entry": 1.08},  # missing sl/tp
        {"pair": "EURUSD", "side": "SELL", "entry": "bad",
         "sl": 1.09, "tp1": 1.07, "tp2": 1.06, "lot": 0.06,
         "entry_bar": "2026-12-02 17:00:00+06:00"},
        "not-a-trade",
    ]
    target = tmp_path / "state.json"
    _write(target, raw)
    monkeypatch.setattr(bot, "STATE", target)
    state = bot.load_state()
    assert state["dat"]["open"] == [good]
    assert state["dat"]["history"][0]["r_net"] == -1.099
    assert state["dat"]["stats"]["EURUSD"]["net_R"] == -1.099


def test_dat_subkey_wrong_types(tmp_path, monkeypatch):
    import bot
    raw = _live_raw()
    raw["dat"].update({"seen": "nope", "stats": "nope", "history": "nope",
                       "last_check": 123, "day_counts": []})
    target = tmp_path / "state.json"
    _write(target, raw)
    monkeypatch.setattr(bot, "STATE", target)
    state = bot.load_state()
    assert state["dat"]["seen"] == []
    assert state["dat"]["stats"] == {}
    assert state["dat"]["history"] == []
    assert state["dat"]["last_check"] == ""
    assert state["dat"]["day_counts"] == {}
    assert state["dat"]["open"][0]["entry"] == 1.08578  # valid trade kept


# ---------------------------------------------------------------------------
# news.load_state
# ---------------------------------------------------------------------------

def test_news_loader_recovers_and_validates(tmp_path, monkeypatch):
    import news
    target = tmp_path / "news_state.json"
    monkeypatch.setattr(news, "STATE_FILE", target)
    good = {"pre": ["a"], "now": [], "seen": ["h1", "h2"],
            "seen_titles": ["t1"], "last_status": "2026-12-02T12:00:00Z",
            "last_calendar_date": "2026-12-02", "last_forecast_date": "",
            "last_analysis_date": "", "last_weekly_forecast": ""}
    state_io.atomic_write_json(target, good)
    state_io.atomic_write_json(target, good)
    _write(target, '{"seen": [')  # truncated
    state = news.load_state()
    assert state["seen"] == ["h1", "h2"]
    assert state["last_status"] == "2026-12-02T12:00:00Z"
    raw = dict(good, seen="nope", last_status=42, future_key="keep-me")
    _write(target, raw)
    state = news.load_state()
    assert state["seen"] == []
    assert state["last_status"] == ""
    assert state["future_key"] == "keep-me"


def test_news_missing_file_returns_empty(tmp_path, monkeypatch):
    import news
    monkeypatch.setattr(news, "STATE_FILE", tmp_path / "news_state.json")
    assert news.load_state()["seen"] == []

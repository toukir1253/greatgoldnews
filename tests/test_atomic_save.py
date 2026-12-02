"""Tests for V2.18 Phase 4 item 1 — Atomic Save & Backup (state_io.py).

The bug it fixes: every state save used ``Path.write_text`` directly,
which truncates the file first. A crash mid-write left truncated JSON;
the next load read ``{}`` and a later save permanently wiped the open
trade, history and stats, with no backup and no validation.

Covers, per the Phase 4 audit test plan:
- round-trip: written JSON reads back identical; no .bak on first
  write; no temp leftovers;
- second write creates .bak of the previous good file;
- .bak is NOT overwritten when the current file is corrupt;
- crash simulations: failure at mkstemp / at os.replace leaves the
  original file untouched and removes the temp file;
- post-write validation failure restores the .bak and raises;
- non-serialisable data raises before touching disk;
- integration: bot.save_state/load_state round-trip on a copy of the
  live state (open EURUSD SELL 1.08578, history, stats, price_alerts
  all identical); bot + dat_signals + news calendar-cache writes go
  through the helper (valid JSON, fetched_week kept, .bak on rewrite).

Self-contained: no network, no Telegram — requests.get is stubbed
where a live fetch is needed. Run: pytest tests/test_atomic_save.py
"""
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

import state_io


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _read(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def _leftovers(directory):
    return [p.name for p in Path(directory).iterdir()
            if ".tmp" in p.name or p.name.startswith(".state")
            or p.name.startswith(".calendar") or p.name.startswith(".news")]


def _v1():
    return {"count": 1, "open": [{"pair": "EURUSD", "entry": 1.08578}],
            "price_alerts": {"সাপোর্ট": {"armed": False}}}


def _v2():
    return {"count": 2, "open": [{"pair": "EURUSD", "entry": 1.08578}],
            "price_alerts": {"সাপোর্ট": {"armed": True}}}


# ---------------------------------------------------------------------------
# Round-trip, .bak, corrupt current file
# ---------------------------------------------------------------------------

def test_round_trip_no_bak_first_write_no_leftovers(tmp_path):
    target = tmp_path / "state.json"
    state_io.atomic_write_json(target, _v1())
    assert _read(target) == _v1()
    assert not (tmp_path / "state.json.bak").exists()
    assert _leftovers(tmp_path) == []


def test_second_write_creates_bak_of_previous(tmp_path):
    target = tmp_path / "state.json"
    state_io.atomic_write_json(target, _v1())
    state_io.atomic_write_json(target, _v2())
    assert _read(target) == _v2()
    assert _read(tmp_path / "state.json.bak") == _v1()
    assert _leftovers(tmp_path) == []


def test_bak_not_overwritten_when_current_corrupt(tmp_path):
    target = tmp_path / "state.json"
    state_io.atomic_write_json(target, _v1())
    state_io.atomic_write_json(target, _v2())  # .bak is now v1
    (target).write_text('{"count": 2, "open": [', encoding="utf-8")  # truncated
    state_io.atomic_write_json(target, {"count": 3})
    assert _read(target) == {"count": 3}
    assert _read(tmp_path / "state.json.bak") == _v1(), \
        "corrupt current file must not overwrite the good backup"


def test_missing_file_writes_cleanly(tmp_path):
    target = tmp_path / "newdir" / "state.json"
    target.parent.mkdir()
    state_io.atomic_write_json(target, {"a": 1})
    assert _read(target) == {"a": 1}


def test_non_serialisable_raises_before_touching_disk(tmp_path):
    target = tmp_path / "state.json"
    state_io.atomic_write_json(target, _v1())
    with pytest.raises(TypeError):
        state_io.atomic_write_json(target, {"bad": object()})
    assert _read(target) == _v1()  # untouched
    assert not (tmp_path / "state.json.bak").exists()  # no backup created


# ---------------------------------------------------------------------------
# Crash simulations (fault injection)
# ---------------------------------------------------------------------------

def test_crash_at_mkstemp_leaves_original_untouched(tmp_path, monkeypatch):
    target = tmp_path / "state.json"
    state_io.atomic_write_json(target, _v1())

    def _boom(*a, **k):
        raise OSError("simulated crash while creating temp file")
    monkeypatch.setattr(state_io.tempfile, "mkstemp", _boom)
    with pytest.raises(OSError):
        state_io.atomic_write_json(target, _v2())
    assert _read(target) == _v1()
    assert _leftovers(tmp_path) == []


def test_crash_at_replace_leaves_original_untouched(tmp_path, monkeypatch):
    target = tmp_path / "state.json"
    state_io.atomic_write_json(target, _v1())

    def _boom(*a, **k):
        raise OSError("simulated crash at os.replace")
    monkeypatch.setattr(state_io.os, "replace", _boom)
    with pytest.raises(OSError):
        state_io.atomic_write_json(target, _v2())
    assert _read(target) == _v1(), "failed replace must not touch the file"
    assert _leftovers(tmp_path) == [], "temp file must be cleaned up"


def test_validation_mismatch_restores_bak_and_raises(tmp_path, monkeypatch):
    target = tmp_path / "state.json"
    state_io.atomic_write_json(target, _v1())
    state_io.atomic_write_json(target, _v2())  # .bak is now v1
    monkeypatch.setattr(state_io, "_load_json_file",
                        lambda p: {"tampered": True})
    with pytest.raises(RuntimeError):
        state_io.atomic_write_json(target, {"count": 3})
    # The tampered write was rolled back to the last good version on disk
    # (v2 — the file before this write); never a partial/tampered file.
    assert _read(target) == _v2()
    assert _read(tmp_path / "state.json.bak") == _v2()


# ---------------------------------------------------------------------------
# Integration: bot save/load, calendar caches
# ---------------------------------------------------------------------------

def test_bot_save_load_round_trip_preserves_live_state(tmp_path, monkeypatch):
    """Real backup state.json through the new save_state: all identical."""
    import bot
    src = Path("/home/hatch/workspace/goals/greatgoldnews-v2-4-signal-update"
               "/hidden_files/phase4-item1-backup/state.json")
    target = tmp_path / "state.json"
    target.write_text(src.read_text(encoding="utf-8"), encoding="utf-8")
    before = _read(target)
    monkeypatch.setattr(bot, "STATE", target)
    state = bot.load_state()
    bot.save_state(state)
    after = _read(target)
    assert after == before
    assert after["dat"]["open"][0]["entry"] == 1.08578
    assert after["dat"]["history"][0]["r_net"] == -1.099
    assert after["dat"]["stats"] == {
        "EURUSD": {"wins": 0, "losses": 1, "timeouts": 0, "net_R": -1.099}}
    assert after["price_alerts"] == {"সাপোর্ট": {"armed": True},
                                     "রেজিস্ট্যান্স": {"armed": True}}
    assert _read(tmp_path / "state.json.bak") == before
    assert bot.load_state()["dat"]["open"][0]["entry"] == 1.08578
    assert _leftovers(tmp_path) == []


class _Resp:
    def __init__(self, payload):
        self._payload = payload

    def raise_for_status(self):
        return None

    def json(self):
        return self._payload


def test_dat_signals_calendar_cache_written_atomically(tmp_path, monkeypatch):
    import dat_signals as ds
    now = datetime(2026, 12, 2, 14, 0, tzinfo=timezone.utc)
    monkeypatch.setattr(ds, "CALENDAR_CACHE", tmp_path / "calendar_cache.json")
    events = [{"country": "USD", "impact": "High", "title": "CPI",
               "date": "2026-12-10T08:30:00-05:00"}]
    monkeypatch.setattr(ds.requests, "get",
                        lambda *a, **k: _Resp(events))
    got, source = ds._fetch_calendar_events(now)
    assert (got, source) == (events, "live")
    cached = _read(tmp_path / "calendar_cache.json")
    assert cached["events"] == events
    assert cached["fetched_week"] == "2026-W49"
    assert "\n" not in (tmp_path / "calendar_cache.json").read_text(
        encoding="utf-8")  # indent=None format kept
    monkeypatch.setattr(ds.requests, "get",
                        lambda *a, **k: _Resp([]))
    ds._fetch_calendar_events(now + timedelta(hours=1))
    assert _read(tmp_path / "calendar_cache.json.bak")["events"] == events
    assert _leftovers(tmp_path) == []


def test_bot_calendar_cache_written_atomically(tmp_path, monkeypatch):
    import bot
    now = datetime(2026, 12, 2, 14, 0, tzinfo=timezone.utc)
    monkeypatch.setattr(bot, "CALENDAR_CACHE", tmp_path / "calendar_cache.json")
    events = [{"country": "USD", "impact": "High", "title": "NFP",
               "date": "2026-12-04T08:30:00-05:00"}]
    monkeypatch.setattr(bot.requests, "get",
                        lambda *a, **k: _Resp(events))
    blocked, source = bot.high_impact_news_blackout(now)
    assert (blocked, source) == (False, "live")
    cached = _read(tmp_path / "calendar_cache.json")
    assert cached["events"] == events
    assert cached["fetched_week"] == "2026-W49"


def test_news_calendar_cache_written_atomically(tmp_path, monkeypatch):
    import news
    now = datetime(2026, 12, 2, 14, 0, tzinfo=timezone.utc)
    monkeypatch.setattr(news, "CALENDAR_CACHE",
                        tmp_path / "news_calendar_cache.json")
    # EUR event: skipped by the USD filter before any translation call.
    events = [{"country": "EUR", "impact": "High", "title": "ECB",
               "date": "2026-12-04T08:30:00-05:00"}]
    monkeypatch.setattr(news.requests, "get",
                        lambda *a, **k: _Resp(events))
    alerts, _ = news.get_calendar_alerts({"pre": [], "now": []}, now)
    assert alerts == []
    cached = _read(tmp_path / "news_calendar_cache.json")
    assert cached["events"] == events
    assert "fetched_week" not in cached  # news cache format unchanged
    assert _leftovers(tmp_path) == []

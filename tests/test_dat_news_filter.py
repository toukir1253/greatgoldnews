"""Tests for V2.18 Phase 3 news filter (DAT) — fail-closed + NFP guard.

Covers, per the remediation plan (workstream 3) and the Final Scope:
- CALENDAR_MAX_AGE_HOURS 36 -> 168 (7 days), same value in bot.py;
- ISO-week validation via fetched_week: a cache is valid only if its
  fetched_week matches the current ISO week AND it is at most 168h
  old; an old cache without fetched_week is stale;
- calendar unavailable -> fail-closed: all 7 pairs blocked inside a
  USD High-impact window; a pair without USD is not blocked;
- cached USD High-impact event blocks +/-120 min (119 blocks, 121
  passes); live events keep the -30/+60 min window;
- no cache -> NFP hardcoded guard only: first Friday of the month,
  08:30 ET, +/-60 min (boundaries checked, EST and EDT); other
  Fridays are not blocked; CPI/FOMC times are NOT blocked by any
  hardcoded guard (documented limitation, proven here);
- run_dat_check() integration: a news-blocked setup is skipped;
- gold's blackout keeps its -15/+30 min window and fail-closed
  behaviour while sharing the cache-validity rule.

Self-contained: stubbed HTTP/cache only, no network, no fixture
files — same philosophy as tests/test_dat_causal.py.
Run: pytest tests/test_dat_news_filter.py
"""
import json
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pytest

import dat_signals as ds

UTC = timezone.utc

# First Friday of December 2026, 08:30 ET (EST, UTC-5) = 13:30 UTC.
NFP_DEC = datetime(2026, 12, 4, 13, 30, tzinfo=UTC)
# First Friday of April 2026, 08:30 ET (EDT, UTC-4) = 12:30 UTC.
NFP_APR = datetime(2026, 4, 3, 12, 30, tzinfo=UTC)
# A fixed "now" inside ISO week 2026-W49 (Wednesday).
NOW = datetime(2026, 12, 2, 12, 0, tzinfo=UTC)


def _ev(country, impact, when, title="Test event"):
    return {"country": country, "impact": impact,
            "date": when.isoformat().replace("+00:00", "Z"), "title": title}


def _write_cache(path, fetched_at, events, fetched_week="__current__"):
    data = {"fetched_at": fetched_at.isoformat(), "events": events}
    if fetched_week == "__current__":
        data["fetched_week"] = ds._iso_week(fetched_at)
    elif fetched_week is not None:
        data["fetched_week"] = fetched_week
    # fetched_week=None -> old cache without the key
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")


def _fail_get(*args, **kwargs):
    raise ConnectionError("stub: feed down")


class _Resp:
    def __init__(self, payload):
        self._payload = payload

    def raise_for_status(self):
        pass

    def json(self):
        return self._payload


def _stub_unavailable(monkeypatch):
    monkeypatch.setattr(ds, "_fetch_calendar_events",
                        lambda now: (None, "unavailable"))


# ---------------------------------------------------------------------------
# Cache fetch: live write, age boundary, ISO week
# ---------------------------------------------------------------------------

def test_fetch_live_writes_fetched_week(tmp_path, monkeypatch):
    """A live fetch writes fetched_week (current ISO week) into the cache."""
    monkeypatch.setattr(ds, "CALENDAR_CACHE", tmp_path / "calendar_cache.json")
    events = [_ev("USD", "High", NOW + timedelta(hours=2), "NFP")]
    monkeypatch.setattr(ds.requests, "get", lambda *a, **k: _Resp(events))
    got, source = ds._fetch_calendar_events(NOW)
    assert source == "live"
    assert got == events
    cached = json.loads((tmp_path / "calendar_cache.json").read_text(encoding="utf-8"))
    assert cached["fetched_week"] == "2026-W49"
    assert cached["fetched_at"] == NOW.isoformat()


def test_cache_age_boundary(tmp_path, monkeypatch):
    """168h is valid, 168h + 1s is stale (fail-closed status).

    NOTE: a genuine 168h-old cache is always in last week's ISO week,
    so in real caches the week check dominates; the age bound is a
    backstop. The week is forged to match here to isolate the age
    check itself."""
    monkeypatch.setattr(ds, "CALENDAR_CACHE", tmp_path / "calendar_cache.json")
    monkeypatch.setattr(ds.requests, "get", _fail_get)
    # Monday 2026-11-30 12:00 UTC, ISO week 49.
    now = datetime(2026, 11, 30, 12, 0, tzinfo=UTC)
    assert ds._iso_week(now) == "2026-W49"
    events = [_ev("USD", "High", now + timedelta(hours=1))]
    _write_cache(tmp_path / "calendar_cache.json",
                 now - timedelta(hours=168), events,
                 fetched_week="2026-W49")
    got, source = ds._fetch_calendar_events(now)
    assert source == "cache" and got == events
    _write_cache(tmp_path / "calendar_cache.json",
                 now - timedelta(hours=168) - timedelta(seconds=1), events,
                 fetched_week="2026-W49")
    got, source = ds._fetch_calendar_events(now)
    assert source == "unavailable"  # stale -> fail-closed status


def test_cache_iso_week(tmp_path, monkeypatch):
    """Same-week cache is valid; last week's cache (1h old!) is stale."""
    monkeypatch.setattr(ds, "CALENDAR_CACHE", tmp_path / "calendar_cache.json")
    monkeypatch.setattr(ds.requests, "get", _fail_get)
    events = [_ev("USD", "High", NOW + timedelta(hours=1))]
    _write_cache(tmp_path / "calendar_cache.json",
                 NOW - timedelta(hours=1), events, fetched_week="2026-W49")
    got, source = ds._fetch_calendar_events(NOW)
    assert source == "cache" and got == events
    _write_cache(tmp_path / "calendar_cache.json",
                 NOW - timedelta(hours=1), events, fetched_week="2026-W48")
    got, source = ds._fetch_calendar_events(NOW)
    assert source == "unavailable"


def test_cache_missing_fetched_week_is_stale(tmp_path, monkeypatch):
    """An old cache without fetched_week is stale (fail-closed status)."""
    monkeypatch.setattr(ds, "CALENDAR_CACHE", tmp_path / "calendar_cache.json")
    monkeypatch.setattr(ds.requests, "get", _fail_get)
    events = [_ev("USD", "High", NOW + timedelta(hours=1))]
    _write_cache(tmp_path / "calendar_cache.json",
                 NOW - timedelta(hours=1), events, fetched_week=None)
    got, source = ds._fetch_calendar_events(NOW)
    assert source == "unavailable"


def test_fetch_no_cache_unavailable(tmp_path, monkeypatch):
    """No cache file at all -> (None, 'unavailable')."""
    monkeypatch.setattr(ds, "CALENDAR_CACHE", tmp_path / "calendar_cache.json")
    monkeypatch.setattr(ds.requests, "get", _fail_get)
    got, source = ds._fetch_calendar_events(NOW)
    assert (got, source) == (None, "unavailable")


# ---------------------------------------------------------------------------
# news_blocked(): cached vs live windows
# ---------------------------------------------------------------------------

def test_cached_event_window_120():
    """Cached USD High event blocks +/-120 min (119 blocks, 121 passes)."""
    for minutes, expected in [(119, True), (121, False),
                              (-119, True), (-121, False)]:
        events = [_ev("USD", "High", NOW + timedelta(minutes=minutes))]
        assert ds.news_blocked("EURUSD", now=NOW, events=events,
                               source="cache") is expected


def test_live_event_window_unchanged():
    """Live events keep the -30/+60 min window (also the default)."""
    cases = [(60, True), (61, False), (-30, True), (-31, False)]
    for minutes, expected in cases:
        events = [_ev("USD", "High", NOW + timedelta(minutes=minutes))]
        assert ds.news_blocked("EURUSD", now=NOW, events=events,
                               source="live") is expected
        assert ds.news_blocked("EURUSD", now=NOW, events=events) is expected


def test_unavailable_stale_cache_events_wide_window():
    """Fail-closed priority 1: a stale cache's USD High events are
    checked with the wide +/-120 min window."""
    for minutes, expected in [(100, True), (130, False)]:
        events = [_ev("USD", "High", NOW + timedelta(minutes=minutes))]
        assert ds.news_blocked("EURUSD", now=NOW, events=events,
                               source="unavailable") is expected


def test_non_usd_event_never_blocks():
    """Currency filtering still applies: a GBP event blocks GBPUSD
    but not EURUSD."""
    events = [_ev("GBP", "High", NOW + timedelta(minutes=10))]
    assert ds.news_blocked("EURUSD", now=NOW, events=events,
                           source="cache") is False
    assert ds.news_blocked("GBPUSD", now=NOW, events=events,
                           source="cache") is True


def test_empty_calendar_proceeds():
    """An empty event list blocks nothing."""
    assert ds.news_blocked("EURUSD", now=NOW, events=[],
                           source="live") is False


# ---------------------------------------------------------------------------
# Fail-closed: calendar unavailable + NFP guard
# ---------------------------------------------------------------------------

def test_unavailable_nfp_blocks_all_pairs(monkeypatch):
    """Calendar unavailable inside the NFP window blocks ALL 7 pairs."""
    _stub_unavailable(monkeypatch)
    for pair in ds.PAIRS:
        assert ds.news_blocked(pair, now=NFP_DEC) is True


def test_unavailable_non_usd_not_blocked(monkeypatch):
    """A pair without USD is not blocked by the USD-only fail-closed."""
    _stub_unavailable(monkeypatch)
    monkeypatch.setitem(ds.PAIRS, "EURGBP",
                        {"ticker": "EURGBP=X", "spread": 0.0001,
                         "units": 100000, "ccy": "GBP",
                         "currencies": ["EUR", "GBP"]})
    assert ds.news_blocked("EURGBP", now=NFP_DEC) is False
    assert ds.news_blocked("EURUSD", now=NFP_DEC) is True


def test_nfp_guard_boundaries(monkeypatch):
    """NFP guard: first Friday 08:30 ET, +/-60 min inclusive (EST)."""
    _stub_unavailable(monkeypatch)
    cases = [
        # 2026-12-04 12:30 UTC = 07:30 ET, exactly -60 min -> block
        (datetime(2026, 12, 4, 12, 30, tzinfo=UTC), True),
        (datetime(2026, 12, 4, 12, 29, tzinfo=UTC), False),
        (datetime(2026, 12, 4, 13, 30, tzinfo=UTC), True),   # 08:30 ET
        # 2026-12-04 14:30 UTC = 09:30 ET, exactly +60 min -> block
        (datetime(2026, 12, 4, 14, 30, tzinfo=UTC), True),
        (datetime(2026, 12, 4, 14, 31, tzinfo=UTC), False),
        # Second Friday of December is NOT NFP Friday.
        (datetime(2026, 12, 11, 13, 30, tzinfo=UTC), False),
    ]
    for when, expected in cases:
        assert ds.news_blocked("EURUSD", now=when) is expected, when


def test_nfp_guard_dst_edt(monkeypatch):
    """NFP guard honours DST: April is EDT (UTC-4), 08:30 ET = 12:30 UTC."""
    _stub_unavailable(monkeypatch)
    assert ds.news_blocked("EURUSD", now=NFP_APR) is True
    assert ds.news_blocked(
        "EURUSD", now=datetime(2026, 4, 3, 11, 29, tzinfo=UTC)) is False
    assert ds.news_blocked(
        "EURUSD", now=datetime(2026, 4, 3, 13, 30, tzinfo=UTC)) is True
    assert ds.news_blocked(
        "EURUSD", now=datetime(2026, 4, 3, 13, 31, tzinfo=UTC)) is False


def test_no_cache_cpi_fomc_not_blocked(monkeypatch):
    """DOCUMENTED LIMITATION: no hardcoded guard for CPI/FOMC — with
    no calendar, their release times do NOT block. (Dec 10 08:30 ET
    is a CPI release time; Dec 9 14:00 ET is an FOMC decision time.)"""
    _stub_unavailable(monkeypatch)
    assert ds.news_blocked(
        "EURUSD", now=datetime(2026, 12, 10, 13, 30, tzinfo=UTC)) is False
    assert ds.news_blocked(
        "EURUSD", now=datetime(2026, 12, 9, 19, 0, tzinfo=UTC)) is False


# ---------------------------------------------------------------------------
# run_dat_check() integration
# ---------------------------------------------------------------------------

def _canned_rec(pair="EURUSD", entry=1.08578, side="SELL"):
    sig = {"side": side, "pattern": "Bearish Engulfing", "entry": entry,
           "sl": entry + 0.00165, "tp1": entry - 0.00249,
           "tp2": entry - 0.00497, "risk": 0.001, "lot": 0.06,
           "entry_bar": "2026-12-02 17:00:00+06:00", "bars_ago": 0,
           "status": "live", "risk_0.01lot_usd": 1.0}
    return {"pair": pair, "signal": sig, "last_price": entry,
            "last_bar": "2026-12-02 17:00:00+06:00", "h4_trend": -1,
            "recent_setups": [sig], "diag": {}}


def _check_pair_stub(canned):
    def fn(pair):
        if pair == canned["pair"]:
            return canned
        return {"pair": pair, "signal": None}
    return fn


def test_run_dat_check_news_blocked_skips_setup():
    """A setup inside a cached USD High window is skipped (not seen,
    not opened); with the event far away it passes through."""
    canned = _canned_rec()
    real_now = datetime.now(UTC)
    near = [_ev("USD", "High", real_now + timedelta(minutes=30))]
    far = [_ev("USD", "High", real_now + timedelta(hours=5))]
    state = {}
    with patch.object(ds, "_fetch_calendar_events",
                      return_value=(near, "cache")), \
         patch.object(ds, "check_pair", side_effect=_check_pair_stub(canned)), \
         patch.object(ds, "DAT_LIVE_VALIDATION", False):
        assert ds.run_dat_check(state) == []
    assert state["dat"]["seen"] == []
    assert state["dat"]["open"] == []
    state = {}
    with patch.object(ds, "_fetch_calendar_events",
                      return_value=(far, "cache")), \
         patch.object(ds, "check_pair", side_effect=_check_pair_stub(canned)), \
         patch.object(ds, "DAT_LIVE_VALIDATION", False):
        fresh = ds.run_dat_check(state)
    assert len(fresh) == 1
    assert state["dat"]["seen"] == ["EURUSD|2026-12-02 17:00:00+06:00|SELL"]


def test_run_dat_check_unavailable_nfp_blocks():
    """Calendar unavailable inside the NFP window blocks the setup in
    the scheduled run too (validation flag off so only news decides).

    run_dat_check() uses the real clock, so the NFP window itself is
    forced here by stubbing _in_nfp_window to True — the window logic
    is proven separately by test_nfp_guard_boundaries."""
    canned = _canned_rec()
    state = {}
    with patch.object(ds, "_fetch_calendar_events",
                      return_value=(None, "unavailable")), \
         patch.object(ds, "check_pair", side_effect=_check_pair_stub(canned)), \
         patch.object(ds, "DAT_LIVE_VALIDATION", False), \
         patch.object(ds, "_in_nfp_window", return_value=True):
        assert ds.run_dat_check(state) == []
    assert state["dat"]["seen"] == []
    assert state["dat"]["open"] == []


# ---------------------------------------------------------------------------
# Gold blackout shares the cache-validity rule (bot.py)
# ---------------------------------------------------------------------------

def test_gold_constants_in_sync():
    """Both copies of CALENDAR_MAX_AGE_HOURS are 168."""
    import bot
    assert ds.CALENDAR_MAX_AGE_HOURS == 168
    assert bot.CALENDAR_MAX_AGE_HOURS == 168


def test_gold_blackout_stale_week_cache_rejected(tmp_path, monkeypatch):
    """Gold rejects a last-week cache (1h old!) as stale -> fail-closed."""
    import bot
    monkeypatch.setattr(bot, "CALENDAR_CACHE", tmp_path / "calendar_cache.json")
    monkeypatch.setattr(bot.requests, "get", _fail_get)
    events = [_ev("USD", "High", NOW + timedelta(minutes=10), "NFP")]
    _write_cache(tmp_path / "calendar_cache.json",
                 NOW - timedelta(hours=1), events, fetched_week="2026-W48")
    assert bot.high_impact_news_blackout(NOW) == (True, "unavailable")


def test_gold_blackout_window_unchanged(tmp_path, monkeypatch):
    """Gold's -15/+30 min window is unchanged on a valid cache."""
    import bot
    monkeypatch.setattr(bot, "CALENDAR_CACHE", tmp_path / "calendar_cache.json")
    monkeypatch.setattr(bot.requests, "get", _fail_get)
    for minutes, expected in [(30, True), (31, False),
                              (-15, True), (-16, False)]:
        events = [_ev("USD", "High", NOW + timedelta(minutes=minutes))]
        _write_cache(tmp_path / "calendar_cache.json",
                     NOW - timedelta(hours=1), events, fetched_week="2026-W49")
        blocked, source = bot.high_impact_news_blackout(NOW)
        assert (blocked, source) == (expected, "cache"), minutes


def test_gold_blackout_live_writes_fetched_week(tmp_path, monkeypatch):
    """Gold's live fetch also writes fetched_week into the shared cache."""
    import bot
    monkeypatch.setattr(bot, "CALENDAR_CACHE", tmp_path / "calendar_cache.json")
    events = [_ev("USD", "High", NOW + timedelta(hours=5))]
    monkeypatch.setattr(bot.requests, "get", lambda *a, **k: _Resp(events))
    blocked, source = bot.high_impact_news_blackout(NOW)
    assert (blocked, source) == (False, "live")
    cached = json.loads((tmp_path / "calendar_cache.json").read_text(encoding="utf-8"))
    assert cached["fetched_week"] == "2026-W49"

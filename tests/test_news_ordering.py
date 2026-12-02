"""V2.18 Phase 4 item 5: News Ordering — newest-first headlines, calendar
sorted by event time, MAX_HEADLINES overflow kept for the next run,
send-then-save (failed send retries), fuzzy-dedup false positives,
and Sent Journal reconciliation."""
import hashlib
from datetime import datetime, timedelta, timezone

import pytest

import news
from news import (
    already_seen,
    get_calendar_alerts,
    get_headline_alerts,
    mark_calendar_seen,
    mark_headlines_seen,
    news_batch_key,
    normalize_title,
)

UTC = timezone.utc
# Anchored to the real clock at import: the fixed 2026-12-02 15:30 value
# this had made test_main_success_marks_and_saves pass only while the
# real clock was near it (news.main() uses datetime.now(), so a +10 min
# event built from a stale NOW falls out of every alert window).
NOW = datetime.now(UTC).replace(second=0, microsecond=0)


def _fresh_state():
    # Non-empty seed so the first-run flood guard does not kick in.
    return {"pre": [], "now": [], "seen": ["seed"],
            "seen_titles": ["seed title that does not match anything"]}


def _item(title, minutes_ago, link=None, source="test"):
    return {
        "title": title,
        "link": link or f"https://example.com/{abs(hash(title)) % 10_000_000}",
        "description": "",
        "published": NOW - timedelta(minutes=minutes_ago),
        "source": source,
    }


@pytest.fixture(autouse=True)
def _stubs(monkeypatch, tmp_path):
    monkeypatch.setattr(news, "NEWS_FEEDS", [("test", "http://test/feed")])
    monkeypatch.setattr(news, "translate_to_bengali", lambda t: t)
    monkeypatch.setattr(news, "CALENDAR_CACHE", tmp_path / "news_calendar_cache.json")
    monkeypatch.setattr(news, "STATE_FILE", tmp_path / "news_state.json")


def _feed(monkeypatch, items):
    monkeypatch.setattr(news, "fetch_feed", lambda source, url: list(items))


def _alert_titles(alerts):
    """Headline alert texts carry the (stub-translated) title after 📰."""
    titles = []
    for text in alerts:
        for line in text.splitlines():
            if line.startswith("📰 "):
                titles.append(line[2:].strip())
    return titles


# ---------------------------------------------------------------- ordering

def test_headlines_newest_first(monkeypatch):
    items = [
        _item("Gold prices climb 4% as dollar weakens", 25),
        _item("Gold prices climb 1% as dollar weakens", 5),
        _item("Gold prices climb 3% as dollar weakens", 15),
        _item("Gold prices climb 2% as dollar weakens", 10),
    ]
    _feed(monkeypatch, items)
    state = _fresh_state()
    alerts, to_mark = get_headline_alerts(state, NOW)
    assert _alert_titles(alerts) == [
        "Gold prices climb 1% as dollar weakens",
        "Gold prices climb 2% as dollar weakens",
        "Gold prices climb 3% as dollar weakens",
        "Gold prices climb 4% as dollar weakens",
    ]
    # Compute must not mutate the state (send-then-save: marking happens
    # only after a successful send).
    assert state["seen"] == ["seed"]


def test_six_headlines_first_four_sent_rest_kept(monkeypatch):
    items = [
        _item(f"Gold prices climb {n}% as dollar weakens", 5 * n)
        for n in (1, 2, 3, 4, 5, 6)
    ]
    _feed(monkeypatch, items)
    state = _fresh_state()
    alerts, to_mark = get_headline_alerts(state, NOW)
    assert len(alerts) == 4
    assert _alert_titles(alerts) == [
        "Gold prices climb 1% as dollar weakens",
        "Gold prices climb 2% as dollar weakens",
        "Gold prices climb 3% as dollar weakens",
        "Gold prices climb 4% as dollar weakens",
    ]
    # Only the 4 sent items are marked; the 5th and 6th are kept.
    mark_headlines_seen(state, to_mark)
    assert len(state["seen"]) == 1 + 4
    kept = [it for it in items if it["title"].endswith(("5% as dollar weakens",
                                                        "6% as dollar weakens"))]
    for item in kept:
        assert not already_seen(item, state)
    # Next run: the remaining two are alerted, the first four are not.
    alerts2, to_mark2 = get_headline_alerts(state, NOW)
    assert _alert_titles(alerts2) == [
        "Gold prices climb 5% as dollar weakens",
        "Gold prices climb 6% as dollar weakens",
    ]
    mark_headlines_seen(state, to_mark2)
    assert all(already_seen(it, state) for it in items)


def test_first_run_flood_guard_marks_without_sending(monkeypatch):
    items = [_item("Gold prices climb 1% as dollar weakens", 5)]
    _feed(monkeypatch, items)
    state = {"pre": [], "now": [], "seen": [], "seen_titles": []}
    alerts, to_mark = get_headline_alerts(state, NOW)
    assert alerts == []
    assert len(to_mark) == 1
    mark_headlines_seen(state, to_mark)
    assert already_seen(items[0], state)


# ---------------------------------------------------------------- calendar

class _Resp:
    def __init__(self, payload):
        self._payload = payload

    def raise_for_status(self):
        pass

    def json(self):
        return self._payload


def _cal_events(monkeypatch, events):
    monkeypatch.setattr(news.requests, "get",
                        lambda *a, **k: _Resp(events))


def _event(title, minutes_from_now):
    return {"country": "USD", "impact": "High", "title": title,
            "date": (NOW + timedelta(minutes=minutes_from_now)).isoformat(),
            "forecast": "1.0", "previous": "0.9"}


def test_calendar_sorted_by_event_time(monkeypatch):
    events = [
        _event("Event late", 50),
        _event("Event now", -5),
        _event("Event early", 10),
        _event("Event mid", 30),
        _event("Event too far", 120),  # outside WARN_MINUTES (60)
    ]
    _cal_events(monkeypatch, events)
    state = _fresh_state()
    alerts, to_mark = get_calendar_alerts(state, NOW)
    titles = [line for text in alerts for line in text.splitlines()
              if line.startswith("খবর: ")]
    assert titles == ["খবর: Event now", "খবর: Event early",
                      "খবর: Event mid", "খবর: Event late"]
    assert state["pre"] == [] and state["now"] == []  # not marked yet
    mark_calendar_seen(state, to_mark)
    assert len(to_mark["pre"]) == 4 and len(to_mark["now"]) == 1


def test_calendar_unavailable_returns_empty(monkeypatch):
    monkeypatch.setattr(news.requests, "get",
                        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("down")))
    alerts, to_mark = get_calendar_alerts(_fresh_state(), NOW)
    assert alerts == [] and to_mark == {"pre": [], "now": []}


def test_mark_calendar_seen_idempotent():
    state = _fresh_state()
    mark_calendar_seen(state, {"pre": ["a", "b"], "now": ["b"]})
    mark_calendar_seen(state, {"pre": ["a", "b"], "now": ["b"]})
    assert state["pre"] == ["a", "b"] and state["now"] == ["b"]


# ------------------------------------------------------- duplicate / distinct

DISTINCT_PAIRS = [
    # (already-seen title, new title) — distinct stories, must NOT be dropped.
    ("US CPI data shows inflation cooling in October",
     "US CPI data shows inflation cooling in November"),
    ("Fed holds rates steady, signals one cut next year",
     "Fed holds rates steady, signals two cuts next year"),
    ("Dollar index falls 0.5% after weak jobs data",
     "Dollar index falls 0.6% after weak jobs data"),
    ("US CPI rises 3.1% in October, below forecasts",
     "US CPI rises 3.2% in November, above forecasts"),
    ("US nonfarm payrolls rise 150,000 in October",
     "US nonfarm payrolls rise 200,000 in November"),
]

DUPLICATE_PAIRS = [
    # (already-seen title, new title) — same story, must be dropped.
    ("Gold prices climb as dollar weakens",
     "Gold prices climb as dollar weakens - Reuters"),
    ("Gold hits record high above $3,700",
     "Gold hits record high above $3700"),
]


@pytest.mark.parametrize("seen_title,new_title", DISTINCT_PAIRS)
def test_distinct_news_not_dropped(seen_title, new_title):
    state = _fresh_state()
    state["seen_titles"] = [normalize_title(seen_title)]
    assert not already_seen(_item(new_title, 5), state)


@pytest.mark.parametrize("seen_title,new_title", DUPLICATE_PAIRS)
def test_true_duplicates_dropped(seen_title, new_title):
    state = _fresh_state()
    state["seen_titles"] = [normalize_title(seen_title)]
    assert already_seen(_item(new_title, 5), state)


def test_exact_link_duplicate_dropped():
    state = _fresh_state()
    item = _item("Gold prices climb 1% as dollar weakens", 5,
                 link="https://example.com/gold-1")
    identity = hashlib.sha256(
        ("https://example.com/gold-1").encode("utf-8")).hexdigest()[:20]
    state["seen"] = [identity]
    assert already_seen(item, state)


def test_mark_headlines_seen_idempotent():
    state = _fresh_state()
    item = _item("Gold prices climb 1% as dollar weakens", 5)
    mark_headlines_seen(state, [item])
    mark_headlines_seen(state, [item])
    assert len(state["seen"]) == 2  # seed + one


def test_news_batch_key_stable_and_distinct():
    assert news_batch_key(["a", "b"]) == news_batch_key(["a", "b"])
    assert news_batch_key(["a", "b"]) != news_batch_key(["a", "c"])


# ------------------------------------------------- send failure / crash / main

def _main_state():
    s = _fresh_state()
    s.update({"last_status": "", "last_calendar_date": "",
              "last_forecast_date": "", "last_analysis_date": "",
              "last_weekly_forecast": ""})
    return s


def _main_stubs(monkeypatch, tmp_path, send_impl, journal_impl):
    monkeypatch.setattr(news, "load_state", _main_state)
    monkeypatch.setattr(news, "send", send_impl)
    monkeypatch.setattr(news, "send_journaled", journal_impl)
    monkeypatch.setattr(news, "market_status", lambda: "STATUS")
    monkeypatch.setattr(news, "calendar_report", lambda: None)
    monkeypatch.setattr(news, "chart_report", lambda cmd: None)
    monkeypatch.setattr(news, "weekly_report", lambda: None)


def test_send_failure_marks_nothing_and_saves_nothing(monkeypatch, tmp_path):
    items = [_item("Gold prices climb 1% as dollar weakens", 5),
             _item("Gold prices climb 2% as dollar weakens", 10)]
    _feed(monkeypatch, items)
    _cal_events(monkeypatch, [_event("Event early", 10)])
    sent = []
    _main_stubs(monkeypatch, tmp_path,
                lambda msg: (_ for _ in ()).throw(RuntimeError("telegram down")),
                lambda *a, **k: sent.append(a))
    with pytest.raises(RuntimeError):
        news.main()
    # Nothing was saved: the next run must retry everything.
    assert not (tmp_path / "news_state.json").exists()
    assert sent == []


def test_main_success_marks_and_saves(monkeypatch, tmp_path):
    items = [_item("Gold prices climb 1% as dollar weakens", 5)]
    _feed(monkeypatch, items)
    _cal_events(monkeypatch, [_event("Event early", 10)])
    sent, journaled = [], []
    _main_stubs(monkeypatch, tmp_path,
                lambda msg: sent.append(msg),
                lambda *a, **k: journaled.append(a))
    news.main()
    state_file = tmp_path / "news_state.json"
    assert state_file.exists()
    import json
    saved = json.loads(state_file.read_text(encoding="utf-8"))
    assert len(saved["seen"]) == 2  # seed + the one headline
    assert len(saved["pre"]) == 1   # the calendar event
    assert len(sent) == 1 and len(journaled) == 1


def test_crash_after_send_before_save_journal_reconciles(monkeypatch, tmp_path):
    """Run 1: send + journal, then crash before marking/saving.
    Run 2: same headlines re-derived, journal blocks the re-send,
    and the state still catches up (marked seen)."""
    import bot
    import sent_journal
    journal_path = tmp_path / "sent_journal.jsonl"
    monkeypatch.setattr(sent_journal, "JOURNAL_FILE", journal_path)
    monkeypatch.setattr(bot, "TOKEN", "test-token")
    monkeypatch.setattr(bot, "CHATS", ["111"])
    sent_messages = []

    def _fake_send(msg, chats, parse_mode=None):
        sent_messages.append(msg)
        return {c: "sent" for c in chats}, {}

    monkeypatch.setattr(bot, "_send_to_chats", _fake_send)
    monkeypatch.setattr(sent_journal, "MAX_JOURNAL_RECORDS", 5000)
    items = [_item(f"Gold prices climb {n}% as dollar weakens", 5 * n)
             for n in (1, 2, 3, 4)]
    _feed(monkeypatch, items)

    def headline_block(state):
        alerts, to_mark = get_headline_alerts(state, NOW)
        if alerts:
            news.send_journaled("news", news_batch_key(alerts),
                                "\n\n".join(alerts), parse_mode="HTML")
            # Crash here on run 1: mark + save never happen.
            if headline_block.crash:
                raise RuntimeError("simulated crash")
            mark_headlines_seen(state, to_mark)
        return alerts

    headline_block.crash = True
    state1 = _fresh_state()
    with pytest.raises(RuntimeError, match="simulated crash"):
        headline_block(state1)
    assert len(sent_messages) == 1
    assert state1["seen"] == ["seed"]  # unmarked: the crash lost it

    headline_block.crash = False
    state2 = _fresh_state()  # fresh load: nothing was saved in run 1
    alerts2 = headline_block(state2)
    assert len(alerts2) == 4  # re-derived (not seen yet)
    assert len(sent_messages) == 1  # journal blocked the re-send
    assert len(state2["seen"]) == 1 + 4  # state caught up anyway
    assert all(already_seen(it, state2) for it in items)

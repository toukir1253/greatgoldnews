"""V2.18 Phase 4 item 6 follow-up (part 2): partial-upload safety of the
GitHub API fallback in scripts/save_state.sh.

Question: the fallback uploads files one by one (journal FIRST, then
state, then caches). What if only SOME of them reach the remote?

  Q1 journal ok, state fails   -> the journal must repair the state
                                 (reconcile_journal) — no duplicate, no loss.
  Q2 state ok, journal fails   -> the state carries everything; the journal
                                 loss is only a receipt (dedup then rests
                                 on the state, not the journal).
  Q3 runner dies mid-upload    -> remote holds the files uploaded so far;
                                 the next run recovers exactly like Q1.
  Q4 can a partial upload duplicate a signal or lose data?
                                 -> tested per record type below.

Run: pytest tests/test_partial_upload_recovery.py
"""
import json
import os
import shutil
import signal
import subprocess
import time
from pathlib import Path

import pandas as pd
import pytest

import bot
import dat_signals as ds
import sent_journal
from test_push_failure_recovery import SIGNAL_KEY, TRADE, _run
from test_save_state_script import _save_env, write_fake_gh

REPO = Path(__file__).resolve().parent.parent
BACKUP = Path.home() / ("workspace/goals/greatgoldnews-v2-4-signal-update/"
                        "hidden_files/phase4-item6-followup-backup")

GOLD_TRADE = {"candle": "2026-12-02T09:00:00-05:00", "strategy": "Strong EMA",
              "side": "BUY", "entry": 3610.0, "sl": 3600.0,
              "tp1": 3625.0, "tp2": 3640.0, "number": 5,
              "time": "2026-12-02T09:00:00-05:00", "tp1_done": False}
GOLD_SIGNAL = {"candle": "2026-12-02T10:00:00-05:00", "strategy": "Fibonacci",
               "side": "BUY", "entry": 3620.0, "sl": 3610.0,
               "tp1": 3635.0, "tp2": 3650.0, "number": 6,
               "time": "2026-12-02T10:00:00-05:00", "tp1_done": False}
GOLD_SIGNAL_KEY = "gold_signal:2026-12-02T10:00:00-05:00|Fibonacci"
# dat["seen"] holds the BARE key (no "dat_signal:" prefix) — the journal
# dedup key (SIGNAL_KEY, imported) and the seen key are different strings
# for the same setup.
SEEN_KEY = "GBPUSD|2026-12-02 18:00:00+06:00|BUY"
DAT_CLOSED = dict(TRADE, result="LOSS", closed="2026-12-02T19:00:00+06:00",
                  exit=1.30146, r_net=-1.0)
DAT_OUTCOME_KEY = ("outcome:GBPUSD|2026-12-02 18:00:00+06:00|BUY|LOSS|"
                   "2026-12-02T19:00:00+06:00")
GOLD_CLOSED = dict(GOLD_TRADE, result="WIN",
                   closed="2026-12-02T19:30:00+06:00", exit=3625.0, r_net=1.5)
GOLD_OUTCOME_KEY = ("outcome:gold:2026-12-02T09:00:00-05:00|Strong EMA|WIN|"
                    "2026-12-02T19:30:00+06:00")

SAVE_CMD = ('bash scripts/save_state.sh "update V2.18 signal state" '
            'sent_journal.jsonl state.json calendar_cache.json')


def _seed_state():
    """The live state, plus the preconditions the scenarios need:
    a gold trade already open (number 5), a pending daily report, and
    one GBPUSD signal already counted today (day_counts 1)."""
    state = json.loads((BACKUP / "state.json").read_text(encoding="utf-8"))
    state["count"] = 5
    state["pending_report"] = {"date": "2026-12-02", "count": 5}
    state["open"] = [dict(GOLD_TRADE)]
    # One GBPUSD signal already counted today: its seen key AND its
    # day_counts entry move together in the real code (run_dat_check sets
    # both), so the seed must carry both.
    state["dat"]["seen"].append("GBPUSD|2026-12-02 10:00:00+06:00|BUY")
    state["dat"]["day_counts"] = {"EURUSD|2026-12-02": 2,
                                   "GBPUSD|2026-12-02": 1}
    return state


def _make_remote(tmp_path):
    remote = tmp_path / "remote.git"
    _run(f"git init --bare -q {remote}", cwd=tmp_path)
    seed = tmp_path / "seed"
    _run(f"git init -q -b main {seed}", cwd=tmp_path)
    _run(f"git remote add origin {remote}", cwd=seed)
    _run("git config user.name t && git config user.email t@t", cwd=seed)
    (seed / "state.json").write_text(json.dumps(_seed_state()),
                                     encoding="utf-8")
    shutil.copy(BACKUP / "calendar_cache.json", seed / "calendar_cache.json")
    (seed / "scripts").mkdir()
    for name in ("validate_state.py", "save_state.sh"):
        shutil.copy(REPO / "scripts" / name, seed / "scripts" / name)
    _run("git add -A && git commit -qm init && git push -q -u origin main",
         cwd=seed)
    shutil.rmtree(seed)
    return remote


def _clone_runner(tmp_path, remote, name):
    work = tmp_path / name
    _run(f"git clone -q -b main {remote} {work}", cwd=tmp_path)
    _run("git config user.name t && git config user.email t@t", cwd=work)
    return work


def _setup_bot(work, sent, monkeypatch):
    """Stub Telegram + spot price in *work*; returns nothing."""
    monkeypatch.chdir(work)
    sent_journal.JOURNAL_FILE = work / "sent_journal.jsonl"
    sent_journal.reload_index()
    bot.TOKEN = "test-token"
    bot.CHATS = ["111"]
    bot.REPLY_TO = None

    def _fake_send(message, chat_ids, parse_mode=None):
        sent.append((message, tuple(chat_ids)))
        return ({c: "sent" for c in chat_ids}, {})

    monkeypatch.setattr(bot, "_send_to_chats", _fake_send)
    stamp = pd.Timestamp("2026-12-02 15:00:00", tz="UTC")
    monkeypatch.setattr(bot, "spot_quote",
                        lambda timeout=10: (3570.0, stamp, 30))


def _rich_cycle(work, sent, monkeypatch):
    """One bot run that sends one of EVERYTHING (all journaled), updates
    state in memory exactly like main() does, and saves state locally.
    Returns the in-memory state. Nothing is committed or pushed here."""
    _setup_bot(work, sent, monkeypatch)
    state = bot.load_state()
    # 1. DAT signal (GBPUSD BUY) — second GBPUSD signal today: day_counts 2.
    record, delivered = bot.send_journaled(
        "dat_signal", SIGNAL_KEY, "DAT signal GBPUSD BUY", payload=TRADE)
    assert delivered
    state["dat"]["seen"].append(SEEN_KEY)
    state["dat"]["open"].append(dict(TRADE))
    state["dat"]["day_counts"]["GBPUSD|2026-12-02"] = 2
    # 2. Gold signal (new, number 6).
    record, delivered = bot.send_journaled(
        "gold_signal", GOLD_SIGNAL_KEY, "GOLD signal BUY",
        payload=GOLD_SIGNAL)
    assert delivered
    state["seen_candles"].append("2026-12-02T10:00:00-05:00|Fibonacci")
    state["open"].append(dict(GOLD_SIGNAL))
    state["count"] = 6
    state["last_ts"] = record["time"]
    # 3. Price alert near support 3567 (spot stubbed at 3570).
    bot.check_price_alerts(state)
    assert state["price_alerts"]["সাপোর্ট"]["armed"] is False
    # 4. Daily report (pending from the rollover) — cleared like main().
    bot.send_daily_report(state, "2026-12-02", 6)
    state["summary"] = "2026-12-02"
    state["pending_report"] = None
    # 5. DAT outcome: the GBPUSD trade closed LOSS in this run.
    record, delivered = bot.send_journaled(
        "outcome", DAT_OUTCOME_KEY, "DAT outcome GBPUSD LOSS",
        payload=DAT_CLOSED)
    assert delivered
    state["dat"]["open"] = [t for t in state["dat"]["open"]
                            if t.get("pair") != "GBPUSD"]
    state["dat"]["history"].append(dict(DAT_CLOSED))
    stats = state["dat"]["stats"].setdefault(
        "GBPUSD", {"wins": 0, "losses": 0, "timeouts": 0, "net_R": 0.0})
    stats["losses"] += 1
    stats["net_R"] = round(stats["net_R"] + DAT_CLOSED["r_net"], 4)
    # 6. Gold outcome: the 09:00 trade closed WIN in this run.
    record, delivered = bot.send_journaled(
        "outcome", GOLD_OUTCOME_KEY, "GOLD outcome WIN",
        payload=GOLD_CLOSED)
    assert delivered
    state["open"] = [t for t in state["open"]
                     if t.get("candle") != GOLD_TRADE["candle"]]
    state["history"].append(dict(GOLD_CLOSED))
    bot.save_state(state)
    return state


def _remote_text(remote, name):
    result = _run(f"git --git-dir={remote} show main:{name}", cwd="/tmp")
    return result.stdout if result.returncode == 0 else None


def _remote_json(remote, name):
    text = _remote_text(remote, name)
    return json.loads(text) if text is not None else None


def _resend_all(work, sent, monkeypatch):
    """Run 2 re-checks every journaled send: re-sending the same key must
    be suppressed by the journal (delivered False, no new Telegram)."""
    _setup_bot(work, sent, monkeypatch)
    before = len(sent)
    for rtype, key, msg, payload in [
            ("dat_signal", SIGNAL_KEY, "DAT signal GBPUSD BUY", TRADE),
            ("gold_signal", GOLD_SIGNAL_KEY, "GOLD signal BUY", GOLD_SIGNAL),
            ("outcome", DAT_OUTCOME_KEY, "DAT outcome GBPUSD LOSS", DAT_CLOSED),
            ("outcome", GOLD_OUTCOME_KEY, "GOLD outcome WIN", GOLD_CLOSED),
            ("price_alert", "price_alert:সাপোর্ট", "alert", None)]:
        _rec, delivered = bot.send_journaled(rtype, key, msg, payload=payload)
        assert delivered is False, f"{key} was re-sent"
    bot.send_daily_report(bot.load_state(), "2026-12-02", 6)
    bot.check_price_alerts(bot.load_state())
    assert len(sent) == before, "a suppressed send still went out"


def _assert_run2_journal_only(work, sent, monkeypatch):
    """Run 2 after a journal-only recovery (Q1/Q3): the journal must have
    repaired the state, and nothing may be sent twice."""
    _setup_bot(work, sent, monkeypatch)
    state = bot.load_state()
    bot.reconcile_journal(state)
    dat = state["dat"]
    # DAT signal: seen restored (no re-signal), trade NOT re-opened
    # (its outcome was already reported).
    assert SEEN_KEY in dat["seen"]
    assert all(t.get("pair") != "GBPUSD" for t in dat["open"])
    # GAP (a): day_counts must be restored, or the 2/day limit is bypassed.
    assert dat["day_counts"].get("GBPUSD|2026-12-02") == 2
    # GAP (b): the closed trade must be in history + stats, or its outcome
    # is lost (it opened AND closed inside the failed run).
    closed = [t for t in dat["history"]
              if t.get("pair") == "GBPUSD"
              and t.get("entry_bar") == TRADE["entry_bar"]]
    assert len(closed) == 1 and closed[0]["result"] == "LOSS"
    assert closed[0]["r_net"] == -1.0
    assert dat["stats"]["GBPUSD"] == {"wins": 0, "losses": 1,
                                       "timeouts": 0, "net_R": -1.0}
    # Reconcile is idempotent: a second run changes nothing.
    bot.reconcile_journal(state)
    assert dat["day_counts"].get("GBPUSD|2026-12-02") == 2
    assert len([t for t in dat["history"]
                if t.get("pair") == "GBPUSD"]) == 1
    assert dat["stats"]["GBPUSD"]["losses"] == 1
    # Gold signal: seen + open + count restored from the journal.
    assert "2026-12-02T10:00:00-05:00|Fibonacci" in state["seen_candles"]
    assert any(t.get("candle") == GOLD_SIGNAL["candle"]
               for t in state["open"])
    assert state["count"] == 6
    assert state["last_ts"] != "2026-12-02T00:39:05.358848+00:00"
    # Gold outcome: the 09:00 trade is still OPEN in the loaded state, so
    # reconcile must NOT put it in history — update_outcomes closes it in
    # the real flow. No duplicate history entry.
    assert any(t.get("candle") == GOLD_TRADE["candle"]
               for t in state["open"])
    assert not any(t.get("candle") == GOLD_TRADE["candle"]
                   and t.get("result") == "WIN" for t in state["history"])
    # Price alert: disarmed by the journal (already sent).
    assert state["price_alerts"]["সাপোর্ট"]["armed"] is False
    # Daily report: the pending report is still set in the loaded state;
    # re-sending it must be suppressed, then the state catches up.
    assert state["pending_report"] == {"date": "2026-12-02", "count": 5}
    pending = state["pending_report"]
    bot.send_daily_report(state, pending["date"], pending["count"])
    state["summary"] = pending["date"]
    state["pending_report"] = None
    assert state["pending_report"] is None
    _resend_all(work, sent, monkeypatch)


def test_q1_journal_ok_state_fails(tmp_path, monkeypatch):
    """Q1: journal uploaded, state PUT fails -> exit 1 (loud), remote
    keeps the OLD state + the NEW journal; run 2 recovers from it."""
    remote = _make_remote(tmp_path)
    runner1 = _clone_runner(tmp_path, remote, "runner1")
    sent = []
    _rich_cycle(runner1, sent, monkeypatch)
    assert len(sent) == 6  # all six sends went out once
    assert (runner1 / "sent_journal.jsonl").exists()
    _run("git remote remove origin", cwd=runner1)
    log_file = tmp_path / "gh.log"
    env = _save_env(tmp_path, remote, log_file,
                    extra={"FAKE_GH_FAIL_FILES": "state.json"})
    result = _run(SAVE_CMD, cwd=runner1, env=env)
    assert result.returncode != 0, "a failed upload must fail the step"
    assert "API fallback: uploaded sent_journal.jsonl" in result.stdout
    assert "save failed" in result.stdout + result.stderr
    # Remote: NEW journal, OLD state.
    remote_journal = _remote_text(remote, "sent_journal.jsonl")
    assert remote_journal is not None
    assert "dat_signal:GBPUSD|2026-12-02 18:00:00+06:00|BUY" in remote_journal
    remote_state = _remote_json(remote, "state.json")
    assert remote_state["count"] == 5  # old state, not 6
    assert all(t.get("pair") != "GBPUSD" for t in remote_state["dat"]["open"])
    assert remote_state["price_alerts"]["সাপোর্ট"]["armed"] is True
    shutil.rmtree(runner1)  # runner shuts down
    runner2 = _clone_runner(tmp_path, remote, "runner2")
    assert (runner2 / "sent_journal.jsonl").exists()
    _assert_run2_journal_only(runner2, sent, monkeypatch)
    assert len(sent) == 6  # NOTHING was sent a second time


def test_q2_state_ok_journal_fails(tmp_path, monkeypatch):
    """Q2: state uploaded, journal PUT fails -> exit 1 (loud), remote
    keeps the NEW state + NO journal; run 2 is safe because the state
    itself carries every dedup (seen keys, armed flags, pending=None)."""
    remote = _make_remote(tmp_path)
    runner1 = _clone_runner(tmp_path, remote, "runner1")
    sent = []
    _rich_cycle(runner1, sent, monkeypatch)
    assert len(sent) == 6
    _run("git remote remove origin", cwd=runner1)
    log_file = tmp_path / "gh.log"
    env = _save_env(tmp_path, remote, log_file,
                    extra={"FAKE_GH_FAIL_FILES": "sent_journal.jsonl"})
    result = _run(SAVE_CMD, cwd=runner1, env=env)
    assert result.returncode != 0, "a failed upload must fail the step"
    assert "save failed" in result.stdout + result.stderr
    # Remote: NEW state, NO journal.
    remote_state = _remote_json(remote, "state.json")
    assert remote_state["count"] == 6
    assert SEEN_KEY in remote_state["dat"]["seen"]
    assert remote_state["dat"]["day_counts"]["GBPUSD|2026-12-02"] == 2
    assert any(t.get("pair") == "GBPUSD" and t.get("result") == "LOSS"
               for t in remote_state["dat"]["history"])
    assert remote_state["price_alerts"]["সাপোর্ট"]["armed"] is False
    assert remote_state["pending_report"] is None
    assert _remote_text(remote, "sent_journal.jsonl") is None
    shutil.rmtree(runner1)
    runner2 = _clone_runner(tmp_path, remote, "runner2")
    assert not (runner2 / "sent_journal.jsonl").exists()
    # The receipt is lost: the journal has no record of run 1's sends.
    # The dedup now rests on the state — assert every state gate.
    _setup_bot(runner2, sent, monkeypatch)
    state = bot.load_state()
    bot.reconcile_journal(state)  # nothing to repair; must not change state
    assert SEEN_KEY in state["dat"]["seen"]  # run_dat_check would skip
    assert "2026-12-02T10:00:00-05:00|Fibonacci" in state["seen_candles"]
    assert not any(t.get("pair") == "GBPUSD" for t in state["dat"]["open"])
    assert not any(t.get("candle") == GOLD_TRADE["candle"]
                   for t in state["open"])
    assert state["price_alerts"]["সাপোর্ট"]["armed"] is False
    assert state["pending_report"] is None
    assert state["summary"] == "2026-12-02"
    assert len(sent) == 6  # nothing re-sent (no re-check was even needed)


def test_q3_runner_dies_mid_upload(tmp_path, monkeypatch):
    """Q3: the runner is killed DURING the fallback — after the journal
    PUT, while the state PUT is still in flight. Remote holds exactly
    the journal; run 2 recovers exactly like Q1."""
    remote = _make_remote(tmp_path)
    runner1 = _clone_runner(tmp_path, remote, "runner1")
    sent = []
    _rich_cycle(runner1, sent, monkeypatch)
    assert len(sent) == 6
    journal_text = (runner1 / "sent_journal.jsonl").read_text(
        encoding="utf-8")
    _run("git remote remove origin", cwd=runner1)
    log_file = tmp_path / "gh.log"
    env = _save_env(tmp_path, remote, log_file,
                    extra={"FAKE_GH_SLOW_FILE": "state.json",
                           "FAKE_GH_SLOW_SECS": "6"})
    proc = subprocess.Popen(
        SAVE_CMD, cwd=runner1, shell=True, stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT, text=True, env={**os.environ, **env},
        start_new_session=True)
    try:
        deadline = time.time() + 30
        while time.time() < deadline:
            if log_file.exists() and "PUT sent_journal.jsonl" in \
                    log_file.read_text(encoding="utf-8"):
                break
            time.sleep(0.1)
        else:
            pytest.fail("the journal PUT never happened")
        # Kill the runner while the state PUT is still sleeping.
        os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
    finally:
        proc.wait(timeout=30)
    shutil.rmtree(runner1)  # runner shuts down mid-upload
    # Remote: NEW journal, OLD state — the same end state as Q1.
    assert _remote_text(remote, "sent_journal.jsonl") == journal_text
    remote_state = _remote_json(remote, "state.json")
    assert remote_state["count"] == 5
    assert remote_state["price_alerts"]["সাপোর্ট"]["armed"] is True
    runner2 = _clone_runner(tmp_path, remote, "runner2")
    _assert_run2_journal_only(runner2, sent, monkeypatch)
    assert len(sent) == 6  # NOTHING was sent a second time


def test_q4_neither_upload_reaches_remote(tmp_path, monkeypatch):
    """Q4 residual: the runner dies BEFORE any upload (after 3 failed
    pushes, before the first PUT completes). No journal, no state — the
    original failure mode. The duplicate is real but bounded: the
    re-derived signal is blocked once the price moved > 0.50 ATR."""
    remote = _make_remote(tmp_path)
    runner1 = _clone_runner(tmp_path, remote, "runner1")
    sent = []
    _rich_cycle(runner1, sent, monkeypatch)
    assert len(sent) == 6
    shutil.rmtree(runner1)  # dies before ANY save — nothing reached remote
    runner2 = _clone_runner(tmp_path, remote, "runner2")
    assert not (runner2 / "sent_journal.jsonl").exists()
    _setup_bot(runner2, sent, monkeypatch)
    _rec, delivered = bot.send_journaled(
        "dat_signal", SIGNAL_KEY, "DAT signal GBPUSD BUY", payload=TRADE)
    assert delivered is True
    assert len(sent) == 7  # DUPLICATE: sent a second time (residual window)
    # ...but only while the price sits still: drift > 0.50 ATR blocks it.
    sig = dict(TRADE)
    stamp = pd.Timestamp("2026-12-02 12:00:00", tz="UTC")
    moved = lambda pair, ticker: (1.30350, stamp, 30)  # 3.08 ATR away
    atr = lambda pair, s: 0.0005
    with pytest.raises(RuntimeError, match="drift"):
        ds.validate_dat_live_entry("GBPUSD", sig, quote_fn=moved, atr_fn=atr)
    still = lambda pair, ticker: (1.30196, stamp, 30)
    out = ds.validate_dat_live_entry("GBPUSD", sig, quote_fn=still, atr_fn=atr)
    assert out["entry"] == 1.30196

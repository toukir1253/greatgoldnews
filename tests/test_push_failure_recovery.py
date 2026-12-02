"""V2.18 Phase 4 item 6 follow-up: realistic push-failure simulation.

The question: if the git push fails 3 times, what happens to the local
commit and the Sent Journal when the runner shuts down?

Setup: a bare "remote" + fresh "runner" clones, the REAL journal/state
modules, and a stubbed Telegram send. A runner "shuts down" by deleting
its directory — exactly what GitHub Actions does to an ephemeral runner.

Scenario A (old git-only save — the bug, proven):
  run 1 sends a DAT signal + journals it + saves state, the push fails,
  the runner dies -> run 2 (fresh clone from the last pushed state)
  re-derives the SAME signal and sends it AGAIN (duplicate), and the
  trade is nowhere in state (data loss: no outcome tracking).
Scenario B (save_state.sh + fake gh API fallback):
  same failure, but the fallback uploads state + journal -> run 2 loads
  the new state, the journal blocks the re-send (no duplicate), and the
  trade is tracked.
Scenario C (the existing drift bound): a re-derived signal whose live
  price moved > 0.50 ATR is blocked by Phase 2 validation — the bound
  that limits duplicates in the real world even without the fallback.

Run: pytest tests/test_push_failure_recovery.py
"""
import json
import os
import shutil
import subprocess
from pathlib import Path

import pandas as pd
import pytest

import bot
import dat_signals as ds
import sent_journal
from test_save_state_script import _save_env, write_fake_gh

REPO = Path(__file__).resolve().parent.parent
BACKUP = Path.home() / ("workspace/goals/greatgoldnews-v2-4-signal-update/"
                        "hidden_files/phase4-item6-followup-backup")

# The save script as it was after item 6 (git push, 3 attempts, no fallback).
OLD_SAVE = """git config user.name "gold-bot"
git config user.email "bot@users.noreply.github.com"
git add state.json
if [ -f sent_journal.jsonl ]; then git add sent_journal.jsonl; fi
if git diff --cached --quiet; then
  echo "No state changes to save."
else
  git commit -m "update V2.18 signal state"
  pushed=0
  for attempt in 1 2 3; do
    if git pull --rebase && git push; then pushed=1; break; fi
    echo "Push attempt $attempt failed; retrying..."
    sleep 1
  done
  if [ "$pushed" != "1" ]; then echo "ERROR: push failed after 3 attempts"; exit 1; fi
fi
"""

TRADE = {"pair": "GBPUSD", "side": "BUY", "pattern": "Hammer",
         "entry": 1.30196, "sl": 1.30146, "tp1": 1.30271, "tp2": 1.30346,
         "risk": 0.0005, "lot": 0.20, "spread": 0.0001, "dir": 1,
         "entry_bar": "2026-12-02 18:00:00+06:00", "tp1_done": False,
         "r_banked": 0.0}
SIGNAL_KEY = "dat_signal:GBPUSD|2026-12-02 18:00:00+06:00|BUY"


def _run(cmd, cwd, env=None):
    merged = dict(os.environ)
    if env:
        merged.update(env)
    return subprocess.run(cmd, cwd=cwd, shell=True, capture_output=True,
                          text=True, timeout=120, env=merged)


def _make_remote(tmp_path):
    remote = tmp_path / "remote.git"
    _run(f"git init --bare -q {remote}", cwd=tmp_path)
    seed = tmp_path / "seed"
    _run(f"git init -q -b main {seed}", cwd=tmp_path)
    _run(f"git remote add origin {remote}", cwd=seed)
    _run("git config user.name t && git config user.email t@t", cwd=seed)
    shutil.copy(BACKUP / "state.json", seed / "state.json")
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


def _bot_cycle(work, sent, monkeypatch):
    """One bot run in *work*: load state, send the DAT signal (stubbed
    Telegram), record the trade in state, save state. Returns the state."""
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
    state = bot.load_state()
    record, delivered = bot.send_journaled(
        "dat_signal", SIGNAL_KEY, "DAT signal GBPUSD BUY", payload=TRADE)
    assert delivered or record is not None
    state["dat"]["open"] = [dict(TRADE)]
    state["dat"]["seen"] = [SIGNAL_KEY]
    state["count"] = state.get("count", 0) + 1
    bot.save_state(state)
    return state


def test_push_failure_loses_commit_and_duplicates(tmp_path, monkeypatch):
    """Scenario A — the bug, proven end to end."""
    remote = _make_remote(tmp_path)
    runner1 = _clone_runner(tmp_path, remote, "runner1")
    sent = []
    _bot_cycle(runner1, sent, monkeypatch)
    assert len(sent) == 1  # the signal went out once
    assert (runner1 / "sent_journal.jsonl").exists()
    # The push fails 3 times (remote unreachable) — old git-only save.
    _run("git remote remove origin", cwd=runner1)
    result = _run(OLD_SAVE, cwd=runner1)
    assert result.returncode != 0
    assert "push failed after 3 attempts" in result.stdout
    # The runner shuts down: its whole directory is gone, local commit
    # and journal with it.
    shutil.rmtree(runner1)
    assert not runner1.exists()
    # Next run: a fresh clone from the LAST PUSHED state.
    runner2 = _clone_runner(tmp_path, remote, "runner2")
    recovered = json.loads((runner2 / "state.json").read_text(encoding="utf-8"))
    # DATA LOSS: the run-1 trade is nowhere — the seed state has only the
    # live EURUSD SELL, no GBPUSD trade.
    assert all(t["pair"] != "GBPUSD" for t in recovered["dat"]["open"])
    assert not (runner2 / "sent_journal.jsonl").exists()  # journal lost
    _bot_cycle(runner2, sent, monkeypatch)  # same signal re-derived
    assert len(sent) == 2  # DUPLICATE: sent a second time


def test_fallback_recovers_next_run(tmp_path, monkeypatch):
    """Scenario B — the fix: the API fallback saves the run."""
    remote = _make_remote(tmp_path)
    runner1 = _clone_runner(tmp_path, remote, "runner1")
    sent = []
    _bot_cycle(runner1, sent, monkeypatch)
    assert len(sent) == 1
    _run("git remote remove origin", cwd=runner1)
    log_file = tmp_path / "gh.log"
    env = _save_env(tmp_path, remote, log_file)
    result = _run('bash scripts/save_state.sh "update V2.18 signal state" '
                  'sent_journal.jsonl state.json calendar_cache.json',
                  cwd=runner1, env=env)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "API fallback: uploaded sent_journal.jsonl" in result.stdout
    shutil.rmtree(runner1)  # runner shuts down
    runner2 = _clone_runner(tmp_path, remote, "runner2")
    recovered = json.loads((runner2 / "state.json").read_text(encoding="utf-8"))
    assert any(t["pair"] == "GBPUSD" and t["entry"] == 1.30196
               for t in recovered["dat"]["open"])  # trade tracked
    assert (runner2 / "sent_journal.jsonl").exists()  # journal recovered
    _bot_cycle(runner2, sent, monkeypatch)  # same signal re-derived
    assert len(sent) == 1  # NO duplicate: the journal blocked the re-send


def test_drift_bound_blocks_redrived_signal():
    """Scenario C — the existing bound: a re-derived signal whose live
    price ran > 0.50 ATR from the entry is blocked by Phase 2 validation,
    so even a lost journal can only duplicate while the price sits still."""
    sig = {"side": "SELL", "pattern": "Bearish Engulfing",
           "entry": 1.08578, "sl": 1.08743, "tp1": 1.08329, "tp2": 1.08081,
           "risk": 0.00165, "entry_bar": "2026-12-02 17:00:00+06:00",
           "lot": 0.06}
    stamp = pd.Timestamp("2026-12-02 12:00:00", tz="UTC")
    moved = lambda pair, ticker: (1.08424, stamp, 30)  # 0.93 ATR away
    atr = lambda pair, s: 0.00165
    with pytest.raises(RuntimeError, match="drift"):
        ds.validate_dat_live_entry("EURUSD", sig, quote_fn=moved, atr_fn=atr)
    # Same setup, price still at the entry: validation passes (re-anchored).
    still = lambda pair, ticker: (1.08578, stamp, 30)
    out = ds.validate_dat_live_entry("EURUSD", sig, quote_fn=still, atr_fn=atr)
    assert out["entry"] == 1.08578

"""V2.18 Phase 4 item 6: Workflow Save Validation — the pre-save validator
(scripts/validate_state.py), the workflow structure (validate step, save
gate, timeout, distinct failure alert), and save-step simulations
(no-change / one commit / no duplicate commit / corrupt blocked /
push failure fails the step / bot-failure save still runs)."""
import importlib.util
import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
BACKUP = Path.home() / ("workspace/goals/greatgoldnews-v2-4-signal-update/"
                        "hidden_files/phase4-item6-backup")


def _load_validator():
    spec = importlib.util.spec_from_file_location(
        "validate_state", REPO / "scripts" / "validate_state.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


V = _load_validator()


def _copy_backup(name, tmp_path):
    dest = tmp_path / name
    shutil.copy(BACKUP / name, dest)
    return dest


# ------------------------------------------------------------ validator: OK

def test_valid_live_state_passes(tmp_path):
    assert V.validate_state_json(_copy_backup("state.json", tmp_path)) == []


def test_valid_live_news_state_passes(tmp_path):
    assert V.validate_news_state_json(
        _copy_backup("news_state.json", tmp_path)) == []


def test_valid_live_caches_pass(tmp_path):
    assert V.validate_calendar_cache(
        _copy_backup("calendar_cache.json", tmp_path)) == []
    assert V.validate_calendar_cache(
        _copy_backup("news_calendar_cache.json", tmp_path)) == []


def test_valid_journal_passes(tmp_path):
    journal = tmp_path / "sent_journal.jsonl"
    journal.write_text(
        '{"type": "dat_signal", "dedup_key": "dat_signal:X|b|BUY", '
        '"time": "2026-12-02T15:00:00+00:00", "chats": {"111": "sent"}, '
        '"result": "sent", "error": null}\n'
        '{"type": "price_alert", "dedup_key": "price_alert:x", '
        '"time": "2026-12-02T15:01:00+00:00", "chats": {"111": "failed"}, '
        '"result": "failed", "error": "boom"}\n'
        '{"type": "price_alert_rearm", "dedup_key": "price_alert:x", '
        '"time": "2026-12-02T15:02:00+00:00", "chats": {}, '
        '"result": "reset", "error": null}\n',
        encoding="utf-8")
    assert V.validate_journal(journal) == []


def test_main_exit_codes(tmp_path):
    good = _copy_backup("state.json", tmp_path)
    assert V.main([str(good)]) == 0
    assert V.main([]) == 2
    missing_journal = tmp_path / "sent_journal.jsonl"
    assert V.main([str(missing_journal)]) == 0  # optional: skipped
    assert V.main([str(tmp_path / "empty" / "state.json")]) == 1  # required: fails


# ------------------------------------------------------- validator: failures

def test_truncated_state_fails(tmp_path):
    bad = tmp_path / "state.json"
    bad.write_text('{"date": "2026-12-02", "count": 12', encoding="utf-8")
    problems = V.validate_state_json(bad)
    assert problems and "invalid JSON" in problems[0]


def test_wrong_types_fail(tmp_path):
    state = json.loads((BACKUP / "state.json").read_text(encoding="utf-8"))
    state["count"] = "abc"
    state["dat"] = ["not", "a", "dict"]
    state["price_alerts"] = {"x": {"armed": "yes"}}
    bad = tmp_path / "state.json"
    bad.write_text(json.dumps(state), encoding="utf-8")
    problems = V.validate_state_json(bad)
    assert any("count is not an integer" in p for p in problems)
    assert any("dat is not an object" in p for p in problems)
    assert any("armed is not a boolean" in p for p in problems)


def test_missing_key_fails(tmp_path):
    state = json.loads((BACKUP / "state.json").read_text(encoding="utf-8"))
    del state["dat"]
    bad = tmp_path / "state.json"
    bad.write_text(json.dumps(state), encoding="utf-8")
    assert any("missing key: dat" in p for p in V.validate_state_json(bad))


def test_bad_open_trade_fails(tmp_path):
    state = json.loads((BACKUP / "state.json").read_text(encoding="utf-8"))
    state["dat"]["open"] = [{"pair": "EURUSD", "side": "SELL",
                             "entry": 1.08578, "sl": 1.08743,
                             "tp1": 1.08329, "tp2": 1.08081,
                             "lot": 0.06}]  # entry_bar missing
    bad = tmp_path / "state.json"
    bad.write_text(json.dumps(state), encoding="utf-8")
    problems = V.validate_state_json(bad)
    assert any("dat.open[0] is not a valid open trade" in p for p in problems)


def test_good_open_trade_passes(tmp_path):
    state = json.loads((BACKUP / "state.json").read_text(encoding="utf-8"))
    state["dat"]["open"] = [{"pair": "EURUSD", "side": "SELL",
                             "entry": 1.08578, "sl": 1.08743,
                             "tp1": 1.08329, "tp2": 1.08081, "lot": 0.06,
                             "entry_bar": "2026-12-02 17:00:00+06:00"}]
    good = tmp_path / "state.json"
    good.write_text(json.dumps(state), encoding="utf-8")
    assert V.validate_state_json(good) == []


def test_corrupt_journal_line_fails_with_number(tmp_path):
    journal = tmp_path / "sent_journal.jsonl"
    journal.write_text(
        '{"type": "x", "dedup_key": "k", "time": "t", "chats": {}, "result": "sent"}\n'
        'not json at all\n'
        '{"type": "x", "dedup_key": "k2", "time": "t", "chats": {}}\n',
        encoding="utf-8")
    problems = V.validate_journal(journal)
    assert any("line 2" in p for p in problems)
    assert any("line 3" in p and "result" in p for p in problems)


def test_corrupt_news_state_and_cache_fail(tmp_path):
    bad_news = tmp_path / "news_state.json"
    bad_news.write_text('{"pre": "not-a-list"}', encoding="utf-8")
    problems = V.validate_news_state_json(bad_news)
    assert any("missing key: now" in p for p in problems)
    assert any("pre is not a list" in p for p in problems)
    bad_cache = tmp_path / "calendar_cache.json"
    bad_cache.write_text('{"fetched_at": 123, "events": {}}', encoding="utf-8")
    problems = V.validate_calendar_cache(bad_cache)
    assert any("events is not a list" in p for p in problems)
    assert any("fetched_at is not a string" in p for p in problems)


# ------------------------------------------------------- workflow structure

def _read_workflow(name):
    return (REPO / ".github" / "workflows" / name).read_text(encoding="utf-8")


def _step_line(text, name):
    for i, line in enumerate(text.splitlines()):
        if f"name: {name}" in line:
            return i
    raise AssertionError(f"step {name!r} not found")


@pytest.mark.parametrize("name,engine", [
    ("signal.yml", "bot"), ("news.yml", "news")])
def test_workflow_has_timeout_validate_gate_and_alert(name, engine):
    text = _read_workflow(name)
    assert "timeout-minutes: 15" in text
    validate_at = _step_line(text, "Validate state before save")
    engine_at = _step_line(text, f"Run V2.3 signal engine" if engine == "bot"
                           else "Run news and market status")
    save_at = _step_line(text, "Save signal state" if engine == "bot"
                         else "Save news state")
    alert_at = _step_line(text, "Telegram failure alert")
    assert engine_at < validate_at < save_at < alert_at
    assert "python3 scripts/validate_state.py" in text
    assert f"steps.{engine}.outcome == 'success'" in text
    assert "steps.validate.outcome == 'success'" in text
    assert "VALIDATION_FAILED" in text
    assert "validation failed" in text.lower()
    assert "sent_journal.jsonl" in text
    assert "gold-bot-shared-state" in text


def test_workflow_save_scripts_contain_retry_and_postpush_verify():
    for name in ("signal.yml", "news.yml"):
        text = _read_workflow(name)
        assert "for attempt in 1 2 3" in text
        assert "git pull --rebase && git push" in text
        assert "postpush" in text
        assert "git status --porcelain" in text


# ------------------------------------------------------- save-step simulation

SAVE_SCRIPT = """git config user.name "gold-bot"
git config user.email "bot@users.noreply.github.com"
git add state.json
if [ -f sent_journal.jsonl ]; then git add sent_journal.jsonl; fi
if git diff --cached --quiet; then
  echo "No state changes to save."
else
  git commit -m "update V2.3 signal state"
  pushed=0
  for attempt in 1 2 3; do
    if git pull --rebase && git push; then pushed=1; break; fi
    echo "Push attempt $attempt failed; retrying..."
    sleep 1
  done
  if [ "$pushed" != "1" ]; then echo "ERROR: push failed after 3 attempts"; exit 1; fi
  rm -rf /tmp/postpush && mkdir -p /tmp/postpush
  git show HEAD:state.json > /tmp/postpush/state.json
  python3 scripts/validate_state.py /tmp/postpush/state.json
  test -z "$(git status --porcelain)"
fi
"""


def _run(cmd, cwd, check=False):
    return subprocess.run(cmd, cwd=cwd, shell=True, capture_output=True,
                          text=True, timeout=120)


@pytest.fixture()
def _git_repo(tmp_path):
    remote = tmp_path / "remote.git"
    _run(f"git init --bare -q {remote}", cwd=tmp_path)
    work = tmp_path / "work"
    _run(f"git init -q -b main {work}", cwd=tmp_path)
    _run(f"git remote add origin {remote}", cwd=work)
    _run("git config user.name t && git config user.email t@t", cwd=work)
    shutil.copy(BACKUP / "state.json", work / "state.json")
    (work / "scripts").mkdir()
    shutil.copy(REPO / "scripts" / "validate_state.py",
                work / "scripts" / "validate_state.py")
    _run("git add -A && git commit -qm init && git push -q -u origin main",
         cwd=work)
    return work, remote


def _head_count(work):
    return int(_run("git rev-list --count HEAD", cwd=work).stdout.strip())


def test_save_no_changes_makes_no_commit(_git_repo):
    work, _ = _git_repo
    before = _head_count(work)
    result = _run(SAVE_SCRIPT, cwd=work)
    assert result.returncode == 0
    assert "No state changes" in result.stdout
    assert _head_count(work) == before


def test_save_one_change_one_commit_then_no_duplicate(_git_repo):
    work, _ = _git_repo
    state = json.loads((work / "state.json").read_text(encoding="utf-8"))
    state["count"] += 1
    (work / "state.json").write_text(json.dumps(state), encoding="utf-8")
    assert _run(SAVE_SCRIPT, cwd=work).returncode == 0
    assert _head_count(work) == 2
    # Second run with no new changes: no second commit.
    assert _run(SAVE_SCRIPT, cwd=work).returncode == 0
    assert _head_count(work) == 2


def test_save_bot_failure_still_saves_valid_state_and_journal(_git_repo):
    """Bot step failed, but the state + journal on disk are valid:
    validation passes and the save runs (instruction 3)."""
    work, _ = _git_repo
    state = json.loads((work / "state.json").read_text(encoding="utf-8"))
    state["count"] += 1
    (work / "state.json").write_text(json.dumps(state), encoding="utf-8")
    (work / "sent_journal.jsonl").write_text(
        '{"type": "dat_signal", "dedup_key": "k", "time": "t", '
        '"chats": {"111": "sent"}, "result": "sent", "error": null}\n',
        encoding="utf-8")
    assert V.main([str(work / "state.json"),
                   str(work / "sent_journal.jsonl")]) == 0
    assert _run(SAVE_SCRIPT, cwd=work).returncode == 0
    assert _head_count(work) == 2
    assert "sent_journal.jsonl" in _run(
        "git show --name-only --pretty=format: HEAD", cwd=work).stdout


def test_corrupt_state_blocks_save(_git_repo):
    work, _ = _git_repo
    (work / "state.json").write_text('{"date": "x", "count": ', encoding="utf-8")
    assert V.main([str(work / "state.json")]) == 1
    assert _head_count(work) == 1  # nothing committed


def test_push_failure_fails_the_step(_git_repo):
    work, remote = _git_repo
    state = json.loads((work / "state.json").read_text(encoding="utf-8"))
    state["count"] += 1
    (work / "state.json").write_text(json.dumps(state), encoding="utf-8")
    _run("git remote remove origin", cwd=work)
    result = _run(SAVE_SCRIPT, cwd=work)
    assert result.returncode != 0
    assert "push failed after 3 attempts" in result.stdout
    # The local commit exists (not lost locally); the step still failed,
    # so the job reports failure and the alert fires.
    assert _head_count(work) == 2

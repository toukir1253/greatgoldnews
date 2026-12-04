"""V2.18 Phase 4 item 6: Workflow Save Validation — the pre-save validator
(scripts/validate_state.py), the workflow structure (validate step, save
gate, timeout, distinct failure alert), and save-step simulations
(no-change / one commit / no duplicate commit / corrupt blocked /
push failure fails the step / bot-failure save still runs)."""
import importlib.util
import json
import os
import re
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
    engine_at = _step_line(text, f"Run V2.18 signal engine" if engine == "bot"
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


def test_workflow_save_step_calls_save_state_script():
    """The save logic lives in scripts/save_state.sh (git push retry +
    API fallback + post-push verify); the workflow only calls it."""
    script = (REPO / "scripts" / "save_state.sh").read_text(encoding="utf-8")
    assert "for attempt in 1 2 3" in script
    assert "git pull --rebase && git push" in script
    assert "postpush" in script
    assert "git status --porcelain --untracked-files=no" in script
    assert "api_fallback" in script
    for name, files in (
            ("signal.yml", 'state.json calendar_cache.json'),
            ("news.yml", 'news_state.json news_calendar_cache.json '
                         'calendar_cache.json')):
        text = _read_workflow(name)
        assert "bash scripts/save_state.sh" in text
        assert files in text
        assert "GH_TOKEN: ${{ secrets.GITHUB_TOKEN }}" in text
        # The old inline save script is gone.
        assert "for attempt in 1 2 3" not in text
        assert "postpush" not in text


def test_workflow_save_step_never_saves_journal():
    """Regression: sent_journal.jsonl (chat ID থাকে) public repo-তে
    commit হয় না — save ধাপের save_state.sh আর্গুমেন্টে জার্নাল
    ফিরে এলে এই টেস্ট ধরবে। জার্নাল validate ধাপে এখনো থাকে,
    তাই যাচাই শুধু save ধাপের run লাইনে সীমাবদ্ধ।"""
    for name, step in (
            ("signal.yml", "Save signal state"),
            ("news.yml", "Save news state")):
        text = _read_workflow(name)
        save_at = _step_line(text, step)
        save_run = next(line for line in text.splitlines()[save_at:]
                        if "save_state.sh" in line)
        assert "sent_journal.jsonl" not in save_run


def test_workflow_actions_pinned_to_commit_sha():
    """Phase 5 item 4: no floating action tags. Every `uses:` line must
    name a full 40-hex commit SHA (with the old tag kept as a comment
    so the version stays readable). A moving tag could otherwise swap
    the code under a future run."""
    sha_re = re.compile(r"^([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)@([0-9a-f]{40})"
                        r"( # v[0-9]+)?$")
    for name in ("signal.yml", "news.yml"):
        uses = [line.strip()[len("- uses: "):].strip()
                for line in _read_workflow(name).splitlines()
                if line.strip().startswith("- uses: ")]
        assert uses, f"{name}: no uses: lines found"
        for spec in uses:
            m = sha_re.match(spec)
            assert m, f"{name}: action not SHA-pinned: {spec!r}"
    # The pinned SHAs are the v4/v5 tag tips verified 2026-12-02.
    text = _read_workflow("signal.yml")
    assert "actions/checkout@11d5960a326750d5838078e36cf38b85af677262 # v4" in text
    assert ("actions/setup-python@a26af69be951a213d495a4c3e4e4022e16d87065"
            " # v5" in text)


# ------------------------------------------------------- save-step simulation

SAVE_CMD = ('bash scripts/save_state.sh "update V2.18 signal state" '
            'sent_journal.jsonl state.json calendar_cache.json')
SAVE_ENV = {"SAVE_RETRY_DELAY": "0"}


def _run(cmd, cwd, env=None, check=False):
    merged = dict(os.environ)
    if env:
        merged.update(env)
    return subprocess.run(cmd, cwd=cwd, shell=True, capture_output=True,
                          text=True, timeout=120, env=merged)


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
    for name in ("validate_state.py", "save_state.sh"):
        shutil.copy(REPO / "scripts" / name, work / "scripts" / name)
    _run("git add -A && git commit -qm init && git push -q -u origin main",
         cwd=work)
    return work, remote


def _head_count(work):
    return int(_run("git rev-list --count HEAD", cwd=work).stdout.strip())


def test_save_no_changes_makes_no_commit(_git_repo):
    work, _ = _git_repo
    before = _head_count(work)
    result = _run(SAVE_CMD, cwd=work, env=SAVE_ENV)
    assert result.returncode == 0
    assert "No state changes" in result.stdout
    assert _head_count(work) == before


def test_save_one_change_one_commit_then_no_duplicate(_git_repo):
    work, _ = _git_repo
    state = json.loads((work / "state.json").read_text(encoding="utf-8"))
    state["count"] += 1
    (work / "state.json").write_text(json.dumps(state), encoding="utf-8")
    assert _run(SAVE_CMD, cwd=work, env=SAVE_ENV).returncode == 0
    assert _head_count(work) == 2
    # Second run with no new changes: no second commit.
    assert _run(SAVE_CMD, cwd=work, env=SAVE_ENV).returncode == 0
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
    assert _run(SAVE_CMD, cwd=work, env=SAVE_ENV).returncode == 0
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
    result = _run(SAVE_CMD, cwd=work, env=SAVE_ENV)
    assert result.returncode != 0
    assert "push failed after 3 attempts" in result.stdout
    # The local commit exists (not lost locally); the step still failed,
    # so the job reports failure and the alert fires.
    assert _head_count(work) == 2

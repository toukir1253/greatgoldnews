"""V2.18 Phase 4 item 6 follow-up: scripts/save_state.sh — git push retry
+ SHA-guarded `gh` API fallback + post-push verify.

A fake `gh` (below) plays the GitHub REST contents API against a local
bare repo, so the fallback is tested for real: GET returns the remote
blob SHA (404 when the file is absent), PUT commits the content into the
bare repo and refuses a stale SHA (409).

Run: pytest tests/test_save_state_script.py
"""
import base64
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
BACKUP = Path.home() / ("workspace/goals/greatgoldnews-v2-4-signal-update/"
                        "hidden_files/phase4-item6-followup-backup")

FAKE_GH = '''#!/usr/bin/env python3
"""Fake `gh` for tests: the contents API against a local bare repo.

Env: FAKE_GH_REMOTE (bare repo path), FAKE_GH_LOG (call log),
FAKE_GH_FAIL=1 (every call fails),
FAKE_GH_FAIL_FILES="a.json,b.jsonl" (PUT fails for those basenames),
FAKE_GH_SLOW_FILE="state.json" + FAKE_GH_SLOW_SECS=5 (PUT sleeps
that long before committing — lets a test kill the caller mid-upload).
"""
import base64, json, os, subprocess, sys, tempfile, time

REMOTE = os.environ["FAKE_GH_REMOTE"]
LOG = os.environ.get("FAKE_GH_LOG", "")
FAIL = os.environ.get("FAKE_GH_FAIL") == "1"
FAIL_FILES = set(os.environ.get("FAKE_GH_FAIL_FILES", "").split(",")) - {""}
SLOW_FILE = os.environ.get("FAKE_GH_SLOW_FILE", "")
SLOW_SECS = float(os.environ.get("FAKE_GH_SLOW_SECS", "5"))


def log(line):
    if LOG:
        with open(LOG, "a", encoding="utf-8") as fh:
            fh.write(line + "\\n")


def git(*args, input_bytes=None, env_extra=None):
    env = dict(os.environ)
    env.update(env_extra or {})
    return subprocess.run(["git", "--git-dir", REMOTE, *args],
                          input=input_bytes, capture_output=True, env=env)


def _blob_bytes(path):
    result = git("cat-file", "-p", f"main:{path}")
    if result.returncode != 0:
        return None
    return result.stdout


def fail(msg, code=1):
    print(msg, file=sys.stderr)
    sys.exit(code)


def main():
    argv = sys.argv[1:]
    if FAIL:
        fail("fake gh: forced failure")
    if not argv or argv[0] != "api":
        fail("fake gh: only 'api' is supported")
    args = argv[1:]
    method = "GET"
    if "-X" in args:
        method = args[args.index("-X") + 1]
    endpoint = next(a for a in args if a.startswith("repos/"))
    fields = {}
    i = 0
    while i < len(args):
        if args[i] == "-f" and i + 1 < len(args):
            key, _, value = args[i + 1].partition("=")
            fields[key] = value
            i += 2
        else:
            i += 1
    path = endpoint.split("/contents/", 1)[1].split("?")[0]
    jq = ""
    if "--jq" in args:
        jq = args[args.index("--jq") + 1]
    if method == "GET":
        result = git("rev-parse", f"main:{path}")
        if result.returncode != 0:
            fail("HTTP 404: Not Found")
        if "content" in jq:
            content = _blob_bytes(path)
            if content is None:
                fail("HTTP 404: Not Found")
            print(base64.b64encode(content).decode())
            return
        print(result.stdout.decode().strip())
        return
    # PUT: create or update the file in the bare repo.
    if os.path.basename(path) in FAIL_FILES:
        fail("HTTP 500: fake gh refuses this file")
    if os.path.basename(path) == SLOW_FILE:
        time.sleep(SLOW_SECS)
    content = base64.b64decode(fields["content"])
    given_sha = fields.get("sha", "")
    current = git("rev-parse", f"main:{path}")
    current_sha = current.stdout.decode().strip() if current.returncode == 0 else ""
    if given_sha and given_sha != current_sha:
        fail("HTTP 409: Conflict (sha mismatch)")
    blob = git("hash-object", "-w", "--stdin", input_bytes=content)
    blob_sha = blob.stdout.decode().strip()
    index = tempfile.mktemp()
    env = {"GIT_INDEX_FILE": index, "GIT_AUTHOR_NAME": "gh",
           "GIT_AUTHOR_EMAIL": "gh@gh", "GIT_COMMITTER_NAME": "gh",
           "GIT_COMMITTER_EMAIL": "gh@gh"}
    git("read-tree", "main", env_extra=env)
    git("update-index", "--add", "--cacheinfo", f"100644,{blob_sha},{path}",
        env_extra=env)
    tree = git("write-tree", env_extra=env).stdout.decode().strip()
    commit = git("commit-tree", tree, "-p", "main", "-m",
                 fields.get("message", "api fallback"),
                 env_extra=env).stdout.decode().strip()
    git("update-ref", "refs/heads/main", commit)
    os.unlink(index)
    log(f"PUT {path}")
    print(json.dumps({"content": {"sha": blob_sha}}))


main()
'''


def write_fake_gh(bin_dir, remote, log_file=None):
    """Write the fake `gh` into bin_dir; returns the env it needs."""
    bin_dir = Path(bin_dir)
    bin_dir.mkdir(parents=True, exist_ok=True)
    gh = bin_dir / "gh"
    gh.write_text(FAKE_GH, encoding="utf-8")
    gh.chmod(0o755)
    env = {"FAKE_GH_REMOTE": str(remote)}
    if log_file is not None:
        env["FAKE_GH_LOG"] = str(log_file)
    return env


def _run(cmd, cwd, env=None, check=False):
    merged = dict(os.environ)
    if env:
        merged.update(env)
    return subprocess.run(cmd, cwd=cwd, shell=True, capture_output=True,
                          text=True, timeout=120, env=merged)


@pytest.fixture()
def _repo(tmp_path):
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


def _remote_file(remote, name):
    result = _run(f"git --git-dir={remote} show main:{name}", cwd="/tmp")
    return result.stdout if result.returncode == 0 else None


def _save_env(tmp_path, remote, log_file=None, extra=None):
    bin_dir = tmp_path / "ghbin"
    env = write_fake_gh(bin_dir, remote, log_file)
    env["PATH"] = f"{bin_dir}:{os.environ['PATH']}"
    env["GITHUB_REPOSITORY"] = "toukir1253/greatgoldnews"
    env["GH_TOKEN"] = "test-token"
    env["SAVE_RETRY_DELAY"] = "0"
    if extra:
        env.update(extra)
    return env


def _modify_state(work, count_delta=1):
    state = json.loads((work / "state.json").read_text(encoding="utf-8"))
    state["count"] += count_delta
    (work / "state.json").write_text(json.dumps(state), encoding="utf-8")
    return state


def test_push_ok_uses_git_no_gh_calls(tmp_path, _repo):
    work, remote = _repo
    log_file = tmp_path / "gh.log"
    _modify_state(work)
    result = _run('bash scripts/save_state.sh "update V2.18 signal state" '
                  'sent_journal.jsonl state.json calendar_cache.json',
                  cwd=work, env=_save_env(tmp_path, remote, log_file))
    assert result.returncode == 0
    assert _head_count(work) == 2
    assert not log_file.exists()  # fallback never ran


def test_push_fails_fallback_uploads_journal_first(tmp_path, _repo):
    work, remote = _repo
    log_file = tmp_path / "gh.log"
    _modify_state(work)
    (work / "sent_journal.jsonl").write_text(
        '{"type": "dat_signal", "dedup_key": "k", "time": "t", '
        '"chats": {"111": "sent"}, "result": "sent", "error": null}\n',
        encoding="utf-8")
    _run("git remote remove origin", cwd=work)
    result = _run('bash scripts/save_state.sh "update V2.18 signal state" '
                  'sent_journal.jsonl state.json calendar_cache.json',
                  cwd=work, env=_save_env(tmp_path, remote, log_file))
    assert result.returncode == 0, result.stdout + result.stderr
    assert "API fallback: uploaded sent_journal.jsonl" in result.stdout
    assert "API fallback: uploaded state.json" in result.stdout
    calls = log_file.read_text(encoding="utf-8").splitlines()
    assert calls[0] == "PUT sent_journal.jsonl"  # journal first
    assert calls[1] == "PUT state.json"
    remote_state = json.loads(_remote_file(remote, "state.json"))
    assert remote_state["count"] == json.loads(
        (work / "state.json").read_text(encoding="utf-8"))["count"]
    assert _remote_file(remote, "sent_journal.jsonl") is not None


def test_push_fails_and_gh_fails_returns_nonzero(tmp_path, _repo):
    work, remote = _repo
    _modify_state(work)
    _run("git remote remove origin", cwd=work)
    result = _run('bash scripts/save_state.sh "update V2.18 signal state" '
                  'sent_journal.jsonl state.json calendar_cache.json',
                  cwd=work, env=_save_env(
                      tmp_path, remote, extra={"FAKE_GH_FAIL": "1"}))
    assert result.returncode != 0
    assert "save failed" in result.stdout + result.stderr


def test_remote_moved_fallback_refuses_to_overwrite(tmp_path, _repo):
    work, remote = _repo
    # Someone else moves remote forward (a non-conflicting change).
    other = tmp_path / "other"
    _run(f"git clone -q -b main {remote} {other}", cwd=tmp_path)
    _run("git config user.name t && git config user.email t@t", cwd=other)
    other_state = json.loads((other / "state.json").read_text(encoding="utf-8"))
    other_state["summary"] = "moved by another run"
    (other / "state.json").write_text(json.dumps(other_state), encoding="utf-8")
    _run("git add -A && git commit -qm other && git push -q origin main",
         cwd=other)
    # Our run: local change on a different key (rebases cleanly), then
    # the push itself is blocked by a pre-receive hook.
    _modify_state(work)
    hook = remote / "hooks" / "pre-receive"
    hook.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
    hook.chmod(0o755)
    log_file = tmp_path / "gh.log"
    result = _run('bash scripts/save_state.sh "update V2.18 signal state" '
                  'sent_journal.jsonl state.json calendar_cache.json',
                  cwd=work, env=_save_env(tmp_path, remote, log_file))
    assert result.returncode != 0
    assert "refusing" in result.stdout + result.stderr
    # Remote still holds the other run's content — nothing overwritten.
    remote_state = json.loads(_remote_file(remote, "state.json"))
    assert remote_state["summary"] == "moved by another run"
    assert not log_file.exists()  # no PUT happened


def test_no_changes_no_commit_no_gh(tmp_path, _repo):
    work, remote = _repo
    log_file = tmp_path / "gh.log"
    result = _run('bash scripts/save_state.sh "update V2.18 signal state" '
                  'sent_journal.jsonl state.json calendar_cache.json',
                  cwd=work, env=_save_env(tmp_path, remote, log_file))
    assert result.returncode == 0
    assert "No state changes" in result.stdout
    assert _head_count(work) == 1
    assert not log_file.exists()


def test_gh_missing_push_fails_returns_nonzero(tmp_path, _repo):
    work, remote = _repo
    _modify_state(work)
    _run("git remote remove origin", cwd=work)
    # PATH with the tools the script needs but no `gh`.
    bin_dir = tmp_path / "nobin"
    bin_dir.mkdir()
    for tool in ("git", "python3", "base64", "bash", "sleep", "grep",
                 "cat", "rm", "mkdir", "test", "sh"):
        target = shutil.which(tool)
        if target:
            os.symlink(target, bin_dir / tool)
    env = {"PATH": str(bin_dir), "GITHUB_REPOSITORY": "toukir1253/greatgoldnews",
           "GH_TOKEN": "test-token", "SAVE_RETRY_DELAY": "0",
           "HOME": os.environ["HOME"]}
    result = _run('bash scripts/save_state.sh "update V2.18 signal state" '
                  'sent_journal.jsonl state.json calendar_cache.json',
                  cwd=work, env=env)
    assert result.returncode != 0
    assert "'gh' is not installed" in result.stdout + result.stderr


def test_new_journal_created_via_fallback(tmp_path, _repo):
    work, remote = _repo
    log_file = tmp_path / "gh.log"
    _modify_state(work)
    (work / "sent_journal.jsonl").write_text(
        '{"type": "x", "dedup_key": "k", "time": "t", "chats": {}, '
        '"result": "sent", "error": null}\n', encoding="utf-8")
    _run("git remote remove origin", cwd=work)
    result = _run('bash scripts/save_state.sh "update V2.18 signal state" '
                  'sent_journal.jsonl state.json calendar_cache.json',
                  cwd=work, env=_save_env(tmp_path, remote, log_file))
    assert result.returncode == 0, result.stdout + result.stderr
    assert _remote_file(remote, "sent_journal.jsonl") is not None


def _journal_line(key):
    return (json.dumps({"type": "dat_signal", "dedup_key": key, "time": "t",
                        "chats": {"111": "sent"}, "result": "sent",
                        "error": None}) + "\n")


def _cache(week="2026-W49", marker=""):
    return {"fetched_at": "2026-12-02T00:00:00+00:00",
            "fetched_week": week, "events": [], "marker": marker}


def test_journal_skipped_when_gitignored_and_untracked(tmp_path, _repo):
    """Phase 1 implementation (2026-12-03): once sent_journal.jsonl is
    gitignored AND untracked, save_state.sh skips it (chat IDs must not
    stay public) while the save itself still succeeds — and the YAML
    arg may still list the journal. The journal must NOT reach remote."""
    work, remote = _repo
    (work / ".gitignore").write_text("sent_journal.jsonl\n", encoding="utf-8")
    _run("git add .gitignore && git commit -qm ignore && git push -q",
         cwd=work)
    _modify_state(work)
    (work / "sent_journal.jsonl").write_text(_journal_line("local-key"),
                                              encoding="utf-8")
    log_file = tmp_path / "gh.log"
    result = _run('bash scripts/save_state.sh "update V2.18 signal state" '
                  'sent_journal.jsonl state.json calendar_cache.json',
                  cwd=work, env=_save_env(tmp_path, remote, log_file))
    assert result.returncode == 0, result.stdout + result.stderr
    assert "Skipping sent_journal.jsonl" in result.stdout
    assert _remote_file(remote, "sent_journal.jsonl") is None
    remote_state = json.loads(_remote_file(remote, "state.json"))
    assert remote_state["count"] == json.loads(
        (work / "state.json").read_text(encoding="utf-8"))["count"]
    assert not log_file.exists()  # fallback never ran


def test_journal_merges_when_remote_moved(tmp_path, _repo):
    """Incident fix (2026-12-03): a concurrent run appends to the journal
    while our run is in flight. The old script left the repo mid-rebase
    and the fallback refused the moved file, so the save failed and the
    receipts never landed. Now the rebase is aborted and the fallback
    MERGES the journal (union of lines) — no receipt is lost."""
    work, remote = _repo
    # Another run appends its receipt to the journal and pushes first.
    other = tmp_path / "other"
    _run(f"git clone -q -b main {remote} {other}", cwd=tmp_path)
    _run("git config user.name t && git config user.email t@t", cwd=other)
    (other / "sent_journal.jsonl").write_text(_journal_line("remote-key"),
                                               encoding="utf-8")
    _run("git add -A && git commit -qm other && git push -q origin main",
         cwd=other)
    # Our run: a different receipt + a state change, committed locally.
    _modify_state(work)
    (work / "sent_journal.jsonl").write_text(_journal_line("local-key"),
                                              encoding="utf-8")
    # Block the git push so the API fallback must do the work.
    hook = remote / "hooks" / "pre-receive"
    hook.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
    hook.chmod(0o755)
    log_file = tmp_path / "gh.log"
    result = _run('bash scripts/save_state.sh "update V2.18 signal state" '
                  'sent_journal.jsonl state.json calendar_cache.json',
                  cwd=work, env=_save_env(tmp_path, remote, log_file))
    assert result.returncode == 0, result.stdout + result.stderr
    assert "merged + uploaded sent_journal.jsonl" in result.stdout
    assert not (work / ".git" / "rebase-merge").exists()
    assert not (work / ".git" / "rebase-apply").exists()
    remote_journal = _remote_file(remote, "sent_journal.jsonl")
    keys = [json.loads(line)["dedup_key"]
            for line in remote_journal.splitlines() if line.strip()]
    assert keys == ["remote-key", "local-key"]  # both receipts, no loss
    remote_state = json.loads(_remote_file(remote, "state.json"))
    assert remote_state["count"] == json.loads(
        (work / "state.json").read_text(encoding="utf-8"))["count"]


def test_cache_skipped_when_remote_moved(tmp_path, _repo):
    """Incident fix (2026-12-03): a concurrent run refreshes the calendar
    cache first. The cache is regenerable, so the fallback skips ours
    instead of failing the save — and never overwrites the newer cache."""
    work, remote = _repo
    other = tmp_path / "other"
    _run(f"git clone -q -b main {remote} {other}", cwd=tmp_path)
    _run("git config user.name t && git config user.email t@t", cwd=other)
    (other / "calendar_cache.json").write_text(
        json.dumps(_cache(marker="remote")), encoding="utf-8")
    _run("git add -A && git commit -qm other && git push -q origin main",
         cwd=other)
    _modify_state(work)
    (work / "calendar_cache.json").write_text(
        json.dumps(_cache(marker="local")), encoding="utf-8")
    hook = remote / "hooks" / "pre-receive"
    hook.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
    hook.chmod(0o755)
    result = _run('bash scripts/save_state.sh "update V2.18 signal state" '
                  'sent_journal.jsonl state.json calendar_cache.json',
                  cwd=work, env=_save_env(tmp_path, remote))
    assert result.returncode == 0, result.stdout + result.stderr
    assert "skipping calendar_cache.json" in result.stdout + result.stderr
    remote_cache = json.loads(_remote_file(remote, "calendar_cache.json"))
    assert remote_cache["marker"] == "remote"  # newer cache kept
    remote_state = json.loads(_remote_file(remote, "state.json"))
    assert remote_state["count"] == json.loads(
        (work / "state.json").read_text(encoding="utf-8"))["count"]


def test_rebase_conflict_does_not_block_retries(tmp_path, _repo):
    """Incident fix (2026-12-03): a rebase conflict used to leave the repo
    mid-rebase, so attempts 2-3 failed spuriously and the fallback saw a
    conflicted tree. Now each attempt aborts the rebase first, so the
    fallback runs on a clean tree and the save succeeds via merge."""
    work, remote = _repo
    other = tmp_path / "other"
    _run(f"git clone -q -b main {remote} {other}", cwd=tmp_path)
    _run("git config user.name t && git config user.email t@t", cwd=other)
    (other / "sent_journal.jsonl").write_text(_journal_line("remote-key"),
                                               encoding="utf-8")
    _run("git add -A && git commit -qm other && git push -q origin main",
         cwd=other)
    _modify_state(work)
    (work / "sent_journal.jsonl").write_text(_journal_line("local-key"),
                                              encoding="utf-8")
    # Push works here (no hook): the rebase conflicts, aborts, retries,
    # and the third attempt still conflicts — then the fallback merges.
    # With the old script the second pull would die on "rebase in
    # progress" and the fallback would see conflict markers.
    result = _run('bash scripts/save_state.sh "update V2.18 signal state" '
                  'sent_journal.jsonl state.json calendar_cache.json',
                  cwd=work, env=_save_env(tmp_path, remote,
                                           extra={"SAVE_RETRY_DELAY": "0"}))
    assert result.returncode == 0, result.stdout + result.stderr
    assert "rebase in progress" not in result.stdout + result.stderr
    assert "conflict" not in (result.stdout + result.stderr).lower() or \
        "merged + uploaded" in result.stdout
    remote_journal = _remote_file(remote, "sent_journal.jsonl")
    keys = [json.loads(line)["dedup_key"]
            for line in remote_journal.splitlines() if line.strip()]
    assert sorted(keys) == ["local-key", "remote-key"]

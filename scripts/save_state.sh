#!/usr/bin/env bash
# Save bot state with a safe fallback (V2.18 Phase 4 item 6 follow-up).
#
# Usage: bash scripts/save_state.sh "<commit-message>" <file> [<file> ...]
#
# Files are added only if they exist on disk. The journal (if listed)
# should come FIRST: the API fallback uploads in argument order, and the
# journal is the most valuable file (it is what stops duplicate sends).
#
# Journal exclusion (2026-12-03, Phase 1 implementation Tasks 1+2):
# sent_journal.jsonl is NO LONGER committed once it is gitignored AND
# untracked — its `chats` map holds Telegram chat IDs, which must not
# stay public. The YAML save args still list it (web-UI removal pending),
# so this script SKIPS it when `git check-ignore` says it is ignored,
# and tolerates the arg being present or absent. While the journal is
# still TRACKED, check-ignore reports it as NOT ignored, so it keeps
# being added — the filter only takes effect after `git rm --cached`
# (plus the .gitignore line). That ordering is deliberate: filter first,
# then untrack, so no workflow save can ever fail on `git add` of an
# ignored file. The merge_journal() fallback path below is kept as
# defence-in-depth (it runs only if the journal is ever tracked again).
#
# Steps: git add -> no change? exit 0 -> commit -> git push (3 attempts)
#   -> on failure: GitHub API fallback (SHA-guarded per file)
#   -> post-push verify (committed files re-validated + tree clean).
#
# Exit 0 = saved (or nothing to save). Exit 1 = save FAILED: the caller
# (the workflow) must fail the job and alert — a failed save must never
# look like success, and a lost push must never be silent.
#
# Why the fallback exists: GitHub Actions runners are ephemeral. A local
# commit that never reaches remote DIES with the runner — the next run
# checks out the last pushed state, so a sent-but-unsaved signal would
# be sent AGAIN (duplicate) and its trade never tracked (data loss).
# The fallback uploads the same files through the REST contents API, a
# second transport that survives a git-protocol failure. It is SHA-guarded:
# the remote file's current SHA must equal the checkout-base blob
# (HEAD~1), otherwise the remote moved. What happens then depends on the
# file: the append-only sent_journal.jsonl is MERGED (union of lines, so
# no receipt is ever lost); a *_cache.json is SKIPPED (the cache
# regenerates next run); a single-writer state file is REFUSED and the
# save fails loudly — the API itself also rejects a stale SHA (409), so
# a race cannot overwrite newer remote state either.
# A failed `git pull --rebase` is aborted before the next attempt, so a
# rebase conflict can never leave the tree mid-rebase for the fallback.
set -u

MSG="$1"
shift
FILES=("$@")
RETRY_DELAY="${SAVE_RETRY_DELAY:-10}"

die() { echo "ERROR: $*" >&2; exit 1; }

# Merge an append-only journal (sent_journal.jsonl) when remote moved:
# fetch the remote journal, union the lines (exact-line dedup, remote
# order first, then our new lines), validate every line as JSON, and PUT
# the merged content with the fresh remote SHA. Returns 0 on success.
# Never overwrites: a stale SHA is rejected by the API (409) and a
# corrupt line refuses the merge instead of uploading bad bytes.
merge_journal() {
    local f="$1" remote_sha="$2" remote_b64 merged_b64
    remote_b64="$(gh api "repos/${GITHUB_REPOSITORY}/contents/${f}?ref=main" --jq .content 2>/tmp/gh_err2.txt || echo "")"
    if [ -z "$remote_b64" ]; then
        echo "API fallback: journal merge failed — could not read remote $f" >&2
        cat /tmp/gh_err2.txt >&2
        return 1
    fi
    merged_b64="$(python3 - "$f" "$remote_b64" <<'PYEOF'
import base64, json, sys
local_path, remote_b64 = sys.argv[1], sys.argv[2]
try:
    remote = base64.b64decode(remote_b64).decode("utf-8").splitlines()
    for line in remote:
        json.loads(line)  # remote journal must be valid JSONL
except Exception as exc:
    print(f"remote journal invalid: {exc}", file=sys.stderr)
    sys.exit(1)
seen = set(remote)
merged = list(remote)
try:
    with open(local_path, encoding="utf-8") as fh:
        for line in fh.read().splitlines():
            if line:
                json.loads(line)  # local journal must be valid JSONL
                if line not in seen:
                    seen.add(line)
                    merged.append(line)
except Exception as exc:
    print(f"local journal invalid: {exc}", file=sys.stderr)
    sys.exit(1)
sys.stdout.write(base64.b64encode(("\n".join(merged) + "\n").encode("utf-8")).decode())
PYEOF
)"
    if [ -z "$merged_b64" ]; then
        echo "API fallback: journal merge failed — see above" >&2
        return 1
    fi
    if gh api -X PUT "repos/${GITHUB_REPOSITORY}/contents/${f}" \
        -f message="$MSG (api fallback, journal merged)" -f content="$merged_b64" \
        -f sha="$remote_sha" -f branch=main >/dev/null; then
        echo "API fallback: merged + uploaded $f"
        return 0
    fi
    echo "API fallback: journal merge PUT failed for $f" >&2
    return 1
}

api_fallback() {
    command -v gh >/dev/null 2>&1 || {
        echo "API fallback unavailable: 'gh' is not installed" >&2
        return 1
    }
    [ -n "${GITHUB_REPOSITORY:-}" ] || {
        echo "API fallback unavailable: GITHUB_REPOSITORY is not set" >&2
        return 1
    }
    if [ -n "${GH_TOKEN:-}" ]; then
        export GH_TOKEN
    elif [ -n "${GITHUB_TOKEN:-}" ]; then
        export GH_TOKEN="$GITHUB_TOKEN"
    else
        echo "API fallback unavailable: no GitHub token (GH_TOKEN/GITHUB_TOKEN)" >&2
        return 1
    fi
    local ok=1 f base_blob remote_sha content
    for f in "${ADDED[@]}"; do
        base_blob="$(git rev-parse --verify -q "HEAD~1:$f" 2>/dev/null || echo "")"
        remote_sha="$(gh api "repos/${GITHUB_REPOSITORY}/contents/${f}?ref=main" --jq .sha 2>/tmp/gh_err.txt || echo "")"
        if [ -z "$remote_sha" ]; then
            if grep -q "404\|Not Found" /tmp/gh_err.txt 2>/dev/null; then
                if [ -n "$base_blob" ]; then
                    echo "API fallback: refusing $f — missing on remote but existed at checkout" >&2
                    ok=0
                    continue
                fi
                # File is genuinely new: create it (PUT without sha).
                remote_sha=""
            else
                echo "API fallback: could not read remote $f:" >&2
                cat /tmp/gh_err.txt >&2
                ok=0
                continue
            fi
        elif [ "$remote_sha" != "$base_blob" ]; then
            # Remote moved since checkout. Note base_blob may be empty
            # (the file did not exist at checkout) while remote_sha is
            # set — another run created it. That is still "moved": a
            # plain PUT here would OVERWRITE the other run's content,
            # so the file's own rule (merge / skip / refuse) applies.
            case "$f" in
                sent_journal.jsonl)
                    # Append-only journal: merge instead of refusing, so a
                    # concurrent run's receipts are never lost.
                    merge_journal "$f" "$remote_sha" || ok=0
                    continue
                    ;;
                *_cache.json)
                    # Regenerable cache: remote is newer; skip ours. The
                    # cache is re-fetched next run — never fail a save
                    # over it, and never overwrite the newer cache.
                    echo "API fallback: skipping $f — remote cache is newer (regenerates next run)" >&2
                    continue
                    ;;
                *)
                    echo "API fallback: refusing $f — remote moved since checkout (remote $remote_sha != base $base_blob)" >&2
                    ok=0
                    continue
                    ;;
            esac
        fi
        content="$(base64 -w0 "$f")"
        if [ -n "$remote_sha" ]; then
            gh api -X PUT "repos/${GITHUB_REPOSITORY}/contents/${f}" \
                -f message="$MSG (api fallback)" -f content="$content" \
                -f sha="$remote_sha" -f branch=main >/dev/null || {
                echo "API fallback: PUT failed for $f" >&2
                ok=0
                continue
            }
        else
            gh api -X PUT "repos/${GITHUB_REPOSITORY}/contents/${f}" \
                -f message="$MSG (api fallback)" -f content="$content" \
                -f branch=main >/dev/null || {
                echo "API fallback: PUT failed for $f" >&2
                ok=0
                continue
            }
        fi
        echo "API fallback: uploaded $f"
    done
    [ "$ok" = "1" ]
}

git config user.name "gold-bot" || die "git config failed"
git config user.email "bot@users.noreply.github.com" || die "git config failed"

ADDED=()
for f in "${FILES[@]}"; do
    if [ "$f" = "sent_journal.jsonl" ] && git check-ignore -q -- "$f"; then
        # Journal is gitignored (untracked): no longer committed.
        # Skipped BEFORE git add — adding an ignored file would fail
        # the save. The YAML arg may still list it; that is tolerated.
        echo "Skipping $f — gitignored, no longer committed (see .gitignore)"
        continue
    fi
    if [ -f "$f" ]; then
        git add "$f" || die "git add $f failed"
        ADDED+=("$f")
    fi
done

if git diff --cached --quiet; then
    echo "No state changes to save."
    exit 0
fi

git commit -m "$MSG" || die "git commit failed"

pushed=0
for attempt in 1 2 3; do
    if git pull --rebase && git push; then
        pushed=1
        break
    fi
    # A failed rebase leaves the repo mid-rebase; later attempts and the
    # API fallback would then see a conflicted tree. Abort it so every
    # attempt — and the fallback — starts from a clean tree.
    git rebase --abort 2>/dev/null || true
    echo "Push attempt $attempt failed; retrying in ${RETRY_DELAY}s..."
    sleep "$RETRY_DELAY"
done
if [ "$pushed" = "1" ]; then
    echo "Pushed via git."
else
    echo "Git push failed after 3 attempts; trying the GitHub API fallback..."
    api_fallback || die "save failed: git push failed and the API fallback failed"
fi

# Post-push verify: the committed files parse and validate, and nothing
# is left unsaved. (After an API fallback this checks the local commit,
# whose bytes are exactly what the API uploaded.)
rm -rf /tmp/postpush && mkdir -p /tmp/postpush
VALIDATE_ARGS=()
for f in "${ADDED[@]}"; do
    git show "HEAD:$f" > "/tmp/postpush/$f" || die "post-push verify: $f missing from HEAD"
    VALIDATE_ARGS+=("/tmp/postpush/$f")
done
python3 scripts/validate_state.py "${VALIDATE_ARGS[@]}" || die "post-push validation failed"
# Untracked files are ignored here on purpose: atomic writes leave
# .bak recovery files (state.json.bak, ...) that must NEVER be committed,
# and they would fail a plain `git status --porcelain` check on every run.
test -z "$(git status --porcelain --untracked-files=no)" || die "post-push verify: working tree is not clean"
echo "Save verified."
exit 0

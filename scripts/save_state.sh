#!/usr/bin/env bash
# Save bot state with a safe fallback (V2.18 Phase 4 item 6 follow-up).
#
# Usage: bash scripts/save_state.sh "<commit-message>" <file> [<file> ...]
#
# Files are added only if they exist on disk. The journal (if listed)
# should come FIRST: the API fallback uploads in argument order, and the
# journal is the most valuable file (it is what stops duplicate sends).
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
# (HEAD~1), otherwise the remote moved and we refuse to overwrite it.
# The API itself also rejects a stale SHA (409), so a race cannot
# overwrite newer remote state either.
set -u

MSG="$1"
shift
FILES=("$@")
RETRY_DELAY="${SAVE_RETRY_DELAY:-10}"

die() { echo "ERROR: $*" >&2; exit 1; }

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
        elif [ -n "$base_blob" ] && [ "$remote_sha" != "$base_blob" ]; then
            echo "API fallback: refusing $f — remote moved since checkout (remote $remote_sha != base $base_blob)" >&2
            ok=0
            continue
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

#!/bin/bash
#
# Vault snapshot -- a ONE-WAY backup of the wiki Vault into its own git repo.
#
# Why this exists: the wiki's own version control (SimpleRCS, the `.srcs` tree)
# knows time only INSIDE a page. It cannot give you "the wiki as of yesterday",
# it does not record a page deleted straight from Obsidian, and -- decisively --
# it lives in the very directory it would have to restore. A second copy is a
# different job from a page history, and this script is that job.
#
# The invariant this script exists to preserve:
#
#     The Vault has exactly ONE authoritative copy. git is a one-way
#     replica of it, never a sync channel.
#
# Two-way git sync would eventually merge two edits of one page, and `.srcs` is
# a delta chain -- a line-level merge inside it destroys that page's history
# silently. Hence `.gitattributes` refusing to auto-merge, and hence this script
# only ever committing and pushing, never pulling or switching branches.
#
# Order matters: reconcile FIRST, then commit. Committing first would freeze a
# snapshot in which the live `.md` and its `.srcs` disagree, and restoring that
# snapshot would resurrect content no version records.
#
# Environment (all optional):
#   VAULT_ROOT              default: <repo>/wiki_data
#   WIKI_URL                default: http://127.0.0.1:8000
#   SNAPSHOT_BRANCH         default: snapshot/<hostname>
#   SNAPSHOT_REMOTE         default: the first configured remote, if any
#   SNAPSHOT_AUTHOR_NAME    default: vault-snapshot
#   SNAPSHOT_AUTHOR_EMAIL   default: vault-snapshot@localhost

set -uo pipefail

SCRIPT_DIR=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
REPO_DIR=$(cd -- "$SCRIPT_DIR/../.." && pwd)

VAULT_ROOT=${VAULT_ROOT:-$REPO_DIR/wiki_data}
WIKI_URL=${WIKI_URL:-http://127.0.0.1:8000}
SNAPSHOT_REMOTE=${SNAPSHOT_REMOTE:-}
SNAPSHOT_AUTHOR_NAME=${SNAPSHOT_AUTHOR_NAME:-vault-snapshot}
SNAPSHOT_AUTHOR_EMAIL=${SNAPSHOT_AUTHOR_EMAIL:-vault-snapshot@localhost}

log() { printf '%s %s\n' "$(date '+%Y-%m-%d %H:%M:%S')" "$*"; }
die() { log "ERROR: $*"; exit 1; }

git_v() { git -C "$VAULT_ROOT" "$@"; }

[ -d "$VAULT_ROOT" ] || die "VAULT_ROOT does not exist: $VAULT_ROOT"

# A vault that is not its OWN repository is the dangerous case, not merely an
# unconfigured one: `git -C <vault>` walks UP, finds an ancestor repository, and
# every command below then operates on THAT repo. This is the default layout --
# `wiki_data/` lives inside the project checkout -- so a fresh clone where
# nobody ran init-vault-repo.sh yet would have this script committing whatever
# unrelated work was pending in the project, on its branch, as `vault-snapshot`.
vault_owns_repo() {
    _top=$(git_v rev-parse --show-toplevel 2>/dev/null) || return 1
    _real_top=$(cd -- "$_top" 2>/dev/null && pwd -P) || return 1
    _real_vault=$(cd -- "$VAULT_ROOT" 2>/dev/null && pwd -P) || return 1
    [ "$_real_vault" = "$_real_top" ]
}
if ! vault_owns_repo; then
    if owner=$(git_v rev-parse --show-toplevel 2>/dev/null) && [ -n "$owner" ]; then
        die "$VAULT_ROOT is not its own git repo -- it sits inside $owner. Refusing to commit: this would snapshot THAT repository. Run ./init-vault-repo.sh"
    fi
    die "not a git repo: $VAULT_ROOT (run ./init-vault-repo.sh)"
fi

# --- one run at a time, PER VAULT --------------------------------------------
# Overlapping runs would race on `git add`/`commit`. A timer that fires while
# the previous run is still going is normal, not an error, so a collision exits
# quietly rather than alarming.
#
# The lock is keyed on the VAULT, not on this script: one machine can hold more
# than one vault (a test copy, or the overlap window while a wiki is migrating
# to a server), and a single shared lock would let one vault's timer silently
# eat the other's -- backups that stop without saying so are the exact failure
# this tool exists to prevent.
lock_key=$(printf '%s' "$(git_v rev-parse --absolute-git-dir)" | cksum | cut -d' ' -f1)
LOCK_DIR=${TMPDIR:-/tmp}/simplercs-wiki-vault-snapshot.$lock_key.lock

if ! mkdir "$LOCK_DIR" 2>/dev/null; then
    stale_pid=$(cat "$LOCK_DIR/pid" 2>/dev/null || echo "")
    stale_reason=""
    if [ -n "$stale_pid" ] && ! kill -0 "$stale_pid" 2>/dev/null; then
        stale_reason="dead pid $stale_pid"
    elif [ -n "$(find "$LOCK_DIR" -maxdepth 0 -mmin +60 2>/dev/null)" ]; then
        # No snapshot takes an hour, so anything this old is wreckage: a run
        # killed between the mkdir and the pid write (no pid left to test), a
        # pid since reused by an unrelated process (kill -0 says "alive"
        # forever), a failed write. Each of those wedges the timer PERMANENTLY
        # while reporting "another snapshot is running" -- a message that
        # sounds true and means backups have stopped. The pid test alone
        # cannot see any of them; age can see all of them.
        stale_reason="lock older than 60 min${stale_pid:+ (pid $stale_pid)}"
    fi
    if [ -n "$stale_reason" ]; then
        log "breaking stale lock: $stale_reason"
        rm -rf "$LOCK_DIR"
        mkdir "$LOCK_DIR" 2>/dev/null || exit 0
    else
        log "another snapshot is running -- skipping this tick"
        exit 0
    fi
fi
printf '%s' "$$" > "$LOCK_DIR/pid"
trap 'rm -rf "$LOCK_DIR"' EXIT

# The eol guard is the one rule whose absence CORRUPTS rather than annoys. A
# vault missing it snapshots fine for months; the damage only appears when
# someone restores, and then every page compares unequal to its history and
# takes an `(external edit)` version nobody made -- the restore forges history.
# It cannot be shipped by the project repo (WIKI_ROOT is gitignored there), so
# a hand-made vault can plausibly lack it. Check on every run, not at setup.
# Both trees are probed. A hand-written `*.md -text` looks right and leaves the
# HISTORY unguarded, which is the half that cannot be regenerated.
for probe in "probe.md" ".srcs/probe.md.srcs"; do
    if [ "$(git_v check-attr text -- "$probe" 2>/dev/null)" != "$probe: text: unset" ]; then
        log "WARNING: '* -text' does not cover $probe in $VAULT_ROOT/.gitattributes --"
        log "         restores from this repo may rewrite line endings and forge"
        log "         (external edit) versions. Fix: ./init-vault-repo.sh"
    fi
done

# --- step 1: capture out-of-band edits into history --------------------------
# Best effort by design. The wiki being down is the NORMAL case for a machine
# where someone edits in Obsidian without running the server, and a snapshot of
# the files is still worth taking then -- it just carries less history with it.
summary="reconcile: skipped (no response from $WIKI_URL)"
if response=$(curl -fsS --max-time 120 -X POST "$WIKI_URL/reconcile" 2>/dev/null); then
    python_bin=""
    for candidate in "$REPO_DIR/.venv/bin/python3" /usr/bin/python3 python3; do
        if command -v "$candidate" >/dev/null 2>&1; then python_bin=$candidate; break; fi
    done
    if [ -n "$python_bin" ]; then
        parsed=$(printf '%s' "$response" | "$python_bin" -c '
import json, sys
try:
    r = json.load(sys.stdin)
except Exception:
    sys.exit(1)
captured, skipped, failed = r.get("captured", []), r.get("skipped", []), r.get("failed", [])
print("reconcile: scanned=%d captured=%d skipped=%d failed=%d"
      % (r.get("scanned", 0), len(captured), len(skipped), len(failed)))
for p in captured:
    print("  captured %s -> %s" % (p.get("path"), p.get("version")))
for p in skipped:
    print("  skipped  %s (not valid UTF-8 -- NOT in sync)" % p)
for p in failed:
    print("  FAILED   %s: %s" % (p.get("path"), p.get("reason")))
' 2>/dev/null) && summary=$parsed || summary="reconcile: ran, but the report could not be parsed"
    else
        summary="reconcile: ran (no python available to summarise the report)"
    fi
    log "$(printf '%s' "$summary" | head -n1)"
else
    log "$summary"
fi

# --- step 2: which branch ----------------------------------------------------
# This script NEVER checks out or switches branches. A checkout inside the Vault
# would rewrite the live `.md` files under a running wiki and under whoever has
# the vault open in Obsidian -- a backup job has no business doing that. So the
# branch is whatever HEAD already points at; the expected name is only reported.
host=$(hostname -s 2>/dev/null || hostname)
host=$(printf '%s' "$host" | tr '[:upper:]' '[:lower:]' | sed 's/[^a-z0-9._-]/-/g')
[ -n "$host" ] || host=unknown   # `snapshot/` alone is not a valid ref name
branch=${SNAPSHOT_BRANCH:-snapshot/$host}

current=$(git_v symbolic-ref --quiet --short HEAD 2>/dev/null || echo "")
if [ -z "$current" ]; then
    if git_v rev-parse --verify HEAD >/dev/null 2>&1; then
        die "vault repo HEAD is detached -- refusing to commit"
    fi
    # Unborn branch: pointing HEAD at a name touches no files, so it is safe.
    git_v symbolic-ref HEAD "refs/heads/$branch" || die "could not set branch $branch"
    current=$branch
fi
if [ "$current" != "$branch" ]; then
    log "NOTE: on branch '$current', expected '$branch' -- using '$current' (never switching: that would rewrite the live vault)"
    branch=$current
fi

# --- step 3: commit ----------------------------------------------------------
# A run killed mid-commit (reboot, logout, force quit) leaves `index.lock`
# behind, and git then refuses every future `add` -- snapshots stop, quietly,
# until a human reads the log. Holding our own lock already proves no other
# snapshot is running, so a lock file here is a leftover; the age gate is for
# the one other writer that can legitimately exist, a person running git in the
# vault right now.
if ! add_error=$(git_v add -A 2>&1); then
    index_lock=$(git_v rev-parse --absolute-git-dir)/index.lock
    if [ ! -f "$index_lock" ]; then
        die "git add failed: $add_error"
    elif [ -z "$(find "$index_lock" -mmin +60 2>/dev/null)" ]; then
        die "git index is locked and the lock is recent -- someone may be using the vault; retrying next tick"
    else
        log "removing a stale index.lock (>60 min) left behind by a killed run"
        rm -f "$index_lock" || die "could not remove $index_lock"
        add_error=$(git_v add -A 2>&1) || die "git add failed after clearing the stale lock: $add_error"
    fi
fi
if git_v diff --cached --quiet; then
    log "nothing changed since the last snapshot"
else
    # Authored by the automation, not by a person. Nobody "made" this commit as
    # an edit -- same reasoning as the wiki's own `(external edit)` author.
    if printf 'snapshot %s\n\n%s\n' "$(date -u '+%Y-%m-%dT%H:%M:%SZ')" "$summary" \
        | git_v -c "user.name=$SNAPSHOT_AUTHOR_NAME" -c "user.email=$SNAPSHOT_AUTHOR_EMAIL" \
                commit -q --no-verify -F - ; then
        log "committed $(git_v rev-parse --short HEAD) on $branch"
    else
        die "git commit failed"
    fi
fi

# --- step 4: push ------------------------------------------------------------
# Runs even when nothing was committed: a push that failed on an earlier tick
# should get another chance without waiting for the next edit.
remote=$SNAPSHOT_REMOTE
[ -n "$remote" ] || remote=$(git_v remote | head -n1)
if [ -z "$remote" ]; then
    log "no remote configured -- LOCAL SNAPSHOT ONLY (this survives an accident, not a dead disk)"
elif ! git_v rev-parse --verify HEAD >/dev/null 2>&1; then
    log "nothing to push yet"
elif git_v push -q "$remote" "$branch"; then
    log "pushed $branch to $remote"
else
    log "WARNING: push to $remote failed -- the snapshot is committed locally, next tick retries"
fi

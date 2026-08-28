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
#   VERIFY_EVERY_DAYS       default: 7   (`0` disables the restore proof)
#   SIZE_WARN_MB            default: 500 (`0` disables the size warning)

set -uo pipefail

SCRIPT_DIR=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
REPO_DIR=$(cd -- "$SCRIPT_DIR/../.." && pwd)

VAULT_ROOT=${VAULT_ROOT:-$REPO_DIR/wiki_data}
WIKI_URL=${WIKI_URL:-http://127.0.0.1:8000}
SNAPSHOT_REMOTE=${SNAPSHOT_REMOTE:-}
SNAPSHOT_AUTHOR_NAME=${SNAPSHOT_AUTHOR_NAME:-vault-snapshot}
SNAPSHOT_AUTHOR_EMAIL=${SNAPSHOT_AUTHOR_EMAIL:-vault-snapshot@localhost}

log() { printf '%s %s\n' "$(date '+%Y-%m-%d %H:%M:%S')" "$*"; }
die() { log "ERROR: $*"; STATUS_ERROR=$*; exit 1; }

git_v() { git -C "$VAULT_ROOT" "$@"; }

[ -d "$VAULT_ROOT" ] || die "VAULT_ROOT does not exist: $VAULT_ROOT"

# --- status file -------------------------------------------------------------
# A backup nobody watches is a backup nobody notices stopping. Every run records
# what happened -- successes AND failures -- and the wiki reads this file to say
# so on screen. The check has to live somewhere other than the thing being
# checked: a wedged script cannot report that it is wedged.
STATUS_FILE=$VAULT_ROOT/.vault-snapshot-status.json
STATUS_ERROR=""
SKIP_STATUS=""
HELD_LOCK=""
LOCK_DIR=""
# Both numeric settings go through one function, because "a value that is not a
# number must not quietly become 'never warn'" is the failure shape this script
# keeps finding in itself, and it has three spellings -- only the first of which
# an all-digits test catches:
#
#   NOT DIGITS. The shape VERIFY_EVERY_DAYS shipped with: `verify_due` runs its
#   `int()` inside a `python -c` whose stderr goes to /dev/null, so a raise there
#   exited non-zero, was read as "not due yet", and every tick from then on
#   skipped verification while the snapshot kept succeeding and the wiki's banner
#   kept reporting `ok`. Nothing anywhere said the weekly proof had stopped.
#
#   LEADING ZEROS. All-digits, and then `$(( ))` reads them as OCTAL: measured on
#   a 381.5 MiB vault, `SIZE_WARN_MB=0500` warned at 320 MiB (120 MiB early, and
#   the warning printed `over the 0500 MiB mark` -- the number it used and the
#   number it reported were different), and `SIZE_WARN_MB=0800` is not legal
#   octal at all, so the arithmetic errored to stderr, the `[ ]` around it
#   returned non-zero and NO warning was ever emitted. `VERIFY_EVERY_DAYS=00` is
#   the same class one setting over: it passes the digits test, fails the
#   `= "0"` string comparison that means "off", and `int("00")` makes
#   `age.days >= 0` always true, so "off" ran a full clone and byte-compare on
#   every 15-minute tick. `10#` forces base 10, which keeps `0500` meaning the
#   500 whoever typed it meant.
#
#   TOO WIDE. bash arithmetic is 64-bit and wraps in silence:
#   `SIZE_WARN_MB=99999999999999999999` becomes 7766279631452241919 and never
#   warns. Nine digits is the bound -- 999999999 MiB is a petabyte of vault, and
#   `* 1024` still fits -- and it is a REJECTION, not a truncation, because a
#   clamped threshold is a third number that is neither the operator's nor the
#   default's.
#
# `0` is all-digits and passes deliberately in both: it turns the feature off,
# which is a choice, not a typo.
#
# The answer comes back in a global rather than on stdout: this function LOGS,
# and `x=$(whole_number ...)` would capture the warning into the setting.
WHOLE_NUMBER=""
whole_number() {   # name value fallback -> sets WHOLE_NUMBER
    case $2 in
        '' | *[!0-9]*)
            log "WARNING: $1='$2' is not a whole number -- falling back to $3"
            WHOLE_NUMBER=$3
            return 0
            ;;
        ??????????*)
            log "WARNING: $1='$2' has more than 9 digits -- falling back to $3"
            WHOLE_NUMBER=$3
            return 0
            ;;
    esac
    WHOLE_NUMBER=$((10#$2))
}

# `:-` substitutes for unset AND empty, so the `''` arm above is unreachable from
# here and defensive only -- it is what catches the value if anyone ever changes
# one of these defaults to `-`. (An earlier version of this comment claimed an
# empty value could still arrive. It cannot; measured.)
whole_number VERIFY_EVERY_DAYS "${VERIFY_EVERY_DAYS:-7}" 7
VERIFY_EVERY_DAYS=$WHOLE_NUMBER

# Hundreds of MB is where SPEC section 9.5 says the git-vs-restic tradeoff
# starts to tip, so 500 is the middle of "hundreds". `0` turns the warning off.
whole_number SIZE_WARN_MB "${SIZE_WARN_MB:-500}" 500
SIZE_WARN_MB=$WHOLE_NUMBER

python_bin=""
for candidate in "$REPO_DIR/.venv/bin/python3" /usr/bin/python3 python3; do
    if command -v "$candidate" >/dev/null 2>&1; then python_bin=$candidate; break; fi
done

write_status() {
    # A tick that skipped because another run holds the lock did not back
    # anything up, and recording it as a success would be the status file
    # telling the exact lie it exists to prevent.
    [ -z "$SKIP_STATUS" ] || return 0
    # No python: skip rather than hand-roll JSON escaping for error strings that
    # contain quotes and newlines. What the wiki then shows -- corrected while
    # auditing this in round 47, where this comment claimed a state that does
    # not exist ("unknown", "we cannot prove the backup ran"): no file is ever
    # written, so `read_snapshot_status()` returns `absent` / "No vault
    # snapshot configured.", which is deliberately NOT alarming (SPEC 9.6), and
    # no banner is rendered at all. So on a box with no python anywhere, an
    # INSTALLED tool that has never proven a single run reads exactly like a
    # tool nobody installed. The log below is the only place that run is
    # visible; put a python3 on PATH (or in the repo's .venv) to get the file.
    [ -n "$python_bin" ] || return 0
    SNAP_FILE=$STATUS_FILE SNAP_VAULT=$VAULT_ROOT SNAP_BRANCH=${branch:-} \
    SNAP_ERROR=$STATUS_ERROR SNAP_COMMIT=${status_commit:-} SNAP_PUSHED=${status_pushed:-} \
    SNAP_VERIFIED=${status_verified:-} SNAP_VERIFY_ERROR=${status_verify_error:-} \
    "$python_bin" -c '
import json, os, datetime
path = os.environ["SNAP_FILE"]
now = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
try:
    with open(path, encoding="utf-8") as fh:
        prev = json.load(fh)
    if not isinstance(prev, dict):
        prev = {}
except Exception:
    prev = {}
err = os.environ.get("SNAP_ERROR") or None
prev_fail = prev.get("consecutive_failures")
prev_fail = prev_fail if isinstance(prev_fail, int) and prev_fail >= 0 else 0
out = {
    "schema": 1,
    "vault": os.environ.get("SNAP_VAULT") or None,
    "branch": os.environ.get("SNAP_BRANCH") or None,
    "last_run": now,
    "last_success": prev.get("last_success") if err else now,
    "last_error": err,
    "consecutive_failures": prev_fail + 1 if err else 0,
    "commit": os.environ.get("SNAP_COMMIT") or prev.get("commit"),
    "last_push": (now if os.environ.get("SNAP_PUSHED") == "yes"
                  else prev.get("last_push")),
    "last_verified": os.environ.get("SNAP_VERIFIED") or prev.get("last_verified"),
    "last_verify_error": (os.environ.get("SNAP_VERIFY_ERROR") or None
                          if os.environ.get("SNAP_VERIFIED") or os.environ.get("SNAP_VERIFY_ERROR")
                          else prev.get("last_verify_error")),
}
tmp = path + ".tmp"
with open(tmp, "w", encoding="utf-8") as fh:
    json.dump(out, fh, ensure_ascii=False, indent=2, sort_keys=True)
    fh.write("\n")
os.replace(tmp, path)
' 2>/dev/null || true
}

on_exit() {
    [ -n "$HELD_LOCK" ] && [ -n "$LOCK_DIR" ] && rm -rf "$LOCK_DIR"
    write_status
}
trap on_exit EXIT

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
        mkdir "$LOCK_DIR" 2>/dev/null || { SKIP_STATUS=yes; exit 0; }
    else
        log "another snapshot is running -- skipping this tick"
        SKIP_STATUS=yes
        exit 0
    fi
fi
printf '%s' "$$" > "$LOCK_DIR/pid"
HELD_LOCK=yes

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
#
# But "down" and "up and answering 500" are OPPOSITE diagnoses, and `$summary` is
# not just logged: it is the body of every snapshot commit, and README's 운용 메모
# names `git -C wiki_data log` as the record of what was snapshotted when. `-f`
# makes curl fail on any status >= 400 exactly as it fails on a refused
# connection, so filing the second under a phrase that names the first writes a
# misdiagnosis durably into the backup -- while the state the header's
# reconcile-first ordering exists to prevent (a live `.md` its `.srcs` does not
# record) is precisely the state that snapshot froze. curl's exit code tells them
# apart: 22 is "the server answered, with an error status". Its own message names
# the status, so stderr goes to a file instead of /dev/null.
_curl_err=$(mktemp "${TMPDIR:-/tmp}/vault-reconcile.XXXXXX") || _curl_err=/dev/null
summary="reconcile: skipped (no response from $WIKI_URL)"
if response=$(curl -fsS --max-time 120 -X POST "$WIKI_URL/reconcile" 2>"$_curl_err"); then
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
    if [ "$?" = 22 ]; then
        _why=$(head -n1 "$_curl_err" 2>/dev/null)
        summary="reconcile: FAILED ($WIKI_URL answered${_why:+ -- $_why}) -- out-of-band edits are NOT in history"
    fi
    log "$summary"
fi
[ "$_curl_err" = /dev/null ] || rm -f "$_curl_err"

# --- step 2: which branch ----------------------------------------------------
# This script NEVER checks out or switches branches. A checkout inside the Vault
# would rewrite the live `.md` files under a running wiki and under whoever has
# the vault open in Obsidian -- a backup job has no business doing that. So the
# branch is whatever HEAD already points at; the expected name is only reported.
# The one exception is a branch with NO commit on it yet, where there is no tree
# to check out and adopting the expected name moves not one file -- see below.
host=$(hostname -s 2>/dev/null || hostname)
host=$(printf '%s' "$host" | tr '[:upper:]' '[:lower:]' | sed 's/[^a-z0-9._-]/-/g')
[ -n "$host" ] || host=unknown   # `snapshot/` alone is not a valid ref name
branch=${SNAPSHOT_BRANCH:-snapshot/$host}

# Two different questions about HEAD, and only one of them is about symrefs.
# `symbolic-ref` answers "does HEAD name a branch"; `rev-parse --verify` answers
# "does that name have a commit yet". An unborn branch says YES to the first
# (it prints `main` and exits 0) and NO to the second -- which is why the
# adoption below hangs off `unborn` and not off an empty `current`. Found
# auditing this in round 47: it used to sit inside the `[ -z "$current" ]`
# branch, where the only state that can reach it is a HEAD that is not a symref
# at all AND resolves to nothing, i.e. corrupt -- never the unborn branch it
# names. A vault made by hand (`git init`, default branch `main`) instead of by
# init-vault-repo.sh therefore kept committing to `main`, and two machines both
# pushing `main` to one remote is exactly the collision the per-machine
# `snapshot/<hostname>` scheme exists to prevent (README, "원격 (선택)":
# "`main`은 두지 않는다").
current=$(git_v symbolic-ref --quiet --short HEAD 2>/dev/null || echo "")
if git_v rev-parse --verify HEAD >/dev/null 2>&1; then unborn=""; else unborn=yes; fi
if [ -z "$current" ]; then
    [ -n "$unborn" ] || die "vault repo HEAD is detached -- refusing to commit"
    # HEAD is not a symbolic ref and resolves to nothing: give it a name to
    # commit to, since a commit needs one.
    git_v symbolic-ref HEAD "refs/heads/$branch" || die "could not set branch $branch"
    current=$branch
elif [ -n "$unborn" ] && [ "$current" != "$branch" ]; then
    # Unborn branch: pointing HEAD at another name touches no files -- there is
    # no commit on this branch, so there is no tree to check out and the index
    # and the live vault are left exactly as they are. That is what keeps this
    # out of the "never switches branches" rule in the header: nothing under
    # the running wiki or under whoever has the vault open is rewritten.
    log "adopting branch '$branch' (nothing committed on '$current' yet)"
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
    status_commit=$(git_v rev-parse --short HEAD 2>/dev/null || echo "")
    log "nothing changed since the last snapshot"
else
    # Authored by the automation, not by a person. Nobody "made" this commit as
    # an edit -- same reasoning as the wiki's own `(external edit)` author.
    if printf 'snapshot %s\n\n%s\n' "$(date -u '+%Y-%m-%dT%H:%M:%SZ')" "$summary" \
        | git_v -c "user.name=$SNAPSHOT_AUTHOR_NAME" -c "user.email=$SNAPSHOT_AUTHOR_EMAIL" \
                commit -q --no-verify -F - ; then
        status_commit=$(git_v rev-parse --short HEAD)
        log "committed $status_commit on $branch"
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
    status_pushed=yes
    log "pushed $branch to $remote"
else
    log "WARNING: push to $remote failed -- the snapshot is committed locally, next tick retries"
fi

# --- step 5: size, so the git-vs-restic tradeoff has a trigger ---------------
# SPEC section 9.5 chose git over restic and wrote down exactly what would tip
# the scale back -- "if G1 (attachments) grows the vault to hundreds of MB" --
# and then gave the tooling no way to notice that happening. A threshold nobody
# measures is not a decision criterion, it is a sentence in a document. This is
# SPEC section 4.10 D12, which also ruled out git-LFS as the answer: LFS breaks
# the property git was chosen FOR (a restore leaves plain files, no tool
# needed), so the response to growth is to reconsider the tool, not to bolt a
# second one onto this one.
#
# TWO numbers, because they answer different questions:
#
#   vault  -- what has to be replicated at all.
#   repo   -- what THIS strategy costs to replicate it. `.srcs` is rewritten
#             whole on every page commit, so git's delta is not minimal and the
#             repo can outgrow the vault it mirrors (SPEC section 9.5 left that
#             as "not measured at this scale, revisit after G1" -- this is the
#             measurement it asked for).
#
# Only the second number separates "the vault got big" from "git is a bad fit
# for this vault", and those have different answers.
#
# Never fatal, and never silent. A measurement that failed says so rather than
# reading as "under the threshold" -- a guard that fails into looking healthy is
# the exact shape section 9.6 exists to rule out.
#
# One case this cannot make loud: `du` on a tree it can only PARTLY read
# returns a small number, not an error, so it under-reports instead of failing
# (measured). That needs a vault the timer's user cannot fully read, which is
# the ownership mismatch the README's migration checklist covers -- and there
# git refuses first, several steps above this one, so this is the second
# symptom rather than the first.
kb_of() {
    # `-sk` (not `-h`) so the number is comparable and safe to do arithmetic on;
    # BSD and GNU du agree on it. A non-numeric result counts as no result.
    _kb=$(du -sk "$1" 2>/dev/null | head -n1 | cut -f1)
    case ${_kb:-} in '' | *[!0-9]*) return 1 ;; esac
    printf '%s' "$_kb"
}
# Shell arithmetic, not `awk`. This script had no `awk` dependency before the
# size step and picking one up for a formatting nicety is the wrong trade in a
# tool whose whole point is running unattended on a machine nobody is watching
# -- the same reasoning that makes `python_bin` a search with fallbacks rather
# than an assumption.
#
# `+ 512` before dividing is a round-half-up, not decoration. Plain integer
# division TRUNCATES, which reports a vault as smaller than it is -- the same
# direction as a guard that fails into looking healthy, and this number exists
# to be compared against a threshold. The threshold test itself uses raw KB and
# is exact either way; this keeps the number a person reads from disagreeing
# with it.
mib() {
    _tenths=$(( ($1 * 10 + 512) / 1024 ))
    printf '%d.%d' "$(( _tenths / 10 ))" "$(( _tenths % 10 ))"
}

vault_kb=$(kb_of "$VAULT_ROOT") || vault_kb=""
repo_kb=""
repo_dir=$(git_v rev-parse --absolute-git-dir 2>/dev/null || echo "")
[ -n "$repo_dir" ] && { repo_kb=$(kb_of "$repo_dir") || repo_kb=""; }

if [ -z "$vault_kb" ]; then
    log "WARNING: could not measure the vault size -- the growth threshold is unwatched this tick"
elif [ -n "$repo_kb" ]; then
    log "size: vault $(mib "$vault_kb") MiB, snapshot repo $(mib "$repo_kb") MiB"
else
    log "size: vault $(mib "$vault_kb") MiB, snapshot repo not measurable"
fi

if [ -n "$vault_kb" ] && [ "$SIZE_WARN_MB" -gt 0 ] && [ "$vault_kb" -gt $((SIZE_WARN_MB * 1024)) ]; then
    log "WARNING: vault is $(mib "$vault_kb") MiB, over the ${SIZE_WARN_MB} MiB mark -- revisit the git-vs-restic choice (docs/SPEC.md section 9.5)"
fi

# --- step 6: prove the backup actually restores, weekly ----------------------
# A commit landing is not evidence that the backup works. What has to hold is
# that a CHECKOUT reproduces the committed bytes -- exactly what `* -text`
# protects, and exactly the property whose absence stays invisible until the
# day someone needs it. So a clone is made and inspected on a schedule instead
# of being trusted.
#
# This is the part that can catch a CORRUPTION nobody enumerated, which is why
# it exists at all: every other guard in this script closes a hole somebody
# already thought of. The scope of "nobody enumerated" is worth being exact
# about, because it was overstated here for a round: a comparison sees only what
# it compares, so a byte that is wrong is caught and a file that is MISSING
# ENTIRELY is not. That needs a second, opposite enumeration, and it is the last
# thing `run_verify` does.
#
# Runs inside the lock, and its failure does NOT fail the snapshot -- the
# snapshot did happen, and conflating the two would hide a good backup behind a
# bad verification.
verify_due() {
    SNAP_FILE=$STATUS_FILE SNAP_DAYS=$VERIFY_EVERY_DAYS "$python_bin" -c '
import datetime, json, os, sys
try:
    with open(os.environ["SNAP_FILE"], encoding="utf-8") as fh:
        stamp = json.load(fh)["last_verified"]
    when = datetime.datetime.strptime(stamp, "%Y-%m-%dT%H:%M:%SZ").replace(
        tzinfo=datetime.timezone.utc)
    # Inside the try on purpose: the shell already rejects a non-numeric
    # interval above, so this is unreachable -- but if it ever were reached,
    # failing toward "verify now" is visible in the log, while failing toward
    # "not due" is the silence that made this a bug in the first place.
    every = int(os.environ["SNAP_DAYS"])
except Exception:
    sys.exit(0)  # never verified, record unreadable, or a bad interval -- verify now
age = datetime.datetime.now(datetime.timezone.utc) - when
sys.exit(0 if age.days >= every else 1)
' 2>/dev/null
}

run_verify() {
    _gitdir=$(git_v rev-parse --absolute-git-dir 2>/dev/null) || { echo "cannot resolve the git dir"; return 1; }
    _head=$(git_v rev-parse HEAD 2>/dev/null) || { echo "no commit to verify yet"; return 1; }
    _tmp=$(mktemp -d "${TMPDIR:-/tmp}/vault-verify.XXXXXX") || { echo "mktemp failed"; return 1; }

    if ! _out=$(git clone -q --branch "$branch" "$_gitdir" "$_tmp/clone" 2>&1); then
        rm -rf "$_tmp"; echo "clone failed: $_out"; return 1
    fi
    _clone_head=$(git -C "$_tmp/clone" rev-parse HEAD 2>/dev/null || echo "")
    _dirty=$(git -C "$_tmp/clone" status --porcelain 2>/dev/null | wc -l | tr -d ' ')
    _files=$(git -C "$_tmp/clone" ls-files 2>/dev/null | wc -l | tr -d ' ')
    _fsck=$(git -C "$_tmp/clone" fsck --no-progress --no-dangling 2>&1)

    [ "$_clone_head" = "$_head" ] || { rm -rf "$_tmp"; echo "clone HEAD $_clone_head != vault HEAD $_head"; return 1; }
    [ "$_files" -gt 0 ] 2>/dev/null || { rm -rf "$_tmp"; echo "clone contains no tracked files"; return 1; }
    [ "$_dirty" = "0" ] || { rm -rf "$_tmp"; echo "a fresh clone is already dirty ($_dirty paths)"; return 1; }
    [ -z "$_fsck" ] || { rm -rf "$_tmp"; echo "git fsck reported: $(printf '%s' "$_fsck" | head -n1)"; return 1; }

    # The first of the two checks that are not self-referential: compare the
    # RESTORED bytes against the bytes in the live vault. (This comment said
    # "the one check" for a round, and that was the whole trouble -- it reads
    # clone->live, so it can only ever compare files the clone HAS. The second
    # one, below, is the other direction.)
    #
    # `git status` cannot do this. It applies the same filters to both sides, so
    # a vault carrying `text=auto` instead of `* -text` commits LF, checks out
    # LF, compares equal -- and reports a clean tree while the CRLF the pages
    # actually had is gone. Measured: that vault passed every other check here.
    # Byte comparison is what makes this step able to catch a corruption nobody
    # predicted, which is the only reason it earns its cost. A corruption: not
    # an absence, which no comparison of compared files can reach.
    #
    # A page written by the wiki between the commit and this read would look
    # like a mismatch, so a differing file is read a SECOND time: if the live
    # bytes moved between the two reads it changed under us and is skipped,
    # and only files that are stable AND different are reported.
    _cmp=$(SNAP_LIVE=$VAULT_ROOT SNAP_CLONE=$_tmp/clone "$python_bin" -c '
import os, pathlib, subprocess, sys
live, clone = pathlib.Path(os.environ["SNAP_LIVE"]), pathlib.Path(os.environ["SNAP_CLONE"])
paths = subprocess.run(["git", "-C", str(clone), "ls-files", "-z"],
                       capture_output=True, check=True).stdout.split(b"\0")
bad, skipped = [], 0
for raw in paths:
    if not raw:
        continue
    rel = raw.decode("utf-8", "surrogateescape")
    try:
        restored = (clone / rel).read_bytes()
        first = (live / rel).read_bytes()
    except OSError as exc:
        bad.append("%s (%s)" % (rel, exc.strerror))
        continue
    if restored == first:
        continue
    try:
        second = (live / rel).read_bytes()
    except OSError:
        skipped += 1
        continue
    if first != second:
        skipped += 1   # changed under us -- a live edit, not a bad restore
    else:
        bad.append(rel)
if bad:
    print("MISMATCH %d: %s" % (len(bad), ", ".join(sorted(bad)[:3])))
elif skipped:
    print("OK (%d file(s) were being edited and were skipped)" % skipped)
else:
    print("OK")
' 2>&1) || { rm -rf "$_tmp"; echo "byte comparison could not run: $_cmp"; return 1; }
    rm -rf "$_tmp"

    case $_cmp in
        MISMATCH*) echo "restored bytes differ from the live vault -- $_cmp"; return 1 ;;
    esac

    # The one direction none of the clauses above can see. Every one of them
    # enumerates the CLONE -- `_files -gt 0` only asks whether it has any files
    # at all, `_dirty` and `fsck` are internal to it, and the byte comparison
    # walks its `ls-files` -- so the most basic backup failure there is, a file
    # that is in the VAULT and in no snapshot, is structurally outside them.
    # Absence is not a corruption of a compared byte, so "byte comparison catches
    # what nobody predicted" was never true of it, predicted or not.
    #
    # The realistic route in is an ignore rule this tool did not write:
    # `init-vault-repo.sh` deliberately leaves a pre-existing `.gitignore` in
    # place (printing a NOTE), and a global `core.excludesFile` never passes
    # through that script at all. Measured -- a vault whose `.gitignore` already
    # said `attachments/` logged `restore verified: 4 files byte-identical` with
    # an unreplaceable attachment in no commit anywhere, and the wiki's banner
    # read `ok`.
    #
    # `--exclude-standard` is everything this vault actually excludes; the same
    # question asked against the tool's OWN `vault.gitignore` is everything it is
    # SUPPOSED to exclude (the status file, Obsidian's window state, .DS_Store).
    # The difference is vault content that is not backed up.
    _ignored=$(git_v ls-files --others --ignored --exclude-standard 2>/dev/null | sort)
    _declared=$(git_v ls-files --others --ignored --exclude-from="$SCRIPT_DIR/vault.gitignore" 2>/dev/null | sort)
    _unsaved=$(comm -23 <(printf '%s\n' "$_ignored") <(printf '%s\n' "$_declared"))
    if [ -n "$_unsaved" ]; then
        echo "$(printf '%s\n' "$_unsaved" | wc -l | tr -d ' ') vault file(s) are in NO snapshot --" \
             "excluded by an ignore rule this tool did not write:" \
             "$(printf '%s' "$_unsaved" | head -n3 | tr '\n' ' ')"
        return 1
    fi

    echo "$_files files byte-identical and nothing in the vault outside them, HEAD $_clone_head ${_cmp#OK}"
}

if [ -z "$python_bin" ] || [ "$VERIFY_EVERY_DAYS" = "0" ]; then
    :
elif verify_due; then
    log "verifying that this backup restores (every ${VERIFY_EVERY_DAYS}d)"
    if verify_msg=$(run_verify 2>&1); then
        status_verified=$(date -u '+%Y-%m-%dT%H:%M:%SZ')
        status_verify_error=""
        log "restore verified: $verify_msg"
    else
        status_verified=""
        status_verify_error=$verify_msg
        log "WARNING: RESTORE VERIFICATION FAILED -- $verify_msg"
    fi
fi

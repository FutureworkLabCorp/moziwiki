#!/bin/bash
#
# Turn a Vault directory into its own git repository, with the rule files that
# make the backup safe to restore.
#
# This exists as a script rather than a README snippet because the rules are
# NOT optional and cannot live in the project repo's tree: `WIKI_ROOT` is
# gitignored there, so `vault.gitattributes` would never reach a new vault by
# itself. A vault set up without `* -text` looks fine for months and then
# forges `(external edit)` versions the first time someone restores it.
#
#   ./init-vault-repo.sh [VAULT_ROOT] [GIT_DIR]
#
# Defaults: VAULT_ROOT=<repo>/wiki_data, GIT_DIR=<repo>/../simplercs-wiki-vault.git

set -uo pipefail

SCRIPT_DIR=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
REPO_DIR=$(cd -- "$SCRIPT_DIR/../.." && pwd)

VAULT_ROOT=${1:-$REPO_DIR/wiki_data}
GIT_DIR=${2:-$(dirname "$REPO_DIR")/simplercs-wiki-vault.git}

[ -d "$VAULT_ROOT" ] || { echo "ERROR: no such vault: $VAULT_ROOT" >&2; exit 1; }

host=$(hostname -s 2>/dev/null || hostname)
host=$(printf '%s' "$host" | tr '[:upper:]' '[:lower:]' | sed 's/[^a-z0-9._-]/-/g')
branch=snapshot/$host

# The rule files come first: `git init` on a tree without them would stage
# nothing yet, but a snapshot run racing this script must never see a repo
# without the eol guard.
install_rule() {
    src=$SCRIPT_DIR/vault.$1
    dst=$VAULT_ROOT/.$1
    if [ -e "$dst" ] && ! cmp -s "$src" "$dst"; then
        echo "NOTE: $dst already exists and differs -- leaving it alone"
        echo "      compare against $src if the backup misbehaves"
    else
        cp "$src" "$dst"
        echo "installed $dst"
    fi
}
install_rule gitattributes
install_rule gitignore

if git -C "$VAULT_ROOT" rev-parse --git-dir >/dev/null 2>&1; then
    echo "already a git repo: $VAULT_ROOT -> $(git -C "$VAULT_ROOT" rev-parse --git-dir)"
else
    git init -q --separate-git-dir="$GIT_DIR" -b "$branch" "$VAULT_ROOT" \
        || { echo "ERROR: git init failed" >&2; exit 1; }
    echo "initialised $VAULT_ROOT"
    echo "  git dir : $GIT_DIR   (outside the vault -- survives 'rm -rf' of it)"
    echo "  branch  : $branch"
fi

echo
echo "next: ./snapshot.sh          # run once by hand and read what it says"
echo "      ./install-launchd.sh   # then register the 15-minute timer"

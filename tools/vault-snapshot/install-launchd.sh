#!/bin/bash
#
# Register (or re-register) the vault snapshot timer as a per-user launchd
# agent. Idempotent: run it again after editing the template or moving the repo.
#
#   ./install-launchd.sh            install / reinstall
#   ./install-launchd.sh --uninstall  remove the timer (the vault repo stays)

set -uo pipefail

LABEL=com.futureworklab.simplercs-wiki.vault-snapshot
SCRIPT_DIR=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
PLIST=$HOME/Library/LaunchAgents/$LABEL.plist
LOG=$HOME/Library/Logs/simplercs-wiki-vault-snapshot.log
DOMAIN=gui/$(id -u)

unload() {
    launchctl bootout "$DOMAIN/$LABEL" 2>/dev/null || launchctl unload "$PLIST" 2>/dev/null
}

if [ "${1:-}" = "--uninstall" ]; then
    unload
    rm -f "$PLIST"
    echo "removed $LABEL (the vault git repo and its snapshots are untouched)"
    exit 0
fi

mkdir -p "$(dirname "$PLIST")" "$(dirname "$LOG")"

# Filled in with bash's own substitution and not with `sed`, because both of
# these paths come from the filesystem and a path is allowed to contain sed's
# metacharacters. In a sed REPLACEMENT `&` means "the text that matched", so a
# checkout under `R&D/` (legal on APFS, and common) wrote
# `.../R__SCRIPT__D/.../snapshot.sh` into a plist that is still valid XML --
# `launchctl bootstrap` accepted it, this script printed `installed`, and
# launchd then ran a nonexistent path every 15 minutes, exiting 127 forever.
# That is exactly the 2026-08-25 accident whose documented recovery (README,
# "옮긴 뒤에 끊기는 것") is to re-run THIS script. A `|` in a path was the same
# class one step louder: it ended sed's `s` command, and the redirect had
# already truncated a working plist to zero bytes. `${var//pat/rep}` treats the
# replacement literally, so neither exists here -- once `patsub_replacement` is
# off: bash 5.2 has it on, and `&` means the matched text again. Older ones do
# not know the option.
shopt -u patsub_replacement 2>/dev/null || true
#
# The values then go into XML text nodes, where `&`, `<` and `>` are markup:
# unescaped, `<` alone made the plist unparseable. Escaping order matters --
# `&` first, or the ampersands of the other two entities get escaped again.
xml_escape() {
    _x=$1
    _x=${_x//&/&amp;}
    _x=${_x//</&lt;}
    _x=${_x//>/&gt;}
    printf '%s' "$_x"
}

plist=$(cat "$SCRIPT_DIR/launchd.plist.template") || {
    echo "ERROR: cannot read $SCRIPT_DIR/launchd.plist.template" >&2
    exit 1
}
plist=${plist//__LABEL__/$(xml_escape "$LABEL")}
plist=${plist//__SCRIPT__/$(xml_escape "$SCRIPT_DIR/snapshot.sh")}
plist=${plist//__LOG__/$(xml_escape "$LOG")}
printf '%s\n' "$plist" > "$PLIST"

unload
if launchctl bootstrap "$DOMAIN" "$PLIST" 2>/dev/null || launchctl load "$PLIST"; then
    echo "installed $LABEL"
    echo "  plist : $PLIST"
    echo "  log   : $LOG"
    echo "  every : 15 minutes (RunAtLoad is off -- the first run is the next tick)"
else
    echo "ERROR: launchctl refused to load $PLIST" >&2
    exit 1
fi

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
sed -e "s|__LABEL__|$LABEL|g" \
    -e "s|__SCRIPT__|$SCRIPT_DIR/snapshot.sh|g" \
    -e "s|__LOG__|$LOG|g" \
    "$SCRIPT_DIR/launchd.plist.template" > "$PLIST"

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

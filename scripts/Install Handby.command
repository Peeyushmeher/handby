#!/bin/bash
# Handby for Mac: double-click this file. Finder opens it in Terminal and runs install.sh from this folder.
# First time only, macOS may say it can't check this file (it is not signed yet): open
# System Settings > Privacy & Security, click "Open Anyway", then double-click it again.
cd "$(dirname "$0")" || exit 1
[ -f install.sh ] || cd ..  # in a git clone this file sits in scripts/
bash ./install.sh --yes --non-interactive "$@"
rc=$?
[ "$rc" = 0 ] || printf '\nThe install stopped (exit %s). The reason is in the lines above.\n' "$rc"
read -r -p "Press Enter to close this window. " _ </dev/tty
exit "$rc"

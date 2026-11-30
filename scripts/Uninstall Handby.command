#!/bin/bash
# Handby for Mac: double-click to remove it for this user. It asks first; nothing is removed before you choose.
APP=Handby
P="$HOME/Library/Application Support/$APP"
PY="$P/.venv/bin/python"
pause() { read -r -p "Press Enter to close this window. " _ </dev/tty; }
[ -x "$PY" ] || { echo "$APP is not installed for this user: no $P"; pause; exit 1; }
echo "What do you want to remove?"
echo "  1  $APP only: the program, its login item, pairing, keys and voice models"
echo "  2  $APP and Tailscale"
echo "  3  $APP and Claude Code (your settings and memory in ~/.claude are kept)"
echo "  4  Everything above"
echo "  0  Cancel"
read -r -p "Type a number and press Enter: " c </dev/tty
case "$c" in
  1) also=() ;;
  2) also=(--also tailscale) ;;
  3) also=(--also claude) ;;
  4) also=(--also tailscale --also claude) ;;
  *) echo "Nothing removed."; pause; exit 0 ;;
esac
"$PY" "$P/bin/handby.py" uninstall --purge "${also[@]}"
cd "$HOME" && rm -rf "$P"
[ -e "$P" ] && echo "Could not delete $P: delete it by hand." || echo "Deleted $P"
echo "Done."
pause

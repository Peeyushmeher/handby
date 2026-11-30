#!/bin/sh
# Handby, one line for Mac (Terminal):  curl -fsSL <release url>/get.sh | sh
# Downloads the release zip and SHA256SUMS, checks the hash, unpacks it in a temp folder and runs install.sh
# with defaults (no questions; Tailscale is installed if missing and asks for one login).
# HANDBY_RELEASE_URL = where the zip + SHA256SUMS are (default: the latest GitHub release).
# HANDBY_SHA256 = the zip's SHA-256 from the release notes / setup page (O-0138 S12): SHA256SUMS comes from the same
# place as the zip, so it proves the download is intact, not that it is genuine; this does, when you set it.
set -eu
# O-0138 A1: the release's GitHub owner/repo, filled in by `scripts/build_release.py --repo owner/handby`. Until then
# it stops here instead of guessing an account that someone else could own.
REPO="Peeyushmeher/handby"
case "$REPO" in
    __*) [ -n "${HANDBY_RELEASE_URL:-}" ] || { echo "this get.sh has no release location set yet (the release build fills it in); set HANDBY_RELEASE_URL" >&2; exit 1; } ;;
esac
base="${HANDBY_RELEASE_URL:-https://github.com/$REPO/releases/latest/download}"
tmp="$(mktemp -d)"
curl -fsSL "$base/SHA256SUMS" -o "$tmp/SHA256SUMS"
line="$(grep -E '^[0-9a-fA-F]{64}[[:space:]]+[*]?handby-v[A-Za-z0-9._-]+[.]zip$' "$tmp/SHA256SUMS" | tail -n 1)"
[ -n "$line" ] || { echo "no handby zip listed in $base/SHA256SUMS" >&2; exit 1; }
want="${line%% *}"; name="${line##* }"; name="${name#[*]}"
curl -fsSL "$base/$name" -o "$tmp/$name"
got="$(shasum -a 256 "$tmp/$name" | cut -d' ' -f1)"
[ "$got" = "$(echo "$want" | tr 'A-F' 'a-f')" ] || { echo "$name does not match SHA256SUMS: not installing" >&2; exit 1; }
if [ -n "${HANDBY_SHA256:-}" ] && [ "$got" != "$(echo "$HANDBY_SHA256" | tr 'A-F' 'a-f')" ]; then
    echo "$name is not the release you were given (HANDBY_SHA256 differs): not installing" >&2; exit 1
fi
(cd "$tmp" && unzip -q "$name")
dir="$(find "$tmp" -mindepth 1 -maxdepth 1 -type d | head -n 1)"
bash "$dir/install.sh" --yes --non-interactive </dev/tty

#!/bin/bash
# Build and sign the Mac app (O-0172). Runs on a Mac with Command Line Tools (swiftc, sips, iconutil, codesign).
#   desktop/mac/build_app.sh <out dir> [version]   ->  <out dir>/<App>.app
# Signs with the "Developer ID Application" identity in $KEYCHAIN (hardened runtime, as notarization needs);
# SKIP_SIGN=1 builds unsigned (to try it locally). build_pkg.sh calls this and notarizes the .pkg around it.
set -euo pipefail
OUT="$1"; VERSION="${2:-1.0}"
KEYCHAIN="${KEYCHAIN:-$HOME/Library/Keychains/handby-signing.keychain-db}"
HERE="$(cd "$(dirname "$0")" && pwd)"
PY="$(command -v python3)"
NAME="$("$PY" "$HERE/../app.py" naming name)"
APP="$OUT/$NAME.app"
W="$(mktemp -d)"; trap 'rm -rf "$W"' EXIT
rm -rf "$APP"; mkdir -p "$APP/Contents/MacOS" "$APP/Contents/Resources"
"$PY" "$HERE/../app.py" naming swift > "$W/Naming.swift"
"$PY" "$HERE/../app.py" naming plist --version "$VERSION" > "$APP/Contents/Info.plist"
# universal: Apple silicon and Intel Macs
for A in arm64 x86_64; do
    swiftc -O -target "$A-apple-macos13.0" -o "$W/$A" "$HERE/main.swift" "$W/Naming.swift"
done
lipo -create -output "$APP/Contents/MacOS/$NAME" "$W/arm64" "$W/x86_64"
mkdir "$W/AppIcon.iconset"
for S in 16 32 128 256 512; do
    sips -z $S $S "$HERE/../icon.png" --out "$W/AppIcon.iconset/icon_${S}x${S}.png" >/dev/null
    sips -z $((S * 2)) $((S * 2)) "$HERE/../icon.png" --out "$W/AppIcon.iconset/icon_${S}x${S}@2x.png" >/dev/null
done
iconutil -c icns -o "$APP/Contents/Resources/AppIcon.icns" "$W/AppIcon.iconset"
if [ "${SKIP_SIGN:-0}" != 1 ]; then
    codesign --force --options runtime --entitlements "$HERE/entitlements.plist" --timestamp --keychain "$KEYCHAIN" --sign "Developer ID Application" "$APP"
    codesign --verify --strict --verbose=2 "$APP"
fi
echo "$APP"

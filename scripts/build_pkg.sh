#!/bin/bash
# Build, sign, notarize and staple "Install Handby.pkg" (O-0135). Runs on a Mac with Command Line Tools.
#   scripts/build_pkg.sh <release tree> <version> <out dir>
# <release tree> = the folder scripts/export_public.py made (or an unzipped release). Signing uses the
# "Developer ID Installer" identity in $KEYCHAIN; notarizing uses the notarytool profile $PROFILE in it.
# SKIP_NOTARIZE=1 builds and signs only. O-0172: the menu-bar app goes in /Applications, signed with the
# "Developer ID Application" identity in the same keychain (desktop/mac/build_app.sh).
set -euo pipefail
TREE="$1"; VERSION="$2"; OUT="$3"
KEYCHAIN="${KEYCHAIN:-$HOME/Library/Keychains/handby-signing.keychain-db}"
PROFILE="${PROFILE:-handby-notary}"
HERE="$(cd "$(dirname "$0")" && pwd)"
W="$(mktemp -d)"; trap 'rm -rf "$W"' EXIT
mkdir -p "$W/root/Library/Application Support/Handby/installer" "$W/scripts" "$OUT"
cp -R "$TREE/." "$W/root/Library/Application Support/Handby/installer/"
rm -rf "$W/root/Library/Application Support/Handby/installer/.git"
cp "$HERE/macpkg/preinstall" "$HERE/macpkg/postinstall" "$W/scripts/"
chmod 755 "$W/scripts/preinstall" "$W/scripts/postinstall"
mkdir -p "$W/root/Applications"
KEYCHAIN="$KEYCHAIN" bash "$TREE/desktop/mac/build_app.sh" "$W/root/Applications" "$VERSION"
# install the app where we put it, even if a copy was moved elsewhere (pkgbuild "relocates" bundles by default)
pkgbuild --analyze --root "$W/root" "$W/component.plist"
python3 -c 'import plistlib,sys; f=sys.argv[1]; d=plistlib.load(open(f,"rb"))
for b in d: b["BundleIsRelocatable"] = False
plistlib.dump(d, open(f,"wb"))' "$W/component.plist"
pkgbuild --root "$W/root" --component-plist "$W/component.plist" --scripts "$W/scripts" \
    --identifier local.handby.installer --version "$VERSION" --install-location / "$W/component.pkg"
PKG="$OUT/Install Handby $VERSION.pkg"
productbuild --keychain "$KEYCHAIN" --sign "Developer ID Installer" --package "$W/component.pkg" "$PKG"
pkgutil --check-signature "$PKG" | head -3
if [ "${SKIP_NOTARIZE:-0}" != 1 ]; then
    xcrun notarytool submit "$PKG" --keychain-profile "$PROFILE" --keychain "$KEYCHAIN" --wait
    xcrun stapler staple "$PKG"
    spctl -a -vv -t install "$PKG"
fi
echo "$PKG"

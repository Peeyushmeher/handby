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
# O-0224 (UNTESTED ON MAC): "Admin installs by Face ID", a scripts-only package behind a choice that is OFF by
# default (Installer > Customize). It runs BEFORE the main package and only leaves a root-only flag in /var/db.
mkdir -p "$W/admin-scripts"
cp "$HERE/macpkg/admininstall/postinstall" "$W/admin-scripts/"
chmod 755 "$W/admin-scripts/postinstall"
pkgbuild --nopayload --scripts "$W/admin-scripts" --identifier local.handby.admininstall --version "$VERSION" \
    "$W/admininstall.pkg"
cat > "$W/dist.xml" <<XML
<?xml version="1.0" encoding="utf-8"?>
<installer-gui-script minSpecVersion="2">
  <title>Handby</title>
  <options customize="allow" require-scripts="false" hostArchitectures="arm64"/>
  <choices-outline>
    <line choice="admininstall"/>
    <line choice="handby"/>
  </choices-outline>
  <choice id="handby" title="Handby" enabled="false" selected="true">
    <pkg-ref id="local.handby.installer"/>
  </choice>
  <choice id="admininstall" title="Admin installs by Face ID" start_selected="false"
          description="Lets your AI install or remove Mac apps as administrator after a Face ID yes on your paired iPhone, for the exact file and publisher shown. After installing, enroll your phone once in Terminal, typing /usr/bin/sudo by hand (see Admin installs in docs/approvals.md). Leave this off unless you want it.">
    <pkg-ref id="local.handby.admininstall"/>
  </choice>
  <pkg-ref id="local.handby.admininstall" version="$VERSION" onConclusion="none">admininstall.pkg</pkg-ref>
  <pkg-ref id="local.handby.installer" version="$VERSION" onConclusion="none">component.pkg</pkg-ref>
</installer-gui-script>
XML
productbuild --keychain "$KEYCHAIN" --sign "Developer ID Installer" --distribution "$W/dist.xml" \
    --package-path "$W" "$PKG"
pkgutil --check-signature "$PKG" | head -3
if [ "${SKIP_NOTARIZE:-0}" != 1 ]; then
    xcrun notarytool submit "$PKG" --keychain-profile "$PROFILE" --keychain "$KEYCHAIN" --wait
    xcrun stapler staple "$PKG"
    spctl -a -vv -t install "$PKG"
fi
echo "$PKG"

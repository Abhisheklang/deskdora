#!/bin/bash
# Build an unsigned DeskDora .dmg for macOS.
#
# Usage: make-dmg.sh <built-binary> <output.dmg> [version]
#
# There is no Apple Developer ID behind DeskDora, so this script
# deliberately does not sign or notarize anything, and says so in
# the image itself (READ-ME-FIRST.txt). Gatekeeper will warn on
# first open; docs/install-and-updates.md gives the exact steps.
# Integrity comes from the release SHA256SUMS file and the build
# provenance attestation, not from a signature.
set -euo pipefail

BINARY="${1:?usage: make-dmg.sh <built-binary> <output.dmg> [version]}"
OUTPUT="${2:?usage: make-dmg.sh <built-binary> <output.dmg> [version]}"
VERSION="${3:-dev}"

if [ "$(uname -s)" != "Darwin" ]; then
  echo "make-dmg.sh needs macOS (hdiutil); nothing was built." >&2
  exit 1
fi
if [ ! -f "$BINARY" ]; then
  echo "built binary not found: $BINARY" >&2
  exit 1
fi

STAGE="$(mktemp -d)"
trap 'rm -rf "$STAGE"' EXIT

APP="$STAGE/DeskDora.app"
mkdir -p "$APP/Contents/MacOS" "$APP/Contents/Resources"
cp "$BINARY" "$APP/Contents/MacOS/deskdora"
chmod +x "$APP/Contents/MacOS/deskdora"

# Icon when the repo's PNG set is present; the app works without it.
ICON_SRC="$(dirname "$0")/../../packaging/icons/deskdora-512.png"
if [ -f "$ICON_SRC" ]; then
  cp "$ICON_SRC" "$APP/Contents/Resources/deskdora.png"
fi

cat > "$APP/Contents/Info.plist" <<PLIST
<?xml version="1.0" encoding="UTF-8"?>
<plist version="1.0">
<dict>
  <key>CFBundleName</key><string>DeskDora</string>
  <key>CFBundleDisplayName</key><string>DeskDora</string>
  <key>CFBundleIdentifier</key><string>com.deskdora.agent</string>
  <key>CFBundleExecutable</key><string>deskdora</string>
  <key>CFBundlePackageType</key><string>APPL</string>
  <key>CFBundleShortVersionString</key><string>$VERSION</string>
  <key>CFBundleVersion</key><string>$VERSION</string>
  <key>LSMinimumSystemVersion</key><string>12.0</string>
  <key>NSHighResolutionCapable</key><true/>
</dict>
</plist>
PLIST

cat > "$STAGE/READ-ME-FIRST.txt" <<'NOTE'
DeskDora for macOS - please read before opening

This build is unsigned. There is no Apple Developer ID behind
DeskDora, so macOS Gatekeeper will warn the first time you open
it. That warning is expected for an unsigned app.

1. Drag DeskDora.app to the Applications folder.
2. Right-click (or Control-click) DeskDora.app and choose Open,
   then confirm Open in the dialog. Do not double-click the
   first time; Gatekeeper blocks unsigned apps opened that way.
3. If macOS still refuses, remove the download quarantine flag
   in Terminal:
     xattr -dr com.apple.quarantine /Applications/DeskDora.app
4. DeskDora needs Accessibility permission to read and control
   other apps: System Settings, Privacy and Security,
   Accessibility, enable DeskDora.

Check the download before installing: the release page carries a
SHA256SUMS file. In Terminal, in the folder with the .dmg:
  shasum -a 256 -c SHA256SUMS
NOTE

ln -s /Applications "$STAGE/Applications"

hdiutil create \
  -volname "DeskDora $VERSION" \
  -srcfolder "$STAGE" \
  -ov -format UDZO \
  "$OUTPUT"

echo "Built unsigned DMG: $OUTPUT"
echo "No code signing or notarization was performed."

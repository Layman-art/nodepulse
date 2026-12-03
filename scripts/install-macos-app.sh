#!/bin/sh
# Install NodePulse as a Mac app + command-line tool.
#
#   ./scripts/install-macos-app.sh            → /Applications/NodePulse.app and ~/.local/bin/nodepulse
#   NODEPULSE_APP_DIR=~/Applications ./scripts/install-macos-app.sh
#
# Re-run after `git pull` to update. What it does, in full:
#   1. `uv tool install` this checkout (with the desktop-window and MCP extras) into
#      ~/.local/share/uv/tools/nodepulse; the `nodepulse` command lands in ~/.local/bin
#   2. writes NodePulse.app: an Info.plist, the icon, and a tiny compiled launcher
#      (scripts/launcher.c) that runs `nodepulse app` through your login shell, so your
#      PATH / conda work for local jobs; the bundle is ad-hoc signed so macOS opens it
set -eu

REPO="$(cd "$(dirname "$0")/.." && pwd)"
APP_DIR="${NODEPULSE_APP_DIR:-/Applications}"
APP="$APP_DIR/NodePulse.app"
VERSION="$(sed -n 's/^version = "\(.*\)"/\1/p' "$REPO/pyproject.toml" | head -1)"

command -v uv >/dev/null 2>&1 || { echo "uv is required: https://docs.astral.sh/uv/" >&2; exit 1; }

echo "● installing nodepulse $VERSION as a uv tool"
uv tool install --force --python 3.12 "nodepulse[app,mcp] @ file://$REPO" >/dev/null
BIN="$HOME/.local/bin/nodepulse"
[ -x "$BIN" ] || { echo "nodepulse was not installed to $BIN" >&2; exit 1; }

echo "● writing $APP"
rm -rf "$APP"
mkdir -p "$APP/Contents/MacOS" "$APP/Contents/Resources"
cp "$REPO/assets/nodepulse.icns" "$APP/Contents/Resources/nodepulse.icns"

cat > "$APP/Contents/Info.plist" <<PLIST
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>CFBundleName</key><string>NodePulse</string>
  <key>CFBundleDisplayName</key><string>NodePulse</string>
  <key>CFBundleIdentifier</key><string>local.nodepulse.app</string>
  <key>CFBundleExecutable</key><string>nodepulse</string>
  <key>CFBundleIconFile</key><string>nodepulse</string>
  <key>CFBundlePackageType</key><string>APPL</string>
  <key>CFBundleShortVersionString</key><string>$VERSION</string>
  <key>CFBundleVersion</key><string>$VERSION</string>
  <key>LSMinimumSystemVersion</key><string>12.0</string>
  <key>NSHighResolutionCapable</key><true/>
  <key>NSRequiresAquaSystemAppearance</key><false/>
  <key>NSDocumentsFolderUsageDescription</key><string>NodePulse uploads the project folders you choose to your machines before running jobs.</string>
  <key>NSDesktopFolderUsageDescription</key><string>NodePulse uploads the project folders you choose to your machines before running jobs.</string>
</dict>
</plist>
PLIST

# macOS will not launch a shell script as an app's main executable: compile the tiny
# launcher (scripts/launcher.c) and ad-hoc sign the bundle (local signature, no Apple ID).
command -v clang >/dev/null 2>&1 || { echo "needs Xcode Command Line Tools: xcode-select --install" >&2; exit 1; }
clang -O2 -mmacosx-version-min=12.0 -o "$APP/Contents/MacOS/nodepulse" "$REPO/scripts/launcher.c"
codesign --force --deep -s - "$APP"

# let Finder / Launchpad / Spotlight pick up the new bundle and icon
touch "$APP"
/System/Library/Frameworks/CoreServices.framework/Frameworks/LaunchServices.framework/Support/lsregister -f "$APP" 2>/dev/null || true
mdimport "$APP" 2>/dev/null || true

echo "● done"
echo "   app:      $APP   (Launchpad / Spotlight: NodePulse)"
echo "   command:  $BIN   (nodepulse --help)"

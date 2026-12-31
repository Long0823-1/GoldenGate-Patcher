#!/bin/sh
# Build GoldenGatePatcher.app (macOS only).
#
#   scripts/build-app.sh [output-dir]     # default: dist/
#
# Builds the SwiftUI front end in release mode and assembles a
# self-contained .app: the ggpatcher Python core, GPU packs, helper
# scripts and upstream-pins.json are copied into Contents/Resources,
# where the GUI finds them (it sets PYTHONPATH accordingly). The
# bundle is ad-hoc signed so it launches locally; it is NOT notarized
# and NOT Developer ID signed.
set -eu

ROOT=$(cd "$(dirname "$0")/.." && pwd)
OUT=${1:-"$ROOT/dist"}
APP="$OUT/GoldenGatePatcher.app"

[ "$(uname -s)" = "Darwin" ] || {
    echo "build-app.sh must run on macOS (swift build + .app assembly)" >&2
    exit 2
}

echo "Building SwiftUI app (release)..."
swift build -c release --package-path "$ROOT/app/GoldenGatePatcher"
BIN_DIR=$(swift build -c release --package-path "$ROOT/app/GoldenGatePatcher" \
    --show-bin-path)

echo "Assembling $APP"
rm -rf "$APP"
mkdir -p "$APP/Contents/MacOS" "$APP/Contents/Resources"
cp "$BIN_DIR/GoldenGatePatcher" "$APP/Contents/MacOS/GoldenGatePatcher"
cp "$ROOT/app/Info.plist" "$APP/Contents/Info.plist"
plutil -lint "$APP/Contents/Info.plist" >/dev/null

# Bundle the core so the app runs without a repo checkout / pip install.
cp -R "$ROOT/src/ggpatcher" "$APP/Contents/Resources/ggpatcher"
find "$APP/Contents/Resources/ggpatcher" -name '__pycache__' -type d \
    -exec rm -rf {} + 2>/dev/null || true
cp -R "$ROOT/packs" "$APP/Contents/Resources/packs"
mkdir -p "$APP/Contents/Resources/scripts"
cp "$ROOT/scripts/make-usb.sh" "$APP/Contents/Resources/scripts/"
cp "$ROOT/upstream-pins.json" "$APP/Contents/Resources/"
cp "$ROOT/README.md" "$ROOT/LICENSE" "$APP/Contents/Resources/"

# Smoke-test the bundled core exactly as the GUI will invoke it.
echo "Smoke-testing bundled core..."
PYTHONPATH="$APP/Contents/Resources" python3 -m ggpatcher \
    gpu --vendor 0x8086 --device 0x5917 >/dev/null
# Explicit Tahoe sizes: autodetect would make the smoke test
# depend on this machine's current free space (2026-12-31).
PYTHONPATH="$APP/Contents/Resources" python3 -m ggpatcher \
    install --container disk5 --esp-device disk0s1 \
    --size-gib 80 --tahoe-container-gib 254 \
    --tahoe-free-gib 219 >/dev/null

codesign --force --deep --sign - "$APP"
echo "Built: $APP"
echo "Launch: open \"$APP\""

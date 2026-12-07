#!/bin/bash
set -euo pipefail

cd "$(dirname "$0")/.."
ARCH="${1:-x86_64}"   # x86_64 (Intel Mac) or universal2 (Intel + Apple Silicon)

if [[ "$(uname -s)" != Darwin ]]; then
    echo "Сборка для macOS запускается на Mac." >&2
    exit 1
fi

PY="${PYTHON:-.venv/bin/python}"
if [[ ! -x "$PY" ]]; then
    ./macos/install.sh --trueconf
fi
"$PY" -m pip install -q pyinstaller==6.22.3

rm -rf build dist/Meetrec dist/Meetrec.app dist/TrueConfLogMirror.app

# 1. Build TrueConfLogMirror.app for target architecture
HELPER="dist/TrueConfLogMirror.app"
mkdir -p "$HELPER/Contents/MacOS"
cp macos/TrueConfLogMirror.plist "$HELPER/Contents/Info.plist"
if [[ "$ARCH" == "x86_64" ]]; then
    xcrun swiftc -target x86_64-apple-macosx10.15 macos/TrueConfLogMirror.swift -o "$HELPER/Contents/MacOS/TrueConfLogMirror"
elif [[ "$ARCH" == "universal2" ]]; then
    xcrun swiftc -target x86_64-apple-macosx10.15 macos/TrueConfLogMirror.swift -o "$HELPER/Contents/MacOS/TrueConfLogMirror.x86_64"
    xcrun swiftc -target arm64-apple-macosx11.0 macos/TrueConfLogMirror.swift -o "$HELPER/Contents/MacOS/TrueConfLogMirror.arm64"
    lipo -create -output "$HELPER/Contents/MacOS/TrueConfLogMirror" \
        "$HELPER/Contents/MacOS/TrueConfLogMirror.x86_64" \
        "$HELPER/Contents/MacOS/TrueConfLogMirror.arm64"
    rm -f "$HELPER/Contents/MacOS/TrueConfLogMirror.x86_64" "$HELPER/Contents/MacOS/TrueConfLogMirror.arm64"
else
    xcrun swiftc macos/TrueConfLogMirror.swift -o "$HELPER/Contents/MacOS/TrueConfLogMirror"
fi
codesign --force --sign - "$HELPER"

# 2. Run PyInstaller targeting Intel (x86_64) or universal2
RUN_PREFIX=()
if [[ "$ARCH" == "x86_64" && "$(uname -m)" == "arm64" ]]; then
    RUN_PREFIX=(arch -x86_64)
fi

"${RUN_PREFIX[@]+"${RUN_PREFIX[@]}"}" "$PY" -m PyInstaller \
    --noconfirm \
    --windowed \
    --target-arch "$ARCH" \
    --osx-bundle-identifier org.meetrec.macos \
    --name Meetrec \
    --add-data "config.example.json:." \
    --add-data "meetrec.py:." \
    macos/menubar.py

# 3. Mark Meetrec.app as menu bar agent (LSUIElement) and embed TrueConfLogMirror.app
/usr/libexec/PlistBuddy -c "Add :LSUIElement bool true" dist/Meetrec.app/Contents/Info.plist 2>/dev/null \
    || /usr/libexec/PlistBuddy -c "Set :LSUIElement true" dist/Meetrec.app/Contents/Info.plist
/usr/libexec/PlistBuddy -c "Add :LSMinimumSystemVersion string 10.15" dist/Meetrec.app/Contents/Info.plist 2>/dev/null \
    || /usr/libexec/PlistBuddy -c "Set :LSMinimumSystemVersion 10.15" dist/Meetrec.app/Contents/Info.plist

cp -R "$HELPER" dist/Meetrec.app/Contents/Resources/TrueConfLogMirror.app
codesign --force --deep --sign - dist/Meetrec.app

OUT_ZIP="dist/Meetrec-macOS-${ARCH}.zip"
rm -f "$OUT_ZIP"
ditto -c -k --sequesterRsrc --keepParent dist/Meetrec.app "$OUT_ZIP"
echo "Готово: $OUT_ZIP"
file dist/Meetrec.app/Contents/MacOS/Meetrec dist/Meetrec.app/Contents/Resources/TrueConfLogMirror.app/Contents/MacOS/TrueConfLogMirror

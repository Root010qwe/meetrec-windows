#!/bin/bash
set -euo pipefail

cd "$(dirname "$0")/.."
if [[ "$(uname -s)" != Darwin ]]; then
    echo "Этот скрипт запускается на macOS." >&2
    exit 1
fi
"${PYTHON:-python3}" -m venv .venv
.venv/bin/python -m pip install -r macos/requirements.txt
if [[ ! -e config.json ]]; then
    cp config.example.json config.json
fi

if [[ "${1:-}" == "--trueconf" ]]; then
    app="dist/TrueConfLogMirror.app"
    mkdir -p "$app/Contents/MacOS"
    cp macos/TrueConfLogMirror.plist "$app/Contents/Info.plist"
    xcrun swiftc macos/TrueConfLogMirror.swift -o "$app/Contents/MacOS/TrueConfLogMirror"
    codesign --force --sign - "$app"
fi

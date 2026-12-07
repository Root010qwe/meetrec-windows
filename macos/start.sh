#!/bin/bash
set -euo pipefail

cd "$(dirname "$0")/.."
if [[ ! -x .venv/bin/python || ! -f config.json ]]; then
    echo "Сначала выполните ./macos/install.sh." >&2
    exit 1
fi
if [[ "${1:-}" == "--trueconf" ]]; then
    if [[ ! -d dist/TrueConfLogMirror.app ]]; then
        echo "Сначала выполните ./macos/install.sh --trueconf." >&2
        exit 1
    fi
    open dist/TrueConfLogMirror.app
fi
exec .venv/bin/python macos/menubar.py

#!/bin/sh
# Make the bridge's virtual environment and check the machine. macOS and Linux; run as yourself, not root:
#     sh setup/setup.sh                    (uses python3)
#     PYTHON=/path/to/python3 sh setup/setup.sh
# On Linux, run sudo sh setup/linux/install.sh once before (udev rule, python3-venv).
set -e
cd "$(dirname "$0")/.."
PY=${PYTHON:-python3}
if [ ! -x .venv/bin/python ]; then
    "$PY" -m venv .venv || {
        echo "could not make the virtual environment." >&2
        echo "On Ubuntu/Debian: sudo sh setup/linux/install.sh (installs python3-venv), then run this again." >&2
        rm -rf .venv
        exit 1
    }
fi
.venv/bin/python -m pip install -q --upgrade pip
.venv/bin/python -m pip install -q -r requirements.txt
.venv/bin/python -m bridge doctor || true
echo
echo "Start: .venv/bin/python -m bridge start      (from $(pwd))"

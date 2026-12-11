#!/bin/sh
# One-time system set-up for the Myo bridge on Linux (tested on Ubuntu 24.04). Run as root, from anywhere:
#     sudo sh setup/linux/install.sh
# What it does, and nothing else:
#   1. installs the udev rule 70-myo-dongle.rules: the desktop user may open the dongles, ModemManager leaves
#      them alone;
#   2. on Debian/Ubuntu, installs python3-venv if Python cannot make a virtual environment without it.
# Then, as yourself (not root): sh setup/setup.sh
set -e
HERE=$(cd "$(dirname "$0")" && pwd)
if [ "$(id -u)" -ne 0 ]; then
    echo "run with sudo: sudo sh $0" >&2
    exit 1
fi

install -m 0644 "$HERE/70-myo-dongle.rules" /etc/udev/rules.d/70-myo-dongle.rules
udevadm control --reload-rules
udevadm trigger --subsystem-match=tty --action=change || true
echo "installed /etc/udev/rules.d/70-myo-dongle.rules (unplug and replug a dongle that was already in)"

if command -v apt-get >/dev/null 2>&1 && ! python3 -c "import ensurepip" >/dev/null 2>&1; then
    PYV=$(python3 -c 'import sys; print("%d.%d" % sys.version_info[:2])')
    echo "python3 cannot make a virtual environment: installing python3-venv (python$PYV-venv)"
    apt-get install -y python3-venv "python$PYV-venv"
fi

if [ -n "$SUDO_USER" ] && ! id -nG "$SUDO_USER" | grep -qw dialout; then
    echo "note: $SUDO_USER is not in the dialout group. The rule is enough at the desktop. For use over SSH:"
    echo "      sudo usermod -aG dialout $SUDO_USER   (then log out and in)"
fi
echo "done. Next, as yourself: sh setup/setup.sh"

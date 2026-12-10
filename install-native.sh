#!/usr/bin/env bash
# Install dn on a normal (mutable) Fedora / Linux desktop.
# On Bazzite or any Fedora Atomic host use install-bazzite.sh instead.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

if command -v rpm-ostree >/dev/null 2>&1; then
    echo "This looks like a Fedora Atomic host (Bazzite)." >&2
    echo "Use ./install-bazzite.sh instead." >&2
    exit 1
fi

SUDO=""
if [[ "$(id -u)" -ne 0 ]]; then SUDO="sudo"; fi

if command -v dnf >/dev/null 2>&1; then
    ${SUDO} dnf install -y chromium xorg-x11-server-Xvfb python3-pip
elif command -v apt-get >/dev/null 2>&1; then
    ${SUDO} apt-get update
    ${SUDO} apt-get install -y chromium xvfb python3-pip
else
    echo "unsupported package manager; install Chromium and Xvfb manually" >&2
fi

python3 -m pip install --user --upgrade pip
python3 -m pip install --user -e "${SCRIPT_DIR}" || \
    python3 -m pip install --user --break-system-packages -e "${SCRIPT_DIR}"

echo
echo "installed. Try:"
echo "  dn doctor"
echo "  dn get ~/links.txt -o ~/Downloads/datanodes"

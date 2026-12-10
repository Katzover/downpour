#!/usr/bin/env bash
# Install dn on Bazzite / Fedora Atomic with Distrobox.
#
#   ./install-bazzite.sh
#
# Distrobox is used instead of rpm-ostree layering: layering Chrome + Xvfb on an
# immutable image forces a reboot and can break future updates. The container
# shares $HOME, so downloads land in the real home directory.
set -euo pipefail

NAME="${DN_BOX:-dn}"
IMAGE="${DN_IMAGE:-fedora:42}"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
USER_HOME="${HOME}"

if ! command -v distrobox >/dev/null 2>&1; then
    echo "distrobox is required (Bazzite ships it)." >&2
    exit 1
fi
if ! command -v podman >/dev/null 2>&1; then
    echo "podman is required (Bazzite ships it)." >&2
    exit 1
fi

if ! distrobox list | awk '{print $1}' | grep -qx "${NAME}"; then
    echo "==> creating distrobox ${NAME} (${IMAGE})"
    distrobox create --name "${NAME}" --image "${IMAGE}" --yes
fi

echo "==> installing Chrome, Xvfb and Python tooling in ${NAME}"
distrobox enter "${NAME}" -- bash -lc '
set -euo pipefail
sudo rpm --import https://dl.google.com/linux/linux_signing_key.pub
sudo tee /etc/yum.repos.d/google-chrome.repo >/dev/null <<EOF
[google-chrome]
name=google-chrome
baseurl=https://dl.google.com/linux/chrome/rpm/stable/x86_64
enabled=1
gpgcheck=1
gpgkey=https://dl.google.com/linux/linux_signing_key.pub
EOF
sudo dnf install -y google-chrome-stable xorg-x11-server-Xvfb python3-pip
'

echo "==> installing dn into the container (editable, from ${SCRIPT_DIR})"
distrobox enter "${NAME}" -- bash -lc "python3 -m pip install --user --upgrade pip && cd '${SCRIPT_DIR}' && (python3 -m pip install --user -e . || python3 -m pip install --user --break-system-packages -e .)"

mkdir -p "${USER_HOME}/.local/bin"
cat > "${USER_HOME}/.local/bin/dn" <<EOF
#!/usr/bin/env bash
# Run the real dn inside the dedicated Distrobox container. Use -m dn, not the
# console script: the console script lives in this same shared home directory
# and would recurse back into this wrapper.
exec distrobox enter ${NAME} -- env PATH="\$HOME/.local/bin:\$PATH" python3 -m dn "\$@"
EOF
chmod +x "${USER_HOME}/.local/bin/dn"

echo
echo "installed. Try:"
echo "  dn doctor"
echo "  dn get ~/links.txt -o ~/Downloads/datanodes"
echo
echo "If ~/.local/bin is not on PATH, add it:"
echo '  export PATH="$HOME/.local/bin:$PATH"'

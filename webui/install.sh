#!/bin/bash
# Install or update the GL-MT3600BE WebUI and LAN-only Web Shell (ttyd) on Debian 13.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
INSTALL_DIR="/opt/mt3600be-webui"
TTYD_VER="1.7.7"
TTYD_URL="https://github.com/tsl0922/ttyd/releases/download/${TTYD_VER}/ttyd.aarch64"

command -v python3 >/dev/null || { echo "python3 missing: apt-get install python3"; exit 1; }
command -v conntrack >/dev/null || echo "note: conntrack missing (connection flush disabled): apt-get install conntrack"

echo "[1/4] Installing WebUI files to ${INSTALL_DIR}..."
mkdir -p "${INSTALL_DIR}/backend" "${INSTALL_DIR}/frontend/icons"
cp "${SCRIPT_DIR}/backend/"*.py "${INSTALL_DIR}/backend/"
cp "${SCRIPT_DIR}/frontend/index.html" "${SCRIPT_DIR}/frontend/style.css" "${SCRIPT_DIR}/frontend/app.js" "${INSTALL_DIR}/frontend/"
cp "${SCRIPT_DIR}/frontend/icons/sprite.svg" "${INSTALL_DIR}/frontend/icons/"

echo "[2/4] Ensuring ttyd (${TTYD_VER} aarch64) is installed..."
if [ ! -x /usr/local/bin/ttyd ]; then
  curl -fsSL "${TTYD_URL}" -o /usr/local/bin/ttyd
  chmod +x /usr/local/bin/ttyd
fi

echo "[3/4] Installing systemd units..."
cp "${SCRIPT_DIR}/mt3600be-webui.service" /etc/systemd/system/
cp "${SCRIPT_DIR}/mt3600be-shell.service" /etc/systemd/system/
systemctl daemon-reload

echo "[4/4] Enabling and starting services..."
systemctl enable --now mt3600be-webui.service mt3600be-shell.service
systemctl restart mt3600be-webui.service mt3600be-shell.service
systemctl is-active mt3600be-webui.service mt3600be-shell.service

LAN_IP=$(ip -4 -o addr show dev eth1 | awk '{print $4}' | cut -d/ -f1 | head -1)
echo "Done. WebUI: http://${LAN_IP}/  |  Web Shell (LAN only): http://${LAN_IP}:7681/"

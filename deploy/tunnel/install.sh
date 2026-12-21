#!/usr/bin/env bash
# Public access to the dashboard through a Cloudflare Tunnel (free). Needs a tunnel token saved in
# .dmi/cloudflared.env as TUNNEL_TOKEN=... (never in chat or config). Usage: deploy/tunnel/install.sh [path/to/cloudflared.deb]
set -euo pipefail
ROOT=$(cd "$(dirname "$0")/../.." && pwd)
ENVF="$ROOT/.dmi/cloudflared.env"
[ -s "$ENVF" ] || { echo "missing $ENVF (TUNNEL_TOKEN=...)"; exit 1; }
if ! command -v cloudflared >/dev/null; then
  DEB=${1:-}
  [ -n "$DEB" ] || { echo "cloudflared isn't installed; pass the .deb path"; exit 1; }
  sudo dpkg -i "$DEB"
fi
sudo tee /etc/systemd/system/dmi-tunnel.service >/dev/null <<UNIT
[Unit]
Description=dmi public tunnel (Cloudflare)
After=network-online.target dmi.service
Wants=network-online.target

[Service]
User=$(id -un)
EnvironmentFile=$ENVF
ExecStart=$(command -v cloudflared) --no-autoupdate tunnel run
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
UNIT
sudo systemctl daemon-reload
sudo systemctl enable --now dmi-tunnel

#!/usr/bin/env bash
# Install Dunder Mifflin as a system service (starts at boot, restarts on a crash).
#   sudo deploy/install-service.sh
# Then:  sudo systemctl restart dmi   (graceful)   |   journalctl -u dmi -f   (logs)
set -euo pipefail
DIR="$(cd "$(dirname "$0")/.." && pwd)"
RUN_USER="${SUDO_USER:-$(id -un)}"
HOME_DIR="$(getent passwd "$RUN_USER" | cut -d: -f6)"
for path in "$DIR" "$HOME_DIR"; do   # the unit can't quote these (systemd expands % and $), and sed would mangle & and #
  case "$path" in
    *[[:space:]\"\\\&#%\$@]*) echo "unsupported path $path (spaces, quotes, &, #, %, \$, @ or \\)"; exit 1;;
  esac
done
[ -x "$DIR/.venv/bin/dmi" ] || { echo "missing $DIR/.venv/bin/dmi (run: uv sync)"; exit 1; }
sed -e "s#@USER@#$RUN_USER#g" -e "s#@DIR@#$DIR#g" -e "s#@HOME@#$HOME_DIR#g" \
    "$DIR/deploy/dmi.service.in" > /etc/systemd/system/dmi.service
chmod 0644 /etc/systemd/system/dmi.service
systemctl daemon-reload
systemctl enable dmi.service
echo "installed dmi.service for $RUN_USER ($DIR); start it with: sudo systemctl start dmi"

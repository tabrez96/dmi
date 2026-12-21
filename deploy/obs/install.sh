#!/usr/bin/env bash
# Install the activity log stack: VictoriaLogs (logs) and Grafana (charts), as two systemd services running in
# their own containerd namespace (dmi-obs) so `sudo nerdctl ps -q` still shows only agents.
#   sudo deploy/obs/install.sh
# VictoriaLogs listens on 127.0.0.1:9428 only. Grafana listens on the LAN address in config/dmi.yaml (dashboard.host);
# the public reaches only its public dashboards, through the dashboard server's /activity/ route.
set -euo pipefail
DIR="$(cd "$(dirname "$0")/../.." && pwd)"
RUN_USER="${SUDO_USER:-$(id -un)}"
HOME_DIR="$(getent passwd "$RUN_USER" | cut -d: -f6)"
HOST="$(awk '/^dashboard:/{d=1} d&&/^  host:/{print $2; exit}' "$DIR/config/dmi.yaml")"
PUBLIC="$(awk '/^dashboard:/{d=1} d&&/^  public_url:/{print $2; exit}' "$DIR/config/dmi.yaml")"
OBS="$DIR/.dmi/obs"
mkdir -p "$OBS/grafana" "$OBS/vlogs"
chown -R 472:0 "$OBS/grafana"
chown "$RUN_USER" "$OBS" "$OBS/vlogs"
# Grafana's admin password lives in .env (never in chat, config or logs); make one the first time.
if ! grep -q '^GRAFANA_ADMIN_PASSWORD=' "$DIR/.env"; then
  [ -s "$DIR/.env" ] && [ -n "$(tail -c1 "$DIR/.env")" ] && echo >> "$DIR/.env"   # end the last line first
  NEW_PASSWORD=1
  printf 'GRAFANA_ADMIN_PASSWORD=%s\n' "$(head -c 24 /dev/urandom | base64 | tr -d '/+=' | head -c 24)" >> "$DIR/.env"
fi
NERDCTL="$(command -v nerdctl)"
NS="$NERDCTL --namespace dmi-obs"
cat > /etc/systemd/system/dmi-victorialogs.service <<EOF
[Unit]
Description=Dunder Mifflin activity log (VictoriaLogs)
After=network-online.target containerd.service
Wants=network-online.target

[Service]
ExecStartPre=-$NS rm -f dmi-victorialogs
ExecStart=$NS run --rm --name dmi-victorialogs --network host -v $OBS/vlogs:/vlogs \
  docker.io/victoriametrics/victoria-logs:latest -storageDataPath=/vlogs -retentionPeriod=365d \
  -httpListenAddr=127.0.0.1:9428
ExecStop=$NS stop dmi-victorialogs
Restart=on-failure
RestartSec=10

[Install]
WantedBy=multi-user.target
EOF
cat > /etc/systemd/system/dmi-grafana.service <<EOF
[Unit]
Description=Dunder Mifflin charts (Grafana)
After=network-online.target containerd.service dmi-victorialogs.service
Wants=network-online.target

[Service]
EnvironmentFile=$DIR/.env
ExecStartPre=-$NS rm -f dmi-grafana
ExecStart=$NS run --rm --name dmi-grafana --network host \
  -v $OBS/grafana:/var/lib/grafana -v $OBS:/obs:ro -v $DIR/deploy/obs/provisioning:/etc/grafana/provisioning:ro \
  -e GF_SERVER_HTTP_ADDR=$HOST -e GF_SERVER_HTTP_PORT=3000 \
  -e GF_SERVER_ROOT_URL=$PUBLIC/activity/ -e GF_SERVER_SERVE_FROM_SUB_PATH=true \
  -e GF_SECURITY_ADMIN_PASSWORD=\${GRAFANA_ADMIN_PASSWORD} -e GF_USERS_ALLOW_SIGN_UP=false \
  -e GF_AUTH_ANONYMOUS_ENABLED=false -e GF_ANALYTICS_REPORTING_ENABLED=false -e GF_ANALYTICS_CHECK_FOR_UPDATES=false \
  -e GF_PUBLIC_DASHBOARDS_ENABLED=true -e GF_LIVE_MAX_CONNECTIONS=0 -e GF_EXPLORE_ENABLED=true \
  -e GF_INSTALL_PLUGINS=frser-sqlite-datasource,victoriametrics-logs-datasource \
  docker.io/grafana/grafana-oss:latest
ExecStop=$NS stop dmi-grafana
Restart=on-failure
RestartSec=10

[Install]
WantedBy=multi-user.target
EOF
systemctl daemon-reload
systemctl enable --now dmi-victorialogs.service dmi-grafana.service
echo "installed: VictoriaLogs on 127.0.0.1:9428, Grafana on http://$HOST:3000$( [ -n "$PUBLIC" ] && echo "/activity/" )"
if [ -n "${NEW_PASSWORD:-}" ]; then
  echo "A new GRAFANA_ADMIN_PASSWORD is in .env. HQ reads it at start: restart it once no agent is running"
  echo "(pgrep -f '^/opt/kata/bin/qemu-system' finds nothing), with: sudo systemctl restart dmi"
fi

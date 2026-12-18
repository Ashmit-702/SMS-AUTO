#!/usr/bin/env bash
set -euo pipefail
APP_DIR="/opt/smsgate-consent-dashboard"
SERVICE="smsgate-consent-dashboard"

if [[ "$(id -u)" -ne 0 ]]; then
  echo "Run with sudo: sudo bash scripts/install_ubuntu.sh"
  exit 1
fi

mkdir -p "$APP_DIR"
# This script is intended to be run from the extracted project directory.
SOURCE_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
tar -C "$SOURCE_DIR" --exclude='./.env' --exclude='./data' --exclude='./.venv' -cf - . | tar -C "$APP_DIR" -xf -
python3 -m venv "$APP_DIR/.venv"
"$APP_DIR/.venv/bin/pip" install --upgrade pip
"$APP_DIR/.venv/bin/pip" install -r "$APP_DIR/requirements.txt"
if [[ ! -f "$APP_DIR/.env" ]]; then
  cp "$APP_DIR/.env.example" "$APP_DIR/.env"
  chmod 600 "$APP_DIR/.env"
  echo "Created $APP_DIR/.env. Edit credentials and dashboard password before starting the service."
fi
id smsgateapp >/dev/null 2>&1 || useradd --system --home "$APP_DIR" --shell /usr/sbin/nologin smsgateapp
mkdir -p "$APP_DIR/data"
chown -R smsgateapp:smsgateapp "$APP_DIR/data"
chmod 700 "$APP_DIR/data"
chown root:smsgateapp "$APP_DIR/.env"
chmod 640 "$APP_DIR/.env"
cat > "/etc/systemd/system/${SERVICE}.service" <<UNIT
[Unit]
Description=SMSGate Consent Dashboard
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
WorkingDirectory=${APP_DIR}
EnvironmentFile=${APP_DIR}/.env
ExecStart=${APP_DIR}/.venv/bin/uvicorn app:app --host 127.0.0.1 --port 8789
Restart=on-failure
RestartSec=4
User=smsgateapp
Group=smsgateapp
UMask=0077
NoNewPrivileges=true
PrivateTmp=true
ProtectSystem=full
ReadWritePaths=${APP_DIR}/data

[Install]
WantedBy=multi-user.target
UNIT
systemctl daemon-reload
systemctl enable "$SERVICE"
echo "Installed to $APP_DIR. Edit $APP_DIR/.env, then run: systemctl start $SERVICE"

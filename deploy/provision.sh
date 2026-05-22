#!/usr/bin/env bash
#
# provision.sh
#
# Idempotent first-boot provisioning for the Hetzner CX22 that runs
# bureauflow-voice. Run as root after the server boots:
#
#   ssh root@<HETZNER_IP> 'bash -s' < deploy/provision.sh
#
# Or, push and run remotely:
#
#   scp deploy/provision.sh root@<IP>:/root/
#   ssh root@<IP> 'bash /root/provision.sh'
#
# Steps:
#   1. apt update + base packages
#   2. Create bureauflow user
#   3. Install Python 3.11, venv, build essentials
#   4. Clone the repo into /opt/bureauflow-voice
#   5. Install Python deps
#   6. Install Caddy (auto-TLS for voice.bureauflow.de)
#   7. Install systemd unit
#   8. ufw (22, 80, 443 only)
#   9. Print final status

set -euo pipefail

REPO_URL="${REPO_URL:-https://github.com/TomSub7/bureauflow-phone-agent.git}"
BRANCH="${BRANCH:-bureauflow-german-handwerker}"
APP_DIR="/opt/bureauflow-voice"
APP_USER="bureauflow"
PUBLIC_HOST="${PUBLIC_HOST:-voice.bureauflow.de}"

echo "==> apt update"
export DEBIAN_FRONTEND=noninteractive
apt-get update -qq
apt-get upgrade -qqy

echo "==> base packages"
apt-get install -qqy \
  ca-certificates curl git ufw \
  python3 python3-venv python3-dev \
  build-essential debian-keyring debian-archive-keyring apt-transport-https gnupg

echo "==> Python 3.11 (if 3.12+ default, fall back to deadsnakes)"
if ! python3 --version | grep -qE "3\.1[12]"; then
  curl -fsSL https://deb.debian.org/debian/pool/main/p/python3-defaults/python3.11_3.11.2-6_amd64.deb -o /tmp/py311.deb 2>/dev/null || true
fi

echo "==> create app user"
id -u "$APP_USER" >/dev/null 2>&1 || useradd -r -m -s /bin/bash "$APP_USER"

echo "==> clone repo"
if [[ -d "$APP_DIR/.git" ]]; then
  cd "$APP_DIR"
  sudo -u "$APP_USER" git fetch origin
  sudo -u "$APP_USER" git checkout "$BRANCH"
  sudo -u "$APP_USER" git pull origin "$BRANCH"
else
  rm -rf "$APP_DIR"
  git clone --branch "$BRANCH" "$REPO_URL" "$APP_DIR"
  chown -R "$APP_USER:$APP_USER" "$APP_DIR"
fi

echo "==> virtualenv + deps"
sudo -u "$APP_USER" bash -c "
  cd $APP_DIR
  python3 -m venv venv
  ./venv/bin/pip install --upgrade pip wheel
  ./venv/bin/pip install -r requirements.txt
"

echo "==> log + recording dirs"
mkdir -p /var/log/bureauflow-voice/recordings
chown -R "$APP_USER:$APP_USER" /var/log/bureauflow-voice

echo "==> .env (stub if missing)"
if [[ ! -f "$APP_DIR/.env" ]]; then
  cp "$APP_DIR/.env.example" "$APP_DIR/.env"
  chown "$APP_USER:$APP_USER" "$APP_DIR/.env"
  chmod 600 "$APP_DIR/.env"
  echo "    NOTE: $APP_DIR/.env created from example. Cockpit will populate secrets next step."
fi

echo "==> Caddy install"
if ! command -v caddy >/dev/null 2>&1; then
  curl -1sLf 'https://dl.cloudsmith.io/public/caddy/stable/gpg.key' | gpg --dearmor -o /usr/share/keyrings/caddy-stable-archive-keyring.gpg
  curl -1sLf 'https://dl.cloudsmith.io/public/caddy/stable/debian.deb.txt' | tee /etc/apt/sources.list.d/caddy-stable.list >/dev/null
  apt-get update -qq
  apt-get install -qqy caddy
fi

echo "==> Caddyfile"
cat > /etc/caddy/Caddyfile <<EOF
$PUBLIC_HOST {
  reverse_proxy localhost:8765
  log {
    output file /var/log/caddy/access.log
  }
}
EOF
systemctl reload caddy

echo "==> systemd unit"
cat > /etc/systemd/system/bureauflow-voice.service <<EOF
[Unit]
Description=BureauFlow voice (Pipecat + Twilio)
After=network.target

[Service]
Type=simple
User=$APP_USER
WorkingDirectory=$APP_DIR
EnvironmentFile=$APP_DIR/.env
ExecStart=$APP_DIR/venv/bin/python server.py
Restart=on-failure
RestartSec=5
StandardOutput=append:/var/log/bureauflow-voice/server.log
StandardError=append:/var/log/bureauflow-voice/server.err

[Install]
WantedBy=multi-user.target
EOF

systemctl daemon-reload
systemctl enable bureauflow-voice.service

echo "==> ufw"
ufw --force reset
ufw default deny incoming
ufw default allow outgoing
ufw allow 22/tcp
ufw allow 80/tcp
ufw allow 443/tcp
ufw --force enable

echo "==> final status"
echo "    Repo at $APP_DIR (branch $BRANCH)"
echo "    Service: bureauflow-voice.service (systemctl status to inspect)"
echo "    Caddy reverse-proxy: $PUBLIC_HOST -> localhost:8765"
echo "    NEXT: populate $APP_DIR/.env with provider keys, then systemctl start bureauflow-voice"
echo "    NEXT: point voice.bureauflow.de DNS A record at $(curl -s ifconfig.me)"

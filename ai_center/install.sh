#!/usr/bin/env bash
set -euo pipefail

if [[ ${EUID} -ne 0 ]]; then
  echo "Run as root: sudo bash install.sh" >&2
  exit 1
fi

SOURCE_DIR=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
APP_DIR=/opt/ai_center

export DEBIAN_FRONTEND=noninteractive
apt-get update
apt-get install -y python3 python3-venv python3-pip rclone fuse3 nginx certbot python3-certbot-nginx curl

install -d -m 750 "$APP_DIR" "$APP_DIR/templates" "$APP_DIR/static" "$APP_DIR/nginx" "$APP_DIR/data" "$APP_DIR/data/uploads" "$APP_DIR/data/jobs" /mnt/gdrive
install -m 644 "$SOURCE_DIR"/*.py "$APP_DIR/"
install -m 644 "$SOURCE_DIR/requirements.txt" "$SOURCE_DIR/.env.example" "$SOURCE_DIR/README.md" "$APP_DIR/"
install -m 644 "$SOURCE_DIR/templates/index.html" "$APP_DIR/templates/"
install -m 644 "$SOURCE_DIR/static/app.js" "$SOURCE_DIR/static/style.css" "$APP_DIR/static/"
install -m 644 "$SOURCE_DIR/nginx/ai-center.conf" "$APP_DIR/nginx/"
install -m 755 "$SOURCE_DIR/install.sh" "$APP_DIR/install.sh"
install -m 644 "$SOURCE_DIR/ai-center.service" "$SOURCE_DIR/gdrive-mount.service" /etc/systemd/system/

if [[ ! -f "$APP_DIR/.env" ]]; then
  umask 077
  python3 - "$APP_DIR" <<'PY'
import secrets
import sys
from pathlib import Path

app = Path(sys.argv[1])
password = secrets.token_urlsafe(18)
secret = secrets.token_hex(32)
env = f"""MISTRAL_API_KEY=
GEMINI_API_KEY=
DASHBOARD_USER=admin
DASHBOARD_PASSWORD={password}
SESSION_SECRET={secret}
GDRIVE_MOUNT=/mnt/gdrive
GDRIVE_REMOTE=gdrive:
ALLOWED_WORKDIRS=/opt,/mnt/gdrive,/root
ALLOWED_HOSTS=localhost,127.0.0.1
HOST=127.0.0.1
PORT=8080
COOKIE_SECURE=false
SESSION_HOURS=12
MAX_UPLOAD_MB=10
"""
(app / ".env").write_text(env, encoding="utf-8")
Path("/root/ai-center-initial-password").write_text(password + "\n", encoding="utf-8")
PY
  chmod 600 /root/ai-center-initial-password
fi

chmod 600 "$APP_DIR/.env"
chmod 700 "$APP_DIR/data" "$APP_DIR/data/uploads" "$APP_DIR/data/jobs"
touch "$APP_DIR/audit.log"
chmod 600 "$APP_DIR/audit.log"
chown -R root:root "$APP_DIR" /mnt/gdrive

if ! grep -qE '^user_allow_other$' /etc/fuse.conf 2>/dev/null; then
  printf '\nuser_allow_other\n' >> /etc/fuse.conf
fi

python3 -m venv "$APP_DIR/venv"
"$APP_DIR/venv/bin/pip" install --upgrade pip
"$APP_DIR/venv/bin/pip" install -r "$APP_DIR/requirements.txt"

systemctl daemon-reload
systemctl enable ai-center.service
systemctl restart ai-center.service

printf '%s\n' "AI Center installed in $APP_DIR"
printf '%s\n' "Initial dashboard password is stored in /root/ai-center-initial-password (chmod 600)."
printf '%s\n' "Add API keys to $APP_DIR/.env, then run: systemctl restart ai-center"
printf '%s\n' "Open through SSH: ssh -L 8080:127.0.0.1:8080 root@SERVER_IP"
printf '%s\n' "Then visit http://127.0.0.1:8080"

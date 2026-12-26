#!/usr/bin/env bash
# Installer sederhana Panel Steel BARU.
# - Docker kalau ada, selain itu venv + systemd (kalau root) / manual.
# - .env dan data/ TIDAK ditimpa saat update.
# - Bind default 0.0.0.0 port 18082 (localhost). Akses luar: SSH tunnel /
#   Tailscale / HTTPS reverse proxy. Jangan asal buka 0.0.0.0.
set -euo pipefail
cd "$(dirname "$0")"

if [ ! -f .env ]; then
  echo "Buat password dashboard (minimal 12 karakter, input tersembunyi):"
  read -r -s -p "Password: " PW; echo
  read -r -s -p "Ulangi password: " PW2; echo
  if [ "$PW" != "$PW2" ] || [ "${#PW}" -lt 12 ]; then
    echo "Password tidak sama / kurang dari 12 karakter. Batal." >&2
    exit 1
  fi
  umask 077
  cat > .env <<EOF
DASHBOARD_PASSWORD=$PW
DASHBOARD_PORT=18082
DASHBOARD_BIND=0.0.0.0
EOF
  echo ".env dibuat (bind 0.0.0.0:18082)."
fi
mkdir -p data

if command -v docker >/dev/null 2>&1 && docker compose version >/dev/null 2>&1; then
  echo "Pakai Docker..."
  docker compose up -d --build
  echo "Panel jalan. Buka http://IP-VPS:18082"
  exit 0
fi

echo "Docker tidak ada, pakai venv..."
python3 -m venv venv
./venv/bin/pip install -q -r requirements.txt
if [ "$(id -u)" = "0" ] && command -v systemctl >/dev/null 2>&1; then
  DEST=/opt/panel-steel-baru
  mkdir -p "$DEST"
  # salin kode + venv + .env/data tanpa menghapus data lama di tujuan
  cp -a engine.py steel_browser.py dashboard.py test_panel.py \
        requirements.txt "$DEST/"
  [ -f "$DEST/.env" ] || cp -a .env "$DEST/"
  mkdir -p "$DEST/data"
  cp -an data/. "$DEST/data/" 2>/dev/null || true
  if [ ! -x "$DEST/venv/bin/python3" ]; then
    python3 -m venv "$DEST/venv"
    "$DEST/venv/bin/pip" install -q -r "$DEST/requirements.txt"
  fi
  cp panel-steel.service /etc/systemd/system/panel-steel-baru.service
  systemctl daemon-reload
  systemctl enable --now panel-steel-baru
  echo "Panel jalan via systemd. Buka http://IP-VPS:18082"
else
  echo "Jalankan manual:"
  echo "  set -a; . ./.env; set +a; ./venv/bin/python3 dashboard.py"
  echo "Lalu buka http://IP-VPS:18082"
fi

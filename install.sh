#!/usr/bin/env bash
# Panel Steel - installer untuk VPS Ubuntu/Debian.
# Cara pakai: extract panel-steel.zip, masuk foldernya, lalu:
#   bash install.sh
# Aman dijalankan ulang: data/ dan .env yang sudah ada TIDAK dihapus.
set -euo pipefail
cd "$(dirname "$0")"
mkdir -p data
chmod 700 data 2>/dev/null || true

if [ ! -f .env ] || grep -q 'ISI_PASSWORD' .env; then
  echo "=================================================="
  echo " Buat password dashboard (minimal 12 karakter)."
  echo " Ketik lalu Enter. Hurufnya tidak kelihatan, itu normal."
  echo "=================================================="
  while true; do
    printf "Password dashboard: "; read -rs PW1 < /dev/tty; echo
    printf "Ulangi password:    "; read -rs PW2 < /dev/tty; echo
    if [ "${#PW1}" -lt 12 ]; then echo "Terlalu pendek, ulangi.";
    elif [ "$PW1" != "$PW2" ]; then echo "Tidak sama, ulangi.";
    else break; fi
  done
  cat > .env <<EOF
DASHBOARD_PASSWORD=$PW1
DASHBOARD_PORT=18082
# 0.0.0.0 = buka langsung http://IP-VPS:18082 (tidak terenkripsi).
# Lebih aman: 127.0.0.1 + HTTPS reverse proxy / SSH tunnel / Tailscale.
DASHBOARD_BIND=0.0.0.0
EOF
  chmod 600 .env
  echo "==> .env tersimpan"
fi
PORT="$(grep -E '^DASHBOARD_PORT=' .env | cut -d= -f2 || echo 18082)"
PORT="${PORT:-18082}"

if command -v docker >/dev/null && docker compose version >/dev/null 2>&1; then
  echo "==> Docker ketemu, build + jalan"
  sudo chown -R 10001:10001 data 2>/dev/null || chown -R 10001:10001 data 2>/dev/null || true
  docker compose up -d --build
  echo "==> Log: docker compose logs -f"
else
  echo "==> Docker tidak ada, pakai venv + systemd"
  command -v python3 >/dev/null || { sudo apt-get update -qq && sudo apt-get install -y -qq python3 python3-venv; }
  if [ ! -x venv/bin/pip ]; then
    rm -rf venv
    python3 -m venv venv || { sudo apt-get install -y -qq python3-venv; rm -rf venv; python3 -m venv venv; }
  fi
  venv/bin/pip install -q --upgrade pip
  venv/bin/pip install -q -r requirements.txt
  sed "s|/opt/panel-steel|$PWD|g" panel-steel.service | sudo tee /etc/systemd/system/panel-steel.service >/dev/null
  sudo systemctl daemon-reload
  sudo systemctl enable panel-steel >/dev/null 2>&1 || true
  sudo systemctl restart panel-steel
  echo "==> Log: journalctl -u panel-steel -f"
fi

sleep 3
IP="$(curl -fsS --max-time 5 https://api.ipify.org 2>/dev/null || hostname -I | awk '{print $1}')"
echo ""
echo "=================================================="
echo " BERHASIL. Dashboard: http://$IP:$PORT"
echo " Login pakai password yang barusan kamu buat."
echo " Kalau tidak kebuka: buka port TCP $PORT di firewall VPS."
echo ""
echo " LANGKAH BERIKUTNYA (di dashboard, bukan di terminal):"
echo " 1. Buka menu Setting"
echo " 2. Isi kotak:  <<< ISI API KEY STEEL DI SINI >>>"
echo " 3. Klik SIMPAN SETTING"
echo " 4. Balik ke tab Akun -> Tambah Akun -> JALANKAN"
echo "=================================================="

#!/usr/bin/env bash
# Panel Steel - installer untuk VPS Ubuntu/Debian.
# Cara pakai (1 perintah, dari mana saja):
#   curl -fsSL https://raw.githubusercontent.com/Egipriyanto5/panel-steel/main/install.sh | bash
# Atau dari folder hasil extract zip:
#   bash install.sh
# Aman dijalankan ulang / buat update: data/ dan .env (password lama)
# TIDAK dihapus dan tidak ditimpa.
# Reset password dashboard:  RESET_PASSWORD=1 bash install.sh
set -euo pipefail

REPO="Egipriyanto5/panel-steel"
# Pin commit (disarankan): PANEL_STEEL_COMMIT=<40-hex-sha> bash install.sh
# Tanpa itu installer mengambil branch main terbaru (TIDAK terpin).
COMMIT="${PANEL_STEEL_COMMIT:-}"
if [ -n "$COMMIT" ] && ! printf '%s' "$COMMIT" | grep -Eq '^[0-9a-fA-F]{40}$'; then
  echo "ERROR: PANEL_STEEL_COMMIT harus SHA commit 40 hex." >&2; exit 1
fi
[ -n "$COMMIT" ] || echo "PERINGATAN: install dari branch main (tidak terpin). Pin: PANEL_STEEL_COMMIT=<sha>."
# User yang menjalankan service: penginstall, bukan root bila bisa.
PANEL_USER="$(id -un)"
if [ "$PANEL_USER" = "root" ] && [ -n "${SUDO_USER:-}" ] && [ "$SUDO_USER" != "root" ]; then
  PANEL_USER="$SUDO_USER"
fi
if [ "$PANEL_USER" = "root" ]; then
  echo "PERINGATAN: installer jalan sebagai root; service systemd akan jalan sebagai root."
  echo "Lebih aman: buat user biasa, jalankan installer sebagai user itu (sudo hanya untuk systemd)."
fi
TARGET="${PANEL_STEEL_DIR:-$HOME/panel-steel}"

# --- Tentukan folder panel -------------------------------------------------
# Kalau script ini dijalankan dari folder yang sudah berisi file panel
# (hasil extract zip / git clone), pakai folder itu.
# Kalau dijalankan via curl|bash, file panel belum ada di folder sekarang:
# download/clone repo dulu ke ~/panel-steel, baru lanjut dari sana.
SCRIPT_DIR=""
if [ -n "${BASH_SOURCE[0]:-}" ] && [ -f "${BASH_SOURCE[0]}" ]; then
  SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
fi

if [ -n "$SCRIPT_DIR" ] && [ -f "$SCRIPT_DIR/requirements.txt" ] && [ -f "$SCRIPT_DIR/dashboard.py" ]; then
  cd "$SCRIPT_DIR"
else
  echo "==> Download Panel Steel ke $TARGET"
  mkdir -p "$TARGET"
  # Amankan .env lama sebelum update file (tidak boleh tertimpa).
  ENV_BACKUP=""
  if [ -f "$TARGET/.env" ]; then
    ENV_BACKUP="$(mktemp)"; chmod 600 "$ENV_BACKUP"
    cp "$TARGET/.env" "$ENV_BACKUP"
  fi
  if [ -d "$TARGET/.git" ] && command -v git >/dev/null; then
    if [ -n "$COMMIT" ]; then
      git -C "$TARGET" fetch --depth 1 origin "$COMMIT" && git -C "$TARGET" checkout -q FETCH_HEAD \
        || { echo "ERROR: checkout commit terpin gagal, update dibatalkan." >&2; exit 1; }
    else
      git -C "$TARGET" pull --ff-only || { echo "ERROR: git pull gagal, update dibatalkan (file lama tidak dicampur)." >&2; exit 1; }
    fi
  elif command -v git >/dev/null && [ -z "$(ls -A "$TARGET" 2>/dev/null | grep -vx -e data -e .env -e venv || true)" ]; then
    # Folder masih kosong (selain data/.env/venv): clone bersih.
    TMP_CLONE="$(mktemp -d)"
    if [ -n "$COMMIT" ]; then
      git clone -q "https://github.com/$REPO.git" "$TMP_CLONE/repo"
      git -C "$TMP_CLONE/repo" checkout -q "$COMMIT"
    else
      git clone --depth 1 "https://github.com/$REPO.git" "$TMP_CLONE/repo"
    fi
    cp -a "$TMP_CLONE/repo/." "$TARGET/"
    rm -rf "$TMP_CLONE"
  else
    # Tanpa git / folder sudah berisi: ambil tarball, timpa file program saja.
    # .env dan data/ tidak ada di tarball, jadi tidak tertimpa.
    curl -fsSL "https://codeload.github.com/$REPO/tar.gz/${COMMIT:-refs/heads/main}" \
      | tar -xz --strip-components=1 -C "$TARGET"
  fi
  if [ -n "$ENV_BACKUP" ]; then
    cp "$ENV_BACKUP" "$TARGET/.env"
    rm -f "$ENV_BACKUP"
  fi
  cd "$TARGET"
fi

if [ ! -f requirements.txt ] || [ ! -f dashboard.py ]; then
  echo "ERROR: file panel tidak lengkap di $PWD (requirements.txt/dashboard.py hilang)." >&2
  echo "Coba hapus folder $TARGET lalu jalankan perintah install lagi." >&2
  exit 1
fi
echo "==> Folder panel: $PWD"

mkdir -p data
chmod 700 data 2>/dev/null || true

# Installer versi lama yang dijalankan via curl|bash sempat membuat .env
# di folder home. Kalau itu .env Panel Steel dan di folder panel belum ada,
# pindahkan ke sini supaya password yang sudah dibuat tetap kepakai.
if [ ! -f .env ] && [ "$PWD" != "$HOME" ] && [ -f "$HOME/.env" ] \
   && grep -q '^DASHBOARD_PORT=18082' "$HOME/.env" \
   && grep -q '^DASHBOARD_PASSWORD=' "$HOME/.env"; then
  cp "$HOME/.env" .env
  chmod 600 .env
  echo "==> .env lama dari $HOME dipindahkan ke folder panel (password lama tetap dipakai)"
fi

if [ "${RESET_PASSWORD:-0}" = "1" ] || [ ! -f .env ] || grep -q 'ISI_PASSWORD' .env; then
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
# Default aman: 127.0.0.1 + HTTPS reverse proxy / SSH tunnel / Tailscale.
# Ganti 0.0.0.0 hanya kalau sadar HTTP publik tidak terenkripsi.
DASHBOARD_BIND=127.0.0.1
EOF
  chmod 600 .env
  echo "==> .env tersimpan"
else
  chmod 600 .env
  echo "==> .env lama dipertahankan (password tidak berubah)"
fi
chmod 700 "$PWD" data 2>/dev/null || true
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
  # pip tidak di-upgrade (hindari unduhan tak terpin); hash-lock bila ada.
  if [ -f requirements.lock ]; then
    venv/bin/pip install -q --require-hashes -r requirements.lock
  else
    echo "PERINGATAN: requirements.lock (hash) belum ada; hanya versi langsung yang dipin."
    venv/bin/pip install -q -r "$PWD/requirements.txt"
  fi
  sed -e "s|/opt/panel-steel|$PWD|g" -e "s|__PANEL_USER__|$PANEL_USER|g" panel-steel.service | sudo tee /etc/systemd/system/panel-steel.service >/dev/null
  sudo systemctl daemon-reload
  sudo systemctl enable panel-steel >/dev/null 2>&1 || true
  sudo systemctl restart panel-steel
  echo "==> Log: journalctl -u panel-steel -f"
fi

# Healthcheck nyata: jangan klaim berhasil sebelum dashboard menjawab.
BIND_CHK="$(grep -E '^DASHBOARD_BIND=' .env | cut -d= -f2 || echo 127.0.0.1)"
case "$BIND_CHK" in 0.0.0.0|::|"") BIND_CHK=127.0.0.1;; esac
SEHAT=0
for _ in $(seq 1 15); do
  if curl -fsS --max-time 3 "http://$BIND_CHK:$PORT/" >/dev/null 2>&1; then SEHAT=1; break; fi
  sleep 2
done
if [ "$SEHAT" != 1 ]; then
  echo "ERROR: dashboard tidak menjawab di http://$BIND_CHK:$PORT sesudah 30 detik." >&2
  echo "Cek log: docker compose logs -f   ATAU   journalctl -u panel-steel -f" >&2
  exit 1
fi
IP="$(curl -fsS --max-time 5 https://api.ipify.org 2>/dev/null || hostname -I | awk '{print $1}')"
echo ""
echo "=================================================="
BIND="$(grep -E '^DASHBOARD_BIND=' .env | cut -d= -f2 || echo 127.0.0.1)"
if [ "$BIND" = "127.0.0.1" ] || [ "$BIND" = "localhost" ]; then
  echo " BERHASIL. Dashboard lokal: http://127.0.0.1:$PORT"
  echo " Akses dari HP: SSH tunnel / Tailscale / HTTPS reverse proxy (jangan buka port publik)."
else
  echo " BERHASIL. Dashboard: http://$IP:$PORT (bind $BIND)"
  echo " PERINGATAN: HTTP publik tidak terenkripsi."
fi
echo " Login pakai password dashboard kamu."
echo ""
echo " LANGKAH BERIKUTNYA (di dashboard, bukan di terminal):"
echo " 1. Buka menu Setting"
echo " 2. Isi kotak:  <<< ISI API KEY STEEL DI SINI >>>"
echo " 3. Klik SIMPAN SETTING"
echo " 4. Balik ke tab Akun -> Tambah Akun -> JALANKAN"
echo "=================================================="

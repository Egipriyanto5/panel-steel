#!/usr/bin/env bash
# Panel Steel - installer untuk VPS Ubuntu/Debian.
# Cara pakai (1 perintah, dari mana saja):
#   curl -fsSL https://raw.githubusercontent.com/Egipriyanto5/panel-steel/main/install.sh | bash
# Atau dari folder hasil extract zip:
#   bash install.sh
# Aman dijalankan ulang / buat update: data/ dan .env (password lama)
# TIDAK dihapus dan tidak ditimpa. File program diganti dari staging
# yang sudah divalidasi (atomik per file), proses lama distop dulu.
# Pin commit yang sudah diaudit (disarankan):
#   PANEL_STEEL_COMMIT=<sha-40-hex> bash install.sh
# Tanpa itu installer mengambil branch main terbaru (TIDAK terpin).
# Reset password dashboard:  RESET_PASSWORD=1 bash install.sh
set -euo pipefail

REPO="Egipriyanto5/panel-steel"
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
printf '%s' "$PANEL_USER" | grep -Eq '^[a-z_][a-z0-9_-]*$' \
  || { echo "ERROR: nama user tidak valid: $PANEL_USER" >&2; exit 1; }
PANEL_HOME="$(getent passwd "$PANEL_USER" 2>/dev/null | cut -d: -f6 || true)"
[ -n "$PANEL_HOME" ] || PANEL_HOME="$HOME"
if [ "$PANEL_USER" = "root" ]; then
  echo "PERINGATAN: installer jalan sebagai root murni; service systemd akan jalan sebagai root."
  echo "Lebih aman: buat user biasa, jalankan installer sebagai user itu (sudo hanya untuk systemd)."
fi
# Target default di home user panel (bukan /root kalau installer via sudo).
TARGET="${PANEL_STEEL_DIR:-$PANEL_HOME/panel-steel}"
case "$TARGET" in /*) ;; *) echo "ERROR: PANEL_STEEL_DIR harus path absolut." >&2; exit 1;; esac
case "$TARGET" in *'"'*|*'\'*|*$'\n'*) echo "ERROR: path target mengandung karakter tidak aman." >&2; exit 1;; esac

is_panel_dir() { [ -f "$1/dashboard.py" ] && [ -f "$1/engine.py" ] && [ -f "$1/requirements.txt" ]; }
PROGRAM_FILES="dashboard.py engine.py steel_browser.py requirements.txt requirements.lock install.sh Dockerfile docker-compose.yml panel-steel.service .env.example README.md test_logic.py .gitignore"

SCRIPT_DIR=""
if [ -n "${BASH_SOURCE[0]:-}" ] && [ -f "${BASH_SOURCE[0]}" ]; then
  SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
fi
# Zip yang extract jadi folder bersarang panel-steel/panel-steel.
if [ -n "$SCRIPT_DIR" ] && ! is_panel_dir "$SCRIPT_DIR" && is_panel_dir "$SCRIPT_DIR/panel-steel"; then
  SCRIPT_DIR="$SCRIPT_DIR/panel-steel"
fi

# Stop proses panel lama (systemd/docker/manual dari folder panel)
# sebelum file diganti, supaya tidak jalan campur kode lama+baru.
stop_proses_lama() {
  if command -v systemctl >/dev/null && systemctl is-active --quiet panel-steel 2>/dev/null; then
    echo "==> Stop service panel-steel lama"; sudo systemctl stop panel-steel || true
  fi
  if command -v docker >/dev/null && [ "$(docker inspect -f '{{.State.Running}}' panel-steel 2>/dev/null || echo false)" = "true" ]; then
    echo "==> Stop container panel-steel lama"; docker stop panel-steel >/dev/null || true
  fi
  local pid cwd
  for pid in $(pgrep -f 'dashboard\.py' 2>/dev/null || true); do
    [ "$pid" = "$$" ] && continue
    cwd="$(readlink "/proc/$pid/cwd" 2>/dev/null || true)"
    if [ "$cwd" = "$TARGET" ] || { [ -n "$SCRIPT_DIR" ] && [ "$cwd" = "$SCRIPT_DIR" ]; }; then
      echo "==> Stop proses panel lama pid $pid ($cwd)"
      kill "$pid" 2>/dev/null || true
      for _ in 1 2 3 4 5; do kill -0 "$pid" 2>/dev/null || break; sleep 1; done
      kill -9 "$pid" 2>/dev/null || true
    fi
  done
}

# Salin file program dari staging tervalidasi ke TARGET, atomik per
# file (tmp di folder tujuan + mv). data/ dan .env tidak disentuh.
salin_program() {
  local src="$1" f tmp
  is_panel_dir "$src" || { echo "ERROR: staging tidak lengkap di $src" >&2; exit 1; }
  for f in dashboard.py engine.py steel_browser.py; do
    [ -L "$src/$f" ] && { echo "ERROR: $src/$f symlink, ditolak." >&2; exit 1; }
  done
  for f in dashboard.py engine.py steel_browser.py; do
    python3 -c 'import sys; compile(open(sys.argv[1],encoding="utf-8").read(), sys.argv[1], "exec")' "$src/$f" \
      || { echo "ERROR: $f staging gagal compile, update dibatalkan." >&2; exit 1; }
  done
  mkdir -p "$TARGET"
  for f in $PROGRAM_FILES; do
    [ -f "$src/$f" ] || continue
    [ -L "$src/$f" ] && { echo "ERROR: $src/$f symlink, ditolak." >&2; exit 1; }
    tmp="$(mktemp "$TARGET/.tmp-$f.XXXXXX")"
    cp "$src/$f" "$tmp"; chmod 644 "$tmp"; mv -f "$tmp" "$TARGET/$f"
  done
  chmod 755 "$TARGET/install.sh" 2>/dev/null || true
}

# --- Tentukan sumber file program ------------------------------------------
if [ -n "$SCRIPT_DIR" ] && is_panel_dir "$SCRIPT_DIR" && { [ -d "$SCRIPT_DIR/.git" ] || [ "$SCRIPT_DIR" = "$TARGET" ]; }; then
  # Git clone / sudah di target: pakai folder ini apa adanya.
  TARGET="$SCRIPT_DIR"; cd "$TARGET"; stop_proses_lama
elif [ -n "$SCRIPT_DIR" ] && is_panel_dir "$SCRIPT_DIR"; then
  # Hasil extract zip (termasuk zip yang extract rata di home):
  # migrasi file program ke TARGET; data/.env lama ikut hanya kalau
  # di TARGET belum ada. Folder asal tidak dihapus/di-chmod.
  echo "==> Migrasi dari $SCRIPT_DIR ke $TARGET"
  stop_proses_lama
  salin_program "$SCRIPT_DIR"
  if [ ! -f "$TARGET/.env" ] && [ -f "$SCRIPT_DIR/.env" ] && [ ! -L "$SCRIPT_DIR/.env" ]; then
    cp "$SCRIPT_DIR/.env" "$TARGET/.env"; chmod 600 "$TARGET/.env"
    echo "==> .env lama dimigrasi (password tetap)"
  fi
  if [ ! -e "$TARGET/data/state.json" ] && [ -f "$SCRIPT_DIR/data/state.json" ] && [ ! -L "$SCRIPT_DIR/data" ]; then
    mkdir -p "$TARGET/data"; cp -a "$SCRIPT_DIR/data/." "$TARGET/data/"
    echo "==> data/ lama dimigrasi"
  fi
  cd "$TARGET"
else
  echo "==> Download Panel Steel ke $TARGET"
  stop_proses_lama
  if [ -d "$TARGET/.git" ] && command -v git >/dev/null; then
    if [ -n "$COMMIT" ]; then
      git -C "$TARGET" fetch --depth 1 origin "$COMMIT" && git -C "$TARGET" checkout -q FETCH_HEAD \
        || { echo "ERROR: checkout commit terpin gagal, update dibatalkan." >&2; exit 1; }
    else
      git -C "$TARGET" pull --ff-only || { echo "ERROR: git pull gagal, update dibatalkan (file lama tidak dicampur)." >&2; exit 1; }
    fi
  else
    # Download ke staging dulu, validasi, baru salin atomik ke TARGET.
    STAGING="$(mktemp -d)"; trap 'rm -rf "$STAGING"' EXIT
    if command -v git >/dev/null; then
      git clone -q "https://github.com/$REPO.git" "$STAGING/repo"
      if [ -n "$COMMIT" ]; then
        git -C "$STAGING/repo" checkout -q "$COMMIT"
        [ "$(git -C "$STAGING/repo" rev-parse HEAD)" = "$(printf '%s' "$COMMIT" | tr 'A-F' 'a-f')" ] \
          || { echo "ERROR: HEAD clone tidak sama dengan commit terpin." >&2; exit 1; }
      fi
      salin_program "$STAGING/repo"
    else
      curl -fsSL "https://codeload.github.com/$REPO/tar.gz/${COMMIT:-refs/heads/main}" \
        | tar -xz --strip-components=1 -C "$STAGING"
      salin_program "$STAGING"
    fi
    rm -rf "$STAGING"; trap - EXIT
  fi
  cd "$TARGET"
fi

is_panel_dir "$PWD" || { echo "ERROR: file panel tidak lengkap di $PWD." >&2; exit 1; }
echo "==> Folder panel: $PWD"
[ -L .env ] && { echo "ERROR: .env symlink, ditolak (data terlindungi)." >&2; exit 1; }

# .env lama dari home (installer versi lama) dipindah kalau panel belum punya.
if [ ! -f .env ] && [ "$PWD" != "$PANEL_HOME" ] && [ -f "$PANEL_HOME/.env" ] && [ ! -L "$PANEL_HOME/.env" ] \
   && grep -q '^DASHBOARD_PORT=18082' "$PANEL_HOME/.env" \
   && grep -q '^DASHBOARD_PASSWORD=' "$PANEL_HOME/.env"; then
  cp "$PANEL_HOME/.env" .env; chmod 600 .env
  echo "==> .env lama dari $PANEL_HOME dipindahkan ke folder panel"
fi

if [ "${RESET_PASSWORD:-0}" = "1" ] || [ ! -f .env ] || grep -q 'ISI_PASSWORD' .env; then
  echo "=================================================="
  echo " Buat password dashboard (minimal 12 karakter)."
  echo " Huruf, angka, dan - _ . saja (tanpa spasi/#/\$/kutip)."
  echo " Ketik lalu Enter. Hurufnya tidak kelihatan, itu normal."
  echo "=================================================="
  while true; do
    printf "Password dashboard: "; read -rs PW1 < /dev/tty; echo
    printf "Ulangi password:    "; read -rs PW2 < /dev/tty; echo
    if [ "${#PW1}" -lt 12 ]; then echo "Terlalu pendek, ulangi.";
    elif ! printf '%s' "$PW1" | grep -Eq '^[A-Za-z0-9._-]+$'; then echo "Ada karakter tidak aman buat .env, ulangi.";
    elif [ "$PW1" != "$PW2" ]; then echo "Tidak sama, ulangi.";
    else break; fi
  done
  ENV_TMP="$(mktemp "$PWD/.env.tmp.XXXXXX")"; chmod 600 "$ENV_TMP"
  cat > "$ENV_TMP" <<EOF
DASHBOARD_PASSWORD=$PW1
DASHBOARD_PORT=18082
# Default aman: 127.0.0.1 + HTTPS reverse proxy / SSH tunnel / Tailscale.
# Ganti 0.0.0.0 hanya kalau sadar HTTP publik tidak terenkripsi.
DASHBOARD_BIND=127.0.0.1
EOF
  mv -f "$ENV_TMP" .env; chmod 600 .env
  echo "==> .env tersimpan"
else
  chmod 600 .env
  echo "==> .env lama dipertahankan (password tidak berubah)"
fi

# Data dir: PANEL_DATA_DIR (env installer menang, lalu .env, lalu ./data).
DATA_DIR="${PANEL_DATA_DIR:-$(grep -E '^PANEL_DATA_DIR=' .env | tail -1 | cut -d= -f2- || true)}"
DATA_DIR="${DATA_DIR:-$PWD/data}"
case "$DATA_DIR" in /*) ;; *) DATA_DIR="$PWD/$DATA_DIR";; esac
case "$DATA_DIR" in *'"'*|*'\'*|*$'\n'*) echo "ERROR: PANEL_DATA_DIR mengandung karakter tidak aman." >&2; exit 1;; esac
[ -L "$DATA_DIR" ] && { echo "ERROR: data dir symlink, ditolak: $DATA_DIR" >&2; exit 1; }
mkdir -p "$DATA_DIR"; chmod 700 "$DATA_DIR" "$PWD" 2>/dev/null || true
if [ "$DATA_DIR" != "$PWD/data" ] && ! grep -q '^PANEL_DATA_DIR=' .env; then
  printf 'PANEL_DATA_DIR=%s\n' "$DATA_DIR" >> .env; chmod 600 .env
fi
# Backup state sebelum update jalan lagi (tidak menimpa backup lama).
if [ -f "$DATA_DIR/state.json" ] && [ ! -L "$DATA_DIR/state.json" ]; then
  cp "$DATA_DIR/state.json" "$DATA_DIR/state.json.pre-install-$(date +%Y%m%d%H%M%S)"
  chmod 600 "$DATA_DIR"/state.json.pre-install-* 2>/dev/null || true
fi

env_get() { grep -E "^$1=" .env | tail -1 | cut -d= -f2- | tr -d ' \r' || true; }
PORT="$(env_get DASHBOARD_PORT)"; PORT="${PORT:-18082}"
printf '%s' "$PORT" | grep -Eq '^[0-9]+$' && [ "$PORT" -ge 1 ] && [ "$PORT" -le 65535 ] \
  || { echo "ERROR: DASHBOARD_PORT tidak valid di .env: $PORT" >&2; exit 1; }
BIND="$(env_get DASHBOARD_BIND)"; BIND="${BIND:-127.0.0.1}"

# Kepemilikan: file tidak boleh tertinggal milik root kalau service
# jalan sebagai user panel (installer via sudo).
miliki_panel() {  # $1=skip-data: data Docker tetap milik uid 10001
  [ "$(id -un)" = "$PANEL_USER" ] && return 0
  sudo chown "$PANEL_USER" "$PWD" .env 2>/dev/null || true
  for f in $PROGRAM_FILES; do [ -f "$f" ] && sudo chown "$PANEL_USER" "$f" 2>/dev/null || true; done
  [ "${1:-}" = "skip-data" ] || find "$DATA_DIR" ! -type l -exec sudo chown "$PANEL_USER" {} + 2>/dev/null || true
}

if command -v docker >/dev/null && docker compose version >/dev/null 2>&1; then
  echo "==> Docker ketemu, build + jalan"
  # Container jalan uid 10001; data di-chown ke uid itu (symlink ditolak di atas).
  find "$DATA_DIR" ! -type l -exec sudo chown 10001:10001 {} + 2>/dev/null \
    || find "$DATA_DIR" ! -type l -exec chown 10001:10001 {} + 2>/dev/null || true
  PANEL_DATA_DIR="$DATA_DIR" docker compose up -d --build
  echo "==> Log: docker compose logs -f"
else
  echo "==> Docker tidak ada, pakai venv + systemd"
  command -v python3 >/dev/null || { sudo apt-get update -qq && sudo apt-get install -y -qq python3 python3-venv; }
  if [ ! -x venv/bin/pip ]; then
    rm -rf venv
    python3 -m venv venv || { sudo apt-get install -y -qq python3-venv; rm -rf venv; python3 -m venv venv; }
  fi
  # pip tidak di-upgrade (hindari unduhan tak terpin); hash-lock bila ada,
  # tanpa itu hanya versi langsung di requirements.txt yang dipin.
  export PIP_DISABLE_PIP_VERSION_CHECK=1
  if [ -f requirements.lock ]; then
    venv/bin/pip install -q --no-cache-dir --only-binary=:all: --require-hashes -r requirements.lock
  else
    echo "PERINGATAN: requirements.lock (hash) belum ada; dependency transitif belum ter-hash."
    venv/bin/pip install -q --no-cache-dir --only-binary=:all: -r "$PWD/requirements.txt"
  fi
  miliki_panel
  find venv ! -type l -exec sudo chown "$PANEL_USER" {} + 2>/dev/null || true
  # Unit digenerate langsung (tanpa sed rapuh), path di-quote, % di-escape.
  esc() { printf '%s' "$1" | sed 's/%/%%/g'; }
  UNIT_TMP="$(mktemp)"
  cat > "$UNIT_TMP" <<EOF
[Unit]
Description=Panel Steel
After=network.target
StartLimitIntervalSec=300
StartLimitBurst=5
[Service]
User=$PANEL_USER
WorkingDirectory="$(esc "$PWD")"
EnvironmentFile="$(esc "$PWD/.env")"
Environment=PYTHONDONTWRITEBYTECODE=1
Environment="PANEL_DATA_DIR=$(esc "$DATA_DIR")"
ExecStart="$(esc "$PWD/venv/bin/python")" dashboard.py
Restart=on-failure
RestartSec=5
NoNewPrivileges=true
PrivateTmp=true
PrivateDevices=true
ProtectSystem=strict
ProtectHome=read-only
ProtectKernelTunables=true
ProtectControlGroups=true
LockPersonality=true
ReadWritePaths="$(esc "$DATA_DIR")"
UMask=0077
[Install]
WantedBy=multi-user.target
EOF
  sudo cp "$UNIT_TMP" /etc/systemd/system/panel-steel.service.tmp
  sudo chmod 644 /etc/systemd/system/panel-steel.service.tmp
  sudo mv -f /etc/systemd/system/panel-steel.service.tmp /etc/systemd/system/panel-steel.service
  rm -f "$UNIT_TMP"
  sudo systemctl daemon-reload
  sudo systemctl enable panel-steel >/dev/null 2>&1 || true
  sudo systemctl restart panel-steel
  echo "==> Log: journalctl -u panel-steel -f"
fi
if command -v docker >/dev/null && docker compose version >/dev/null 2>&1; then
  miliki_panel skip-data  # data tetap 10001 buat container
else
  miliki_panel
fi

# Healthcheck identitas: harus Panel Steel ini (/healthz), bukan
# aplikasi lain yang kebetulan menjawab di port yang sama.
BIND_CHK="$BIND"
case "$BIND_CHK" in 0.0.0.0|::|"") BIND_CHK=127.0.0.1;; esac
SEHAT=0
for _ in $(seq 1 15); do
  if curl -fsS --max-time 3 "http://$BIND_CHK:$PORT/healthz" 2>/dev/null | grep -q '"app": *"panel-steel"'; then SEHAT=1; break; fi
  sleep 2
done
if [ "$SEHAT" != 1 ]; then
  echo "ERROR: Panel Steel tidak menjawab /healthz di http://$BIND_CHK:$PORT sesudah 30 detik." >&2
  echo "Cek log: docker compose logs -f   ATAU   journalctl -u panel-steel -f" >&2
  exit 1
fi
IP="$(curl -fsS --max-time 5 https://api.ipify.org 2>/dev/null || hostname -I | awk '{print $1}')"
echo ""
echo "=================================================="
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
echo " 1. Buka tab Biaya Steel > Tambah stok API key"
echo " 2. Tempel key di kotak:  <<< TEMPEL API KEY STEEL DI SINI, SATU PER BARIS >>>"
echo " 3. Klik TAMBAH KE STOK KEY, lalu SYNC SALDO WALLET di tab yang sama"
echo " 4. Tab Setting: isi proxy wajib, SIMPAN + TES PROXY"
echo " 5. Tab Akun -> Tambah akun -> JALANKAN"
echo "=================================================="

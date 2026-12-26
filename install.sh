#!/usr/bin/env bash
# Panel Steel - installer untuk VPS Ubuntu/Debian.
#
# Cara pakai dari folder hasil extract zip:
#   bash install.sh
# Download dari GitHub wajib pin commit yang sudah diaudit:
#   PANEL_STEEL_COMMIT=<sha-40-hex> bash install.sh
# Branch main terbaru hanya dengan pengakuan risiko eksplisit:
#   PANEL_STEEL_ALLOW_UNPINNED=1 bash install.sh
#
# Dependency FAIL-CLOSED:
# - requirements.lock dengan hash wajib ada. Tanpa lock installer
#   berhenti, kecuali operator eksplisit sadar dependency transitif
#   belum ter-hash:  PANEL_STEEL_ALLOW_UNHASHED_DEPS=1
# - Docker: base image wajib digest terverifikasi lewat
#   PANEL_STEEL_BASE_IMAGE=python:3.12.7-slim-bookworm@sha256:<digest>
#   Tanpa digest installer berhenti, kecuali eksplisit:
#   PANEL_STEEL_ALLOW_UNDIGESTED_BASE=1
# Hash/digest TIDAK pernah dikarang installer.
#
# Update bersifat transaksional sejauh bisa dibuktikan dari shell:
# validasi env/data/source + build Docker / download+uji pip venv
# dilakukan SEBELUM proses lama distop; backup program/.env/unit/
# state wajib terverifikasi; file dipasang via rename dari staging
# satu filesystem; gagal build/pip/start/health = rollback program,
# .env, unit/container, dan venv ke keadaan lama (backup dipertahankan
# dan path-nya dilaporkan kalau rollback sendiri gagal).
# data/ dan password lama tidak dihapus. Adopsi .env dari folder lain
# hanya allowlist aman (bind publik/trust-proxy/data/lock dari .env
# adopsi TIDAK ikut; lihat .env.example).
# Reset password dashboard:  RESET_PASSWORD=1 bash install.sh
# Mode paksa: PANEL_STEEL_MODE=docker|systemd (default auto).
set -euo pipefail
umask 077

REPO="Egipriyanto5/panel-steel"
PROGRAM_FILES="dashboard.py engine.py steel_browser.py requirements.txt requirements.lock install.sh Dockerfile docker-compose.yml panel-steel.service .env.example README.md test_logic.py .gitignore"
REQUIRED_FILES="dashboard.py engine.py steel_browser.py requirements.txt install.sh Dockerfile docker-compose.yml panel-steel.service .env.example"

die() { echo "ERROR: $*" >&2; exit 1; }
warn() { echo "PERINGATAN: $*" >&2; }
info() { echo "==> $*"; }

flag01() { # nama nilai
  case "$2" in 0|1) ;; *) die "$1 harus 0 atau 1 (dapat: $2)";; esac
}
COMMIT="${PANEL_STEEL_COMMIT:-}"
if [ -n "$COMMIT" ] && ! printf '%s' "$COMMIT" | grep -Eq '^[0-9a-fA-F]{40}$'; then
  die "PANEL_STEEL_COMMIT harus SHA commit 40 hex."
fi
COMMIT="$(printf '%s' "$COMMIT" | tr 'A-F' 'a-f')"
ALLOW_UNPINNED="${PANEL_STEEL_ALLOW_UNPINNED:-0}"
ALLOW_UNHASHED="${PANEL_STEEL_ALLOW_UNHASHED_DEPS:-0}"
ALLOW_UNDIGESTED="${PANEL_STEEL_ALLOW_UNDIGESTED_BASE:-0}"
ALLOW_DIRTY="${PANEL_STEEL_ALLOW_DIRTY:-0}"
ALLOW_TRUST_PUBLIC="${PANEL_STEEL_ALLOW_TRUST_PROXY_PUBLIC:-0}"
ALLOW_DATA_SWITCH="${PANEL_STEEL_ALLOW_DATA_SWITCH:-0}"
RESET_PASSWORD_FLAG="${RESET_PASSWORD:-0}"
flag01 PANEL_STEEL_ALLOW_UNPINNED "$ALLOW_UNPINNED"
flag01 PANEL_STEEL_ALLOW_UNHASHED_DEPS "$ALLOW_UNHASHED"
flag01 PANEL_STEEL_ALLOW_UNDIGESTED_BASE "$ALLOW_UNDIGESTED"
flag01 PANEL_STEEL_ALLOW_DIRTY "$ALLOW_DIRTY"
flag01 PANEL_STEEL_ALLOW_TRUST_PROXY_PUBLIC "$ALLOW_TRUST_PUBLIC"
flag01 PANEL_STEEL_ALLOW_DATA_SWITCH "$ALLOW_DATA_SWITCH"
flag01 RESET_PASSWORD "$RESET_PASSWORD_FLAG"
MODE_REQ="${PANEL_STEEL_MODE:-auto}"
case "$MODE_REQ" in auto|docker|systemd) ;; *) die "PANEL_STEEL_MODE harus auto, docker, atau systemd.";; esac

wajib_pin_download() {
  if [ -z "$COMMIT" ] && [ "$ALLOW_UNPINNED" != "1" ]; then
    echo "ERROR: download dari GitHub wajib pin commit yang sudah diaudit." >&2
    echo "  PANEL_STEEL_COMMIT=<sha-40-hex> bash install.sh" >&2
    echo "Atau sadar risiko branch main terbaru: PANEL_STEEL_ALLOW_UNPINNED=1" >&2
    exit 1
  fi
  [ -n "$COMMIT" ] || warn "download branch main TIDAK terpin (PANEL_STEEL_ALLOW_UNPINNED=1)."
}

# --- User panel -------------------------------------------------------------
PANEL_USER="$(id -un)"
if [ "$PANEL_USER" = "root" ] && [ -n "${SUDO_USER:-}" ] && [ "$SUDO_USER" != "root" ]; then
  PANEL_USER="$SUDO_USER"
fi
printf '%s' "$PANEL_USER" | grep -Eq '^[a-z_][a-z0-9_-]*$' \
  || die "nama user tidak valid: $PANEL_USER"
PANEL_UID="$(id -u "$PANEL_USER" 2>/dev/null || true)"
PANEL_GID="$(id -g "$PANEL_USER" 2>/dev/null || true)"
[ -n "$PANEL_UID" ] && [ -n "$PANEL_GID" ] || die "user panel $PANEL_USER tidak ditemukan."
PANEL_HOME="$(getent passwd "$PANEL_USER" 2>/dev/null | cut -d: -f6 || true)"
[ -n "$PANEL_HOME" ] || PANEL_HOME="${HOME:-}"
case "$PANEL_HOME" in /*) ;; *) die "home user panel tidak absolut: $PANEL_HOME";; esac
PANEL_HOME="${PANEL_HOME%/}"; [ -n "$PANEL_HOME" ] || PANEL_HOME="/"
command -v python3 >/dev/null \
  || die "python3 wajib untuk validasi installer. Install dulu: sudo apt-get update && sudo apt-get install -y python3 python3-venv"
PANEL_HOME="$(python3 -c 'import os,sys; print(os.path.realpath(sys.argv[1]))' "$PANEL_HOME")"
if [ "$PANEL_USER" = "root" ]; then
  warn "installer jalan sebagai root murni; service systemd akan jalan sebagai root."
  warn "Lebih aman: buat user biasa, jalankan installer sebagai user itu (sudo hanya untuk systemd)."
fi

# --- Helper path ------------------------------------------------------------
# Path yang diterima installer sengaja sempit: tanpa quote/backslash/$/backtick/
# titik-dua/kontrol. Itu menghilangkan kelas injeksi systemd/compose/env_file
# dan ambiguitas volume Docker. Spasi dan % tetap boleh (di-escape systemd).
path_dasar_valid() { # label path
  local label="$1" p="$2"
  case "$p" in /*) ;; *) die "$label harus path absolut: $p";; esac
  case "$p" in
    *'"'*|*"'"*|*'\'*|*'$'*|*'`'*|*':'*|*'#'*|*'*'*|*'?'*|*'['*|*']'*|*$'\n'*|*$'\r'*|*$'\t'*)
      die "$label mengandung karakter tidak aman: $p";;
    *'//'*) die "$label mengandung // : $p";;
    */./*|*/.|*/../*|*/..) die "$label mengandung komponen . atau .. : $p";;
  esac
}
di_bawah() { # anak induk
  case "$1" in "$2"/*) return 0;; *) return 1;; esac
}
# Tolak symlink final; symlink ancestor dikanonikkan lalu path hasil
# wajib lolos guard yang sama (path symlink mentah tidak pernah dipakai).
kanonikkan_path() { # label path -> stdout path kanonik
  local label="$1" p="$2" hasil
  path_dasar_valid "$label" "$p"
  [ ! -L "$p" ] || die "$label adalah symlink, ditolak: $p"
  hasil="$(python3 -c 'import os,sys; print(os.path.realpath(sys.argv[1]))' "$p")"
  path_dasar_valid "$label" "$hasil"
  [ ! -L "$hasil" ] || die "$label sesudah kanonik tetap symlink: $hasil"
  printf '%s' "$hasil"
}
cek_komponen_path() { # label path : komponen existing harus direktori non-symlink,
  # ancestor existing terdekat milik panel/root dan tidak other-writable
  # (kecuali /tmp sticky untuk lock, ditangani pemanggil).
  local label="$1" p="$2" cur="" part owner mode
  local IFS='/'
  for part in $p; do
    [ -n "$part" ] || continue
    cur="$cur/$part"
    if [ -L "$cur" ]; then die "$label melewati symlink: $cur"; fi
    if [ -e "$cur" ] && [ ! -d "$cur" ]; then die "$label melewati bukan-direktori: $cur"; fi
  done
  cur="$p"
  while [ ! -e "$cur" ] && [ "$cur" != "/" ]; do cur="$(dirname "$cur")"; done
  owner="$(stat -c %u "$cur")"; mode="$(stat -c %a "$cur")"
  if [ "$owner" != "$PANEL_UID" ] && [ "$owner" != "0" ] && [ "$owner" != "10001" ]; then
    die "$label: ancestor existing $cur milik uid $owner, bukan user panel/root; path tidak terverifikasi."
  fi
  if [ "$cur" != "/tmp" ] && [ $((8#$mode & 8#002)) -ne 0 ]; then
    die "$label: ancestor existing $cur other-writable (mode $mode); path tidak terverifikasi."
  fi
}
path_sistem_terlarang() { # path -> 0 kalau terlarang mutlak
  local p="$1" d
  [ "$p" = "/" ] && return 0
  for d in /bin /boot /dev /etc /lib /lib32 /lib64 /libx32 /proc /run /sbin /sys /usr /home /root /tmp /var/tmp; do
    [ "$p" = "$d" ] && return 0
    case "$d" in /home|/root|/tmp|/var/tmp) ;; *) di_bawah "$p" "$d" && return 0;; esac
  done
  if [ "$p" = "/var" ]; then return 0; fi
  if di_bawah "$p" /var && ! di_bawah "$p" /var/lib/panel-steel && [ "$p" != "/var/lib/panel-steel" ]; then
    return 0
  fi
  # Home bersama / home user lain tidak pernah jadi data/lock/target.
  if di_bawah "$p" /home && ! di_bawah "$p" "$PANEL_HOME" && [ "$p" != "$PANEL_HOME" ]; then
    return 0
  fi
  if [ "$PANEL_USER" != "root" ] && { [ "$p" = "/root" ] || di_bawah "$p" /root; }; then
    return 0
  fi
  return 1
}
root_terizinkan() { # path : di bawah home panel / root khusus panel
  local p="$1" d
  if di_bawah "$p" "$PANEL_HOME"; then return 0; fi
  for d in /var/lib/panel-steel /srv/panel-steel /opt/panel-steel; do
    [ "$p" = "$d" ] || di_bawah "$p" "$d" && return 0
  done
  return 1
}
owner_boleh() { # uid
  [ "$1" = "$PANEL_UID" ] || [ "$1" = "0" ] || [ "$1" = "10001" ]
}
cek_dir_existing_dasar() { # label path; return 1 (bukan die) agar fase transaksi bisa rollback
  local label="$1" p="$2" owner mode
  [ -e "$p" ] || return 0
  if [ ! -d "$p" ] || [ -L "$p" ]; then
    echo "ERROR: $label existing bukan direktori biasa: $p" >&2; return 1
  fi
  owner="$(stat -c %u "$p")"; mode="$(stat -c %a "$p")"
  if ! owner_boleh "$owner"; then
    echo "ERROR: $label existing $p milik uid $owner (bukan panel/root/10001); tidak di-chown/diambil alih." >&2; return 1
  fi
  if [ $((8#$mode & 8#022)) -ne 0 ]; then
    echo "ERROR: $label existing $p group/other-writable (mode $mode); perbaiki manual dulu (chmod 700)." >&2; return 1
  fi
}

is_panel_dir() { [ -f "$1/dashboard.py" ] && [ -f "$1/engine.py" ] && [ -f "$1/requirements.txt" ]; }

TARGET_RAW="${PANEL_STEEL_DIR:-$PANEL_HOME/panel-steel}"
TARGET="$(kanonikkan_path "PANEL_STEEL_DIR" "$TARGET_RAW")"
guard_target() {
  path_sistem_terlarang "$TARGET" && die "target terlarang (sistem/home bersama/root bersama): $TARGET"
  [ "$TARGET" != "$PANEL_HOME" ] || die "target tidak boleh home panel itu sendiri: $TARGET"
  root_terizinkan "$TARGET" \
    || die "target di luar lokasi terverifikasi (di bawah $PANEL_HOME, /var/lib/panel-steel, /srv/panel-steel, /opt/panel-steel): $TARGET"
  cek_komponen_path "target" "$TARGET"
  cek_dir_existing_dasar "target" "$TARGET" || die "target existing tidak terverifikasi."
  if [ -d "$TARGET" ]; then
    local f isi
    for f in $PROGRAM_FILES .env; do
      if [ -e "$TARGET/$f" ] && { [ -L "$TARGET/$f" ] || [ ! -f "$TARGET/$f" ]; }; then
        die "file target $TARGET/$f bukan file biasa (symlink/direktori), ditolak."
      fi
    done
    if ! is_panel_dir "$TARGET"; then
      isi="$(find "$TARGET" -mindepth 1 -maxdepth 1 ! -name data ! -name .env ! -name venv \
              ! -name account-locks ! -name '.panel-steel-backup.*' ! -name '.panel-steel-staging.*' \
              -print -quit 2>/dev/null)"
      [ -z "$isi" ] || die "target $TARGET sudah berisi file bukan panel ($isi); installer tidak menimpa direktori sembarang. Pilih PANEL_STEEL_DIR lain."
    fi
  fi
}
guard_target

SCRIPT_DIR=""
if [ -n "${BASH_SOURCE[0]:-}" ] && [ -f "${BASH_SOURCE[0]}" ]; then
  SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"
fi
if [ -n "$SCRIPT_DIR" ] && ! is_panel_dir "$SCRIPT_DIR" && is_panel_dir "$SCRIPT_DIR/panel-steel"; then
  SCRIPT_DIR="$SCRIPT_DIR/panel-steel"
fi

# --- Validasi nilai ---------------------------------------------------------
valid_port() { # nilai
  printf '%s' "$1" | grep -Eq '^[0-9]+$' || return 1
  case "$1" in 0*) return 1;; esac
  [ "$1" -ge 1 ] && [ "$1" -le 65535 ]
}
valid_bind() { # localhost atau IP literal (bukan hostname sembarang)
  [ "$1" = "localhost" ] && return 0
  python3 -c 'import ipaddress,sys; ipaddress.ip_address(sys.argv[1])' "$1" 2>/dev/null
}
bind_loopback() {
  [ "$1" = "localhost" ] && return 0
  python3 -c 'import ipaddress,sys; raise SystemExit(0 if ipaddress.ip_address(sys.argv[1]).is_loopback else 1)' "$1" 2>/dev/null
}
bind_url_host() { # IPv6 wajib kurung siku di URL
  case "$1" in *:*) printf '[%s]' "$1";; *) printf '%s' "$1";; esac
}
instance_hash() {
  printf '%s' "$1" | python3 -c 'import hashlib,sys; print(hashlib.sha256(sys.stdin.read().encode()).hexdigest()[:16])'
}

# --- Parser .env allowlist --------------------------------------------------
# Sintaks sengaja sempit (KEY=VALUE polos, tanpa export/quote/CRLF/#;
# duplikat) supaya tafsir installer = systemd EnvironmentFile = Docker
# env_file = compose. Kunci di luar allowlist DIBUANG (nama dilaporkan,
# nilai tidak). Mode adopsi: bind/host-bind/trust-proxy/data/lock/
# instance dari folder lain TIDAK ikut.
CFG_PASSWORD=""; CFG_PORT="18082"; CFG_BIND="127.0.0.1"; CFG_HOST_BIND=""
CFG_TRUST_PROXY="0"; CFG_COOKIE_SECURE=""; CFG_DATA_DIR=""; CFG_LOCK_DIR=""
CFG_INSTANCE_ID=""; CFG_STAGGER=""; ENV_SUMBER=""; ENV_PASSWORD_PLACEHOLDER=0
parse_env() { # file mode(existing|adopsi)
  local file="$1" mode="$2" line key val seen=" " dropped=""
  CFG_PASSWORD=""; CFG_PORT="18082"; CFG_BIND="127.0.0.1"; CFG_HOST_BIND=""
  CFG_TRUST_PROXY="0"; CFG_COOKIE_SECURE=""; CFG_DATA_DIR=""; CFG_LOCK_DIR=""
  CFG_INSTANCE_ID=""; CFG_STAGGER=""; ENV_PASSWORD_PLACEHOLDER=0
  [ -f "$file" ] && [ ! -L "$file" ] || die ".env bukan file biasa: $file"
  local owner modef
  owner="$(stat -c %u "$file")"; modef="$(stat -c %a "$file")"
  owner_boleh "$owner" || die ".env $file milik uid $owner, bukan panel/root; tidak diadopsi."
  if [ $((8#$modef & 8#077)) -ne 0 ]; then
    warn ".env $file mode $modef terlalu terbuka; akan ditulis ulang 600."
  fi
  while IFS= read -r line || [ -n "$line" ]; do
    case "$line" in ''|'#'*) continue;; esac
    case "$line" in *$'\r'*) die ".env $file mengandung CRLF; ubah ke LF dulu.";; esac
    if ! printf '%s' "$line" | grep -Eq '^[A-Z][A-Z0-9_]*=[^#]*$'; then
      die ".env $file baris tidak valid (wajib KEY=VALUE polos tanpa quote/export/#): ${line%%=*}"
    fi
    key="${line%%=*}"; val="${line#*=}"
    case "$seen" in *" $key "*) die ".env $file kunci duplikat $key; parser berbeda bisa beda tafsir, perbaiki manual.";; esac
    seen="$seen$key "
    case "$key" in
      DASHBOARD_PASSWORD)
        if [ "$val" = "ISI_PASSWORD" ] || printf '%s' "$val" | grep -q '^<<<'; then
          ENV_PASSWORD_PLACEHOLDER=1
        elif printf '%s' "$val" | grep -Eq '^[A-Za-z0-9._-]{12,128}$'; then
          CFG_PASSWORD="$val"
        else
          die "DASHBOARD_PASSWORD di $file tidak memenuhi syarat installer (12-128, huruf/angka/-_.) ; reset lewat RESET_PASSWORD=1 sesudah memperbaiki/menghapus baris itu."
        fi;;
      DASHBOARD_PORT)
        valid_port "$val" || die "DASHBOARD_PORT di $file harus 1-65535 tanpa nol di depan: $val"
        CFG_PORT="$val";;
      DASHBOARD_BIND)
        if [ "$mode" = "adopsi" ]; then
          [ "$val" = "127.0.0.1" ] || warn "adopsi .env: DASHBOARD_BIND=$val TIDAK ikut, dipaksa 127.0.0.1."
          CFG_BIND="127.0.0.1"
        else
          valid_bind "$val" || die "DASHBOARD_BIND di $file harus localhost/IP literal: $val"
          CFG_BIND="$val"
        fi;;
      PANEL_HOST_BIND)
        if [ "$mode" = "adopsi" ]; then
          warn "adopsi .env: PANEL_HOST_BIND TIDAK ikut (publish host default 127.0.0.1)."
        else
          val="${val#[}"; val="${val%]}"
          valid_bind "$val" || die "PANEL_HOST_BIND di $file harus localhost/IP literal: $val"
          CFG_HOST_BIND="$val"
        fi;;
      DASHBOARD_TRUST_PROXY)
        case "$val" in 0|1) ;; *) die "DASHBOARD_TRUST_PROXY di $file harus 0 atau 1.";; esac
        if [ "$mode" = "adopsi" ] && [ "$val" = "1" ]; then
          warn "adopsi .env: DASHBOARD_TRUST_PROXY=1 TIDAK ikut."
          CFG_TRUST_PROXY="0"
        else CFG_TRUST_PROXY="$val"; fi;;
      DASHBOARD_COOKIE_SECURE)
        case "$val" in 0|1) CFG_COOKIE_SECURE="$val";; *) die "DASHBOARD_COOKIE_SECURE di $file harus 0 atau 1.";; esac;;
      PANEL_DATA_DIR|PANEL_LOCK_DIR)
        if [ "$mode" = "adopsi" ]; then
          warn "adopsi .env: $key TIDAK ikut (data/lock adopsi sembarang ditolak; set eksplisit ke installer bila memang itu folder panel ini)."
        elif [ "$key" = "PANEL_DATA_DIR" ]; then CFG_DATA_DIR="$val"
        else CFG_LOCK_DIR="$val"; fi;;
      PANEL_INSTANCE_ID)
        if [ "$mode" = "adopsi" ]; then
          warn "adopsi .env: PANEL_INSTANCE_ID lama TIDAK ikut, dibuat baru (hindari dua instance seidentitas)."
        elif printf '%s' "$val" | grep -Eq '^[A-Za-z0-9_-]{16,64}$'; then
          CFG_INSTANCE_ID="$val"
        else
          warn "PANEL_INSTANCE_ID di $file tidak valid; dibuat baru."
        fi;;
      PANEL_STAGGER_DETIK)
        printf '%s' "$val" | grep -Eq '^[0-9]+$' && [ "$val" -ge 20 ] && [ "$val" -le 300 ] \
          || die "PANEL_STAGGER_DETIK di $file harus 20-300."
        CFG_STAGGER="$val";;
      *) dropped="$dropped $key";;
    esac
  done < "$file"
  [ -z "$dropped" ] || warn ".env $file kunci di luar allowlist dibuang:$dropped"
  ENV_SUMBER="$file ($mode)"
}

# --- Validasi data/lock -----------------------------------------------------
state_json_valid() { # file
  [ -f "$1" ] && [ ! -L "$1" ] || return 1
  python3 -c 'import json,sys; d=json.load(open(sys.argv[1],encoding="utf-8")); assert isinstance(d,dict) and isinstance(d.get("accounts"),list) and isinstance(d.get("settings",{}),dict)' "$1" 2>/dev/null
}
validasi_data_dir() { # label path wajib_state(0/1)
  local label="$1" p="$2" wajib="$3"
  cek_dir_existing_dasar "$label" "$p" || return 1
  if [ ! -d "$p" ]; then [ "$wajib" = "0" ] && return 0; echo "ERROR: $label tidak ada: $p" >&2; return 1; fi
  python3 - "$p" "$wajib" <<'PY' || { echo "ERROR: $label $p bukan data panel terverifikasi (symlink/file khusus/mount lain/isi asing/state tidak valid); tidak di-chown rekursif." >&2; return 1; }
import os, sys
root, wajib = sys.argv[1], sys.argv[2] == "1"
dev = os.stat(root).st_dev
known = ("state.json", "state.lock", "stagger.lock", "wd.lock", "attempt.lock")
has_state = os.path.isfile(os.path.join(root, "state.json"))
if wajib and not has_state:
    raise SystemExit(1)
for base, dirs, files in os.walk(root):
    for name in dirs + files:
        path = os.path.join(base, name)
        st = os.lstat(path)
        if os.path.islink(path) or not (os.path.isdir(path) or os.path.isfile(path)):
            raise SystemExit(1)
        if st.st_dev != dev:
            raise SystemExit(1)
    if not has_state and base == root:
        for name in dirs:
            if name not in ("account-locks", "steel_slots"):
                raise SystemExit(1)
        for name in files:
            if name not in known and not name.startswith(("state.json.bak", "state.json.pre-install-")):
                raise SystemExit(1)
PY
  if [ -f "$p/state.json" ]; then
    state_json_valid "$p/state.json" \
      || { echo "ERROR: $label state.json bukan JSON panel valid: $p/state.json" >&2; return 1; }
    local owner modef
    owner="$(stat -c %u "$p/state.json")"; modef="$(stat -c %a "$p/state.json")"
    owner_boleh "$owner" || { echo "ERROR: $label state.json milik uid $owner, bukan panel/root/10001." >&2; return 1; }
    [ $((8#$modef & 8#022)) -eq 0 ] || { echo "ERROR: $label state.json group/other-writable (mode $modef)." >&2; return 1; }
  fi
}
validasi_lock_dir() { # label path
  local label="$1" p="$2"
  cek_dir_existing_dasar "$label" "$p" || return 1
  [ -d "$p" ] || return 0
  python3 - "$p" <<'PY' || { echo "ERROR: $label $p bukan folder lock terverifikasi (hanya file *.lock biasa, tanpa symlink/subfolder); tidak di-chown rekursif." >&2; return 1; }
import os, sys
root = sys.argv[1]
for name in os.listdir(root):
    path = os.path.join(root, name)
    if os.path.islink(path) or not os.path.isfile(path) or not name.endswith(".lock"):
        raise SystemExit(1)
PY
}
guard_data_lock() { # kind(data|lock) path -> stdout kanonik
  local kind="$1" p="$2" label="PANEL_DATA_DIR"
  [ "$kind" = "lock" ] && label="PANEL_LOCK_DIR"
  p="$(kanonikkan_path "$label" "$p")"
  path_sistem_terlarang "$p" && die "$label terlarang (/, sistem, home bersama/root bersama): $p"
  [ "$p" != "$PANEL_HOME" ] && [ "$p" != "$TARGET" ] \
    || die "$label tidak boleh home/target itu sendiri: $p"
  if [ "$kind" = "data" ]; then
    case "$p" in /tmp/*|/var/tmp/*) die "PANEL_DATA_DIR di /tmp ditolak (state rahasia, tmp dibersihkan/terisolasi): $p";; esac
    root_terizinkan "$p" || di_bawah "$p" "$TARGET" \
      || die "PANEL_DATA_DIR di luar lokasi terverifikasi (target, $PANEL_HOME, /var/lib/panel-steel, /srv/panel-steel, /opt/panel-steel): $p"
  else
    root_terizinkan "$p" || di_bawah "$p" "$TARGET" || di_bawah "$p" /tmp \
      || die "PANEL_LOCK_DIR di luar lokasi terverifikasi (target, $PANEL_HOME, root panel, /tmp/<folder-khusus>): $p"
  fi
  cek_komponen_path "$label" "$p"
  printf '%s' "$p"
}

# --- Staging / keadaan transaksi -------------------------------------------
STAGE_SRC="$(mktemp -d)"; chmod 700 "$STAGE_SRC"
PREFLIGHT_DIR="$(mktemp -d)"; chmod 700 "$PREFLIGHT_DIR"
BACKUP_DIR=""; BACKUP_RETAIN=0; TRANSACTION_STARTED=0; TARGET_CREATED=0
SOURCE_KIND=""; GIT_TARGET=0; GIT_OLD_HEAD=""; GIT_NEW_HEAD=""
MODE=""; BASE_IMAGE=""; DOCKER_TAG=""; DOCKER_IMAGE_ID=""
UNIT_EXISTS=0; UNIT_ACTIVE=0; UNIT_ENABLED=0; CONTAINER_EXISTS=0
CONTAINER_RUNNING=0; CONTAINER_ID=""; CONTAINER_IMAGE_ID=""; OLD_CONTAINER_RENAMED=""
MANUAL_PIDS=""; DATA_ADOPTED=0; DATA_DIR_EXISTED=0; LOCK_DIR_EXISTED=0
VENV_OLD_MOVED=0; UNIT_WRITTEN=0; PROGRAM_SWAPPED=0; ENV_WRITTEN=0
OLD_INSTANCE_HASH=""; OLD_PORT=""; OLD_BIND_EFEKTIF=""

cleanup_preflight() {
  rm -rf "$STAGE_SRC" "$PREFLIGHT_DIR"
  if [ -n "$BACKUP_DIR" ] && [ "$BACKUP_RETAIN" != "1" ] && [ "$TRANSACTION_STARTED" != "1" ]; then
    rm -rf "$BACKUP_DIR"
  fi
  if [ "$TARGET_CREATED" = "1" ] && [ "$TRANSACTION_STARTED" != "1" ]; then
    rmdir "$TARGET" 2>/dev/null || true
  fi
}
trap cleanup_preflight EXIT

salin_ke_staging() { # src
  local src="$1" f
  is_panel_dir "$src" || die "sumber program tidak lengkap di $src"
  for f in $PROGRAM_FILES; do
    if [ -e "$src/$f" ]; then
      [ -f "$src/$f" ] && [ ! -L "$src/$f" ] \
        || die "file sumber $src/$f bukan file biasa (symlink/direktori), ditolak."
      cp "$src/$f" "$STAGE_SRC/$f" || die "salin $f ke staging gagal."
      chmod 644 "$STAGE_SRC/$f"
    fi
  done
  for f in $REQUIRED_FILES; do
    [ -f "$STAGE_SRC/$f" ] || die "staging kekurangan file wajib $f dari $src"
  done
  chmod 755 "$STAGE_SRC/install.sh"
}
validasi_staging() {
  local f
  for f in $PROGRAM_FILES; do
    if [ -e "$STAGE_SRC/$f" ] && { [ ! -f "$STAGE_SRC/$f" ] || [ -L "$STAGE_SRC/$f" ]; }; then
      die "file staging $f bukan file biasa (symlink/direktori), ditolak."
    fi
  done
  for f in dashboard.py engine.py steel_browser.py; do
    python3 -c 'import sys; compile(open(sys.argv[1],encoding="utf-8").read(), sys.argv[1], "exec")' "$STAGE_SRC/$f" \
      || die "$f staging gagal compile, update dibatalkan sebelum proses lama distop."
  done
  bash -n "$STAGE_SRC/install.sh" || die "install.sh staging gagal bash -n."
  # requirements.txt: hanya pin langsung name==version, tanpa URL/option.
  python3 - "$STAGE_SRC/requirements.txt" "$STAGE_SRC/requirements.lock" <<'PY' \
    || die "requirements.txt/requirements.lock format tidak aman (wajib pin ==; lock wajib --hash=sha256:... tiap paket)."
import os, re, sys
req_path, lock_path = sys.argv[1], sys.argv[2]
def logical(path):
    out, buf = [], ""
    for raw in open(path, encoding="utf-8"):
        line = raw.strip()
        if not buf and (not line or line.startswith("#")):
            continue
        buf = (buf + " " + line).strip()
        if buf.endswith("\\"):
            buf = buf[:-1].strip(); continue
        out.append(buf); buf = ""
    if buf: out.append(buf)
    return out
direct = {}
for line in logical(req_path):
    m = re.fullmatch(r"([A-Za-z0-9_.-]+)==([A-Za-z0-9_.!+-]+)", line)
    if not m: raise SystemExit(1)
    direct[m.group(1).lower()] = m.group(2)
if not direct: raise SystemExit(1)
if os.path.exists(lock_path):
    locked = {}
    for line in logical(lock_path):
        parts = line.split()
        m = re.fullmatch(r"([A-Za-z0-9_.-]+)==([A-Za-z0-9_.!+-]+)", parts[0]) if parts else None
        if not m: raise SystemExit(1)
        hashes = [p for p in parts[1:] if re.fullmatch(r"--hash=sha256:[0-9a-f]{64}", p)]
        if not hashes or len(hashes) != len(parts) - 1: raise SystemExit(1)
        locked[m.group(1).lower()] = m.group(2)
    if not locked: raise SystemExit(1)
    for name, ver in direct.items():
        if locked.get(name) != ver: raise SystemExit(1)
PY
}
cek_git_source() { # dir
  local dir="$1" head dirty
  command -v git >/dev/null || die "folder sumber git tapi git tidak ada; pin/dirty tidak bisa diverifikasi."
  head="$(git -C "$dir" rev-parse HEAD 2>/dev/null || true)"
  printf '%s' "$head" | grep -Eq '^[0-9a-f]{40}$' || die "HEAD git sumber tidak valid di $dir"
  if [ -n "$COMMIT" ] && [ "$head" != "$COMMIT" ]; then
    die "HEAD folder sumber $head tidak sama PANEL_STEEL_COMMIT terpin $COMMIT. Checkout commit itu dulu."
  fi
  dirty="$(git -C "$dir" status --porcelain --untracked-files=all -- $PROGRAM_FILES 2>/dev/null || echo GAGAL)"
  [ "$dirty" != "GAGAL" ] || die "git status sumber gagal di $dir"
  if [ -n "$dirty" ]; then
    if [ "$ALLOW_DIRTY" = "1" ]; then
      warn "sumber git dirty (PANEL_STEEL_ALLOW_DIRTY=1); yang dipasang isi working tree, bukan HEAD murni:"
      printf '%s\n' "$dirty" >&2
    else
      echo "ERROR: sumber git dirty, update dibatalkan (commit/stash dulu, atau eksplisit PANEL_STEEL_ALLOW_DIRTY=1):" >&2
      printf '%s\n' "$dirty" >&2; exit 1
    fi
  fi
}

# --- Tentukan & ambil sumber (belum menyentuh target/proses lama) ----------
if [ -n "$SCRIPT_DIR" ] && is_panel_dir "$SCRIPT_DIR"; then
  if [ "$SCRIPT_DIR" = "$TARGET" ]; then SOURCE_KIND="inplace"; else SOURCE_KIND="local"; fi
  if [ -e "$SCRIPT_DIR/.git" ]; then cek_git_source "$SCRIPT_DIR"; fi
  if [ -z "$COMMIT" ] && [ ! -e "$SCRIPT_DIR/.git" ]; then
    info "Install dari folder lokal $SCRIPT_DIR (tidak download, pin tidak berlaku)."
  fi
  salin_ke_staging "$SCRIPT_DIR"
elif [ -e "$TARGET/.git" ]; then
  # Update git target: fetch + archive ke staging untuk validasi/build;
  # checkout baru hanya di fase transaksi sesudah backup+stop terverifikasi.
  wajib_pin_download
  command -v git >/dev/null || die "target git tapi git tidak ada."
  SOURCE_KIND="git-target"; GIT_TARGET=1
  GIT_OLD_HEAD="$(git -C "$TARGET" rev-parse HEAD 2>/dev/null || true)"
  printf '%s' "$GIT_OLD_HEAD" | grep -Eq '^[0-9a-f]{40}$' || die "HEAD git target tidak valid."
  dirty_target="$(git -C "$TARGET" status --porcelain --untracked-files=all -- $PROGRAM_FILES 2>/dev/null || echo GAGAL)"
  [ "$dirty_target" != "GAGAL" ] || die "git status target gagal."
  if [ -n "$dirty_target" ] && [ "$ALLOW_DIRTY" != "1" ]; then
    echo "ERROR: target git dirty, checkout update bisa menimpa perubahan lokal. Commit/stash dulu atau PANEL_STEEL_ALLOW_DIRTY=1 (backup tetap wajib):" >&2
    printf '%s\n' "$dirty_target" >&2; exit 1
  fi
  [ -z "$dirty_target" ] || warn "target git dirty diizinkan eksplisit; backup program wajib sebelum checkout."
  info "Fetch Panel Steel ke staging (target belum diubah)"
  if [ -n "$COMMIT" ]; then
    git -C "$TARGET" fetch --depth 1 origin "$COMMIT" \
      || die "fetch commit terpin gagal; target/proses lama tidak diubah."
  else
    git -C "$TARGET" fetch --depth 1 origin main \
      || die "fetch main gagal; target/proses lama tidak diubah."
  fi
  GIT_NEW_HEAD="$(git -C "$TARGET" rev-parse FETCH_HEAD)"
  if [ -n "$COMMIT" ] && [ "$GIT_NEW_HEAD" != "$COMMIT" ]; then
    die "FETCH_HEAD $GIT_NEW_HEAD tidak sama commit terpin $COMMIT."
  fi
  git -C "$TARGET" archive "$GIT_NEW_HEAD" | tar -x -C "$STAGE_SRC" \
    || die "archive commit baru ke staging gagal."
  for f in $REQUIRED_FILES; do [ -f "$STAGE_SRC/$f" ] || die "staging git kekurangan $f"; done
  chmod 755 "$STAGE_SRC/install.sh"
else
  wajib_pin_download
  SOURCE_KIND="download"
  command -v git >/dev/null \
    || die "download wajib git untuk verifikasi HEAD commit (tarball tidak bisa membuktikan commit). Install git atau pakai zip."
  info "Download Panel Steel ke staging (target belum diubah)"
  git clone -q "https://github.com/$REPO.git" "$PREFLIGHT_DIR/repo" \
    || die "git clone gagal; target/proses lama tidak diubah."
  if [ -n "$COMMIT" ]; then
    git -C "$PREFLIGHT_DIR/repo" checkout -q "$COMMIT" || die "checkout commit terpin gagal."
  fi
  head_clone="$(git -C "$PREFLIGHT_DIR/repo" rev-parse HEAD)"
  if [ -n "$COMMIT" ] && [ "$head_clone" != "$COMMIT" ]; then
    die "HEAD clone $head_clone tidak sama commit terpin $COMMIT."
  fi
  salin_ke_staging "$PREFLIGHT_DIR/repo"
fi
validasi_staging

# --- Mode + policy dependency/base ------------------------------------------
docker_siap() {
  command -v docker >/dev/null && docker compose version >/dev/null 2>&1 \
    && docker info >/dev/null 2>&1
}
if [ "$MODE_REQ" = "docker" ]; then
  docker_siap || die "PANEL_STEEL_MODE=docker tapi docker/compose/daemon tidak siap."
  MODE="docker"
elif [ "$MODE_REQ" = "systemd" ]; then
  MODE="systemd"
elif docker_siap; then
  MODE="docker"
elif command -v docker >/dev/null; then
  die "docker ada tapi compose/daemon tidak siap; perbaiki docker atau eksplisit PANEL_STEEL_MODE=systemd bila yakin tidak ada container panel-steel."
else
  MODE="systemd"
fi
if [ "$MODE" = "systemd" ]; then
  command -v systemctl >/dev/null || die "mode systemd tapi systemctl tidak ada."
fi
info "Mode: $MODE (sumber: $SOURCE_KIND, target: $TARGET)"
if [ "$MODE" = "docker" ]; then SVC_UID=10001; SVC_GID=10001; else SVC_UID="$PANEL_UID"; SVC_GID="$PANEL_GID"; fi

if [ ! -f "$STAGE_SRC/requirements.lock" ] && [ "$ALLOW_UNHASHED" != "1" ]; then
  echo "ERROR: requirements.lock (hash) belum ada; installer fail-closed." >&2
  echo "Sediakan requirements.lock terverifikasi, atau sadar risiko dependency transitif belum ter-hash:" >&2
  echo "  PANEL_STEEL_ALLOW_UNHASHED_DEPS=1 bash install.sh" >&2
  exit 1
fi
[ -f "$STAGE_SRC/requirements.lock" ] \
  || warn "requirements.lock belum ada; jalan hanya karena PANEL_STEEL_ALLOW_UNHASHED_DEPS=1 (transitif belum ter-hash)."
if [ "$MODE" = "docker" ]; then
  BASE_IMAGE="${PANEL_STEEL_BASE_IMAGE:-}"
  if [ -n "$BASE_IMAGE" ] && printf '%s' "$BASE_IMAGE" \
       | grep -Eq '^[A-Za-z0-9._/-]+(:[A-Za-z0-9._-]+)?@sha256:[0-9a-f]{64}$'; then
    :
  elif [ "$ALLOW_UNDIGESTED" = "1" ]; then
    BASE_IMAGE="${BASE_IMAGE:-python:3.12.7-slim-bookworm}"
    printf '%s' "$BASE_IMAGE" | grep -Eq '^[A-Za-z0-9._/-]+(:[A-Za-z0-9._-]+)?$' \
      || die "PANEL_STEEL_BASE_IMAGE tidak valid: $BASE_IMAGE"
    warn "base image tanpa digest dipakai hanya karena PANEL_STEEL_ALLOW_UNDIGESTED_BASE=1: $BASE_IMAGE"
  else
    echo "ERROR: base image Docker wajib digest terverifikasi; installer fail-closed." >&2
    echo "  PANEL_STEEL_BASE_IMAGE=python:3.12.7-slim-bookworm@sha256:<digest-terverifikasi> bash install.sh" >&2
    echo "Atau sadar risiko tag bisa berubah: PANEL_STEEL_ALLOW_UNDIGESTED_BASE=1" >&2
    exit 1
  fi
fi

# --- Kandidat .env (divalidasi sebelum stop/migrasi) ------------------------
prompt_password() {
  local pw1 pw2
  [ -r /dev/tty ] || die "password dashboard wajib dibuat interaktif; jalankan di terminal (bukan pipe tanpa tty)."
  echo "=================================================="
  echo " Buat password dashboard (minimal 12 karakter)."
  echo " Huruf, angka, dan - _ . saja (tanpa spasi/#/\$/kutip)."
  echo " Ketik lalu Enter. Hurufnya tidak kelihatan, itu normal."
  echo "=================================================="
  while true; do
    printf "Password dashboard: "; read -rs pw1 < /dev/tty; echo
    printf "Ulangi password:    "; read -rs pw2 < /dev/tty; echo
    if [ "${#pw1}" -lt 12 ] || [ "${#pw1}" -gt 128 ]; then echo "Panjang harus 12-128, ulangi."
    elif ! printf '%s' "$pw1" | grep -Eq '^[A-Za-z0-9._-]+$'; then echo "Ada karakter tidak aman buat .env, ulangi."
    elif [ "$pw1" != "$pw2" ]; then echo "Tidak sama, ulangi."
    else CFG_PASSWORD="$pw1"; break; fi
  done
}
ENV_ADOPSI=0
if [ -e "$TARGET/.env" ]; then
  parse_env "$TARGET/.env" existing
elif [ "$SOURCE_KIND" = "local" ] && [ -e "$SCRIPT_DIR/.env" ]; then
  parse_env "$SCRIPT_DIR/.env" adopsi; ENV_ADOPSI=1
elif [ "$TARGET" != "$PANEL_HOME" ] && [ -f "$PANEL_HOME/.env" ] \
     && grep -q '^DASHBOARD_PASSWORD=' "$PANEL_HOME/.env" \
     && grep -q '^DASHBOARD_PORT=' "$PANEL_HOME/.env"; then
  parse_env "$PANEL_HOME/.env" adopsi; ENV_ADOPSI=1
else
  ENV_SUMBER="baru"
fi
if [ "$ENV_PASSWORD_PLACEHOLDER" = "1" ] && [ "$ENV_ADOPSI" = "1" ]; then
  die ".env adopsi masih placeholder password; tidak diadopsi. Isi password asli atau hapus .env sumber."
fi
if [ "$RESET_PASSWORD_FLAG" = "1" ] || [ -z "$CFG_PASSWORD" ]; then
  prompt_password
fi
info ".env kandidat: $ENV_SUMBER (allowlist, port $CFG_PORT)"

# Override eksplisit operator ke installer menang atas .env existing,
# tapi tetap divalidasi penuh di bawah.
DATA_DIR_RAW="${PANEL_DATA_DIR:-$CFG_DATA_DIR}"
LOCK_DIR_RAW="${PANEL_LOCK_DIR:-$CFG_LOCK_DIR}"
if [ -n "${PANEL_HOST_BIND:-}" ]; then
  hb="${PANEL_HOST_BIND#[}"; hb="${hb%]}"
  valid_bind "$hb" || die "PANEL_HOST_BIND installer harus localhost/IP literal: $PANEL_HOST_BIND"
  CFG_HOST_BIND="$hb"
fi
CFG_HOST_BIND="${CFG_HOST_BIND:-127.0.0.1}"
case "$DATA_DIR_RAW" in '' ) DATA_DIR_RAW="$TARGET/data";; /*) ;; *) DATA_DIR_RAW="$TARGET/$DATA_DIR_RAW";; esac
case "$LOCK_DIR_RAW" in '' ) LOCK_DIR_RAW="";; /*) ;; *) LOCK_DIR_RAW="$TARGET/$LOCK_DIR_RAW";; esac
DATA_DIR="$(guard_data_lock data "$DATA_DIR_RAW")"
[ -n "$LOCK_DIR_RAW" ] || LOCK_DIR_RAW="$DATA_DIR/account-locks"
LOCK_DIR="$(guard_data_lock lock "$LOCK_DIR_RAW")"
[ "$DATA_DIR" != "$LOCK_DIR" ] || die "PANEL_DATA_DIR dan PANEL_LOCK_DIR tidak boleh sama."
if di_bawah "$DATA_DIR" "$LOCK_DIR"; then die "PANEL_DATA_DIR tidak boleh di dalam PANEL_LOCK_DIR."; fi
# Ganti pointer data yang sudah berisi state = risiko panel kosong diam-diam.
if [ -n "${PANEL_DATA_DIR:-}" ] && [ -n "$CFG_DATA_DIR" ]; then
  old_data_raw="$CFG_DATA_DIR"
  case "$old_data_raw" in /*) ;; *) old_data_raw="$TARGET/$old_data_raw";; esac
  old_data="$(kanonikkan_path "PANEL_DATA_DIR lama" "$old_data_raw")"
  if [ "$old_data" != "$DATA_DIR" ] && [ -f "$old_data/state.json" ] \
     && [ ! -f "$DATA_DIR/state.json" ] && [ "$ALLOW_DATA_SWITCH" != "1" ]; then
    die "PANEL_DATA_DIR eksplisit pindah dari $old_data (ada state) ke $DATA_DIR (kosong). Installer tidak memindah/mengosongkan diam-diam; migrasi manual atau PANEL_STEEL_ALLOW_DATA_SWITCH=1."
  fi
fi
if [ -z "$CFG_INSTANCE_ID" ]; then
  CFG_INSTANCE_ID="$(python3 -c 'import secrets; print(secrets.token_urlsafe(24))')"
  info "PANEL_INSTANCE_ID dibuat baru (identitas healthcheck wajib instance ini)."
fi
INSTANCE_HASH="$(instance_hash "$CFG_INSTANCE_ID")"
if [ "$MODE" = "docker" ]; then BIND_EFEKTIF="$CFG_HOST_BIND"; else BIND_EFEKTIF="$CFG_BIND"; fi
if [ "$CFG_TRUST_PROXY" = "1" ] && ! bind_loopback "$BIND_EFEKTIF" \
   && [ "$ALLOW_TRUST_PUBLIC" != "1" ]; then
  die "DASHBOARD_TRUST_PROXY=1 dengan bind efektif publik $BIND_EFEKTIF ditolak: header proxy bisa dipalsukan klien langsung. Bind loopback di belakang proxy, atau buktikan firewall menutup akses langsung lalu PANEL_STEEL_ALLOW_TRUST_PROXY_PUBLIC=1."
fi
bind_loopback "$BIND_EFEKTIF" \
  || warn "bind efektif $BIND_EFEKTIF membuka dashboard HTTP ke jaringan (tidak terenkripsi)."
if [ "$MODE" = "docker" ] && [ "$CFG_BIND" != "127.0.0.1" ]; then
  warn "mode Docker: DASHBOARD_BIND=$CFG_BIND di .env tidak membuka host; publish host ditentukan PANEL_HOST_BIND=$CFG_HOST_BIND."
fi

# Data/lock existing + rencana adopsi data, semua sebelum stop/migrasi.
[ -d "$DATA_DIR" ] && DATA_DIR_EXISTED=1
[ -d "$LOCK_DIR" ] && LOCK_DIR_EXISTED=1
validasi_data_dir "PANEL_DATA_DIR" "$DATA_DIR" 0 || die "data existing tidak terverifikasi; proses lama tidak diubah."
validasi_lock_dir "PANEL_LOCK_DIR" "$LOCK_DIR" || die "lock existing tidak terverifikasi; proses lama tidak diubah."
SOURCE_DATA=""
if [ "$SOURCE_KIND" = "local" ] && [ -f "$SCRIPT_DIR/data/state.json" ] \
   && [ ! -f "$DATA_DIR/state.json" ]; then
  SOURCE_DATA="$SCRIPT_DIR/data"
  validasi_data_dir "data sumber" "$SOURCE_DATA" 1 || die "data sumber tidak terverifikasi; tidak diadopsi."
  if [ -d "$DATA_DIR" ] && [ -n "$(find "$DATA_DIR" -mindepth 1 -print -quit)" ]; then
    die "data target $DATA_DIR tidak kosong tapi tanpa state.json; adopsi data sumber tidak di-merge diam-diam. Kosongkan/pindah manual dulu."
  fi
  DATA_ADOPTED=1
  info "Data lama $SOURCE_DATA akan dimigrasi (copy terverifikasi, sumber tidak dihapus)."
elif [ "$SOURCE_KIND" = "local" ] && [ -f "$SCRIPT_DIR/data/state.json" ]; then
  warn "data sumber dan data target sama-sama ada state; data target dipertahankan, sumber tidak ditimpa."
fi
if [ "$MODE" = "docker" ] && [ -d "$LOCK_DIR" ] \
   && [ "$(stat -c %u "$LOCK_DIR")" = "$PANEL_UID" ] \
   && [ -n "$(find "$LOCK_DIR" -maxdepth 1 -name '*.lock' -print -quit)" ] \
   && ! di_bawah "$LOCK_DIR" "$DATA_DIR" && ! di_bawah "$LOCK_DIR" "$TARGET"; then
  die "PANEL_LOCK_DIR $LOCK_DIR tampak lock bersama milik user panel; chown ke uid container 10001 akan memutus panel lama. Pakai lock khusus Docker, mode systemd, atau atur ACL manual lalu verifikasi kedua uid bisa menulis."
fi

# Identitas instance lama untuk healthcheck rollback.
OLD_ENV_FILE=""
if [ -f "$TARGET/.env" ]; then OLD_ENV_FILE="$TARGET/.env"
elif [ "$SOURCE_KIND" = "local" ] && [ -f "$SCRIPT_DIR/.env" ]; then OLD_ENV_FILE="$SCRIPT_DIR/.env"; fi
OLD_PORT="$CFG_PORT"; OLD_BIND_EFEKTIF="$BIND_EFEKTIF"; OLD_INSTANCE_HASH="$INSTANCE_HASH"
if [ -n "$OLD_ENV_FILE" ]; then
  old_id="$(grep -E '^PANEL_INSTANCE_ID=' "$OLD_ENV_FILE" | tail -1 | cut -d= -f2- || true)"
  if printf '%s' "$old_id" | grep -Eq '^[A-Za-z0-9_-]{16,64}$'; then
    OLD_INSTANCE_HASH="$(instance_hash "$old_id")"
  fi
  old_port="$(grep -E '^DASHBOARD_PORT=' "$OLD_ENV_FILE" | tail -1 | cut -d= -f2- || true)"
  if valid_port "$old_port"; then OLD_PORT="$old_port"; fi
  if [ "$MODE" = "docker" ]; then
    old_bind="$(grep -E '^PANEL_HOST_BIND=' "$OLD_ENV_FILE" | tail -1 | cut -d= -f2- || true)"
  else
    old_bind="$(grep -E '^DASHBOARD_BIND=' "$OLD_ENV_FILE" | tail -1 | cut -d= -f2- || true)"
  fi
  old_bind="${old_bind#[}"; old_bind="${old_bind%]}"
  if valid_bind "$old_bind"; then OLD_BIND_EFEKTIF="$old_bind"; fi
fi

# --- Instance lama: cwd/label kosong = fail-closed ---------------------------
cek_instance_lama() {
  if command -v systemctl >/dev/null && systemctl cat panel-steel >/dev/null 2>&1; then
    UNIT_EXISTS=1
    local wd wd_kanonik
    wd="$(systemctl show panel-steel -p WorkingDirectory --value 2>/dev/null || true)"
    [ -n "$wd" ] || die "unit panel-steel ada tapi WorkingDirectory kosong/tidak terbaca; fail-closed, tidak distop/ditimpa."
    wd_kanonik="$(python3 -c 'import os,sys; print(os.path.realpath(sys.argv[1]))' "$wd")"
    if [ "$wd_kanonik" != "$TARGET" ] && [ "$wd_kanonik" != "${SCRIPT_DIR:-}" ]; then
      die "service panel-steel yang ada menunjuk $wd, bukan $TARGET. Itu instance lain; installer tidak menstop/menimpa-nya."
    fi
    systemctl is-active --quiet panel-steel 2>/dev/null && UNIT_ACTIVE=1 || UNIT_ACTIVE=0
    systemctl is-enabled --quiet panel-steel 2>/dev/null && UNIT_ENABLED=1 || UNIT_ENABLED=0
  fi
  if command -v docker >/dev/null && docker info >/dev/null 2>&1; then
    if docker inspect panel-steel >/dev/null 2>&1; then
      CONTAINER_EXISTS=1
      local proj proj_kanonik
      proj="$(docker inspect -f '{{index .Config.Labels "com.docker.compose.project.working_dir"}}' panel-steel 2>/dev/null || true)"
      [ -n "$proj" ] && [ "$proj" != "<no value>" ] \
        || die "container panel-steel ada tapi label compose working_dir kosong; fail-closed, tidak distop/ditimpa."
      proj_kanonik="$(python3 -c 'import os,sys; print(os.path.realpath(sys.argv[1]))' "$proj")"
      if [ "$proj_kanonik" != "$TARGET" ] && [ "$proj_kanonik" != "${SCRIPT_DIR:-}" ]; then
        die "container panel-steel yang ada dari project $proj, bukan $TARGET. Itu instance lain; installer tidak menstop/menimpa-nya."
      fi
      CONTAINER_ID="$(docker inspect -f '{{.Id}}' panel-steel)"
      CONTAINER_IMAGE_ID="$(docker inspect -f '{{.Image}}' panel-steel)"
      [ "$(docker inspect -f '{{.State.Running}}' panel-steel)" = "true" ] \
        && CONTAINER_RUNNING=1 || CONTAINER_RUNNING=0
    fi
  elif command -v docker >/dev/null; then
    warn "docker daemon tidak terbaca; keberadaan container panel-steel tidak bisa diverifikasi (mode $MODE)."
  fi
  local pid uid cwd
  MANUAL_PIDS=""
  for pid in $(pgrep -f 'dashboard\.py' 2>/dev/null || true); do
    [ "$pid" = "$$" ] && continue
    uid="$(stat -c %u "/proc/$pid" 2>/dev/null || true)"
    cwd="$(readlink "/proc/$pid/cwd" 2>/dev/null || true)"
    if [ "$cwd" = "$TARGET" ] || { [ -n "$SCRIPT_DIR" ] && [ "$cwd" = "$SCRIPT_DIR" ]; }; then
      MANUAL_PIDS="$MANUAL_PIDS $pid"
    elif [ -z "$cwd" ] && { [ "$uid" = "$PANEL_UID" ] || [ "$uid" = "0" ]; }; then
      die "proses dashboard.py pid $pid milik uid $uid tapi cwd tidak terbaca; fail-closed, tidak bisa membuktikan bukan instance ini."
    fi
  done
}
cek_instance_lama
info "Instance lama: unit=$UNIT_EXISTS(aktif=$UNIT_ACTIVE) container=$CONTAINER_EXISTS(jalan=$CONTAINER_RUNNING) manual:${MANUAL_PIDS:- tidak ada}"

# --- .env kanonik disiapkan di staging --------------------------------------
ENV_CANONICAL="$PREFLIGHT_DIR/env.canonical"
{
  printf 'DASHBOARD_PASSWORD=%s\n' "$CFG_PASSWORD"
  printf 'DASHBOARD_PORT=%s\n' "$CFG_PORT"
  printf 'DASHBOARD_BIND=%s\n' "$CFG_BIND"
  printf 'PANEL_HOST_BIND=%s\n' "$CFG_HOST_BIND"
  printf 'PANEL_DATA_DIR=%s\n' "$DATA_DIR"
  printf 'PANEL_LOCK_DIR=%s\n' "$LOCK_DIR"
  printf 'PANEL_INSTANCE_ID=%s\n' "$CFG_INSTANCE_ID"
  [ "$CFG_TRUST_PROXY" = "1" ] && printf 'DASHBOARD_TRUST_PROXY=1\n'
  [ -n "$CFG_COOKIE_SECURE" ] && printf 'DASHBOARD_COOKIE_SECURE=%s\n' "$CFG_COOKIE_SECURE"
  [ -n "$CFG_STAGGER" ] && printf 'PANEL_STAGGER_DETIK=%s\n' "$CFG_STAGGER"
  true
} > "$ENV_CANONICAL"
chmod 600 "$ENV_CANONICAL"

# --- Build / pip dibuktikan SEBELUM stop ------------------------------------
if [ "$MODE" = "docker" ]; then
  DOCKER_TAG="panel-steel:install-$(date +%Y%m%d%H%M%S)-$$"
  info "Build image baru $DOCKER_TAG (container lama masih jalan)"
  docker build --pull -t "$DOCKER_TAG" \
    --build-arg "BASE_IMAGE=$BASE_IMAGE" \
    --build-arg "ALLOW_UNHASHED_DEPS=$ALLOW_UNHASHED" \
    "$STAGE_SRC" \
    || die "docker build gagal; container/program lama tidak diubah."
  DOCKER_IMAGE_ID="$(docker image inspect -f '{{.Id}}' "$DOCKER_TAG")"
  [ -n "$DOCKER_IMAGE_ID" ] || die "image hasil build tidak terbaca."
else
  info "Download + uji dependency di venv staging (service lama masih jalan)"
  mkdir -p "$PREFLIGHT_DIR/wheels"
  if ! python3 -m venv "$PREFLIGHT_DIR/venv-test" 2>/dev/null; then
    warn "python3-venv belum ada; install via apt sebelum transaksi."
    sudo apt-get update -qq && sudo apt-get install -y -qq python3-venv \
      || die "install python3-venv gagal; service lama tidak diubah."
    rm -rf "$PREFLIGHT_DIR/venv-test"
    python3 -m venv "$PREFLIGHT_DIR/venv-test" \
      || die "buat venv staging gagal; service lama tidak diubah."
  fi
  export PIP_DISABLE_PIP_VERSION_CHECK=1
  if [ -f "$STAGE_SRC/requirements.lock" ]; then
    "$PREFLIGHT_DIR/venv-test/bin/pip" download -q --no-cache-dir \
      --only-binary=:all: --require-hashes -r "$STAGE_SRC/requirements.lock" \
      -d "$PREFLIGHT_DIR/wheels" \
      || die "pip download hash-lock gagal; service lama tidak diubah."
  else
    "$PREFLIGHT_DIR/venv-test/bin/pip" download -q --no-cache-dir \
      --only-binary=:all: -r "$STAGE_SRC/requirements.txt" \
      -d "$PREFLIGHT_DIR/wheels" \
      || die "pip download gagal; service lama tidak diubah."
  fi
  if [ -f "$STAGE_SRC/requirements.lock" ]; then
    "$PREFLIGHT_DIR/venv-test/bin/pip" install -q --no-cache-dir --no-index \
      --find-links "$PREFLIGHT_DIR/wheels" --only-binary=:all: \
      --require-hashes -r "$STAGE_SRC/requirements.lock" \
      || die "pip install staging (hash-lock) gagal; service lama tidak diubah."
  else
    "$PREFLIGHT_DIR/venv-test/bin/pip" install -q --no-cache-dir --no-index \
      --find-links "$PREFLIGHT_DIR/wheels" --only-binary=:all: \
      -r "$STAGE_SRC/requirements.txt" \
      || die "pip install staging gagal; service lama tidak diubah."
  fi
fi

# --- Backup wajib terverifikasi ---------------------------------------------
if [ ! -d "$TARGET" ]; then
  mkdir -p "$TARGET" || die "buat target $TARGET gagal."
  TARGET_CREATED=1; chmod 700 "$TARGET"
fi
guard_target
if [ "$(id -u)" != "0" ] && [ ! -w "$TARGET" ]; then
  die "target $TARGET tidak bisa ditulis user installer; jalankan sebagai pemilik/sudo. Proses lama tidak diubah."
fi
BACKUP_DIR="$(mktemp -d "$TARGET/.panel-steel-backup.XXXXXX")" \
  || die "buat folder backup di target gagal; update dibatalkan."
chmod 700 "$BACKUP_DIR"; mkdir -p "$BACKUP_DIR/program"
for f in $PROGRAM_FILES; do
  if [ -f "$TARGET/$f" ]; then
    cp -a "$TARGET/$f" "$BACKUP_DIR/program/$f" \
      || die "backup $f gagal; update dibatalkan sebelum stop."
  fi
done
if [ -f "$TARGET/.env" ]; then
  cp -a "$TARGET/.env" "$BACKUP_DIR/env" || die "backup .env gagal; update dibatalkan."
  chmod 600 "$BACKUP_DIR/env"
fi
UNIT_FRAGMENT=""
if [ "$UNIT_EXISTS" = "1" ]; then
  UNIT_FRAGMENT="$(systemctl show panel-steel -p FragmentPath --value 2>/dev/null || true)"
  [ -n "$UNIT_FRAGMENT" ] && [ -f "$UNIT_FRAGMENT" ] \
    || die "unit panel-steel ada tapi FragmentPath tidak terbaca; rollback unit tidak bisa dijamin, fail-closed."
  sudo cp "$UNIT_FRAGMENT" "$BACKUP_DIR/unit.service" \
    || die "backup unit systemd gagal; update dibatalkan sebelum stop."
  chmod 600 "$BACKUP_DIR/unit.service"
fi
if [ -f "$DATA_DIR/state.json" ]; then
  cp -a "$DATA_DIR/state.json" "$BACKUP_DIR/state.json" \
    || die "backup state.json gagal; update dibatalkan sebelum stop."
  chmod 600 "$BACKUP_DIR/state.json"
fi
{
  printf 'source_kind=%s\nmode=%s\n' "$SOURCE_KIND" "$MODE"
  printf 'git_old_head=%s\ngit_new_head=%s\n' "$GIT_OLD_HEAD" "$GIT_NEW_HEAD"
  printf 'unit_exists=%s\nunit_active=%s\nunit_enabled=%s\nunit_fragment=%s\n' \
    "$UNIT_EXISTS" "$UNIT_ACTIVE" "$UNIT_ENABLED" "$UNIT_FRAGMENT"
  printf 'container_exists=%s\ncontainer_running=%s\ncontainer_id=%s\ncontainer_image=%s\n' \
    "$CONTAINER_EXISTS" "$CONTAINER_RUNNING" "$CONTAINER_ID" "$CONTAINER_IMAGE_ID"
  printf 'target_mode=%s\ntarget_owner=%s\n' "$(stat -c %a "$TARGET")" "$(stat -c %u "$TARGET")"
  printf 'data_existed=%s\nlock_existed=%s\ndata_adopted=%s\n' \
    "$DATA_DIR_EXISTED" "$LOCK_DIR_EXISTED" "$DATA_ADOPTED"
} > "$BACKUP_DIR/manifest"
chmod 600 "$BACKUP_DIR/manifest"
( cd "$BACKUP_DIR" && find program -type f -print0 | sort -z | xargs -0 -r sha256sum > SHA256SUMS
  for f in env unit.service state.json manifest; do
    [ -f "$f" ] && sha256sum "$f" >> SHA256SUMS
  done
  sha256sum -c SHA256SUMS >/dev/null ) \
  || die "verifikasi checksum backup gagal; update dibatalkan sebelum stop."
info "Backup terverifikasi: $BACKUP_DIR"

# --- Helper transaksi --------------------------------------------------------
DATA_ADOPTION_DONE=0; VENV_CREATED=0; CONTAINER_NEW_CREATED=0; ROLLBACK_DONE=0
sebagai_root() {
  if [ "$(id -u)" = "0" ]; then "$@"; else sudo "$@"; fi
}
chown_fatal() { # owner path...
  local owner="$1"; shift
  local perlu_root=0 q
  for q in "$@"; do [ "$(stat -c %u "$q")" = "$(id -u)" ] || perlu_root=1; done
  if [ "$perlu_root" = "1" ]; then sebagai_root chown "$owner" "$@" || return 1
  else chown "$owner" "$@" || return 1; fi
  local uid_want p
  uid_want="${owner%%:*}"
  case "$uid_want" in *[!0-9]*) uid_want="$(id -u "$uid_want")";; esac
  for p in "$@"; do
    [ "$(stat -c %u "$p")" = "$uid_want" ] || return 1
  done
}
chmod_fatal() { # mode path...
  local mode="$1"; shift
  local perlu_root=0 q
  for q in "$@"; do [ "$(stat -c %u "$q")" = "$(id -u)" ] || perlu_root=1; done
  if [ "$perlu_root" = "1" ]; then sebagai_root chmod "$mode" "$@" || return 1
  else chmod "$mode" "$@" || return 1; fi
  local p
  for p in "$@"; do [ "$(stat -c %a "$p")" = "$mode" ] || return 1; done
}
cek_health() { # port bind instance_hash detik
  local port="$1" bind="$2" hash="$3" detik="${4:-30}" chk="$2" hz i
  case "$chk" in 0.0.0.0|::|"") chk="127.0.0.1";; esac
  for i in $(seq 1 "$detik"); do
    hz="$(curl -fsS --max-time 3 "http://$(bind_url_host "$chk"):$port/healthz" 2>/dev/null || true)"
    if printf '%s' "$hz" | grep -q '"app": *"panel-steel"' \
       && printf '%s' "$hz" | grep -q "\"instance\": *\"$hash\""; then
      return 0
    fi
    [ "$i" = "$detik" ] || sleep 1
  done
  return 1
}
pid_starttime() { awk '{print $22}' "/proc/$1/stat" 2>/dev/null || true; }
stop_manual_pid() { # pid
  local pid="$1" start i
  start="$(pid_starttime "$pid")"
  [ -n "$start" ] || return 0
  kill -TERM "$pid" 2>/dev/null || sebagai_root kill -TERM "$pid" 2>/dev/null || true
  for i in $(seq 1 10); do
    [ "$(pid_starttime "$pid")" = "$start" ] || return 0
    sleep 1
  done
  kill -KILL "$pid" 2>/dev/null || sebagai_root kill -KILL "$pid" 2>/dev/null || true
  for i in $(seq 1 5); do
    [ "$(pid_starttime "$pid")" = "$start" ] || return 0
    sleep 1
  done
  [ "$(pid_starttime "$pid")" != "$start" ]
}
stop_unit() {
  command -v systemctl >/dev/null || return 0
  systemctl cat panel-steel >/dev/null 2>&1 || return 0
  local state i
  state="$(systemctl is-active panel-steel 2>/dev/null || true)"
  case "$state" in active|activating|deactivating|reloading)
    sebagai_root systemctl stop panel-steel || true;;
  esac
  for i in $(seq 1 20); do
    state="$(systemctl is-active panel-steel 2>/dev/null || true)"
    case "$state" in active|activating|deactivating|reloading) sleep 1;;
      *) [ "$(systemctl show panel-steel -p MainPID --value 2>/dev/null || echo 0)" = "0" ] && return 0
         sleep 1;;
    esac
  done
  return 1
}
stop_container() { # nama
  command -v docker >/dev/null && docker info >/dev/null 2>&1 || return 0
  docker inspect "$1" >/dev/null 2>&1 || return 0
  if [ "$(docker inspect -f '{{.State.Running}}' "$1" 2>/dev/null || echo false)" = "true" ]; then
    docker stop -t 20 "$1" >/dev/null || true
  fi
  [ "$(docker inspect -f '{{.State.Running}}' "$1" 2>/dev/null || echo false)" != "true" ]
}
stop_proses_lama() {
  local gagal=0 pid
  stop_unit || gagal=1
  stop_container panel-steel || gagal=1
  for pid in $MANUAL_PIDS; do stop_manual_pid "$pid" || gagal=1; done
  [ "$gagal" = "0" ]
}

rollback() { # alasan
  [ "$ROLLBACK_DONE" = "0" ] || exit 1
  ROLLBACK_DONE=1
  set +e
  echo "ERROR: $1" >&2
  echo "==> Rollback ke program/.env/unit/container/venv lama..." >&2
  local gagal=0 f tmp
  stop_unit || { echo "ROLLBACK GAGAL: unit baru tidak terbukti mati." >&2; gagal=1; }
  stop_container panel-steel || { echo "ROLLBACK GAGAL: container baru tidak terbukti mati." >&2; gagal=1; }
  if [ "$GIT_TARGET" = "1" ] && [ "$PROGRAM_SWAPPED" = "1" ]; then
    git -C "$TARGET" checkout -q "$GIT_OLD_HEAD" \
      || { echo "ROLLBACK GAGAL: checkout HEAD lama $GIT_OLD_HEAD." >&2; gagal=1; }
  fi
  if [ "$PROGRAM_SWAPPED" = "1" ]; then
    for f in $PROGRAM_FILES; do
      if [ -f "$BACKUP_DIR/program/$f" ]; then
        tmp="$TARGET/.rollback.$f.$$"
        cp -a "$BACKUP_DIR/program/$f" "$tmp" && mv -f "$tmp" "$TARGET/$f" \
          || { echo "ROLLBACK GAGAL: pulihkan $f." >&2; gagal=1; }
      else
        rm -f "$TARGET/$f" || { echo "ROLLBACK GAGAL: hapus file baru $f." >&2; gagal=1; }
      fi
    done
  fi
  if [ "$ENV_WRITTEN" = "1" ]; then
    if [ -f "$BACKUP_DIR/env" ]; then
      tmp="$TARGET/.rollback.env.$$"
      cp -a "$BACKUP_DIR/env" "$tmp" && chmod 600 "$tmp" && mv -f "$tmp" "$TARGET/.env" \
        || { echo "ROLLBACK GAGAL: pulihkan .env." >&2; gagal=1; }
    else
      rm -f "$TARGET/.env" || gagal=1
    fi
  fi
  if [ "$DATA_ADOPTION_DONE" = "1" ] && [ -d "$DATA_DIR" ]; then
    mv "$DATA_DIR" "$BACKUP_DIR/data-hasil-adopsi-gagal" \
      || { echo "ROLLBACK GAGAL: singkirkan data hasil adopsi dari $DATA_DIR (sumber asli tetap utuh di $SOURCE_DATA)." >&2; gagal=1; }
    if [ "$DATA_DIR_EXISTED" = "1" ]; then mkdir -p "$DATA_DIR" && chmod 700 "$DATA_DIR" || gagal=1; fi
  elif [ -f "$BACKUP_DIR/state.json" ] && [ -d "$DATA_DIR" ]; then
    tmp="$DATA_DIR/.rollback.state.$$"
    cp -a "$BACKUP_DIR/state.json" "$tmp" && chmod 600 "$tmp" \
      && sebagai_root chown "$SVC_UID:$SVC_GID" "$tmp" \
      && mv -f "$tmp" "$DATA_DIR/state.json" \
      || { echo "ROLLBACK GAGAL: pulihkan state.json." >&2; gagal=1; }
  fi
  if [ "$VENV_OLD_MOVED" = "1" ] || [ "$VENV_CREATED" = "1" ]; then
    rm -rf "$TARGET/venv" || gagal=1
    if [ -d "$BACKUP_DIR/venv-old" ]; then
      mv "$BACKUP_DIR/venv-old" "$TARGET/venv" \
        || { echo "ROLLBACK GAGAL: pulihkan venv lama." >&2; gagal=1; }
    fi
  fi
  if [ "$UNIT_WRITTEN" = "1" ]; then
    local unit_path="${UNIT_FRAGMENT:-/etc/systemd/system/panel-steel.service}"
    if [ -f "$BACKUP_DIR/unit.service" ]; then
      sebagai_root cp "$BACKUP_DIR/unit.service" "$unit_path.rollback.$$" \
        && sebagai_root chmod 644 "$unit_path.rollback.$$" \
        && sebagai_root mv -f "$unit_path.rollback.$$" "$unit_path" \
        || { echo "ROLLBACK GAGAL: pulihkan unit $unit_path." >&2; gagal=1; }
    else
      sebagai_root rm -f "$unit_path" || gagal=1
    fi
    sebagai_root systemctl daemon-reload || gagal=1
    if [ "$UNIT_EXISTS" = "1" ] && [ "$UNIT_ENABLED" = "1" ]; then
      sebagai_root systemctl enable panel-steel >/dev/null 2>&1 || gagal=1
    elif [ "$UNIT_EXISTS" = "1" ]; then
      sebagai_root systemctl disable panel-steel >/dev/null 2>&1 || gagal=1
    fi
  fi
  if [ -n "$OLD_CONTAINER_RENAMED" ]; then
    if docker inspect panel-steel >/dev/null 2>&1; then
      docker rm -f panel-steel >/dev/null || gagal=1
    fi
    docker rename "$OLD_CONTAINER_RENAMED" panel-steel \
      || { echo "ROLLBACK GAGAL: container lama masih bernama $OLD_CONTAINER_RENAMED." >&2; gagal=1; }
  elif [ "$CONTAINER_EXISTS" = "0" ] && [ "$CONTAINER_NEW_CREATED" = "1" ]; then
    docker rm -f panel-steel >/dev/null 2>&1 || gagal=1
  fi
  # Restart instance lama yang tadi jalan + buktikan identitasnya.
  local lama_jalan=0
  if [ "$UNIT_ACTIVE" = "1" ]; then
    sebagai_root systemctl start panel-steel && lama_jalan=1 \
      || { echo "ROLLBACK GAGAL: start unit lama." >&2; gagal=1; }
  fi
  if [ "$CONTAINER_RUNNING" = "1" ]; then
    docker start panel-steel >/dev/null && lama_jalan=1 \
      || { echo "ROLLBACK GAGAL: start container lama." >&2; gagal=1; }
  fi
  if [ "$lama_jalan" = "1" ]; then
    if cek_health "$OLD_PORT" "$OLD_BIND_EFEKTIF" "$OLD_INSTANCE_HASH" 30; then
      echo "==> Rollback terbukti: instance lama sehat lagi di port $OLD_PORT."
    else
      echo "ROLLBACK TIDAK TERBUKTI SEHAT: instance lama distart tapi healthcheck identitas gagal." >&2
      gagal=1
    fi
  elif [ -n "$MANUAL_PIDS" ]; then
    echo "PERINGATAN: proses manual lama sudah distop dan TIDAK distart otomatis; program lama sudah dipulihkan, start manual dari $TARGET bila perlu." >&2
  fi
  if [ -n "$DOCKER_TAG" ]; then docker image rm "$DOCKER_TAG" >/dev/null 2>&1 || true; fi
  if [ "$gagal" = "1" ]; then
    BACKUP_RETAIN=1
    echo "ERROR: rollback tidak sempurna. Backup DIPERTAHANKAN di $BACKUP_DIR (berisi .env/state, mode 700; jangan kirim ke siapa pun)." >&2
  else
    rm -rf "$BACKUP_DIR" 2>/dev/null || sebagai_root rm -rf "$BACKUP_DIR" || true
    echo "==> Rollback selesai; backup transaksi dibersihkan." >&2
  fi
  exit 1
}
gagal_transaksi() { rollback "$*"; }

# --- Transaksi: stop terverifikasi ------------------------------------------
TRANSACTION_STARTED=1
info "Stop instance lama (wajib terbukti mati)"
stop_proses_lama || gagal_transaksi "instance lama tidak terbukti mati; file belum diganti."
# Revalidasi sesudah stop: tidak ada yang berubah di belakang backup.
for f in $PROGRAM_FILES; do
  if [ -f "$BACKUP_DIR/program/$f" ]; then
    cmp -s "$BACKUP_DIR/program/$f" "$TARGET/$f" \
      || gagal_transaksi "file $f berubah sesudah backup; update dibatalkan."
  elif [ -e "$TARGET/$f" ] && [ "$SOURCE_KIND" != "inplace" ]; then
    gagal_transaksi "file $f muncul sesudah backup; update dibatalkan."
  fi
done
if [ -f "$BACKUP_DIR/env" ]; then
  cmp -s "$BACKUP_DIR/env" "$TARGET/.env" \
    || gagal_transaksi ".env berubah sesudah backup; update dibatalkan."
fi
DATA_DIR="$(guard_data_lock data "$DATA_DIR")" || gagal_transaksi "guard data gagal sesudah stop."
LOCK_DIR="$(guard_data_lock lock "$LOCK_DIR")" || gagal_transaksi "guard lock gagal sesudah stop."
validasi_data_dir "PANEL_DATA_DIR" "$DATA_DIR" 0 || gagal_transaksi "data tidak valid sesudah stop."
validasi_lock_dir "PANEL_LOCK_DIR" "$LOCK_DIR" || gagal_transaksi "lock tidak valid sesudah stop."
if [ -f "$DATA_DIR/state.json" ]; then
  cp -a "$DATA_DIR/state.json" "$BACKUP_DIR/state.json.final" \
    && chmod 600 "$BACKUP_DIR/state.json.final" \
    && mv -f "$BACKUP_DIR/state.json.final" "$BACKUP_DIR/state.json" \
    || gagal_transaksi "backup final state.json gagal."
  state_json_valid "$BACKUP_DIR/state.json" \
    || gagal_transaksi "state.json final bukan JSON panel valid."
  # Backup state yang dipertahankan di data (tidak menimpa yang lama).
  state_backup="$DATA_DIR/state.json.pre-install-$(date +%Y%m%d%H%M%S)-$$"
  cp -a "$BACKUP_DIR/state.json" "$state_backup" && chmod 600 "$state_backup" \
    || gagal_transaksi "buat state.json.pre-install-* gagal."
elif [ -f "$BACKUP_DIR/state.json" ]; then
  gagal_transaksi "state.json hilang sesudah stop; update dibatalkan."
fi
( cd "$BACKUP_DIR" && find program -type f -print0 | sort -z | xargs -0 -r sha256sum > SHA256SUMS
  for f in env unit.service state.json manifest; do
    [ -f "$f" ] && sha256sum "$f" >> SHA256SUMS
  done
  sha256sum -c SHA256SUMS >/dev/null ) \
  || gagal_transaksi "verifikasi checksum backup final gagal."

# --- Data adopsi (copy staging -> rename) + mkdir data/lock -----------------
if [ "$DATA_ADOPTED" = "1" ]; then
  data_stage="$(mktemp -d "$(dirname "$DATA_DIR")/.panel-data-staging.XXXXXX")" \
    || gagal_transaksi "buat staging data di $(dirname "$DATA_DIR") gagal."
  chmod 700 "$data_stage"
  if [ "$(stat -c %u "$SOURCE_DATA/state.json")" != "$(id -u)" ] && [ "$(id -u)" != "0" ]; then
    sebagai_root cp -a "$SOURCE_DATA/." "$data_stage/" \
      || { sebagai_root rm -rf "$data_stage"; gagal_transaksi "copy data sumber ke staging gagal."; }
  else
    cp -a "$SOURCE_DATA/." "$data_stage/" \
      || { rm -rf "$data_stage"; gagal_transaksi "copy data sumber ke staging gagal."; }
  fi
  validasi_data_dir "data staging" "$data_stage" 1 \
    || { rm -rf "$data_stage"; gagal_transaksi "data staging tidak valid."; }
  cmp -s "$SOURCE_DATA/state.json" "$data_stage/state.json" \
    || { rm -rf "$data_stage"; gagal_transaksi "state.json staging beda dari sumber."; }
  if [ -n "$(find "$data_stage" ! -user "$(id -u)" -print -quit 2>/dev/null)" ] || [ "$(id -u)" = "0" ]; then
    sebagai_root find "$data_stage" -type d -exec chmod 700 {} + \
      && sebagai_root find "$data_stage" -type f -exec chmod 600 {} + \
      || { sebagai_root rm -rf "$data_stage"; gagal_transaksi "chmod data staging gagal."; }
  else
    find "$data_stage" -type d -exec chmod 700 {} + \
      && find "$data_stage" -type f -exec chmod 600 {} + \
      || { rm -rf "$data_stage"; gagal_transaksi "chmod data staging gagal."; }
  fi
  if [ -d "$DATA_DIR" ]; then
    rmdir "$DATA_DIR" || { rm -rf "$data_stage"; gagal_transaksi "data target tidak kosong saat adopsi."; }
  fi
  mv "$data_stage" "$DATA_DIR" || gagal_transaksi "rename data staging ke $DATA_DIR gagal."
  DATA_ADOPTION_DONE=1
  info "Data lama dimigrasi ke $DATA_DIR (sumber $SOURCE_DATA utuh)."
fi
mkdir -p "$DATA_DIR" "$LOCK_DIR" || gagal_transaksi "buat data/lock dir gagal."
[ ! -L "$DATA_DIR" ] && [ ! -L "$LOCK_DIR" ] \
  || gagal_transaksi "data/lock berubah jadi symlink."
validasi_data_dir "PANEL_DATA_DIR" "$DATA_DIR" 0 || gagal_transaksi "data tidak valid sesudah mkdir."
validasi_lock_dir "PANEL_LOCK_DIR" "$LOCK_DIR" || gagal_transaksi "lock tidak valid sesudah mkdir."

# --- Swap program (rename satu filesystem) / checkout git -------------------
if [ "$GIT_TARGET" = "1" ]; then
  PROGRAM_SWAPPED=1
  git -C "$TARGET" checkout -q "$GIT_NEW_HEAD" \
    || gagal_transaksi "checkout commit baru gagal."
  [ "$(git -C "$TARGET" rev-parse HEAD)" = "$GIT_NEW_HEAD" ] \
    || gagal_transaksi "HEAD sesudah checkout tidak sama commit baru."
elif [ "$SOURCE_KIND" = "inplace" ]; then
  info "Program sudah di target; tidak ada swap file."
else
  swap_stage="$(mktemp -d "$TARGET/.panel-steel-staging.XXXXXX")" \
    || gagal_transaksi "buat staging swap di target gagal."
  chmod 700 "$swap_stage"
  for f in $PROGRAM_FILES; do
    if [ -f "$STAGE_SRC/$f" ]; then
      cp "$STAGE_SRC/$f" "$swap_stage/$f" && cmp -s "$STAGE_SRC/$f" "$swap_stage/$f" \
        || { rm -rf "$swap_stage"; gagal_transaksi "staging swap $f gagal/beda."; }
      chmod 644 "$swap_stage/$f"
    fi
  done
  chmod 755 "$swap_stage/install.sh" || { rm -rf "$swap_stage"; gagal_transaksi "chmod install.sh staging gagal."; }
  PROGRAM_SWAPPED=1
  for f in $PROGRAM_FILES; do
    if [ -f "$swap_stage/$f" ]; then
      mv -f "$swap_stage/$f" "$TARGET/$f" \
        || { rm -rf "$swap_stage"; gagal_transaksi "rename $f ke target gagal di tengah swap."; }
    elif [ -e "$TARGET/$f" ]; then
      rm -f "$TARGET/$f" \
        || { rm -rf "$swap_stage"; gagal_transaksi "hapus file program lama $f gagal."; }
    fi
  done
  rm -rf "$swap_stage"
fi
is_panel_dir "$TARGET" || gagal_transaksi "file panel tidak lengkap sesudah swap."

# --- .env kanonik (rename atomik) -------------------------------------------
ENV_WRITTEN=1
env_tmp="$(mktemp "$TARGET/.env.tmp.XXXXXX")" || gagal_transaksi "buat .env sementara gagal."
cp "$ENV_CANONICAL" "$env_tmp" && chmod 600 "$env_tmp" && mv -f "$env_tmp" "$TARGET/.env" \
  || { rm -f "$env_tmp"; gagal_transaksi "pasang .env kanonik gagal."; }

# --- Kepemilikan/mode/writability: gagal = fatal + rollback -----------------
chmod_fatal 700 "$TARGET" || gagal_transaksi "chmod 700 target gagal."
chown_fatal "$PANEL_USER" "$TARGET" "$TARGET/.env" \
  || gagal_transaksi "chown target/.env ke $PANEL_USER gagal."
for f in $PROGRAM_FILES; do
  if [ -f "$TARGET/$f" ]; then
    chown_fatal "$PANEL_USER" "$TARGET/$f" \
      || gagal_transaksi "chown $f ke $PANEL_USER gagal."
  fi
done
# Rekursif HANYA sesudah data/lock terbukti panel/kosong di atas.
if [ -n "$(find "$DATA_DIR" "$LOCK_DIR" -xdev ! -type l ! -user "$SVC_UID" -print -quit 2>/dev/null)" ] \
   || [ "$(id -u)" = "0" ]; then
  sebagai_root find "$DATA_DIR" "$LOCK_DIR" -xdev ! -type l \
      -exec chown "$SVC_UID:$SVC_GID" {} + \
    || gagal_transaksi "chown rekursif data/lock ke uid $SVC_UID gagal (jalankan installer via sudo/sebagai pemilik)."
fi
sisa_owner="$(find "$DATA_DIR" "$LOCK_DIR" -xdev ! -user "$SVC_UID" -print -quit 2>/dev/null || true)"
[ -z "$sisa_owner" ] \
  || gagal_transaksi "data/lock masih ada milik uid lain sesudah chown: $sisa_owner"
if [ "$(id -u)" = "0" ] || [ "$SVC_UID" != "$(id -u)" ]; then
  sebagai_root find "$DATA_DIR" "$LOCK_DIR" -xdev -type d -exec chmod 700 {} + \
    && sebagai_root find "$DATA_DIR" "$LOCK_DIR" -xdev -type f -exec chmod 600 {} + \
    || gagal_transaksi "chmod rekursif data/lock (700/600) gagal."
else
  find "$DATA_DIR" "$LOCK_DIR" -xdev -type d -exec chmod 700 {} + \
    && find "$DATA_DIR" "$LOCK_DIR" -xdev -type f -exec chmod 600 {} + \
    || gagal_transaksi "chmod rekursif data/lock (700/600) gagal."
fi
chmod_fatal 700 "$DATA_DIR" "$LOCK_DIR" || gagal_transaksi "verifikasi mode data/lock 700 gagal."
if [ -f "$DATA_DIR/state.json" ]; then
  chmod_fatal 600 "$DATA_DIR/state.json" || gagal_transaksi "verifikasi mode state.json 600 gagal."
fi
if [ "$MODE" = "docker" ]; then
  docker run --rm --user 10001:10001 --read-only --cap-drop ALL \
    --security-opt no-new-privileges:true \
    -v "$DATA_DIR:/app/data" -v "$LOCK_DIR:/app/account-locks" \
    --entrypoint python3 "$DOCKER_TAG" -c '
import os
for d in ("/app/data", "/app/account-locks"):
    p = os.path.join(d, ".panel-write-test")
    with open(p, "w") as fh: fh.write("ok")
    os.remove(p)
s = "/app/data/state.json"
assert not os.path.exists(s) or os.access(s, os.W_OK)
' || gagal_transaksi "uid container 10001 tidak bisa menulis data/lock (save state akan gagal)."
else
  for d in "$DATA_DIR" "$LOCK_DIR"; do
    if [ "$PANEL_USER" = "root" ]; then
      wt="$(mktemp "$d/.panel-write-test.XXXXXX")" || gagal_transaksi "root tidak bisa menulis $d."
      rm -f "$wt"
    else
      wt="$(sudo -u "$PANEL_USER" mktemp "$d/.panel-write-test.XXXXXX")" \
        || gagal_transaksi "user panel $PANEL_USER tidak bisa menulis $d (save state akan gagal)."
      sebagai_root rm -f "$wt" || gagal_transaksi "hapus file uji tulis di $d gagal."
    fi
  done
  if [ -f "$DATA_DIR/state.json" ] && [ "$PANEL_USER" != "root" ]; then
    sudo -u "$PANEL_USER" test -w "$DATA_DIR/state.json" \
      || gagal_transaksi "state.json tidak bisa ditulis user panel."
  fi
fi
info "Data/lock milik uid $SVC_UID, mode 700/600, terbukti bisa ditulis."

# --- Start mode terpilih -----------------------------------------------------
if [ "$MODE" = "docker" ]; then
  if [ "$CONTAINER_EXISTS" = "1" ]; then
    OLD_CONTAINER_RENAMED="panel-steel-rollback-$$"
    docker rename panel-steel "$OLD_CONTAINER_RENAMED" \
      || { OLD_CONTAINER_RENAMED=""; gagal_transaksi "rename container lama untuk rollback gagal."; }
    info "Container lama disimpan sebagai $OLD_CONTAINER_RENAMED sampai health terbukti."
  fi
  CONTAINER_NEW_CREATED=1
  info "Start container baru dari image terverifikasi $DOCKER_TAG"
  ( cd "$TARGET" && \
    COMPOSE_PROJECT_NAME=panel-steel \
    PANEL_STEEL_IMAGE="$DOCKER_TAG" \
    PANEL_STEEL_BASE_IMAGE="$BASE_IMAGE" \
    PANEL_STEEL_ALLOW_UNHASHED_DEPS="$ALLOW_UNHASHED" \
    PANEL_DATA_DIR="$DATA_DIR" PANEL_LOCK_DIR="$LOCK_DIR" \
    PANEL_HOST_BIND="$CFG_HOST_BIND" DASHBOARD_PORT="$CFG_PORT" \
    PANEL_INSTANCE_ID="$CFG_INSTANCE_ID" \
    docker compose up -d --no-build ) \
    || gagal_transaksi "docker compose up gagal."
  [ "$(docker inspect -f '{{.State.Running}}' panel-steel 2>/dev/null || echo false)" = "true" ] \
    || gagal_transaksi "container baru tidak terbukti jalan."
  [ "$(docker inspect -f '{{.Image}}' panel-steel)" = "$DOCKER_IMAGE_ID" ] \
    || gagal_transaksi "container baru bukan dari image hasil build installer ini."
  new_proj="$(docker inspect -f '{{index .Config.Labels "com.docker.compose.project.working_dir"}}' panel-steel 2>/dev/null || true)"
  [ "$(python3 -c 'import os,sys; print(os.path.realpath(sys.argv[1]))' "$new_proj")" = "$TARGET" ] \
    || gagal_transaksi "label working_dir container baru tidak menunjuk target."
else
  if [ -e "$TARGET/venv" ]; then
    [ -d "$TARGET/venv" ] && [ ! -L "$TARGET/venv" ] \
      || gagal_transaksi "venv existing bukan direktori biasa."
    mv "$TARGET/venv" "$BACKUP_DIR/venv-old" \
      || gagal_transaksi "simpan venv lama untuk rollback gagal."
    VENV_OLD_MOVED=1
  fi
  VENV_CREATED=1
  python3 -m venv "$TARGET/venv" || gagal_transaksi "buat venv baru gagal."
  if [ -f "$STAGE_SRC/requirements.lock" ]; then
    "$TARGET/venv/bin/pip" install -q --no-cache-dir --no-index \
      --find-links "$PREFLIGHT_DIR/wheels" --only-binary=:all: \
      --require-hashes -r "$TARGET/requirements.lock" \
      || gagal_transaksi "pip install venv final (hash-lock) gagal."
  else
    "$TARGET/venv/bin/pip" install -q --no-cache-dir --no-index \
      --find-links "$PREFLIGHT_DIR/wheels" --only-binary=:all: \
      -r "$TARGET/requirements.txt" \
      || gagal_transaksi "pip install venv final gagal."
  fi
  "$TARGET/venv/bin/python" -c 'import sys; compile(open(sys.argv[1],encoding="utf-8").read(),sys.argv[1],"exec")' \
    "$TARGET/dashboard.py" || gagal_transaksi "dashboard.py final gagal compile di venv baru."
  if [ -n "$(find "$TARGET/venv" ! -type l ! -user "$PANEL_UID" -print -quit 2>/dev/null)" ] \
     || [ "$(id -u)" = "0" ]; then
    sebagai_root find "$TARGET/venv" ! -type l -exec chown "$PANEL_USER" {} + \
      || gagal_transaksi "chown venv ke $PANEL_USER gagal (jalankan installer via sudo/sebagai pemilik)."
  fi
  sisa_venv="$(find "$TARGET/venv" ! -type l ! -user "$PANEL_UID" -print -quit 2>/dev/null || true)"
  [ -z "$sisa_venv" ] || gagal_transaksi "venv masih ada milik uid lain: $sisa_venv"
  # Unit digenerate langsung. Path sudah ditolak bila mengandung
  # quote/backslash/$; di sini % di-escape %% dan spasi \x20 untuk
  # directive tanpa quote, % %% untuk directive berquote.
  esc() { printf '%s' "$1" | sed 's/%/%%/g'; }
  esc_path() { printf '%s' "$1" | sed 's/%/%%/g; s/ /\\x20/g'; }
  unit_new="$BACKUP_DIR/unit.new"
  cat > "$unit_new" <<EOF
[Unit]
Description=Panel Steel
After=network.target
StartLimitIntervalSec=300
StartLimitBurst=5
[Service]
User=$PANEL_USER
WorkingDirectory=$(esc_path "$TARGET")
EnvironmentFile=$(esc_path "$TARGET/.env")
Environment=PYTHONDONTWRITEBYTECODE=1
Environment="PANEL_DATA_DIR=$(esc "$DATA_DIR")"
Environment="PANEL_LOCK_DIR=$(esc "$LOCK_DIR")"
BindPaths="$(esc "$DATA_DIR")" "$(esc "$LOCK_DIR")"
ExecStart="$(esc "$TARGET/venv/bin/python")" dashboard.py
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
CapabilityBoundingSet=
RestrictAddressFamilies=AF_INET AF_INET6 AF_UNIX
ReadWritePaths="$(esc "$DATA_DIR")" "$(esc "$LOCK_DIR")"
UMask=0077
[Install]
WantedBy=multi-user.target
EOF
  chmod 644 "$unit_new"
  UNIT_WRITTEN=1
  sebagai_root cp "$unit_new" /etc/systemd/system/panel-steel.service.tmp \
    && sebagai_root chmod 644 /etc/systemd/system/panel-steel.service.tmp \
    && sebagai_root mv -f /etc/systemd/system/panel-steel.service.tmp \
         /etc/systemd/system/panel-steel.service \
    || gagal_transaksi "pasang unit systemd baru gagal."
  sebagai_root systemctl daemon-reload || gagal_transaksi "systemctl daemon-reload gagal."
  sebagai_root systemctl enable panel-steel >/dev/null 2>&1 \
    || gagal_transaksi "systemctl enable panel-steel gagal."
  sebagai_root systemctl restart panel-steel \
    || gagal_transaksi "systemctl restart panel-steel gagal."
  systemctl is-active --quiet panel-steel \
    || gagal_transaksi "unit baru tidak terbukti aktif."
  main_pid="$(systemctl show panel-steel -p MainPID --value 2>/dev/null || echo 0)"
  [ "${main_pid:-0}" -gt 0 ] 2>/dev/null \
    || gagal_transaksi "MainPID unit baru kosong."
  [ "$(readlink "/proc/$main_pid/cwd" 2>/dev/null || true)" = "$TARGET" ] \
    || gagal_transaksi "cwd proses unit baru bukan target."
  [ "$(stat -c %u "/proc/$main_pid" 2>/dev/null || true)" = "$PANEL_UID" ] \
    || gagal_transaksi "uid proses unit baru bukan user panel."
fi

# --- Health identitas instance wajib -----------------------------------------
info "Healthcheck identitas instance di http://$(bind_url_host "$BIND_EFEKTIF"):$CFG_PORT/healthz"
cek_health "$CFG_PORT" "$BIND_EFEKTIF" "$INSTANCE_HASH" 30 \
  || gagal_transaksi "instance Panel Steel ini tidak terbukti sehat sesudah 30 detik (cek log: docker compose logs -f ATAU journalctl -u panel-steel -f)."
if [ "$MODE" = "docker" ]; then
  [ "$(docker inspect -f '{{.State.Running}}' panel-steel 2>/dev/null || echo false)" = "true" ] \
    || gagal_transaksi "container mati sesudah healthcheck."
else
  systemctl is-active --quiet panel-steel \
    || gagal_transaksi "unit mati sesudah healthcheck."
fi

# --- Sukses: bersihkan artefak transaksi ------------------------------------
if [ -n "$OLD_CONTAINER_RENAMED" ]; then
  docker rm "$OLD_CONTAINER_RENAMED" >/dev/null 2>&1 \
    || warn "container lama $OLD_CONTAINER_RENAMED gagal dihapus; hapus manual sesudah yakin."
fi
rm -rf "$BACKUP_DIR" 2>/dev/null || sebagai_root rm -rf "$BACKUP_DIR" \
  || warn "backup transaksi $BACKUP_DIR gagal dibersihkan; hapus manual (berisi .env/state)."
BACKUP_DIR=""
TRANSACTION_STARTED=0

echo ""
echo "=================================================="
if bind_loopback "$BIND_EFEKTIF"; then
  echo " BERHASIL. Dashboard lokal: http://$(bind_url_host "$BIND_EFEKTIF"):$CFG_PORT"
  echo " Akses dari HP: SSH tunnel / Tailscale / HTTPS reverse proxy (jangan buka port publik)."
else
  ip_tampil="$BIND_EFEKTIF"
  case "$ip_tampil" in 0.0.0.0|::)
    ip_tampil="$(curl -fsS --max-time 5 https://api.ipify.org 2>/dev/null || hostname -I | awk '{print $1}')"
    ;;
  esac
  echo " BERHASIL. Dashboard: http://$(bind_url_host "$ip_tampil"):$CFG_PORT (bind $BIND_EFEKTIF)"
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

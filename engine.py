"""Panel Steel BARU (minimal) — engine.

Tugas pr.social follow+like, aksi IG lewat Steel cloud browser
(steel_browser.py). Sengaja sederhana seperti versi sebelum audit:
tanpa CAS/fingerprint/tombstone. Fokus perbaikan cuma
timeout koneksi browser (di steel_browser.py).

Aturan aman yang dipertahankan (sederhana):
- cap per jam/hari + jeda antar aksi (setting, default 10/240/2mnt;
  10 follow/jam selesai ~20 menit, session Steel dipakai ulang
  idle antar tugas maks 12 menit, tidak bikin session baru tiap tugas)
- paralel tetap maks 50, stagger 15 detik antar akun (keputusan Egi:
  jangan jalan serentak), stok API key maks 10 browser/key
  (50 akun = min 5 key); proxy OPSIONAL default MATI (keputusan Egi
  26 Des: coba tanpa proxy, sticky/rotate bermasalah terus) — kalau
  dinyalakan lagi, health-check sebelum claim; pacing global ringan fetch+start
  pr.social (default 1 detik antar request) + semaphore SEBELUM claim
- Feedback/Suspend/challenge: parkir + berhenti total,
  recheck MANUAL saja (tombol COBA LAGI), tidak ada auto-recheck
- Halaman login IG (Log in/Sign up/Open Instagram): langsung
  tab STOP/LOGOUT + berhenti total, perbaiki sessionid di tab itu
- Full cookie IG JSON (cookie-editor): SEMUA cookie di-inject
  SEKALI ke profile Steel tetap per akun; sesi berikutnya profile
  yang sama dipakai, sessionid TIDAK di-reinject tiap sesi
  (inject lagi hanya profile baru/kosong atau cookie berubah)
- pending task yang kliknya uncertain tidak pernah diklik ulang
- Auto WD > $0.10: intent disimpan sebelum POST, status unknown
  tidak pernah di-submit ulang
"""
import base64
import hashlib
import io
import zipfile
import json
import math
import os
import re
import shutil
import socket
import threading
import time
import uuid
from urllib.parse import quote, unquote

import requests

BASE = "https://pr.social"
STEEL_BASE = "https://api.steel.dev"
STEEL_TIMEOUT_MS = 15 * 60 * 1000
UA_DEFAULT = ("Mozilla/5.0 (Linux; Android 10; K) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/137.0.0.0 Mobile Safari/537.36")
DATA_DIR = os.environ.get("PANEL_DATA_DIR") or os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "data")

DEFAULT_SETTINGS = {
    "max_jam": 10, "max_hari": 240, "jeda_menit": 2, "paralel": 50,
    "steel_api_key": "", "steel_api_keys": [], "proxy_on": False, "proxy_host": "",
    "migrasi_proxy_opsional": False, "migrasi_session_reuse": False,
    "migrasi_pacing_pr": False,
    "reuse_session_detik": 720,   # session idle dipakai ulang maks 12mnt
    "proxy_port": 823, "proxy_user": "", "proxy_pass": "",
    "proxy_scheme": "http",
    "wd_auto": True, "ua": UA_DEFAULT,
    "steel_wallet_last": 0, "steel_wallet_baseline": 0,
    # --- dari PR Automation Render, versi aman kita ---
    "mode_akun": "bersamaan",          # satu|bergantian|bersamaan
    "jenis_tugas": "semua",            # semua|follow|like
    "pr_base_url": "https://pr.social",
    "pr_login_timeout_ms": 90000,      # batas tunggu request pr.social
    "pr_ua": "",                       # kosong = UA bawaan
    "tunggu_follow_ms": 20000, "tunggu_like_ms": 20000,
    "retry_tugas": 2,                  # retry SEBELUM klik saja
    "batalkan_macet_awal": True,
    "hemat_media": False,              # cara lama: media tidak diblokir
    "screenshot_sebelum_follow": False,
    "istirahat_action_block_jam": 24,
    "lanjut_otomatis": True, "jeda_lanjut_detik": 15,
    "jeda_lapor_detik": 3, "batas_cek_status": 3,
    "idle_session_detik": 900,         # timeout sesi Steel (maks)
    "kuota_aktif": False, "kuota_maks": 3.0,
    "kuota_refill_per_jam": 10.0,      # aman = cap kita, BUKAN 25/jam
    "kuota_follow": 1.0, "kuota_like": 0.5, "kuota_min_like": 2.0,
    "tahan_tugas_detik": 60, "jeda_aman_detik": 10,
    "jeda_cek_kosong_detik": 60,
    "stagger_detik": 15, "pacing_global_detik": 4,
    "klik_timeout_ms": 15000,
    "auto_start": False, "auto_restart": False,
    "jeda_restart_detik": 5, "batas_log": 2000,
    "offset_timezone_jam": 7,
    "unfollow_aktif": False, "unfollow_jam": 23,
    "unfollow_durasi_menit": 30, "unfollow_per_gelombang": 20,
    "unfollow_jeda_gelombang_detik": 300,
    "unfollow_jeda_min_detik": 45, "unfollow_jeda_max_detik": 80,
    "unfollow_whitelist": "",
    "surfing_aktif": False, "surfing_jeda_cek_detik": 5,
}
# spesifikasi validasi: (min, maks) angka; pilihan untuk enum
_NUM_SPEC = {
    "max_jam": (1, 10), "max_hari": (1, 240), "jeda_menit": (0, 1440),
    "proxy_port": (1, 65535), "pr_login_timeout_ms": (5000, 300000),
    "tunggu_follow_ms": (1000, 120000), "tunggu_like_ms": (1000, 120000),
    "retry_tugas": (0, 5), "istirahat_action_block_jam": (1, 168),
    "jeda_lanjut_detik": (0, 3600), "jeda_lapor_detik": (0, 120),
    "batas_cek_status": (1, 10), "idle_session_detik": (60, 3600),
    "reuse_session_detik": (0, 720),
    "kuota_maks": (0.5, 100), "kuota_refill_per_jam": (0.1, 100),
    "kuota_follow": (0.1, 10), "kuota_like": (0.1, 10),
    "kuota_min_like": (0, 100), "tahan_tugas_detik": (0, 600),
    "jeda_aman_detik": (0, 3600), "jeda_cek_kosong_detik": (5, 3600),
    "jeda_restart_detik": (1, 600), "batas_log": (100, 10000),
    "offset_timezone_jam": (-12, 14), "unfollow_jam": (0, 23),
    "unfollow_durasi_menit": (1, 720), "unfollow_per_gelombang": (1, 100),
    "unfollow_jeda_gelombang_detik": (0, 7200),
    "unfollow_jeda_min_detik": (5, 3600),
    "unfollow_jeda_max_detik": (5, 3600),
    "surfing_jeda_cek_detik": (5, 3600), "stagger_detik": (0, 120),
    "pacing_global_detik": (0, 30), "klik_timeout_ms": (3000, 30000),
    "steel_wallet_last": (0, 1000000), "steel_wallet_baseline": (0, 1000000),
}
_FLOAT_KEYS = {k for k in _NUM_SPEC if k.startswith("kuota_")
               or k in ("offset_timezone_jam", "steel_wallet_last",
                        "steel_wallet_baseline")}
_BOOL_KEYS = {"proxy_on", "migrasi_proxy_opsional", "migrasi_session_reuse", "migrasi_pacing_pr", "wd_auto", "batalkan_macet_awal", "hemat_media",
              "screenshot_sebelum_follow", "lanjut_otomatis", "kuota_aktif",
              "auto_start", "auto_restart", "unfollow_aktif",
              "surfing_aktif"}
_CHOICES = {"mode_akun": ("satu", "bergantian", "bersamaan"),
            "jenis_tugas": ("semua", "follow", "like"),
            "proxy_scheme": ("http", "https", "socks5")}
_SECRET_KEYS = ("steel_api_key", "steel_api_keys", "proxy_pass")


def clean_settings(masuk, sekarang=None):
    """Gabung setting masuk ke yang sekarang, validasi + clamp.
    Secret tidak disentuh di sini (dashboard yang urus)."""
    out = dict(DEFAULT_SETTINGS)
    if isinstance(sekarang, dict):
        out.update({k: v for k, v in sekarang.items()
                    if k in DEFAULT_SETTINGS})
    if not isinstance(masuk, dict):
        masuk = {}
    for k, v in masuk.items():
        if k not in DEFAULT_SETTINGS or k in _SECRET_KEYS:
            continue
        if k in _CHOICES:
            if v in _CHOICES[k]:
                out[k] = v
        elif k in _BOOL_KEYS:
            out[k] = bool(v)
        elif k == "paralel":
            out[k] = clamp_paralel(v)
        elif k in _NUM_SPEC:
            try:
                angka = float(v)
            except (TypeError, ValueError):
                continue
            lo, hi = _NUM_SPEC[k]
            angka = max(lo, min(hi, angka))
            out[k] = angka if k in _FLOAT_KEYS else int(angka)
        elif k == "pr_base_url":
            url = str(v or "").strip().rstrip("/")
            if re.match(r"^https://[A-Za-z0-9.-]+(?::\d+)?$", url):
                out[k] = url
        elif isinstance(v, str):
            out[k] = v.strip()[:2000]
    if out["unfollow_jeda_max_detik"] < out["unfollow_jeda_min_detik"]:
        out["unfollow_jeda_max_detik"] = out["unfollow_jeda_min_detik"]
    return out


def paralel_efektif(settings):
    """Paralel maks 50 (10 browser/API key). Mode satu/bergantian = 1 aksi Steel sekaligus
    (bergantian: worker lain menunggu, lanjut saat yang jalan
    kena cap/jeda/istirahat)."""
    if (settings or {}).get("mode_akun") in ("satu", "bergantian"):
        return 1
    return clamp_paralel((settings or {}).get("paralel"))


def hari_key(now, offset_jam=7):
    import datetime
    tz = datetime.timezone(datetime.timedelta(hours=float(offset_jam or 0)))
    return datetime.datetime.fromtimestamp(now, tz).strftime("%Y-%m-%d")


def jam_lokal(now, offset_jam=7):
    import datetime
    tz = datetime.timezone(datetime.timedelta(hours=float(offset_jam or 0)))
    return datetime.datetime.fromtimestamp(now, tz).hour


def kuota_sekarang(a, settings, now=None):
    """Saldo kuota token-bucket akun sesudah refill (tanpa menyimpan)."""
    now = time.time() if now is None else now
    maks = float(settings.get("kuota_maks") or 3)
    saldo = a.get("kuota")
    if saldo is None:
        return maks
    refill = float(settings.get("kuota_refill_per_jam") or 10) / 3600
    return min(maks, float(saldo) + max(0, now - (a.get("kuota_time") or now)) * refill)


def kuota_cukup(a, settings, action, now=None):
    if not settings.get("kuota_aktif"):
        return True, 0
    saldo = kuota_sekarang(a, settings, now)
    biaya = float(settings.get("kuota_follow" if action == "follow"
                               else "kuota_like") or 1)
    perlu = biaya
    if action == "like":
        perlu = max(perlu, float(settings.get("kuota_min_like") or 0))
    if saldo >= perlu:
        return True, 0
    refill = float(settings.get("kuota_refill_per_jam") or 10) / 3600
    return False, int((perlu - saldo) / refill) + 1 if refill > 0 else 3600


def kuota_pakai(a, settings, action, now=None):
    now = time.time() if now is None else now
    if not settings.get("kuota_aktif"):
        return
    biaya = float(settings.get("kuota_follow" if action == "follow"
                               else "kuota_like") or 1)
    a["kuota"] = max(0.0, kuota_sekarang(a, settings, now) - biaya)
    a["kuota_time"] = now


def catat_saldo(a, saldo_baru, settings, now=None):
    """Penghasilan hari ini dari kenaikan saldo (WD tidak mengurangi)."""
    now = time.time() if now is None else now
    hari = hari_key(now, settings.get("offset_timezone_jam", 7))
    if a.get("earn_date") != hari:
        a["earn_date"], a["earn_today"] = hari, 0.0
    lama = a.get("balance")
    if isinstance(lama, (int, float)) and lama >= 0 and saldo_baru > lama:
        a["earn_today"] = round(float(a.get("earn_today") or 0)
                                + saldo_baru - lama, 6)
    a["balance"], a["balance_time"] = saldo_baru, now


def pilih_unfollow(a, settings, now=None):
    """Target unfollow aman: hasil follow kita sendiri, umur >24 jam,
    tidak di whitelist. Return daftar target."""
    now = time.time() if now is None else now
    putih = {x.strip().lstrip("@").lower() for x in
             re.split(r"[,\s]+", str(settings.get("unfollow_whitelist") or ""))
             if x.strip()}
    out = []
    for f in a.get("followed") or []:
        if not isinstance(f, dict):
            continue
        target = str(f.get("target") or "").strip()
        if not target or target.lower() in putih:
            continue
        if now - float(f.get("time") or 0) < 86400:
            continue
        out.append(target)
    return out

MIN_LEFT = 500
# 9 halaman pertama sering habis oleh tugas left<=500 / sudah
# dikerjakan akun ini (Q 16-18 tapi follow 0, 26 Des): cari lebih
# dalam sampai ketemu tugas bersih, berhenti kalau halaman
# mengulang / kosong. Daftar per halaman di-cache sebentar di
# PrClient supaya 22 akun tidak fetch halaman sama berulang.
MAX_TASK_PAGE = 25
TASK_PAGE_CACHE_DETIK = 45
QUEUE_TTL_DETIK = 2 * 3600   # Q = submitted nunggu review ~1 jam
SUBMIT_GAP = 5.0
WD_MIN = 0.10
STAGGER_DETIK = 15
STEEL_PER_KEY = 10


# ---------- proxy rotate (BUKAN sticky) ----------
def _clean(s):
    return re.sub(r"\s+", "", str(s or ""))


def proxy_user_bersih(base_user):
    """Username proxy apa adanya untuk mode rotate.

    Parameter sticky lama (sessid/sessttl) DIBUANG kalau masih
    nempel di setting tersimpan: tiap session Steel baru provider
    memberi IP rotate baru, retry splash/proxy otomatis IP lain."""
    return re.sub(r"(__|;)sess(id|ttl)\.[^;_]*", "", _clean(base_user))


def parse_proxy(teks):
    """Parsing proxy robust dari tempelan umum provider.

    Terima: scheme://user:pass@host:port | user:pass@host:port |
    host:port:user:pass | host:port. Return dict scheme/host/port/
    user/pass. Format salah -> ValueError jelas TANPA mengutip
    isi tempelan (bisa berisi password)."""
    t = str(teks or "").strip()
    if not t:
        raise ValueError("proxy kosong")
    if any(c.isspace() for c in t):
        raise ValueError("format proxy salah: ada spasi")
    scheme = "http"
    sisa = t
    if "://" in t:
        scheme, sisa = t.split("://", 1)
        scheme = scheme.lower()
        if scheme not in ("http", "https", "socks5"):
            raise ValueError(
                "format proxy salah: scheme harus http/https/socks5")
    user = pw = ""
    if "@" in sisa:
        auth, hostport = sisa.rsplit("@", 1)
        if ":" not in auth:
            raise ValueError(
                "format proxy salah: auth harus user:pass@host:port")
        user, pw = auth.split(":", 1)
        user, pw = unquote(user), unquote(pw)
        if ":" not in hostport:
            raise ValueError("format proxy salah: port proxy tidak ada")
        host, port_s = hostport.rsplit(":", 1)
    else:
        bagian = sisa.split(":")
        if len(bagian) == 2:
            host, port_s = bagian
        elif len(bagian) == 4:
            host, port_s, user, pw = bagian
        else:
            raise ValueError(
                "format proxy salah: pakai user:pass@host:port "
                "atau host:port:user:pass")
    host = host.strip().strip("[]")
    try:
        port = int(port_s)
    except (TypeError, ValueError):
        raise ValueError("format proxy salah: port bukan angka")
    if not host or not (0 < port < 65536):
        raise ValueError("format proxy salah: host/port tidak valid")
    if not re.match(r"^[A-Za-z0-9._-]+$", host):
        raise ValueError("format proxy salah: host tidak valid")
    if (user and not pw) or (pw and not user):
        raise ValueError("format proxy salah: user/password tidak lengkap")
    return {"proxy_scheme": scheme, "proxy_host": host,
            "proxy_port": port, "proxy_user": user, "proxy_pass": pw}


def proxy_format_error(settings):
    """Error format setting proxy tersimpan, atau '' kalau beres.

    Menangkap tempelan kotor lama: host berisi scheme/@/host:port,
    scheme tidak dikenal, port di luar rentang."""
    scheme = str(settings.get("proxy_scheme") or "http").lower()
    if scheme not in ("http", "https", "socks5"):
        return "scheme proxy harus http/https/socks5"
    host = str(settings.get("proxy_host") or "").strip()
    if host and ("://" in host or "@" in host or "/" in host
                 or re.search(r":\d+$", host)):
        return ("host proxy kotor (berisi scheme/@/port) — isi ulang "
                "lewat kotak Proxy lengkap di Setting")
    if host and not re.match(r"^[A-Za-z0-9._-]+$", host):
        return "host proxy tidak valid"
    try:
        port = int(settings.get("proxy_port") or 0)
    except (TypeError, ValueError):
        return "port proxy bukan angka"
    if host and not (0 < port < 65536):
        return "port proxy di luar rentang 1-65535"
    return ""


def proxy_url(settings, nama=None, salt=0):
    """URL proxy rotate / None. Mengandung password: jangan dilog.

    Format Steel: proxyUrl scheme://user:pass@host:port, auth di
    dalam URL (bukan field terpisah). TANPA sessid/sessttl: mode
    rotate, tiap session baru IP berganti dari provider. Parameter
    nama/salt dipertahankan untuk kompatibilitas pemanggil saja."""
    if not settings.get("proxy_on") or proxy_format_error(settings):
        return None
    host = _clean(settings.get("proxy_host"))
    user = _clean(settings.get("proxy_user"))
    pw = str(settings.get("proxy_pass") or "").strip()
    scheme = str(settings.get("proxy_scheme") or "http").lower()
    try:
        port = int(settings.get("proxy_port") or 0)
    except (TypeError, ValueError):
        port = 0
    if not host or not user or not pw or not (0 < port < 65536):
        return None
    return (f"{scheme}://{quote(proxy_user_bersih(user), safe=';._-')}"
            f":{quote(pw, safe='')}@{host}:{port}")


def proxy_missing(settings):
    # Proxy OPSIONAL (keputusan Egi 26 Des): default MATI, coba tanpa
    # proxy dulu. Mati = tidak ada yang kurang, session Steel dibuat
    # tanpa proxyUrl. Kalau dinyalakan, wajib lengkap (tidak ada
    # fallback diam-diam ke tanpa proxy saat setting nyala tapi rusak).
    if not settings.get("proxy_on"):
        return []
    kurang = []
    err = proxy_format_error(settings)
    if err:
        kurang.append(err)
    if not _clean(settings.get("proxy_host")):
        kurang.append("host proxy kosong")
    if not _clean(settings.get("proxy_user")):
        kurang.append("username proxy kosong")
    if not str(settings.get("proxy_pass") or "").strip():
        kurang.append("password proxy belum tersimpan")
    return kurang


def classify_proxy_error(teks, status_code=None):
    """Klasifikasi error proxy ringkas, tanpa kredensial."""
    t = str(teks or "").lower()
    if status_code == 407 or "407" in t or "proxy authentication" in t:
        return "auth proxy gagal (407): user/password salah atau expired"
    if "err_tunnel_connection_failed" in t or "tunnel" in t:
        return "tunnel proxy gagal (ERR_TUNNEL_CONNECTION_FAILED)"
    if "err_connection_closed" in t or "connection closed" in t \
            or "remote end closed" in t or "connection reset" in t:
        return "koneksi proxy ditutup (ERR_CONNECTION_CLOSED)"
    if "timed out" in t or "timeout" in t:
        return "proxy timeout: server lambat/mati atau port salah"
    if "name_not_resolved" in t or "name resolution" in t \
            or "nodename" in t or "getaddrinfo" in t:
        return "DNS proxy gagal: host proxy tidak ketemu"
    if "connection refused" in t or "err_connection_refused" in t:
        return "proxy menolak koneksi: port salah / proxy mati"
    if "socks" in t:
        return "proxy socks5 gagal: cek scheme socks5 + dukungan socks"
    return "proxy gagal: " + redact_secret(str(teks or ""))[:120]


# ---------- cap / jeda ----------
BLOCK_UNCERTAIN_DETIK = 7 * 86400   # klik mungkin terjadi: jangan ulang
BLOCK_CLAIMED_DETIK = 2 * 3600      # anti-rebutan claim/submit
BLOCK_GAGAL_DETIK = 2 * 3600        # target blank/private/dll
BLOCK_PENUH_DETIK = 600             # SLOTS_TAKEN/TASK_IN_PROGRESS
BLOCK_GONE_DETIK = 7 * 86400        # target IG_ACCOUNT_GONE
START_BACKOFF = (60, 120, 300, 600) # Too many requests pr.social
PROXY_JEDA_DETIK = 20 * 60          # proxy gagal -> jeda akun


def istirahat_proxy(a):
    """True kalau rest_until akun ini sisa jeda PROXY GAGAL lama.

    Bukan jeda lain: 429/please wait/MACET/koneksi IG tanpa proxy
    tetap dihormati walau proxy mati."""
    info = str(a.get("rest_info") or "").strip().lower()
    if "tanpa proxy" in info:
        return False
    return info.startswith("proxy") or "proxy gagal" in info \
        or "proxy wajib" in info


def bersihkan_sisa_proxy(a):
    """Bersihkan sisa jeda/label PROXY GAGAL lama. True kalau berubah.

    Dipanggil saat proxy MATI: istirahat proxy lama tidak boleh
    menahan akun (worker tidur di gerbang rest_until sebelum sempat
    cek proxy, jadi clear di cek_proxy_akun saja tidak pernah
    tercapai). Jeda non-proxy (429/MACET/dll) tidak disentuh."""
    berubah = False
    for k, v in (("proxy_until", 0), ("proxy_info", ""),
                 ("proxy_cek_ok", None), ("proxy_cek_time", 0),
                 ("proxy_cek_error", ""), ("proxy_ip", "")):
        if a.get(k) != v:
            a[k] = v
            berubah = True
    if istirahat_proxy(a) and (a.get("rest_until") or a.get("rest_info")):
        a["rest_until"] = 0
        a["rest_info"] = ""
        berubah = True
    return berubah
MACET_BATAS = 3                     # MACET beruntun -> jeda akun
MACET_JEDA_DETIK = 30 * 60
CIRCUIT_BATAS = 20                  # error start beruntun -> pause global
CIRCUIT_JEDA_DETIK = 5 * 60


def clean_history(history, now=None):
    """Timestamp cap valid saja: detik, bukan ms, bukan masa depan."""
    now = time.time() if now is None else now
    out = []
    for t in history or []:
        try:
            t = float(t)
        except (TypeError, ValueError):
            continue
        if t > 1e12:        # milidetik dari panel lama
            t /= 1000
        if 0 <= now - t < 86400:
            out.append(t)
    return sorted(out)


def cap_wait(history, now, max_jam=10, max_hari=240):
    max_jam = max(1, min(10, int(max_jam or 10)))
    max_hari = max(1, min(240, int(max_hari or 240)))
    hari = clean_history(history, now)
    if len(hari) >= max_hari:
        # tunggu sampai entri ke-max_hari dari belakang kedaluwarsa
        return "hari", max(1, int(hari[-max_hari] + 86400 - now))
    jam = [t for t in hari if now - t < 3600]
    if len(jam) < max_jam:
        return "ok", 0
    return "jam", max(1, int(jam[-max_jam] + 3600 - now))


def block_task(a, tid, detik, now=None):
    if tid in (None, ""):
        return
    now = time.time() if now is None else now
    blocked = a.setdefault("blocked_tasks", {})
    if not isinstance(blocked, dict):
        blocked = a["blocked_tasks"] = {}
    blocked[str(tid)] = max(float(blocked.get(str(tid)) or 0), now + detik)


def blocked_ids(a, now=None):
    now = time.time() if now is None else now
    blocked = a.get("blocked_tasks")
    if not isinstance(blocked, dict):
        a["blocked_tasks"] = {}
        return set()
    hidup = {}
    for tid, sampai in blocked.items():
        try:
            sampai = float(sampai)
        except (TypeError, ValueError):
            continue
        if sampai > now:
            hidup[str(tid)] = sampai
    a["blocked_tasks"] = hidup
    out = set()
    for tid in hidup:
        out.add(tid)
        try:
            out.add(int(tid))
        except ValueError:
            pass
    return out


def clear_pending_lama(a, now=None):
    """Pending lama dibersihkan; tugasnya diblokir, akun lanjut lain.

    Uncertain/sudah klik diblokir 7 hari (tidak diklik ulang), belum
    klik 2 jam. Mengembalikan dict pending lama atau None.
    """
    pend = a.get("pending")
    if not isinstance(pend, dict) or not pend.get("task_id"):
        a["pending"] = None
        return None
    detik = (BLOCK_UNCERTAIN_DETIK if pend.get("uncertain")
             or pend.get("clicked") else BLOCK_CLAIMED_DETIK)
    block_task(a, pend["task_id"], detik, now)
    a["pending"] = None
    return pend


def prune_queue(a, now=None):
    """Q = tugas submitted nunggu review, BUKAN antrean belum
    dikerjakan. Entri >2 jam dibuang supaya angka Q tidak basi
    numpuk 16-18 selamanya padahal follow hari ini 0 (26 Des).
    Entri lama tanpa timestamp distempel sekali, sesudah itu
    ikut kedaluwarsa normal (tidak hidup lagi tiap restart)."""
    now = time.time() if now is None else now
    ts = a.get("queue_ts")
    if not isinstance(ts, dict):
        ts = {}
    sisa, ts_baru = [], {}
    for tid in a.get("queue") or []:
        try:
            t = float(ts.get(str(tid)) or 0)
        except (TypeError, ValueError):
            t = 0
        if not t or t > now:
            t = now
        if now - t < QUEUE_TTL_DETIK and tid not in sisa:
            sisa.append(tid)
            ts_baru[str(tid)] = t
    a["queue"] = sisa[-100:]
    a["queue_ts"] = {str(t): ts_baru[str(t)] for t in a["queue"]}
    return a["queue"]


def normalize_account(a, now=None):
    """Migrasi state lama: pending awet -> blokir berjangka."""
    now = time.time() if now is None else now
    # Full cookie IG tersimpan: bersihkan ke format Playwright,
    # sessionid ikut dari cookie itu kalau field lama kosong.
    if a.get("ig_cookies"):
        a["ig_cookies"] = parse_ig_cookies(a["ig_cookies"])
        sid = next((c["value"] for c in a["ig_cookies"]
                    if c["name"] == "sessionid"), "")
        if sid and not a.get("sessionid"):
            a["sessionid"] = sid
    else:
        a["ig_cookies"] = []
    if not isinstance(a.get("ig_cookie_profiles"), dict):
        a["ig_cookie_profiles"] = {}
    a["history"] = clean_history(a.get("history"), now)
    blocked_ids(a, now)
    # JANGAN blokir ulang claimed/queue tiap load/restart: blokir
    # aslinya sudah tercatat berjangka di blocked_tasks saat
    # claim/sukses. Blokir ulang memperpanjang 2 jam terus tiap
    # panel update/restart (sering 26 Des) sampai daftar tugas
    # habis dan follow 0. Claimed lama dibuang, Q diprune TTL.
    a["claimed"] = []
    prune_queue(a, now)
    return clear_pending_lama(a, now)


def jeda_wait(last_action, now, jeda_menit=6):
    if not last_action:
        return 0
    return max(0, int(last_action + jeda_menit * 60 - now))


PARALEL_MAKS = 50


def clamp_paralel(v):
    """Paralel maks 50 (keputusan Egi); >50 ter-clamp ke 50."""
    try:
        return max(1, min(PARALEL_MAKS, int(v)))
    except (TypeError, ValueError):
        return 50


def steel_keys(settings):
    """Stok API key Steel: list baru + key lama, unik, urutan tetap."""
    raw = (settings or {}).get("steel_api_keys") or []
    if isinstance(raw, str):
        raw = raw.replace(",", "\n").splitlines()
    keys = []
    for k in list(raw) + [(settings or {}).get("steel_api_key")]:
        k = str(k or "").strip()
        if k and k not in keys:
            keys.append(k)
    return keys


def steel_key_id(api_key):
    return hashlib.sha256(str(api_key or "").encode()).hexdigest()[:12]


# ---------- klasifikasi halaman IG (sederhana) ----------
_SUSPEND = re.compile(
    r"challenge_required|checkpoint|account_disabled|suspended_account"
    r"|we suspended your account|your account has been suspended"
    r"|account (?:was |has been )?(?:suspended|disabled)"
    r"|we disabled your account|your account was disabled"
    r"|confirm it'?s you|verify your identity|unusual activity"
    r"|akun.{0,30}(?:ditangguhkan|dinonaktifkan)"
    r"|aktivitas tidak biasa|konfirmasi bahwa ini kamu", re.I)
_FEEDBACK = re.compile(
    r"feedback_required|growth_friction_dialog|action blocked"
    r"|temporarily blocked|try again later|we restrict certain activity"
    r"|tindakan diblokir|diblokir sementara|coba lagi nanti"
    r"|kami membatasi aktivitas", re.I)
_RATE = re.compile(r"too many requests|\b429\b|rate.?limit", re.I)
_WAIT = re.compile(r"please wait|wait a few minutes|tunggu beberapa menit", re.I)
_LOGIN = re.compile(
    r"login_required|log in to instagram|masuk ke instagram"
    r"|log in or sign up|login or sign up", re.I)
_LOGIN_TOMBOL = re.compile(r"\blog ?in\b|\bmasuk\b", re.I)
_SIGNUP_TOMBOL = re.compile(r"\bsign ?up\b|\bdaftar\b", re.I)
_PROXY_FAIL = re.compile(
    r"err_tunnel_connection_failed|err_proxy|proxy.*(?:failed|error)"
    r"|net::err_(?:connection|name_not_resolved|timed_out)", re.I)
_PRIVATE = re.compile(
    r"this account is private|account is private|akun ini privat"
    r"|this is a private account|private account", re.I)
_NOT_FOUND = re.compile(
    r"this page (?:isn.t|is not) available|sorry,? this page"
    r"|page not found|user not found|account (?:was )?not found"
    r"|halaman (?:ini )?tidak tersedia|pengguna tidak ditemukan"
    r"|akun tidak ditemukan|konten tidak tersedia", re.I)
_SECRET_LOG = [
    (re.compile(r"(sessionid\s*[:=]\s*)\S+", re.I), r"\1•••"),
    (re.compile(r"\b\d{5,}%3A[A-Za-z0-9_\-]{8,}(?:%3A\d+)?(?:%3A[A-Za-z0-9_\-]{8,})?", re.I), "•••sessionid•••"),
    (re.compile(r"\b\d{5,}:[A-Za-z0-9_\-]{8,}:\d+:[A-Za-z0-9_\-]{8,}"), "•••sessionid•••"),
    (re.compile(r"((?:token|kd|api[_ -]?key|password|cookie)\s*[:=]\s*)\S+", re.I), r"\1•••"),
    (re.compile(r"((?:csrftoken|ds_user_id|mid|ig_did|datr|rur|ig_nrcb|wd)\s*[:=]\s*)\S+", re.I), r"\1•••"),
    (re.compile(r"((?:https?|socks5)://[^:/\s]+:)[^@/\s]+@"), r"\1•••@"),
]


def redact_secret(teks):
    """Masker secret sebelum log/status tampil. Sessionid tidak pernah utuh."""
    out = str(teks or "")
    for pola, ganti in _SECRET_LOG:
        out = pola.sub(ganti, out)
    return out


def classify_page(text, url=""):
    """-> suspend|feedback|rate_limit|please_wait|login|proxy_failed|private|not_found|blank|ok"""
    teks = f"{url or ''}\n{text or ''}"
    if re.search(r"/challenge/|/accounts/suspended|checkpoint", url or "", re.I):
        return "suspend"
    if _SUSPEND.search(teks):
        return "suspend"
    if _FEEDBACK.search(teks):
        return "feedback"
    if _RATE.search(teks):
        return "rate_limit"
    if _WAIT.search(teks):
        return "please_wait"
    if re.search(r"/accounts/login", url or "") or _LOGIN.search(teks):
        return "login"
    # Halaman login IG tampil sebagai tombol "Open Instagram /
    # Log in / Sign up" (log live 26 Des: tombol follow tidak
    # ketemu, tombol terlihat open instagram,log in,sign up) —
    # itu LOGOUT, bukan MACET. Kombinasi dua tombol ini tidak
    # tampil di halaman profil yang sudah login.
    if re.search(r"log ?in with facebook",teks,re.I) or (_LOGIN_TOMBOL.search(teks) and _SIGNUP_TOMBOL.search(teks)):
        return "login"
    if re.search(r"open instagram", teks, re.I) and (
            _LOGIN_TOMBOL.search(teks) or _SIGNUP_TOMBOL.search(teks)):
        return "login"
    if _PROXY_FAIL.search(teks):
        return "proxy_failed"
    if _NOT_FOUND.search(teks):
        return "not_found"
    if _PRIVATE.search(teks):
        return "private"
    if not str(text or "").strip():
        return "blank"
    return "ok"


def feedback_cooldown(count, jam=24):
    return min(7 * 86400, int(jam or 24) * 3600 * max(1, int(count or 1)))


# ---------- cookie / tugas pr.social ----------
def parse_cookie(teks):
    cookies, teks = {}, str(teks or "").strip()
    if not teks:
        return cookies
    try:
        data = json.loads(teks)
        if isinstance(data, list):
            for item in data:
                if isinstance(item, dict) and item.get("name"):
                    cookies[str(item["name"])] = str(item.get("value", ""))
            if cookies:
                return cookies
        if isinstance(data, dict):
            return {str(k): str(v) for k, v in data.items()}
    except Exception:
        pass
    for pasangan in teks.replace("\n", ";").split(";"):
        if "=" in pasangan:
            k, v = pasangan.split("=", 1)
            cookies[k.strip()] = v.strip()
    return cookies


def parse_pr_cookie(teks):
    c = parse_cookie(teks)
    return {"cookie_door": c.get("door") or "new",
            "cookie_token": c.get("token") or "",
            "cookie_kd": c.get("kd") or ""}


def left_ok(row):
    try:
        return float(row.get("left")) > MIN_LEFT
    except (TypeError, ValueError, AttributeError):
        return False


_TASK_ALIAS = {
    "follow": "follow", "follow_user": "follow",
    "user_follow": "follow", "follow_account": "follow",
    "like": "like", "like_post": "like", "post_like": "like",
    "media_like": "like", "like_media": "like",
}


def task_action(row, bawaan):
    """Hanya follow/like valid. Jenis lain / mismatch endpoint = None.

    Endpoint list sudah difilter action=follow|like, jadi row tanpa
    field action diterima sebagai bawaan. Kalau row menyebut jenis
    eksplisit (action/type/task_type/kind/action_type), jenis itu
    harus follow/like DAN sama dengan endpoint-nya; comment/share/
    view/subscribe/dll selalu di-skip, tidak pernah di-claim.
    """
    if not isinstance(row, dict) or bawaan not in ("follow", "like"):
        return None
    for f in ("net", "network", "platform", "social_network"):
        v = str(row.get(f) or "").strip().lower()
        if v and v not in ("instagram", "ig", "insta"):
            return None
    eksplisit = []
    for f in ("action", "type", "task_type", "kind", "action_type"):
        v = row.get(f)
        if isinstance(v, dict):
            v = v.get("name") or v.get("type") or v.get("action")
        v = re.sub(r"[\s-]+", "_", str(v or "").strip().lower())
        if v:
            eksplisit.append(v)
    if not eksplisit:
        return bawaan
    hasil = {_TASK_ALIAS.get(v) for v in eksplisit}
    if hasil != {bawaan}:
        return None
    return bawaan


def merge_tasks(follow_rows, like_rows):
    out, seen = [], set()
    for rows, bawaan in ((follow_rows, "follow"), (like_rows, "like")):
        for row in rows or []:
            if not isinstance(row, dict):
                continue
            act = task_action(row, bawaan)
            if not act:
                continue
            rid = row.get("id") or 0
            if rid and rid in seen:
                continue
            if rid:
                seen.add(rid)
            out.append({"row": row, "action": act})
    def reward(t):
        try:
            return float(t["row"].get("reward") or 0)
        except (TypeError, ValueError):
            return 0.0
    out.sort(key=lambda t: -reward(t))
    return out


_LIKE_URL = re.compile(r"instagram\.com/(?:p|reel|reels|tv)/([A-Za-z0-9_-]+)")


def parse_like_target(row):
    if not isinstance(row, dict):
        return None
    cands = []
    for f in ("target", "url", "link", "media_url", "post_url", "href",
              "shortcode", "media_code", "code"):
        v = row.get(f)
        if isinstance(v, str) and v.strip():
            cands.append((f, v.strip()))
    for v in row.values():
        if isinstance(v, dict):
            for f in ("target", "url", "link", "shortcode", "code"):
                if isinstance(v.get(f), str) and v[f].strip():
                    cands.append((f, v[f].strip()))
    for _f, c in cands:
        m = _LIKE_URL.search(c)
        if m:
            return f"https://www.instagram.com/p/{m.group(1)}/"
    for f, c in cands:
        if f in ("shortcode", "media_code", "code") and \
                re.match(r"^[A-Za-z0-9_-]{5,30}$", c):
            return f"https://www.instagram.com/p/{c}/"
    return None


def follow_target(row):
    t = str((row or {}).get("target") or "").strip().lstrip("@")
    t = re.sub(r"^https?://(www\.)?instagram\.com/", "", t).strip("/")
    return t if re.match(r"^[A-Za-z0-9._]{1,30}$", t) else ""


def parse_cooldown_wait(r, default=360):
    for k in ("wait_sec", "cooldown_sec", "retry_after_sec", "seconds",
              "wait", "cooldown", "retry_after"):
        try:
            v = float((r or {}).get(k) or 0)
        except (TypeError, ValueError):
            continue
        if v > 10000:
            v = v / 1000
        if v > 0:
            return max(35, int(v) + 5)
    return max(35, int(default) + 5)


# ---------- auto WD (sederhana) ----------
_WALLET_RE = re.compile(r"^0x[0-9a-fA-F]{40}$")


def wallet_valid(s):
    return bool(_WALLET_RE.match(_clean(s)))


def mask_wallet(s):
    w = _clean(s)
    return ("..." + w[-6:]) if len(w) >= 6 else ""


def wd_amount(balance):
    try:
        bal = float(balance)
    except (TypeError, ValueError):
        return None
    if bal <= WD_MIN:
        return None
    amount = math.floor((bal + 1e-9) * 100) / 100
    return amount if amount >= WD_MIN else None


def cabinet_wallet_info(r):
    r = r if isinstance(r, dict) else {}
    wd = r.get("withdraw") or {}
    addr = ((wd.get("addresses") or {}).get("usdt_bep20") or {})
    wallet = _clean(addr.get("address")
                    or (wd.get("last") or {}).get("usdt_bep20"))
    try:
        bal = float(r.get("balance"))
    except (TypeError, ValueError):
        bal = None
    blocked = ""
    if r.get("restricted"):
        blocked = "akun dibatasi (restricted)"
    elif wd.get("paused"):
        blocked = "withdraw lagi di-pause pr.social"
    elif wd.get("problem"):
        blocked = f"withdraw bermasalah: {str(wd['problem'])[:80]}"
    else:
        email = wd.get("email") or {}
        if email.get("required") and not email.get("verified"):
            blocked = "email belum terverifikasi"
    return {"balance": bal, "wallet": wallet, "blocked": blocked}


# ---------- Steel payload ----------
def normalize_sessionid(raw):
    """Bersihkan sessionid tempelan: buang label sessionid=, kutip,
    spasi, dan cookie lain sesudah ';'. Nilai %3A dipertahankan
    (bentuk cookie IG di browser memang ter-encode)."""
    v = str(raw or "").strip().strip('"').strip("'")
    m = re.search(r"sessionid\s*=\s*([^;\s]+)", v, re.I)
    if m:
        v = m.group(1)
    return v.split(";")[0].strip().strip('"').strip("'")


def _ig_domain_ok(domain):
    d = str(domain or "").strip().lower().lstrip(".")
    return not d or d == "instagram.com" or d.endswith(".instagram.com")


def parse_ig_cookies(raw):
    """Parse FULL cookie IG -> list format Playwright add_cookies.

    Terima export cookie-editor JSON (list {name,value,domain,path,
    secure,httpOnly,sameSite,expirationDate}), dict {"cookies":[...]},
    dict nama->nilai, list tersimpan panel, atau header "a=b; c=d".
    Hanya domain instagram.com; domain kosong = .instagram.com.
    Semua cookie dipertahankan (sessionid, ds_user_id, csrftoken,
    mid, ig_did, datr, rur, dll) — bukan sessionid doang, supaya
    device/session IG konsisten di profile Steel tetap. Cookie
    kedaluwarsa dibuang; dedupe nama+domain+path (terakhir menang).
    """
    items = []
    if isinstance(raw, (list, tuple)):
        items = list(raw)
    elif isinstance(raw, dict):
        if isinstance(raw.get("cookies"), list):
            items = raw["cookies"]
        else:
            items = [{"name": k, "value": v} for k, v in raw.items()]
    elif isinstance(raw, str) and raw.strip():
        teks = raw.strip()
        try:
            return parse_ig_cookies(json.loads(teks))
        except Exception:
            items = [{"name": k.strip(), "value": v.strip()}
                     for k, v in (p.split("=", 1) for p in
                                  teks.replace("\n", ";").split(";")
                                  if "=" in p)]
    out, posisi = [], {}
    now = time.time()
    for item in items:
        if not isinstance(item, dict):
            continue
        nama = str(item.get("name") or "").strip()
        nilai = item.get("value")
        if not nama or nilai is None or str(nilai) == "":
            continue
        domain = str(item.get("domain") or ".instagram.com").strip()
        if not _ig_domain_ok(domain):
            continue
        if not domain.startswith("."):
            domain = "." + domain.lstrip(".")
            if domain == ".www.instagram.com":
                domain = ".instagram.com"
        path = str(item.get("path") or "/")
        if not path.startswith("/"):
            path = "/" + path
        cookie = {"name": nama, "value": str(nilai),
                  "domain": domain, "path": path,
                  "secure": bool(item.get("secure", True)),
                  "httpOnly": bool(item.get("httpOnly",
                                            item.get("http_only", False)))}
        ss = str(item.get("sameSite") or item.get("same_site")
                 or "").strip().lower().replace("-", "_")
        ss = {"lax": "Lax", "strict": "Strict", "none": "None",
              "no_restriction": "None", "unspecified": ""}.get(ss, "")
        if ss:
            cookie["sameSite"] = ss
            if ss == "None":
                cookie["secure"] = True
        exp = item.get("expires", item.get("expirationDate",
                                           item.get("expiry")))
        try:
            exp = float(exp) if exp not in (None, "", -1) else 0
        except (TypeError, ValueError):
            exp = 0
        if exp > 1e12:      # milidetik -> detik
            exp = exp / 1000
        if exp:
            if exp <= now:
                continue    # sudah kedaluwarsa, jangan inject
            cookie["expires"] = exp
        kunci = (nama, domain, path)
        if kunci in posisi:
            out[posisi[kunci]] = cookie
        else:
            posisi[kunci] = len(out)
            out.append(cookie)
    return out


def ig_cookies(account):
    """Cookie IG untuk injeksi Playwright ke profile Steel tetap.

    Full cookie JSON tersimpan = SEMUA cookie itu. Tanpa full
    cookie, fallback lama sessionid + ds_user_id. ds_user_id
    ditambah dari prefix sessionid kalau full cookie tidak punya.
    Nilai tidak pernah dilog (nama saja)."""
    cookies = parse_ig_cookies((account or {}).get("ig_cookies"))
    sid = normalize_sessionid((account or {}).get("sessionid"))
    ada = {c["name"] for c in cookies}
    if sid and "sessionid" not in ada:
        cookies.insert(0, {"name": "sessionid", "value": sid,
                           "domain": ".instagram.com", "path": "/",
                           "secure": True, "httpOnly": True})
        ada.add("sessionid")
    elif sid:
        # Field sessionid lebih baru dari full cookie lama: pakai itu.
        for c in cookies:
            if c["name"] == "sessionid" and c["value"] != sid:
                c["value"] = sid
    sid_final = next((c["value"] for c in cookies
                      if c["name"] == "sessionid"), "")
    ds = ds_user_id_from_sessionid(sid_final)
    if ds and "ds_user_id" not in ada:
        cookies.append({"name": "ds_user_id", "value": ds,
                        "domain": ".instagram.com", "path": "/",
                        "secure": True})
    return cookies


def ig_cookie_fingerprint(account):
    """Sidik jari set cookie IG (tanpa nilai di log/status).

    Dipakai menandai profile Steel mana yang sudah di-inject set
    cookie ini: fingerprint sama + profile sama = jangan reinject.
    Cookie berubah = fingerprint berubah = inject sekali lagi."""
    cookies = ig_cookies(account)
    if not cookies:
        return ""
    bahan = json.dumps(
        sorted((c["name"], c["value"], c["domain"], c["path"])
               for c in cookies), separators=(",", ":"))
    return hashlib.sha256(bahan.encode()).hexdigest()[:24]


def ig_cookie_names(account):
    return sorted({c["name"] for c in ig_cookies(account)})


def steel_payload(account, settings, api_key=""):
    """Body POST /v1/sessions — PERSIS cara lama yang berhasil
    (26 Des 02:32 WIB): hanya persistProfile + timeout 15 menit,
    profileId kalau sudah ada, proxyUrl rotate kalau proxy nyala.
    TANPA userAgent, TANPA dimensions/viewport, TANPA
    sessionContext cookies — tiga tambahan v2 itu yang bikin IG
    tampil halaman login/blank. Cookie di-inject Playwright
    sesudah connect (steel_browser._inject_cookies), UA/viewport
    bawaan Steel apa adanya. profileId dipilih per API key dari
    state lokal (profile org key lain = expired), bentuk payload
    ke Steel tetap sama seperti lama."""
    body = {"persistProfile": True, "timeout": STEEL_TIMEOUT_MS}
    profiles = account.get("steel_profiles") or {}
    profile = profiles.get(steel_key_id(api_key)) if api_key else ""
    if profile and str(profile).startswith("pending:"):
        profile = ""    # marker recover, bukan profileId asli
    if not profile and not profiles:
        profile = account.get("steel_profile_id") or ""
        if str(profile).startswith("pending:"):
            profile = ""
    if profile:
        body["profileId"] = profile
    url = proxy_url(settings, account.get("nama"),
                    account.get("proxy_salt") or 0)
    if url:
        body["proxyUrl"] = url
    return body

def ds_user_id_from_sessionid(sessionid):
    awal = unquote(str(sessionid or "")).split(":")[0].strip()
    return awal if awal.isdigit() else ""


def account_tab(a, now=None):
    now = time.time() if now is None else now
    if a.get("suspend_parked"):
        return "suspend"
    # LOGOUT: halaman login IG / sesi mati (termasuk state lama
    # sesi_mati sebelum tab ini ada) langsung tab STOP/LOGOUT,
    # tidak nyangkut di tab Akun.
    if a.get("logout_parked") or a.get("sesi_mati"):
        return "logout"
    if (a.get("feedback_until") or 0) > now:
        return "feedback"
    return "akun"


def account_state(a):
    if a.get("logout_parked") or a.get("sesi_mati"):
        return "LOGOUT"
    if not a.get("sessionid") and "sessionid" not in ig_cookie_names(a):
        return "BELUM SESSIONID"
    if not (a.get("cookie_kd") and a.get("cookie_token")):
        return "BELUM COOKIE PR"
    return "LENGKAP"


def public_settings(settings):
    bersih = clean_settings({}, settings)
    out = {k: v for k, v in bersih.items() if k not in _SECRET_KEYS}
    out["steel_api_key_set"] = bool(steel_keys(settings))
    out["steel_api_key_count"] = len(steel_keys(settings))
    out["steel_api_key_needed"] = -(-clamp_paralel(
        settings.get("paralel")) // STEEL_PER_KEY)
    out["proxy_pass_set"] = bool(settings.get("proxy_pass"))
    out["paralel_efektif"] = paralel_efektif(bersih)
    return out


# ---------- store: JSON atomik + .bak, tidak lebih ----------
class Store:
    def __init__(self, data_dir=None):
        self.dir = data_dir or DATA_DIR
        os.makedirs(self.dir, exist_ok=True)
        self.path = os.path.join(self.dir, "state.json")
        self.lock = threading.RLock()
        self.settings = dict(DEFAULT_SETTINGS)
        self.accounts = []
        self.wd_log = []
        self.events = []
        # Blacklist tugas GLOBAL persisten (IG_ACCOUNT_GONE + penuh):
        # disimpan di state.json, tidak hilang saat panel restart.
        self.gone_until = {}
        self.full_until = {}
        self.load()

    def load(self):
        data = None
        for p in (self.path, self.path + ".bak"):
            try:
                with open(p, encoding="utf-8") as f:
                    data = json.load(f)
                break
            except Exception:
                continue
        if not isinstance(data, dict):
            # Instal baru: default sudah proxy mati/stagger15/jeda2/
            # reuse720, migrasi tidak perlu menimpa pilihan pertama Egi.
            self.settings["migrasi_proxy_opsional"] = True
            self.settings["migrasi_session_reuse"] = True
            self.settings["migrasi_pacing_pr"] = True
            return
        if isinstance(data.get("settings"), dict):
            rahasia = {k: data["settings"].get(k) or ""
                       for k in _SECRET_KEYS}
            mentah = data["settings"]
            self.settings = clean_settings(mentah)
            self.settings.update(rahasia)
            # Migrasi sekali (26 Des, keputusan Egi): proxy jadi
            # opsional default MATI + stagger 15 detik jangan
            # serentak. Setting live lama (proxy nyala/stagger 2)
            # diubah sekali; sesudah itu pilihan Egi di Setting
            # (proxy nyala lagi / stagger lain) tetap dihormati.
            if not self.settings.get("migrasi_proxy_opsional"):
                self.settings["proxy_on"] = False
                try:
                    if int(self.settings.get("stagger_detik") or 0) < 15:
                        self.settings["stagger_detik"] = 15
                except (TypeError, ValueError):
                    self.settings["stagger_detik"] = 15
                self.settings["migrasi_proxy_opsional"] = True
            # Migrasi sekali (26 Des, ide Egi): session Steel idle
            # dipakai ulang antar tugas maks 12 menit + jeda follow
            # 2 menit (cap tetap 10/jam, selesai ~20 menit), tanpa
            # proxy + stagger 15 tetap. Setting live lama jeda 6
            # diubah sekali; sesudah itu pilihan Egi dihormati.
            if not self.settings.get("migrasi_session_reuse"):
                self.settings["jeda_menit"] = 2
                self.settings["reuse_session_detik"] = 720
                self.settings["max_jam"] = min(
                    10, int(self.settings.get("max_jam") or 10))
                self.settings["proxy_on"] = False
                try:
                    if int(self.settings.get("stagger_detik") or 0) < 15:
                        self.settings["stagger_detik"] = 15
                except (TypeError, ValueError):
                    self.settings["stagger_detik"] = 15
                self.settings["migrasi_session_reuse"] = True
            # Migrasi sekali (26 Des): pacing POST pr.social 1->4 dtk.
            # Panel lama 11 akun jeda 6mnt tidak kena Too many
            # requests; panel baru 22 akun jeda 2mnt + pacing 1 dtk
            # = start/api-check terlalu rapat dari IP VPS yang sama.
            # 4 dtk = maks 15 POST/mnt, tetap cukup cap 10/jam/akun.
            if not self.settings.get("migrasi_pacing_pr"):
                try:
                    if int(self.settings.get("pacing_global_detik") or 0) < 4:
                        self.settings["pacing_global_detik"] = 4
                except (TypeError, ValueError):
                    self.settings["pacing_global_detik"] = 4
                self.settings["migrasi_pacing_pr"] = True
            # Paralel di atas maks ter-clamp + diperingatkan.
            # Paralel 50 tetap jalan.
            try:
                if int(mentah.get("paralel") or 0) > PARALEL_MAKS:
                    self._peringatan_clamp = (
                        f"Setting lama paralel {mentah.get('paralel')} "
                        f"di-clamp ke {self.settings['paralel']} "
                        f"(maks {PARALEL_MAKS}) demi aman.")
            except (TypeError, ValueError):
                pass
        self.accounts = [a for a in data.get("accounts") or []
                         if isinstance(a, dict) and a.get("nama")]
        # akun lama (versi sebelum audit) mungkin belum punya field baru
        for a in self.accounts:
            for k, v in new_account(a["nama"]).items():
                a.setdefault(k, v)
            if a.get("suspend_recheck_at") and not a.get("suspend_parked"):
                a["suspend_parked"] = True  # parkir lama tetap parkir
            if a.get("sesi_mati") and not a.get("logout_parked"):
                # State lama SESI MATI -> tab STOP/LOGOUT.
                a["logout_parked"] = True
                a["logout_info"] = a.get("logout_info") or (
                    "halaman login IG / sesi mati, perbaiki sessionid")
            normalize_account(a)
            if not self.settings.get("proxy_on"):
                # Proxy mati (termasuk hasil migrasi): sisa istirahat
                # PROXY GAGAL lama dibersihkan sejak load, akun
                # langsung bangun, label kartu tidak PROXY GAGAL.
                bersihkan_sisa_proxy(a)
        self.wd_log = list(data.get("wd_log") or [])[-500:]
        self.events = list(data.get("events") or [])[-int(self.settings.get("batas_log") or 2000):]
        bl = data.get("global_blacklist") or {}
        now = time.time()
        for nama_bl, tujuan in (("gone", self.gone_until),
                                ("full", self.full_until)):
            mentah_bl = bl.get(nama_bl) if isinstance(bl, dict) else None
            if isinstance(mentah_bl, dict):
                for k, v in mentah_bl.items():
                    try:
                        if float(v) > now:
                            tujuan[str(k)] = float(v)
                    except (TypeError, ValueError):
                        continue
        if getattr(self, "_peringatan_clamp", ""):
            self.events.append({
                "time": int(now), "text": self._peringatan_clamp[:300],
                "kategori": "sistem", "akun": "", "count": 1})
            print(self._peringatan_clamp, flush=True)

    def save(self):
        with self.lock:
            tmp = self.path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump({"settings": self.settings,
                           "accounts": self.accounts,
                           "global_blacklist": {
                               "gone": self.gone_until,
                               "full": self.full_until},
                           "wd_log": self.wd_log[-500:],
                           "events": self.events[-int(self.settings.get("batas_log") or 2000):]}, f)
                f.flush()
                os.fsync(f.fileno())
            os.chmod(tmp, 0o600)
            if os.path.exists(self.path):
                try:
                    shutil.copyfile(self.path, self.path + ".bak")
                    os.chmod(self.path + ".bak", 0o600)
                except OSError:
                    pass
            os.replace(tmp, self.path)

    def log(self, teks, kategori="sistem", akun=""):
        teks = redact_secret(teks)
        with self.lock:
            # Log error berulang digrup jadi satu baris + hitungan,
            # bukan ratusan baris sama di Riwayat.
            if kategori == "error" and self.events:
                terakhir = self.events[-1]
                if (terakhir.get("kategori") == "error"
                        and terakhir.get("akun") == akun
                        and terakhir.get("text") == teks[:300]):
                    terakhir["count"] = int(
                        terakhir.get("count") or 1) + 1
                    terakhir["time"] = int(time.time())
                    print(teks, flush=True)
                    return
            self.events.append({"time": int(time.time()),
                                "text": teks[:300],
                                "kategori": kategori, "akun": akun,
                                "count": 1})
            batas = int(self.settings.get("batas_log") or 2000)
            self.events = self.events[-batas:]
        print(teks, flush=True)

    def find(self, nama):
        for a in self.accounts:
            if a["nama"] == nama:
                return a
        return None


def new_account(nama):
    return {"nama": nama, "sessionid": "", "ig_cookies": [],
            "ig_cookie_profiles": {}, "cookie_door": "new",
            "cookie_token": "", "cookie_kd": "", "account_id": 0,
            "steel_profile_id": "", "steel_profiles": {}, "proxy_salt": 0, "ua": "",
            "history": [], "queue": [], "queue_ts": {},
            "claimed": [], "pending": None,
            "blocked_tasks": {},
            "balance": -1, "balance_time": 0, "approved": -1,
            "sesi_mati": False, "feedback_until": 0, "feedback_count": 0,
            "feedback_info": "", "suspend_parked": False,
            "suspend_info": "", "logout_parked": False,
            "logout_info": "", "rest_until": 0, "rest_info": "",
            "last_action": 0, "last_submit": 0, "wd_armed": True,
            "wd_intent": None, "wd_error_time": 0,
            "steel_sessions": 0, "steel_credits": 0.0, "macet_count": 0,
            "proxy_until": 0, "proxy_info": "", "debug_terakhir": "",
            "proxy_cek_ok": None, "proxy_cek_time": 0,
            "proxy_cek_error": "", "proxy_ip": "",
            "steel_last_info": "", "history_aksi": [], "followed": [],
            "kuota": None, "kuota_time": 0, "earn_today": 0.0,
            "earn_date": "", "reward_today": 0.0}


# ---------- klien pr.social ----------
class PrClient:
    def __init__(self, settings=None):
        self.settings = settings if settings is not None else {}
        # Hook pacing GLOBAL dipasang Engine: dipanggil sebelum tiap
        # request pr.social (fetch daftar, start/claim, api-check),
        # jadi 22 worker tidak hammer bersamaan. None = tanpa pacing
        # (test unit klien saja).
        self.pacing = None
        # Cache halaman daftar tugas (45 dtk, bersama semua akun):
        # pencarian dalam s.d. 25 halaman x 22 akun tidak fetch
        # halaman yang sama berulang-ulang. Filter terlarang/left
        # tetap per akun sesudahnya; claim tetap dicek server.
        self._task_cache = {}
        self._task_cache_lock = threading.Lock()
        self._task_fetch_locks = {}  # kunci -> Lock (single-flight)
        self.last_fetch_info = {}

    @property
    def base(self):
        return str(self.settings.get("pr_base_url") or BASE).rstrip("/")

    @property
    def timeout(self):
        try:
            ms = float(self.settings.get("pr_login_timeout_ms") or 90000)
        except (TypeError, ValueError):
            ms = 90000
        return (10, max(5.0, ms / 1000))

    def _headers(self, a, referer="/tasks"):
        return {"accept": "*/*", "content-type": "application/json",
                "origin": self.base, "referer": self.base + referer,
                "user-agent": (str(self.settings.get("pr_ua") or "").strip()
                               or UA_DEFAULT),
                "cookie": f"door={a.get('cookie_door') or 'new'}; "
                          f"token={a.get('cookie_token', '')}; "
                          f"kd={a.get('cookie_kd', '')}"}

    def _get(self, a, path, referer="/tasks"):
        if self.pacing is not None:
            # GET daftar tugas tidak antre pacing (22 akun x s.d. 18
            # request @1 dtk global = antre menit-menitan, status
            # stagger terlihat stuck). Backoff tetap dicek.
            self.pacing(a, kind="get")
        r = requests.get(self.base + path,
                         headers=self._headers(a, referer),
                         timeout=self.timeout)
        try:
            return r.json()
        except Exception:
            raise Exception(f"pr.social HTTP {r.status_code} bukan JSON")

    def _post(self, a, path, body=None, referer="/tasks"):
        if self.pacing is not None:
            self.pacing(a, kind="post")
        r = requests.post(self.base + path,
                          headers=self._headers(a, referer),
                          json=body or {}, timeout=self.timeout)
        try:
            return r.json()
        except Exception:
            raise Exception(f"pr.social HTTP {r.status_code} bukan JSON")

    def fetch_profile(self, a):
        r = self._get(a, "/api/cabinet/profile")
        accounts = r.get("accounts") or []
        if not accounts:
            raise Exception("profile pr.social kosong (cookie mati?)")
        a["account_id"] = accounts[0].get("id") or 0
        stats = r.get("stats") or {}
        if "approved" in stats:
            a["approved"] = stats["approved"]
        return a["account_id"]

    def _task_rows(self, a, action, page):
        kunci = (action, page)
        # Single-flight: cache kedaluwarsa + 22 akun fetch halaman
        # sama bersamaan = stampede GET ke pr.social (Too many
        # requests). Satu akun fetch, yang lain tunggu lalu pakai
        # cache yang sama.
        with self._task_cache_lock:
            lock = self._task_fetch_locks.setdefault(
                kunci, threading.Lock())
        with lock:
            now = time.time()
            with self._task_cache_lock:
                entri = self._task_cache.get(kunci)
                if entri and now - entri[0] < TASK_PAGE_CACHE_DETIK:
                    return list(entri[1])
            r = self._get(
                a, f"/api/cabinet/tasks/list?sort=reward&p={page}"
                   f"&net=instagram&action={action}")
            rows = ((r.get("list") or {}).get("rows")) or []
            if not isinstance(rows, list):
                rows = []
            rows = [x for x in rows if isinstance(x, dict)]
            with self._task_cache_lock:
                self._task_cache[kunci] = (time.time(), list(rows))
            return rows

    def fetch_tasks(self, a, terlarang):
        """Tugas bersih left>500, cari dalam s.d. MAX_TASK_PAGE.

        Dulu berhenti di 9 halaman: halaman awal habis oleh tugas
        left<=500 / sudah dikerjakan akun ini, akun muter "tidak
        ada tugas tersisa >500" dan follow 0 walau Q numpuk.
        Sekarang lanjut halaman berikutnya selama masih ada baris
        BARU (id belum terlihat); halaman mengulang/kosong = stop.
        Alasan kosong dicatat di last_fetch_info buat status kartu.
        """
        follow, like, gagal, bersih = [], [], None, []
        terlihat = set()
        info = {"halaman": 0, "baris": 0, "left_kecil": 0,
                "terlarang": 0, "target_invalid": 0}
        for page in range(1, MAX_TASK_PAGE + 1):
            baru = 0
            jenis = self.settings.get("jenis_tugas") or "semua"
            pasangan = [x for x in (("follow", follow), ("like", like))
                        if jenis == "semua" or jenis == x[0]]
            for action, acc in pasangan:
                try:
                    rows = self._task_rows(a, action, page)
                    for row in rows:
                        rid = row.get("id")
                        if rid is not None and rid not in terlihat:
                            terlihat.add(rid)
                            baru += 1
                    acc.extend(rows)
                except Exception as e:
                    gagal = gagal or e
            info["halaman"] = page
            bersih = []
            info.update(baris=0, left_kecil=0, terlarang=0,
                        target_invalid=0)
            for t in merge_tasks(follow, like):
                row = t["row"]
                info["baris"] += 1
                if row.get("id") in terlarang:
                    info["terlarang"] += 1
                    continue
                if not left_ok(row):
                    info["left_kecil"] += 1
                    continue
                if t["action"] == "like" and not parse_like_target(row):
                    info["target_invalid"] += 1
                    continue
                if t["action"] == "follow" and not follow_target(row):
                    info["target_invalid"] += 1
                    continue
                bersih.append(t)
            # Lewat 9 halaman cukup 1 tugas bersih: jangan fetch
            # terus cuma buat mengumpulkan 5 alternatif.
            if len(bersih) >= 5 or baru == 0 or (bersih and page >= 9):
                break
        self.last_fetch_info = info
        if not bersih and gagal and not (follow or like):
            raise gagal
        return bersih

    def fetch_wallet(self, a, paksa=False):
        # Jangan fetch wallet tiap tugas sukses (22 akun = banjir
        # GET). Saldo <2 menit lalu cukup; WD/manual paksa=True.
        if not paksa and time.time() - float(
                a.get("balance_time") or 0) < 120 \
                and (a.get("balance") or -1) >= 0:
            return {"balance": a.get("balance"), "wallet": "",
                    "blocked": ""}
        r = self._get(a, "/api/cabinet/wallet", referer="/wallet")
        if not r.get("ok"):
            raise Exception("cabinet/wallet ditolak: "
                            + str(r.get("code") or r.get("error")
                                  or "tidak ok")[:80])
        info = cabinet_wallet_info(r)
        if info["balance"] is not None:
            catat_saldo(a, info["balance"], self.settings)
        return info


def _session_idle_info(nama):
    try:
        import steel_browser
        return steel_browser.pooled_info(nama)
    except Exception:
        return None


# ---------- engine / worker ----------
class Engine:
    def __init__(self, store=None, wd_loop=True):
        self.store = store or Store()
        self.pr = PrClient(self.store.settings)
        self.lock = threading.Lock()
        self.running = {}       # nama -> Event stop
        self.desired = set()    # akun yang user mau jalan (auto-restart)
        self._unfollow_hari = ""
        self.status = {}
        self.inflight = {}
        # Blacklist global PERSISTEN milik Store (state.json):
        # referensi sama, mutasi di sini ikut tersimpan saat save().
        self.full_until = self.store.full_until
        self.gone_until = self.store.gone_until
        self.start_backoff_until = 0.0
        self.start_backoff_level = 0
        self.start_backoff_logged_until = 0.0
        # Pacing global fetch+start + circuit breaker start error.
        self._pace_lock = threading.Lock()
        self._pace_next = 0.0
        self._pace_stop = {}    # thread id -> Event stop worker
        self.circuit_until = 0.0
        self._start_error_beruntun = 0
        self.pr.pacing = self._pace_global
        self.semaphore = threading.Semaphore(
            paralel_efektif(self.store.settings))
        self.key_lock = threading.Lock()
        self.key_load = {}
        # Reservasi slot API key per akun selama session Steel idle
        # dipakai ulang (maks 12 menit): session idle tetap makan
        # 1 dari 10 browser/key, jadi slot tidak dilepas antar tugas.
        self._key_reservasi = {}
        self._key_habis = set()       # kid kredit habis, skip rotate
        self._key_penuh_until = {}    # kid -> penuh sementara
        self.wd_lock = threading.Lock()
        self.bersihkan_sisa_proxy_semua()
        if wd_loop:
            threading.Thread(target=self._wd_loop, daemon=True).start()
            threading.Thread(target=self._unfollow_loop, daemon=True).start()
            if self.store.settings.get("auto_start"):
                threading.Timer(2, self._auto_start).start()

    def bersihkan_sisa_proxy_semua(self, simpan=True):
        """Proxy MATI: clear sisa istirahat/label proxy semua akun.

        Return jumlah akun yang dibersihkan. Worker yang sedang
        tidur istirahat proxy bangun lewat wake_check di _worker
        (poll 0,5 detik), tidak menunggu sisa jeda habis."""
        if self.store.settings.get("proxy_on"):
            return 0
        n = sum(1 for a in self.store.accounts
                if bersihkan_sisa_proxy(a))
        if n and simpan:
            self.store.save()
            self.store.log(
                f"Proxy MATI: sisa istirahat PROXY GAGAL lama "
                f"{n} akun dibersihkan, akun bangun tanpa proxy.")
        return n

    def refresh_semaphore(self):
        # Semaphore baru hanya untuk aksi berikutnya; yang sedang jalan
        # tetap melepas semaphore lamanya lewat referensi lokal.
        # Setting disimpan = stok key mungkin diganti/ditambah:
        # tandai kredit habis/penuh dibersihkan, dicoba lagi.
        self._key_habis = set()
        self._key_penuh_until = {}
        self.semaphore = threading.Semaphore(
            paralel_efektif(self.store.settings))

    def acquire_key(self, stop=None, exclude=None):
        """Rotate otomatis: key paling longgar, maks 10 browser/key,
        skip key kredit habis / exclude (sudah dicoba tugas ini).
        Semua penuh = tunggu slot bebas (tugas belum di-claim).
        "" = tidak ada key layak, None = STOP."""
        exclude = set(exclude or ())
        while stop is None or not stop.is_set():
            keys = steel_keys(self.store.settings)
            if not keys:
                return ""
            with self.key_lock:
                layak = [k for k in keys
                         if steel_key_id(k) not in exclude
                         and steel_key_id(k) not in self._key_habis]
                if not layak:
                    return ""
                now = time.time()
                bebas = [k for k in layak
                         if self.key_load.get(steel_key_id(k), 0)
                         < STEEL_PER_KEY
                         and self._key_penuh_until.get(
                             steel_key_id(k), 0) <= now]
                if bebas:
                    key = min(bebas, key=lambda k: self.key_load.get(
                        steel_key_id(k), 0))
                    kid = steel_key_id(key)
                    self.key_load[kid] = self.key_load.get(kid, 0) + 1
                    return key
            time.sleep(0.5)
        return None

    def release_key(self, api_key):
        if not api_key:
            return
        with self.key_lock:
            kid = steel_key_id(api_key)
            self.key_load[kid] = max(0, self.key_load.get(kid, 1) - 1)

    def acquire_key_akun(self, nama, stop=None, exclude=None):
        """Key untuk akun ini; session idle yang masih hidup pakai
        reservasi yang sama (tidak makan slot baru). Reservasi key
        kredit habis/exclude dilepas, rotate ke key berikutnya."""
        exclude = set(exclude or ())
        with self.key_lock:
            lama = self._key_reservasi.get(nama)
            lama_habis = lama and steel_key_id(lama) in self._key_habis
        if lama and lama in steel_keys(self.store.settings) \
                and not lama_habis \
                and steel_key_id(lama) not in exclude:
            return lama
        if lama:
            self._lepas_session_akun(nama)
        api_key = self.acquire_key(stop, exclude)
        if api_key:
            with self.key_lock:
                self._key_reservasi[nama] = api_key
        return api_key

    def _lepas_reservasi(self, nama):
        with self.key_lock:
            api_key = self._key_reservasi.pop(nama, None)
        if api_key:
            self.release_key(api_key)

    def _deps_steel(self, nama):
        return {"on_session_release": lambda: self._lepas_reservasi(nama)}

    def _selesai_steel(self, nama, hasil):
        """Session tidak hidup lagi = reservasi slot dilepas.
        (Callback pool biasanya sudah melepas; ini pengaman mock/
        jalur tanpa pool.)"""
        if not (hasil or {}).get("session_alive"):
            self._lepas_reservasi(nama)

    def _lepas_session_akun(self, nama, paksa=False):
        """Hapus session browser + bebaskan slot key sekarang."""
        try:
            import steel_browser
            steel_browser.release_pooled(nama, paksa=paksa)
        except Exception:
            pass
        self._lepas_reservasi(nama)

    def _tandai_key(self, api_key, kind):
        if not api_key:
            return
        kid = steel_key_id(api_key)
        with self.key_lock:
            if kind == "kredit":
                self._key_habis.add(kid)
            else:
                self._key_penuh_until[kid] = time.time() + 60

    def _steel_rotate(self, nama, a, fn, stop=None):
        """Jalankan fn(api_key) untuk tugas yang SAMA. Key penuh
        (10 browser) / kredit habis sebelum klik = tandai key itu,
        lepas session+reservasi, rotate key berikutnya, ulangi fn
        tugas sama — tidak skip, tidak blokir tugas, pending tetap.
        Return (hasil, api_key_terakhir)."""
        dicoba = set()
        while True:
            api_key = self.acquire_key_akun(nama, stop, dicoba)
            if api_key is None:
                return ({"status": "key_habis", "key_habis": "penuh",
                         "info": "STOP saat menunggu key Steel",
                         "clicked": False, "attempts": 0,
                         "sessions_created": 0, "session_alive": False},
                        "")
            if not api_key:
                return ({"status": "key_habis", "key_habis": "kredit",
                         "info": "semua API key Steel kredit habis / "
                                 "belum diisi — tambah key di Setting, "
                                 "tugas ini tidak di-skip",
                         "clicked": False, "attempts": 0,
                         "sessions_created": 0, "session_alive": False},
                        "")
            hasil = fn(api_key)
            self._selesai_steel(nama, hasil)
            self._catat_steel(a, hasil, api_key)
            if hasil.get("status") != "key_habis" \
                    or hasil.get("clicked"):
                return hasil, api_key
            kind = hasil.get("key_habis") or "penuh"
            dicoba.add(steel_key_id(api_key))
            self._tandai_key(api_key, kind)
            self._lepas_session_akun(nama)
            sisa = [k for k in steel_keys(self.store.settings)
                    if steel_key_id(k) not in dicoba
                    and steel_key_id(k) not in self._key_habis]
            self.store.log(
                f"[{nama}] API key Steel "
                f"{'kredit habis' if kind == 'kredit' else 'penuh 10 browser'}, "
                f"rotate otomatis ke key berikutnya, lanjut tugas "
                f"yang sama (tidak skip)."
                if sisa else
                f"[{nama}] API key Steel "
                f"{'kredit habis' if kind == 'kredit' else 'penuh 10 browser'} "
                f"dan tidak ada key lain — tambah key di Setting, "
                f"tugas tidak di-skip/diblokir.",
                "error", nama)
            if not sisa:
                return hasil, api_key

    def _auto_start(self):
        if steel_keys(self.store.settings):
            self.store.log("Auto-start: Jalankan Semua saat panel aktif.")
            self.start_all()

    def reset_settings(self):
        rahasia = {k: self.store.settings.get(k) or ([] if k == "steel_api_keys" else "")
                   for k in _SECRET_KEYS}
        wallet = self.store.settings.get("steel_wallet_last")
        baseline = self.store.settings.get("steel_wallet_baseline")
        self.store.settings = dict(DEFAULT_SETTINGS)
        self.store.settings["migrasi_proxy_opsional"] = True
        self.store.settings["migrasi_session_reuse"] = True
        self.store.settings.update(rahasia)
        self.store.settings["steel_wallet_last"] = wallet
        self.store.settings["steel_wallet_baseline"] = baseline
        self.pr.settings = self.store.settings
        self.bersihkan_sisa_proxy_semua(simpan=False)
        self.store.save()
        self.refresh_semaphore()
        return "Setting dikembalikan ke bawaan (API key/password proxy tetap)."

    def refresh_wallet(self, nama=""):
        daftar = [self.store.find(nama)] if nama else list(self.store.accounts)
        ok = gagal = 0
        for a in daftar:
            if not a or account_state(a) != "LENGKAP":
                continue
            try:
                self.pr.fetch_wallet(a, paksa=True)
                ok += 1
                self.maybe_auto_wd(a)
            except Exception:
                gagal += 1
        self.store.save()
        total = sum(a["balance"] for a in self.store.accounts
                    if (a.get("balance") or 0) > 0)
        return (f"Saldo diperbarui: {ok} akun ok, {gagal} gagal, "
                f"total ${total:.4f}.")

    def wd_manual(self, nama):
        a = self.store.find(nama)
        if not a:
            return "Akun tidak ketemu."
        hasil = self._withdraw(a, paksa=True)
        return hasil.get("message") or hasil.get("status") or "WD diproses."

    def hapus_semua(self):
        self.stop_all()
        with self.lock:
            self.desired.clear()
        with self.store.lock:
            n = len(self.store.accounts)
            self.store.accounts = []
            self.store.save()
        return f"{n} akun dihapus dari panel (profile Steel tidak dihapus)."

    # ----- kontrol -----
    def start(self, nama, delay=0):
        a = self.store.find(nama)
        if not a:
            return f"Akun {nama} tidak ketemu."
        if a.get("suspend_parked"):
            return f"[{nama}] parkir Suspend — pakai COBA LAGI (recheck manual)."
        if a.get("logout_parked") or a.get("sesi_mati"):
            return (f"[{nama}] LOGOUT (halaman login IG) — perbaiki "
                    "sessionid di tab STOP/LOGOUT, atau COBA LAGI "
                    "(recheck manual).")
        if account_state(a) != "LENGKAP":
            return f"[{nama}] belum lengkap: {account_state(a)}."
        if not steel_keys(self.store.settings):
            return "API key Steel belum diisi di Setting."
        if (a.get("feedback_until") or 0) > time.time():
            return f"[{nama}] parkir Feedback sampai cooldown habis."
        if self.store.settings.get("mode_akun") == "satu" and \
                any(n != nama for n in self.running):
            return (f"[{nama}] mode Satu akun: akun lain sedang jalan, "
                    "stop dulu atau ganti mode di Setting.")
        if not self.store.settings.get("proxy_on") and \
                bersihkan_sisa_proxy(a):
            self.store.save()
        kurang = proxy_missing(self.store.settings)
        if kurang:
            return "Proxy nyala tapi belum lengkap: " + ", ".join(kurang) + " (atau matikan proxy di Setting)"
        # Worker belum jalan = pending apa pun adalah pending lama.
        # Bersihkan (uncertain diblokir 7 hari, tidak diklik ulang)
        # supaya akun lanjut tugas lain, tidak parkir selamanya.
        pend = clear_pending_lama(a)
        if pend:
            self.store.save()
            self.store.log(
                f"[{nama}] pending lama {pend.get('task_id')} "
                "dibersihkan, tugas diblokir, lanjut tugas lain.",
                "sistem", nama)
        with self.lock:
            if nama in self.running:
                return f"[{nama}] sudah jalan."
            stop = threading.Event()
            self.running[nama] = stop
            self.desired.add(nama)
        threading.Thread(target=self._worker, args=(a, stop, delay),
                         daemon=True).start()
        return f"[{nama}] JALAN."

    def stop(self, nama):
        with self.lock:
            self.desired.discard(nama)
            ev = self.running.pop(nama, None)
        if ev:
            ev.set()
            self._lepas_session_akun(nama)
            a = self.store.find(nama) or {}
            if a.get("logout_parked") or a.get("sesi_mati"):
                self._set_status(nama, "LOGOUT",
                                 a.get("logout_info") or
                                 "halaman login IG, perbaiki sessionid")
            elif a.get("suspend_parked"):
                self._set_status(nama, "SUSPEND",
                                 a.get("suspend_info") or "")
            else:
                self._set_status(nama, "berhenti", "STOP dari dashboard")
            return f"[{nama}] STOP (session Steel idle dilepas)."
        return f"[{nama}] memang tidak jalan."

    def start_all(self):
        hasil = []
        daftar = [a for a in list(self.store.accounts)
                  if account_tab(a) == "akun"]
        if self.store.settings.get("mode_akun") == "satu":
            daftar = daftar[:1]
        for i, a in enumerate(daftar):
            hasil.append(self.start(a["nama"], delay=i * self._stagger()))
        self.wd_sweep_async()
        return " | ".join(hasil) or "Tidak ada akun di tab Akun."

    def start_ulang(self):
        hasil = []
        daftar = [a for a in list(self.store.accounts)
                  if account_tab(a) == "akun"
                  and a["nama"] not in self.running]
        if self.store.settings.get("mode_akun") == "satu":
            daftar = daftar[:1]
        for i, a in enumerate(daftar):
            hasil.append(self.start(a["nama"], delay=i * self._stagger()))
        return " | ".join(hasil) or "Tidak ada akun belum jalan."

    def _stagger(self):
        try:
            v = self.store.settings.get("stagger_detik")
            return max(0, min(120, int(
                STAGGER_DETIK if v is None else v)))
        except (TypeError, ValueError):
            return STAGGER_DETIK

    def stop_all(self):
        for nama in list(self.running):
            self.stop(nama)
        return "Semua STOP."

    def ganti_ip(self, nama):
        a = self.store.find(nama)
        if not a:
            return "Akun tidak ketemu."
        a["proxy_salt"] = int(a.get("proxy_salt") or 0) + 1
        a["proxy_until"] = 0
        a["proxy_info"] = ""
        a["proxy_cek_ok"] = None
        a["proxy_cek_error"] = ""
        a["proxy_ip"] = ""
        if istirahat_proxy(a):
            a["rest_until"] = 0
            a["rest_info"] = ""
        self.store.save()
        self.store.log(f"[{nama}] GANTI IP proxy (salt baru).", "sistem", nama)
        return f"[{nama}] IP proxy diganti, berlaku aksi berikutnya."

    def cek(self):
        st = self.public_status()["stats"]
        return (f"CEK: {st['total']} akun, {st['aktif']} aktif, "
                f"{st['feedback']} Feedback, {st['suspend']} Suspend, "
                f"{st.get('logout', 0)} Logout, "
                f"saldo ${st['saldo']:.4f}.")

    # ----- tambah / hapus / parkir -----
    def add_account(self, nama, pr_cookie_text, sessionid, steel_profile_id="", ua="", ig_cookie_text=""):
        nama = str(nama or "").strip().lstrip("@")
        if not re.match(r"^[A-Za-z0-9._]{1,30}$", nama):
            raise ValueError("username IG tidak valid")
        with self.store.lock:
            a = self.store.find(nama)
            baru = a is None
            if baru:
                a = new_account(nama)
                a["ua"] = self.store.settings.get("ua") or UA_DEFAULT
                self.store.accounts.append(a)
            if str(pr_cookie_text or "").strip():
                c = parse_pr_cookie(pr_cookie_text)
                if not (c["cookie_token"] and c["cookie_kd"]):
                    raise ValueError(
                        "cookie pr.social tidak lengkap: token/kd tidak "
                        "ketemu (export cookie-editor JSON dari pr.social)")
                a.update(c)
                a["account_id"] = 0
            if str(steel_profile_id or "").strip():
                a["steel_profile_id"] = str(steel_profile_id).strip()
            if str(ua or "").strip():
                a["ua"] = str(ua).strip()
            if str(ig_cookie_text or "").strip():
                # Full cookie IG JSON: simpan SEMUA cookie, inject
                # sekali ke profile Steel tetap pada sesi berikutnya
                # (marker profile dibersihkan), sesudah itu profile
                # dipakai apa adanya tanpa reinject sessionid.
                penuh = parse_ig_cookies(ig_cookie_text)
                sid_penuh = next((c["value"] for c in penuh
                                  if c["name"] == "sessionid"), "")
                if not sid_penuh:
                    raise ValueError(
                        "full cookie IG tidak ada sessionid — export "
                        "cookie-editor JSON dari instagram.com saat "
                        "sudah login, tempel semua cookie-nya")
                a["ig_cookies"] = penuh
                a["sessionid"] = normalize_sessionid(sid_penuh)
                a["ig_cookie_profiles"] = {}
                a["sesi_mati"] = False
                a["logout_parked"] = False
                a["logout_info"] = ""
                a["feedback_until"] = a["feedback_count"] = 0
                a["feedback_info"] = ""
                a["suspend_parked"] = False
                a["suspend_info"] = ""
                a["rest_until"] = 0
                clear_pending_lama(a)
            if str(sessionid or "").strip():
                sid_baru = normalize_sessionid(sessionid)
                if sid_baru != a.get("sessionid"):
                    # Sessionid saja yang baru: full cookie lama
                    # sudah tidak sepasang, buang + inject ulang
                    # sekali ke profile pada sesi berikutnya.
                    a["ig_cookies"] = []
                    a["ig_cookie_profiles"] = {}
                a["sessionid"] = sid_baru
                a["sesi_mati"] = False
                a["logout_parked"] = False
                a["logout_info"] = ""
                a["feedback_until"] = a["feedback_count"] = 0
                a["feedback_info"] = ""
                a["suspend_parked"] = False
                a["suspend_info"] = ""
                a["rest_until"] = 0
                clear_pending_lama(a)
            self.store.save()
        self.store.log(f"[{nama}] akun {'ditambah' if baru else 'diperbarui'}"
                       f" ({account_state(a)})", "sistem", nama)
        return a

    def delete_account(self, nama):
        self.stop(nama)
        with self.store.lock:
            self.store.accounts = [a for a in self.store.accounts
                                   if a["nama"] != nama]
            self.store.save()
        return f"[{nama}] dihapus dari panel (profile Steel tidak dihapus)."

    def reset_parkir(self, nama):
        a = self.store.find(nama)
        if not a:
            return "Akun tidak ketemu."
        a.update(feedback_until=0, feedback_count=0, feedback_info="",
                 suspend_parked=False, suspend_info="", rest_until=0,
                 rest_info="", sesi_mati=False, logout_parked=False,
                 logout_info="")
        clear_pending_lama(a)
        self.store.save()
        return f"[{nama}] parkir dibersihkan manual."

    def recheck_manual(self, nama):
        """COBA LAGI: 1x health check manual untuk akun parkir.
        Bukan auto-recheck; hanya jalan saat tombol ditekan."""
        a = self.store.find(nama)
        if not a:
            return "Akun tidak ketemu."
        if nama in self.running:
            return f"[{nama}] sedang jalan."
        threading.Thread(target=self._recheck, args=(a,),
                         daemon=True).start()
        return f"[{nama}] recheck manual dimulai (1x buka IG di Steel)."

    def _recheck(self, a):
        import steel_browser
        nama = a["nama"]
        self._set_status(nama, "recheck manual", "")
        hasil, api_key = self._steel_rotate(
            nama, a, lambda k: steel_browser.health_check(
                k, a, self.store.settings,
                _deps=self._deps_steel(nama)))
        if hasil["status"] == "ok":
            a.update(feedback_until=0, feedback_count=0, feedback_info="",
                     suspend_parked=False, suspend_info="", rest_until=0,
                     sesi_mati=False, logout_parked=False, logout_info="")
            self.store.save()
            self._set_status(nama, "bersih", "recheck manual bersih")
            self.store.log(f"[{nama}] recheck manual BERSIH.", "sukses", nama)
        else:
            self._parkir(a, hasil["status"], hasil.get("info") or "")
            if hasil["status"] == "login":
                self._set_status(nama, "LOGOUT",
                                 a.get("logout_info") or
                                 "halaman login IG, perbaiki sessionid")
            elif hasil["status"] == "suspend":
                self._set_status(nama, "SUSPEND",
                                 a.get("suspend_info") or "")
            else:
                self._set_status(nama, hasil["status"],
                                 hasil.get("info") or "")

    # ----- import / export sederhana -----
    def export_data(self):
        s = {k: v for k, v in self.store.settings.items()
             if k not in ("steel_api_key", "steel_api_keys", "proxy_pass")}
        return {"app": "panel-steel-baru", "version": 2, "settings": s,
                "accounts": self.store.accounts,
                "wd_log": self.store.wd_log,
                "events": self.store.events}

    @staticmethod
    def _buka_zip_backup(raw, password):
        try:
            z = zipfile.ZipFile(io.BytesIO(raw))
        except Exception:
            raise ValueError("file ZIP backup rusak / bukan ZIP valid")
        names = [n for n in z.namelist()
                 if n.lower().endswith(".json") and not n.endswith("/")]
        if not names:
            raise ValueError("ZIP backup tidak berisi file JSON akun")
        try:
            isi = z.read(names[0],
                         pwd=(str(password or "").encode() or None))
        except RuntimeError:
            raise ValueError(
                "password backup salah / belum diisi \u2014 isi password "
                "backup panel lama lalu import lagi")
        except Exception:
            raise ValueError(
                "ZIP backup tidak bisa dibuka (password salah atau "
                "enkripsi ZIP tidak didukung, pakai ZipCrypto)")
        return isi.decode("utf-8", "replace")

    def import_data(self, text="", password="", filename="",
                    data_b64=""):
        # Backup panel lama: JSON polos (password = re-auth dashboard
        # lama, file sendiri tidak terenkripsi) ATAU ZIP berpassword
        # berisi JSON. Password tidak pernah disimpan/dilog.
        if data_b64:
            try:
                raw = base64.b64decode(data_b64, validate=True)
            except Exception:
                raise ValueError("file import rusak (base64 tidak valid)")
            if raw[:2] == b"PK" or str(filename).lower().endswith(".zip"):
                text = self._buka_zip_backup(raw, password)
            else:
                text = raw.decode("utf-8", "replace")
        elif isinstance(text, (bytes, bytearray)) and text[:2] == b"PK":
            text = self._buka_zip_backup(bytes(text), password)
        try:
            data = json.loads(text)
        except Exception:
            raise ValueError(
                "file import bukan JSON valid \u2014 kalau backup ZIP "
                "berpassword, isi password backup panel lama dulu")
        if isinstance(data, dict) and data.get("encrypted"):
            raise ValueError(
                "backup terenkripsi format tidak dikenal; export ulang "
                "dari panel lama (JSON/ZIP berpassword)")
        rows = data if isinstance(data, list) else \
            data.get("accounts") if isinstance(data, dict) else None
        if not isinstance(rows, list):
            raise ValueError("format import tidak dikenal (butuh accounts[])")
        if not rows:
            raise ValueError("file import kosong: 0 akun")
        baru = ganti = 0
        with self.store.lock:
            rahasia = {k: self.store.settings.get(k) or
                       ([] if k == "steel_api_keys" else "")
                       for k in _SECRET_KEYS}
            if isinstance(data, dict) and isinstance(
                    data.get("settings"), dict):
                self.store.settings = clean_settings(
                    data["settings"], self.store.settings)
                self.store.settings.update(rahasia)
                self.pr.settings = self.store.settings
                err_proxy = proxy_format_error(self.store.settings)
                if err_proxy:
                    self.store.log(
                        "Import: setting proxy bermasalah: "
                        + err_proxy, "error")
            for row in rows:
                if not isinstance(row, dict):
                    continue
                nama = str(row.get("nama") or row.get("username")
                           or row.get("name") or "").strip()
                if not nama:
                    continue
                a = new_account(nama)
                a.update({k: v for k, v in row.items() if k in a})
                for lama, baru_k in (("cookieDoor", "cookie_door"),
                                     ("cookieToken", "cookie_token"),
                                     ("cookieKd", "cookie_kd"),
                                     ("accountId", "account_id"),
                                     ("proxySalt", "proxy_salt")):
                    if row.get(lama) not in (None, ""):
                        a[baru_k] = row[lama]
                a["sessionid"] = normalize_sessionid(a.get("sessionid"))
                # Full cookie IG dari backup/import (beberapa nama field)
                for kunci_ig in ("ig_cookie", "ig_cookies_json",
                                 "instagram_cookies", "full_cookie",
                                 "cookie_ig"):
                    if row.get(kunci_ig) and not a.get("ig_cookies"):
                        mentah = row[kunci_ig]
                        a["ig_cookies"] = parse_ig_cookies(
                            mentah if isinstance(mentah, (list, dict))
                            else str(mentah))
                        break
                a["ig_cookies"] = parse_ig_cookies(a.get("ig_cookies"))
                sid_ig = next((c["value"] for c in a["ig_cookies"]
                               if c["name"] == "sessionid"), "")
                if sid_ig and not a["sessionid"]:
                    a["sessionid"] = normalize_sessionid(sid_ig)
                if not isinstance(a.get("ig_cookie_profiles"), dict):
                    a["ig_cookie_profiles"] = {}
                # cookie pr.social: terima token/kd langsung atau
                # string cookie utuh, jangan sampai tertukar/kosong
                if not a.get("cookie_token") and row.get("token"):
                    a["cookie_token"] = str(row["token"]).strip()
                if not a.get("cookie_kd") and row.get("kd"):
                    a["cookie_kd"] = str(row["kd"]).strip()
                if not (a.get("cookie_token") and a.get("cookie_kd")):
                    for kunci in ("cookie", "pr_cookie", "cookies"):
                        if row.get(kunci):
                            c = parse_pr_cookie(
                                row[kunci] if isinstance(row[kunci], str)
                                else json.dumps(row[kunci]))
                            a["cookie_token"] = a.get("cookie_token") or c["cookie_token"]
                            a["cookie_kd"] = a.get("cookie_kd") or c["cookie_kd"]
                            a["cookie_door"] = c["cookie_door"]
                            break
                if row.get("suspend_recheck_at"):
                    a["suspend_parked"] = True
                if a.get("sesi_mati") and not a.get("logout_parked"):
                    a["logout_parked"] = True
                    a["logout_info"] = a.get("logout_info") or (
                        "halaman login IG / sesi mati, "
                        "perbaiki sessionid")
                normalize_account(a)
                old = self.store.find(a["nama"])
                if old:
                    if not a.get("steel_profile_id"):
                        a["steel_profile_id"] = old.get("steel_profile_id") or ""
                    if not a.get("steel_profiles"):
                        a["steel_profiles"] = old.get("steel_profiles") or {}
                    # Import format lama tanpa full cookie: jangan
                    # hilangkan full cookie + marker profile yang
                    # sudah ter-inject (kalau sessionid sama).
                    if not a.get("ig_cookies") and old.get("ig_cookies") \
                            and a.get("sessionid") == old.get("sessionid"):
                        a["ig_cookies"] = old["ig_cookies"]
                    if not a.get("ig_cookie_profiles"):
                        a["ig_cookie_profiles"] = \
                            old.get("ig_cookie_profiles") or {}
                    self.store.accounts[self.store.accounts.index(old)] = a
                    ganti += 1
                else:
                    self.store.accounts.append(a)
                    baru += 1
            if isinstance(data, dict) and isinstance(data.get("wd_log"), list):
                self.store.wd_log = data["wd_log"][-500:]
            if isinstance(data, dict) and isinstance(data.get("events"), list):
                batas = int(self.store.settings.get("batas_log") or 2000)
                self.store.events = [e for e in data["events"]
                                     if isinstance(e, dict)][-batas:]
            if baru + ganti == 0:
                raise ValueError(
                    "tidak ada akun valid di file (butuh nama/username)")
            if not self.store.settings.get("proxy_on"):
                for a in self.store.accounts:
                    bersihkan_sisa_proxy(a)
            self.store.save()
        self.refresh_semaphore()
        self.store.log(f"Import selesai: {baru} baru, {ganti} diganti.")
        return baru, ganti

    # ----- auto WD -----
    def maybe_auto_wd(self, a):
        if not self.store.settings.get("wd_auto"):
            return None
        if wd_amount(a.get("balance")) is None and not a.get("wd_intent"):
            if not a.get("wd_armed", True):
                a["wd_armed"] = True
                self.store.save()
            return None
        return self._withdraw(a)

    def wd_sweep(self):
        if not self.store.settings.get("wd_auto"):
            return
        for a in list(self.store.accounts):
            if account_state(a) != "LENGKAP":
                continue
            if wd_amount(a.get("balance")) or a.get("wd_intent"):
                self._withdraw(a)
            elif time.time() - (a.get("balance_time") or 0) > 900:
                try:
                    self.pr.fetch_wallet(a)
                    self.store.save()
                    self.maybe_auto_wd(a)
                except Exception:
                    pass

    def wd_sweep_async(self):
        threading.Thread(target=self._wd_sweep_aman, daemon=True).start()

    def _wd_sweep_aman(self):
        try:
            self.wd_sweep()
        except Exception:
            pass

    def _wd_loop(self):
        time.sleep(10)
        while True:
            self._wd_sweep_aman()
            time.sleep(60)

    def _catat_wd(self, a, status, amount, wid, wallet, message, code=""):
        with self.store.lock:
            self.store.wd_log.append({
                "time": int(time.time()), "account": a["nama"],
                "amount": round(float(amount or 0), 2), "status": status,
                "withdrawal_id": str(wid or ""),
                "wallet_masked": mask_wallet(wallet),
                "message": str(message or "")[:300],
                "code": str(code)[:80]})
            self.store.save()
        self.store.log(message, "wd", a["nama"])

    def _withdraw(self, a, paksa=False):
        with self.wd_lock:
            return self._withdraw_locked(a, paksa=paksa)

    def _withdraw_locked(self, a, paksa=False):
        nama = a["nama"]
        if not paksa and not self.store.settings.get("wd_auto"):
            return {"status": "skip", "message": f"[{nama}] Auto WD mati."}
        if time.time() - (a.get("wd_error_time") or 0) < 3600:
            return {"status": "skip", "message": f"[{nama}] WD cooldown error."}
        try:
            info = self.pr.fetch_wallet(a, paksa=True)
        except Exception as e:
            a["wd_error_time"] = time.time()
            self.store.save()
            msg = f"[{nama}] WD gagal cek wallet: {type(e).__name__}"
            self._catat_wd(a, "error", 0, "", "", msg, type(e).__name__)
            return {"status": "error", "message": msg}
        bal = info["balance"] if info["balance"] is not None \
            else (a.get("balance") or 0)
        intent = a.get("wd_intent") if isinstance(a.get("wd_intent"), dict) else None
        if intent and bal < (intent.get("amount") or 0):
            a["wd_intent"], a["wd_armed"], intent = None, True, None
        amount = wd_amount(bal)
        if info["blocked"] or not wallet_valid(info["wallet"]) or amount is None:
            sebab = info["blocked"] or (
                "wallet belum terdaftar/valid di pr.social"
                if not wallet_valid(info["wallet"])
                else f"balance ${bal:.4f} belum lewat $0.10")
            self.store.save()
            return {"status": "skip",
                    "message": f"[{nama}] WD dilewati: {sebab}"}
        if intent:
            msg = (f"[{nama}] WD status unknown, TIDAK submit ulang; "
                   "cek riwayat WD pr.social.")
            if not intent.get("logged"):
                intent["logged"] = True
                self.store.save()
                self._catat_wd(a, "unknown", intent.get("amount") or 0, "",
                               info["wallet"], msg, "WD_UNKNOWN")
            return {"status": "unknown", "message": msg}
        if not a.get("wd_armed", True):
            return {"status": "skip",
                    "message": f"[{nama}] WD sudah submit, nunggu balance turun."}
        intent = {"key": uuid.uuid4().hex, "amount": amount,
                  "created_at": time.time()}
        a["wd_intent"], a["wd_armed"] = intent, False
        self.store.save()
        try:
            r = self.pr._post(a, "/api/wallet/withdraw", {
                "amount": amount, "method": "usdt_bep20",
                "wallet_address": info["wallet"], "key": intent["key"]},
                referer="/wallet")
        except Exception as e:
            a["wd_error_time"] = time.time()
            self.store.save()
            msg = (f"[{nama}] WD unknown: POST ambigu "
                   f"({type(e).__name__}), tidak submit ulang.")
            self._catat_wd(a, "unknown", amount, "", info["wallet"], msg,
                           "WD_UNKNOWN")
            return {"status": "unknown", "message": msg}
        if r.get("ok"):
            a["wd_intent"] = None
            wid = r.get("withdrawalId") or ""
            try:
                self.pr.fetch_wallet(a)
            except Exception:
                a["balance"] = max(0.0, bal - amount)
                a["balance_time"] = time.time()
            if wd_amount(a.get("balance")) is None:
                a["wd_armed"] = True
            self.store.save()
            msg = (f"[{nama}] WD terkirim ${amount:.2f} ke "
                   f"{mask_wallet(info['wallet'])}"
                   + (f" (ID {wid})" if wid else ""))
            self._catat_wd(a, "submitted", amount, wid, info["wallet"], msg)
            return {"status": "ok", "message": msg}
        code = str(r.get("code") or r.get("error") or "ditolak")[:80]
        a["wd_intent"], a["wd_armed"] = None, True
        a["wd_error_time"] = time.time()
        self.store.save()
        msg = f"[{nama}] WD ditolak pr.social: {code}"
        self._catat_wd(a, "error", amount, "", info["wallet"], msg, code)
        return {"status": "error", "message": msg}

    # ----- worker -----
    def _set_status(self, nama, status, info="", target="-",
                    wake_at=0):
        with self.lock:
            self.status[nama] = {"status": status,
                                 "info": str(info)[:200],
                                 "target": target, "time": time.time(),
                                 "wake_at": float(wake_at or 0)}

    def _sleep(self, detik, stop):
        return not stop.wait(max(0, detik))

    def _sleep_countdown(self, nama, status, info, detik, stop,
                         target="-", wake_check=None):
        """Tidur dengan wake_at: dashboard hitung mundur live dari
        wake_at, bukan teks statis "mulai dalam 2 detik" yang tidak
        pernah berubah. Bangun tepat waktu / langsung saat STOP /
        saat wake_check True (mis. proxy dimatikan di tengah
        istirahat PROXY GAGAL lama)."""
        detik = max(0, float(detik or 0))
        self._set_status(nama, status, info, target,
                         wake_at=time.time() + detik)
        if wake_check is None:
            ok = self._sleep(detik, stop)
        else:
            batas = time.time() + detik
            ok = True
            while time.time() < batas:
                if stop.wait(min(0.5, batas - time.time())):
                    ok = False
                    break
                if wake_check():
                    break
        if ok:
            # Bersihkan teks countdown basi begitu bangun, walau
            # langkah berikutnya (fetch/proxy) lama.
            self._set_status(nama, "jalan", "bangun, lanjut cek tugas",
                             target)
        return ok

    def _terlarang(self, a):
        # Hanya blokir berjangka + pending aktif + inflight + tugas
        # penuh global. claimed/queue lama TIDAK lagi melarang selamanya.
        now = time.time()
        prune_queue(a, now)
        larang = blocked_ids(a, now)
        larang |= set(a.get("queue") or [])
        if isinstance(a.get("pending"), dict) and a["pending"].get("task_id"):
            larang.add(a["pending"]["task_id"])
        with self.lock:
            larang |= {tid for tid, n in self.inflight.items()
                       if n != a["nama"]}
            # Prune in-place: dict ini milik Store (persisten).
            for kamus in (self.full_until, self.gone_until):
                for k in [k for k, v in kamus.items() if v <= now]:
                    del kamus[k]
            for kamus in (self.full_until, self.gone_until):
                for k in kamus:
                    larang.add(k)
                    if str(k).isdigit():
                        larang.add(int(k))
        # PENTING: blocked_tasks akun LAIN tidak ikut dilarang.
        # Dulu union blokir semua akun (claim 2 jam, sukses 7 hari
        # per akun x 31 akun) menghabiskan seluruh daftar tugas:
        # akun lama stuck "cek tugas lagi" >30 menit tidak jalan.
        # Anti-rebutan cukup pending/inflight akun lain + blacklist
        # global penuh/gone; tugas yang sudah dikerjakan akun lain
        # tetap boleh diambil akun ini (tiap akun dapat bayaran).
        for lain in self.store.accounts:
            if lain["nama"] != a["nama"]:
                if isinstance(lain.get("pending"), dict) and \
                        lain["pending"].get("task_id"):
                    larang.add(lain["pending"]["task_id"])
        return larang

    def _catat_cap(self, a, action):
        """Cap/jeda/kuota hanya untuk klik nyata (ok/uncertain/klik)."""
        now = time.time()
        a["history"] = clean_history(a.get("history"), now) + [now]
        a["last_action"] = now
        kuota_pakai(a, self.store.settings, action)

    def _pace_submit(self, a, stop):
        tunggu = (a.get("last_submit") or 0) + SUBMIT_GAP - time.time()
        if tunggu > 0 and not self._sleep(tunggu, stop):
            return False
        a["last_submit"] = time.time()
        return True

    def _catat_steel(self, a, hasil, api_key=""):
        if hasil.get("proxy_salt") is not None:
            # Retry splash/proxy = session baru, IP rotate berganti
            # steel_browser): simpan supaya aksi berikutnya tidak
            # balik ke IP lambat yang sama, cek proxy ikut segar.
            try:
                salt = int(hasil["proxy_salt"])
            except (TypeError, ValueError):
                salt = None
            if salt is not None and salt != (a.get("proxy_salt") or 0):
                a["proxy_salt"] = salt
                a["proxy_cek_ok"] = None
                a["proxy_cek_error"] = ""
                a["proxy_ip"] = ""
        if "profile_id" in hasil:
            pid = hasil.get("profile_id") or ""
            if not pid and hasil.get("profile_recreated"):
                # Recover terjadi tapi Steel tidak mengembalikan
                # profileId: simpan marker pending per API key
                # supaya profile lama yang rusak tidak dipakai lagi
                # dan mapping per key tidak hilang.
                pid = "pending:" + str(hasil.get("session_id") or "baru")
            a["steel_profile_id"] = pid
            if api_key:
                profiles = a.setdefault("steel_profiles", {})
                if pid:
                    profiles[steel_key_id(api_key)] = pid
                else:
                    profiles.pop(steel_key_id(api_key), None)
        marker = hasil.get("ig_cookie_marker")
        if isinstance(marker, dict) and marker.get("profile") \
                and marker.get("fingerprint"):
            # Profile ini sudah memegang set cookie IG ini:
            # sesi berikutnya jangan reinject sessionid/full cookie.
            a.setdefault("ig_cookie_profiles", {})[
                str(marker["profile"])] = str(marker["fingerprint"])
        if hasil.get("session_id"):
            a["steel_last_session_id"] = str(hasil["session_id"])[:80]
        # Session idle dipakai ulang bukan session baru: hitung
        # hanya yang benar-benar dibuat (sessions_created).
        a["steel_sessions"] = int(a.get("steel_sessions") or 0) + int(
            hasil.get("sessions_created", hasil.get("attempts") or 1)
            or 0)
        try:
            a["steel_credits"] = float(a.get("steel_credits") or 0) + \
                float(hasil.get("credits_used") or 0)
        except (TypeError, ValueError):
            pass
        a["steel_last_info"] = redact_secret(hasil.get("info") or "")[:200]
        self.store.save()

    def _parkir(self, a, hasil, info):
        now = time.time()
        nama = a["nama"]
        if hasil == "feedback":
            a["feedback_count"] = int(a.get("feedback_count") or 0) + 1
            cd = feedback_cooldown(a["feedback_count"],
                                   self.store.settings.get("istirahat_action_block_jam", 24))
            a["feedback_until"] = now + cd
            a["feedback_info"] = str(info)[:200]
            self.store.log(f"[{nama}] FEEDBACK, istirahat {cd // 3600} jam"
                           + (" lalu lanjut otomatis." if
                              self.store.settings.get("lanjut_otomatis")
                              else ". Recheck manual sesudah cooldown."),
                           "feedback", nama)
        elif hasil == "suspend":
            # SUSPEND: langsung tab Suspend + STOP TOTAL sekarang.
            # Worker dihentikan, desired dibuang (tidak auto-restart,
            # tidak ikut Jalankan Semua), session idle dilepas,
            # pending dibersihkan. Recheck manual saja.
            a["suspend_parked"] = True
            a["suspend_info"] = str(info)[:200]
            a["feedback_until"] = 0
            a["feedback_info"] = ""
            a["pending"] = None
            with self.lock:
                self.desired.discard(nama)
                ev = self.running.pop(nama, None)
            if ev:
                ev.set()
            self._lepas_session_akun(nama, paksa=True)
            self._set_status(nama, "SUSPEND",
                             a["suspend_info"] or "suspend/challenge")
            self.store.log(f"[{nama}] SUSPEND/challenge, langsung "
                           "pindah tab Suspend + STOP total, session browser dihapus slot bebas. "
                           "Recheck manual saja.", "suspend", nama)
        elif hasil == "rate_limit":
            a["rest_until"] = now + 6 * 3600
            a["rest_info"] = "429 Too Many Requests (bukan suspend)"
            self.store.log(f"[{nama}] 429, istirahat 6 jam.", "error", nama)
        elif hasil == "please_wait":
            a["rest_until"] = now + 3600
            a["rest_info"] = "Please wait a few minutes"
        elif hasil == "login":
            # LOGOUT: halaman login IG = langsung tab STOP/LOGOUT
            # + STOP TOTAL sekarang (seperti Suspend). Worker
            # dihentikan, desired dibuang (tidak auto-restart,
            # tidak ikut Jalankan Semua), session idle dilepas,
            # pending dibersihkan. Perbaiki sessionid di tab
            # STOP/LOGOUT atau COBA LAGI manual.
            a["sesi_mati"] = True
            a["logout_parked"] = True
            a["logout_info"] = str(info)[:200] or (
                "halaman login IG, perbaiki sessionid")
            a["feedback_until"] = 0
            a["feedback_info"] = ""
            a["pending"] = None
            with self.lock:
                self.desired.discard(nama)
                ev = self.running.pop(nama, None)
            if ev:
                ev.set()
            self._lepas_session_akun(nama, paksa=True)
            self._set_status(nama, "LOGOUT",
                             a["logout_info"])
            self.store.log(f"[{nama}] LOGOUT (halaman login IG), "
                           "langsung pindah tab STOP/LOGOUT + STOP total, session browser dihapus slot bebas. "
                           "Perbaiki sessionid di tab itu.",
                           "logout", nama)
        elif hasil == "proxy_failed" and not self.store.settings.get("proxy_on"):
            # Tanpa proxy: ini kegagalan koneksi IG biasa, bukan
            # proxy. Jeda pendek saja, jangan label PROXY GAGAL.
            a["rest_until"] = now + 600
            a["rest_info"] = "koneksi IG gagal tanpa proxy, jeda 10 menit"
            self.store.log(f"[{nama}] koneksi IG gagal (tanpa proxy), "
                           "jeda 10 menit.", "error", nama)
        elif hasil == "proxy_failed":
            # Proxy gagal: jeda akun, jangan claim beruntun lewat
            # proxy yang sama. Saran Ganti IP di dashboard.
            a["proxy_until"] = now + PROXY_JEDA_DETIK
            a["proxy_info"] = str(info)[:200]
            a["rest_until"] = max(a.get("rest_until") or 0,
                                  a["proxy_until"])
            a["rest_info"] = ("proxy gagal sesudah retry ganti IP, "
                              f"jeda {PROXY_JEDA_DETIK // 60} menit; "
                              "retry berikutnya IP rotate baru")
            self.store.log(
                f"[{nama}] PROXY GAGAL, akun dijeda "
                f"{PROXY_JEDA_DETIK // 60} menit (Ganti IP).",
                "error", nama)
        if hasil in ("feedback", "rate_limit", "please_wait", "login",
                     "proxy_failed"):
            # Istirahat panjang: session idle dilepas sekarang,
            # tidak bakar kredit nunggu cooldown.
            self._lepas_session_akun(nama)
        self.store.save()

    def _worker(self, a, stop, delay=0):
        nama = a["nama"]
        try:
            if delay:
                if not self._sleep_countdown(
                        nama, "stagger", "mulai sesudah stagger",
                        delay, stop):
                    return
            while not stop.is_set():
                s = self.store.settings
                if not s.get("proxy_on") and bersihkan_sisa_proxy(a):
                    # Sisa istirahat PROXY GAGAL lama: bangun sekarang,
                    # jangan tidur di gerbang rest_until (clear di
                    # cek proxy tidak akan pernah tercapai).
                    self.store.save()
                    self._set_status(nama, "jalan",
                                     "proxy mati, istirahat proxy lama "
                                     "dibersihkan, lanjut tanpa proxy")
                now = time.time()
                if a.get("suspend_parked"):
                    self._set_status(nama, "SUSPEND",
                                     a.get("suspend_info") or "")
                    break
                if a.get("logout_parked") or a.get("sesi_mati"):
                    self._set_status(nama, "LOGOUT",
                                     a.get("logout_info") or
                                     "halaman login IG, "
                                     "perbaiki sessionid")
                    break
                if (a.get("feedback_until") or 0) > now:
                    self._set_status(nama, "FEEDBACK",
                                     a.get("feedback_info") or "")
                    if not s.get("lanjut_otomatis"):
                        break
                    if not self._sleep_countdown(
                            nama, "FEEDBACK",
                            a.get("feedback_info") or "",
                            min(60, a["feedback_until"] - now), stop):
                        break
                    continue
                if a.get("feedback_until"):
                    # cooldown habis: jeda tambahan lalu lanjut
                    jeda_lanjut = int(s.get("jeda_lanjut_detik") or 0)
                    if jeda_lanjut:
                        if not self._sleep_countdown(
                                nama, "istirahat", "jeda lanjut",
                                jeda_lanjut, stop):
                            break
                    a["feedback_until"] = 0
                    a["feedback_info"] = ""
                    self.store.save()
                    self.store.log(f"[{nama}] istirahat selesai, lanjut "
                                   "otomatis.", "sistem", nama)
                if (a.get("rest_until") or 0) > now:
                    if not self._sleep_countdown(
                            nama, "istirahat", a.get("rest_info") or "",
                            min(60, a["rest_until"] - now), stop,
                            wake_check=lambda: (
                                (a.get("rest_until") or 0) <= time.time()
                                or (not self.store.settings.get(
                                        "proxy_on")
                                    and istirahat_proxy(a)))):
                        break
                    continue
                if a.get("logout_parked") or a.get("sesi_mati"):
                    self._set_status(nama, "LOGOUT",
                                     a.get("logout_info") or
                                     "halaman login IG, "
                                     "perbaiki sessionid")
                    break
                state, tunggu = cap_wait(a.get("history"), now,
                                         s["max_jam"], s["max_hari"])
                if state != "ok":
                    self._lepas_session_akun(nama)
                    if not self._sleep_countdown(
                            nama, f"cap {state}",
                            f"{s['max_jam']}/jam {s['max_hari']}/hari penuh",
                            min(300, tunggu), stop):
                        break
                    continue
                jeda = max(jeda_wait(a.get("last_action") or 0, now,
                                     s["jeda_menit"]),
                           jeda_wait(a.get("last_action") or 0, now,
                                     int(s.get("jeda_aman_detik") or 0) / 60))
                if jeda > 0:
                    if not self._sleep_countdown(
                            nama, "jeda",
                            f"jeda {s['jeda_menit']} menit / aman "
                            f"{s.get('jeda_aman_detik')} detik",
                            min(60, jeda), stop):
                        break
                    continue
                if not self._satu_tugas(a, stop):
                    kosong = int(s.get("jeda_cek_kosong_detik") or 60)
                    # Alasan kosong jangan ditimpa: tampil di kartu
                    # (tidak ada tugas / semua penuh / key habis /
                    # pr.social error), bukan cuma "cek tugas lagi".
                    alasan = str((self.status.get(nama) or {})
                                 .get("info") or "").strip()
                    info = ("cek tugas lagi — " + alasan)[:200] \
                        if alasan else "cek tugas lagi"
                    if not self._sleep_countdown(
                            nama, "nunggu", info, kosong, stop):
                        break
        finally:
            self._lepas_session_akun(nama)
            with self.lock:
                if self.running.get(nama) is stop:
                    del self.running[nama]
                mau_jalan = nama in self.desired
            if (self.status.get(nama) or {}).get("status") not in (
                    "FEEDBACK", "SUSPEND", "LOGOUT", "SESI MATI"):
                self._set_status(nama, "berhenti", "")
            # Auto-restart hanya untuk berhenti tak terduga: TIDAK untuk
            # Suspend/Feedback/sesi mati, dan tidak kalau user STOP.
            if (mau_jalan and not stop.is_set()
                    and self.store.settings.get("auto_restart")
                    and not a.get("suspend_parked")
                    and not a.get("logout_parked")
                    and not a.get("sesi_mati")
                    and (a.get("feedback_until") or 0) <= time.time()):
                jeda_r = int(self.store.settings.get(
                    "jeda_restart_detik") or 5)
                self.store.log(f"[{nama}] worker berhenti, auto-restart "
                               f"dalam {jeda_r} detik.", "sistem", nama)
                threading.Timer(jeda_r, self._restart_worker,
                                args=(nama,)).start()

    def _restart_worker(self, nama):
        with self.lock:
            if nama not in self.desired or nama in self.running:
                return
        self.start(nama)

    # ----- unfollow terjadwal (default MATI, belum terbukti live) -----
    def _unfollow_loop(self):
        while True:
            time.sleep(60)
            try:
                s = self.store.settings
                if not s.get("unfollow_aktif"):
                    continue
                now = time.time()
                hari = hari_key(now, s.get("offset_timezone_jam", 7))
                if jam_lokal(now, s.get("offset_timezone_jam", 7)) != \
                        int(s.get("unfollow_jam") or 23):
                    continue
                if self._unfollow_hari == hari:
                    continue
                self._unfollow_hari = hari
                self._unfollow_jalankan(now)
            except Exception as e:
                self.store.log(f"Unfollow terjadwal error: {e}", "error")

    def _unfollow_jalankan(self, now=None):
        import random as _random
        import steel_browser
        s = self.store.settings
        mulai = time.time()
        batas = mulai + int(s.get("unfollow_durasi_menit") or 30) * 60
        per_gelombang = int(s.get("unfollow_per_gelombang") or 20)
        dilakukan = 0
        for a in list(self.store.accounts):
            if time.time() > batas:
                break
            if account_tab(a) != "akun" or a.get("sesi_mati") \
                    or a.get("logout_parked"):
                continue
            for target in pilih_unfollow(a, s, now):
                if time.time() > batas:
                    break
                hasil, api_key = self._steel_rotate(
                    a["nama"], a, lambda k, t=target: steel_browser.do_action(
                        k, a, s, "unfollow", t,
                        _deps=self._deps_steel(a["nama"])))
                if hasil["status"] == "ok":
                    a["followed"] = [f for f in a.get("followed") or []
                                     if f.get("target") != target]
                    self.store.save()
                    self.store.log(f"[{a['nama']}] unfollow {target} OK.",
                                   "sukses", a["nama"])
                else:
                    self._parkir(a, hasil["status"],
                                 hasil.get("info") or "")
                    self.store.log(
                        f"[{a['nama']}] unfollow {target}: "
                        f"{hasil['status']} {hasil.get('info')}",
                        "error", a["nama"])
                    break
                dilakukan += 1
                if dilakukan % per_gelombang == 0:
                    time.sleep(int(s.get(
                        "unfollow_jeda_gelombang_detik") or 0))
                else:
                    time.sleep(_random.randint(
                        int(s.get("unfollow_jeda_min_detik") or 45),
                        int(s.get("unfollow_jeda_max_detik") or 80)))
        self.store.log(f"Unfollow terjadwal selesai: {dilakukan} aksi.",
                       "sistem")
        return dilakukan

    # ----- pacing global + circuit breaker + proxy health -----
    def _pace_global(self, a=None, kind="post"):
        """Gerbang global request pr.social.

        Backoff/circuit dicek sebelum TIAP request. Gap pacing hanya
        untuk POST (start/api-check): GET daftar tugas bebas gap,
        kalau tidak 22 akun antre 1 request/detik global dan terlihat
        stuck di stagger. Tanpa reservasi slot masa depan: dulu tiap
        request memesan slot +1 dtk tanpa batas, antrean hantu
        menit-menitan tetap menghalangi worker baru walau yang lama
        sudah STOP. Sekarang hanya satu slot berikutnya yang dijaga;
        penunggu bangun, coba lagi, status countdown live."""
        nama = (a or {}).get("nama") or ""
        stop = self._pace_stop.get(threading.get_ident())
        if stop is not None and not self._start_backoff_wait(nama, stop):
            raise Exception("stop saat pacing global")
        if kind == "get":
            return True
        try:
            v = self.store.settings.get("pacing_global_detik")
            gap = max(0, min(30, int(4 if v is None else v)))
        except (TypeError, ValueError):
            gap = 4
        if gap <= 0:
            return True     # pacing mati; backoff di atas tetap jalan
        geser = (sum(nama.encode()) % 20) / 100.0  # anti bangun serempak
        while True:
            if stop is not None and stop.is_set():
                raise Exception("stop saat pacing global")
            with self._pace_lock:
                now = time.time()
                if now >= self._pace_next:
                    self._pace_next = now + gap
                    return True
                tunggu = self._pace_next - now
            if nama:
                self._set_status(nama, "antre pr.social",
                                 "antre pacing start tugas",
                                 wake_at=time.time() + tunggu)
            if stop is not None:
                if not self._sleep(min(tunggu, 0.5) + geser, stop):
                    raise Exception("stop saat pacing global")
            else:
                time.sleep(min(tunggu, 0.5) + geser)

    def _catat_start_error(self, nama, sebab=""):
        """Circuit breaker: error start beruntun -> pause global."""
        with self.lock:
            self._start_error_beruntun += 1
            n = self._start_error_beruntun
            if n >= CIRCUIT_BATAS and self.circuit_until <= time.time():
                self.circuit_until = time.time() + CIRCUIT_JEDA_DETIK
                self._start_error_beruntun = 0
            else:
                return False
        self.store.log(
            f"Circuit breaker: {n} error start beruntun ({sebab}), "
            f"pause global {CIRCUIT_JEDA_DETIK // 60} menit, "
            "lanjut otomatis sesudahnya.", "error", nama)
        return True

    def _catat_start_sukses(self):
        with self.lock:
            self._start_error_beruntun = 0
            self.start_backoff_level = 0

    def cek_proxy_akun(self, a, paksa=False):
        """Cek proxy akun LEWAT proxy ke endpoint ringan (exit IP).

        Return True sehat. Gagal: akun dijeda + ditandai PROXY
        GAGAL (proxy_cek_*), tanpa password di log/dashboard.
        Hasil sehat di-cache 5 menit per akun+salt."""
        s = self.store.settings
        now = time.time()
        if not s.get("proxy_on"):
            # Proxy mati = mode tanpa proxy, bukan gagal. Bersihkan
            # sisa jeda/label PROXY GAGAL lama supaya akun jalan.
            if bersihkan_sisa_proxy(a):
                self.store.save()
            return True
        if (not paksa and a.get("proxy_cek_ok")
                and now - float(a.get("proxy_cek_time") or 0) < 300
                and a.get("_proxy_cek_salt") == (a.get("proxy_salt") or 0)):
            return True
        kurang = proxy_missing(s)
        url = proxy_url(s, a.get("nama"), a.get("proxy_salt") or 0)
        if kurang or not url:
            err = "; ".join(kurang) or "proxy belum lengkap"
            a.update(proxy_cek_ok=False, proxy_cek_time=int(now),
                     proxy_cek_error=err[:200], proxy_ip="")
            self.store.save()
            return False
        try:
            r = requests.get(
                "https://api.ipify.org?format=json",
                proxies={"http": url, "https": url}, timeout=(5, 15))
            if r.status_code == 407:
                raise Exception("407 proxy authentication required")
            r.raise_for_status()
            ip = str((r.json() or {}).get("ip") or "")
            if not ip:
                raise Exception("respons cek proxy kosong")
        except Exception as e:
            err = classify_proxy_error(
                f"{type(e).__name__}: {e}",
                getattr(getattr(e, "response", None), "status_code", None))
            a.update(proxy_cek_ok=False, proxy_cek_time=int(now),
                     proxy_cek_error=err[:200], proxy_ip="")
            self.store.save()
            self.store.log(f"[{a['nama']}] CEK PROXY GAGAL: {err}",
                           "error", a["nama"])
            return False
        a.update(proxy_cek_ok=True, proxy_cek_time=int(now),
                 proxy_cek_error="", proxy_ip=ip[:45],
                 _proxy_cek_salt=a.get("proxy_salt") or 0)
        if istirahat_proxy(a):
            a["rest_until"] = 0
            a["rest_info"] = ""
        a["proxy_until"] = 0
        a["proxy_info"] = ""
        self.store.save()
        self.store.log(f"[{a['nama']}] CEK PROXY OK, exit IP {ip}.",
                       "sistem", a["nama"])
        return True

    def cek_proxy(self, nama=""):
        """Aksi dashboard: cek proxy 1 akun / semua akun."""
        if not self.store.settings.get("proxy_on"):
            self.bersihkan_sisa_proxy_semua()
            return ("Proxy MATI (mode tanpa proxy) — tidak ada yang "
                    "dicek, akun tidak dijeda. Nyalakan di Setting "
                    "kalau mau pakai proxy lagi.")
        if nama:
            a = self.store.find(nama)
            if not a:
                return "Akun tidak ketemu."
            if self.cek_proxy_akun(a, paksa=True):
                return (f"[{nama}] PROXY OK, exit IP "
                        f"{a.get('proxy_ip')}.")
            self._parkir(a, "proxy_failed",
                         a.get("proxy_cek_error") or "")
            return (f"[{nama}] PROXY GAGAL: "
                    f"{a.get('proxy_cek_error')} Akun dijeda "
                    f"{PROXY_JEDA_DETIK // 60} menit, tugas tidak "
                    "di-claim. Cek format/auth atau Ganti IP.")
        # 50 akun: cek bersamaan maks 10, jangan serial kena timeout.
        from concurrent.futures import ThreadPoolExecutor
        daftar = list(self.store.accounts)
        with ThreadPoolExecutor(max_workers=10) as ex:
            hasil = list(ex.map(
                lambda a: self.cek_proxy_akun(a, paksa=True), daftar))
        ok = sum(1 for h in hasil if h)
        gagal = len(hasil) - ok
        for a, h in zip(daftar, hasil):
            if not h:
                self._parkir(a, "proxy_failed",
                             a.get("proxy_cek_error") or "")
        return (f"Cek proxy semua: {ok} OK, {gagal} GAGAL "
                "(yang gagal dijeda, tidak claim tugas).")

    def _proxy_sehat(self, a):
        """Health-check proxy SEBELUM claim (cache 5 menit)."""
        return self.cek_proxy_akun(a)

    def _start_backoff_wait(self, nama, stop):
        """Backoff global start pr.social: semua akun berhenti start
        bersama, bangun bergeser per akun (anti thundering herd)."""
        with self.lock:
            sampai = max(self.start_backoff_until, self.circuit_until)
        sisa = sampai - time.time()
        if sisa <= 0:
            return True
        geser = (sum(nama.encode()) % 61)
        return self._sleep_countdown(
            nama, "backoff pr.social", "jeda global pr.social",
            sisa + geser, stop)

    def _catat_start_rate_limit(self, nama):
        now = time.time()
        with self.lock:
            if self.start_backoff_until > now:
                # Request in-flight yang gagal saat backoff sudah
                # aktif BUKAN pelanggaran baru: jangan perpanjang.
                # Dulu 22 akun gagal bersamaan menaikkan 60->120->
                # 300 dtk sendiri. Level naik hanya kalau kena
                # lagi SESUDAH backoff habis.
                return max(1, int(self.start_backoff_until - now))
            level = min(self.start_backoff_level,
                        len(START_BACKOFF) - 1)
            tunggu = START_BACKOFF[level]
            self.start_backoff_level = min(level + 1,
                                           len(START_BACKOFF) - 1)
            self.start_backoff_until = now + tunggu
            log = self.start_backoff_logged_until < self.start_backoff_until
            self.start_backoff_logged_until = self.start_backoff_until
        if log:
            self.store.log(
                f"pr.social Too many requests saat start: backoff global "
                f"{tunggu} detik untuk semua akun (bukan suspend).",
                "error", nama)
        return tunggu

    def _satu_tugas(self, a, stop):
        """Semaphore/paralel diambil SEBELUM fetch+claim.

        Dulu semaphore hanya membatasi aksi Steel sesudah claim,
        jadi semua worker tetap fetch+start bersamaan dan kena
        Too many requests. Sekarang maks paralel akun yang masuk
        fetch/claim/aksi sekaligus."""
        sem = self.semaphore
        while not sem.acquire(timeout=2):
            if stop.is_set():
                return True
            self._set_status(a["nama"], "antre paralel",
                             "menunggu slot paralel")
        self._pace_stop[threading.get_ident()] = stop
        try:
            hasil = self._satu_tugas_isi(a, stop)
            if not hasil and not _session_idle_info(a["nama"]):
                # Cuma cek tugas kosong/key habis tanpa session hidup:
                # jangan tahan slot key, akun lain bisa jalan.
                self._lepas_reservasi(a["nama"])
            return hasil
        finally:
            self._pace_stop.pop(threading.get_ident(), None)
            sem.release()

    def _satu_tugas_isi(self, a, stop):
        import steel_browser
        nama = a["nama"]
        if self.store.settings.get("proxy_on"):
            self._set_status(nama, "cek proxy",
                             "cek proxy sebelum ambil tugas")
        else:
            self._set_status(nama, "tanpa proxy",
                             "mode tanpa proxy, ambil tugas")
        # Proxy nyala wajib sehat sebelum claim: gagal = jeda akun,
        # tugas tidak di-claim, Steel session tidak dibuat.
        # Proxy mati: _proxy_sehat True, langsung ambil tugas.
        # Slot key diambil SEBELUM fetch/claim: 10 browser/key penuh
        # = rotate key lain / tunggu di sini, tugas belum di-claim
        # jadi tidak ada tugas ke-skip/expired gara-gara key penuh.
        api_key_awal = self.acquire_key_akun(nama, stop)
        if api_key_awal is None:
            return True
        if not api_key_awal:
            self._set_status(nama, "key habis",
                             "semua API key Steel kredit habis / "
                             "belum diisi, tambah key di Setting")
            return False
        if not self._proxy_sehat(a):
            self._parkir(a, "proxy_failed",
                         a.get("proxy_cek_error")
                         or "cek proxy gagal sebelum claim")
            self._set_status(nama, "proxy gagal",
                             a.get("rest_info") or "proxy gagal")
            return True
        # Ronde ulang: kalau semua tugas ronde ini penuh, tugas penuh
        # diblokir global 10 menit lalu fetch lagi cari tugas lain —
        # tidak parkir "semua tugas penuh" mencoba daftar yang sama.
        for ronde in range(3):
            if not self._start_backoff_wait(nama, stop):
                return True
            self._set_status(nama, "ambil tugas",
                             "ambil daftar tugas pr.social")
            try:
                if not a.get("account_id"):
                    self.pr.fetch_profile(a)
                    self.store.save()
                tugas_list = self.pr.fetch_tasks(a, self._terlarang(a))
            except Exception as e:
                if "too many requests" in str(e).lower():
                    tunggu = self._catat_start_rate_limit(nama)
                    self._set_status(nama, "backoff pr.social",
                                     f"tunggu {tunggu} detik")
                    return True
                self._catat_start_error(nama, "fetch pr.social")
                self._set_status(nama, "macet", f"pr.social: {e}")
                self.store.log(f"[{nama}] pr.social error: {e}",
                               "error", nama)
                return False
            if not tugas_list:
                fi = getattr(self.pr, "last_fetch_info", {}) or {}
                self._set_status(
                    nama, "nunggu",
                    "tidak ada tugas tersisa >500 "
                    f"(cek {fi.get('halaman', 0)} halaman, "
                    f"{fi.get('left_kecil', 0)} left<=500, "
                    f"{fi.get('terlarang', 0)} sudah dikerjakan/"
                    "diblokir)")
                return False
            penuh = 0
            kuota_tunggu = None
            for tugas in tugas_list:
                if stop.is_set():
                    return True
                if tugas.get("action") not in ("follow", "like"):
                    continue
                row, tid = tugas["row"], tugas["row"].get("id")
                target = (parse_like_target(row)
                          if tugas["action"] == "like"
                          else follow_target(row))
                if not target:
                    block_task(a, tid, BLOCK_GAGAL_DETIK)
                    penuh += 1
                    continue
                with self.lock:
                    gone = self.gone_until.get(
                        str(target).lower(), 0) > time.time()
                if gone:
                    block_task(a, tid, BLOCK_GONE_DETIK)
                    penuh += 1
                    continue
                cukup, tunggu_kuota = kuota_cukup(
                    a, self.store.settings, tugas["action"])
                if not cukup:
                    kuota_tunggu = tunggu_kuota
                    continue    # coba tugas lain yang lebih murah
                with self.lock:
                    if tid in self.inflight:
                        penuh += 1
                        continue
                    self.inflight[tid] = nama
                claimed = False
                try:
                    if not self._pace_submit(a, stop):
                        return True
                    r = self.pr._post(
                        a, f"/api/tasks/{tid}/start",
                        {"social_account_id": int(a["account_id"])})
                    if not r.get("ok"):
                        kode = str(r.get("code") or r.get("error") or "")
                        if "too many requests" in kode.lower() or \
                                kode == "429":
                            tunggu = self._catat_start_rate_limit(nama)
                            self._set_status(
                                nama, "backoff pr.social",
                                f"tunggu {tunggu} detik", target)
                            return True
                        if kode == "IG_ACCOUNT_GONE":
                            with self.lock:
                                expiry = time.time() + BLOCK_GONE_DETIK
                                self.gone_until[str(tid)] = expiry
                                self.gone_until[
                                    str(target).lower()] = expiry
                            block_task(a, tid, BLOCK_GONE_DETIK)
                            self.store.save()
                            penuh += 1
                            continue
                        if kode in ("SLOTS_TAKEN", "TASK_IN_PROGRESS"):
                            with self.lock:
                                self.full_until[str(tid)] = \
                                    time.time() + BLOCK_PENUH_DETIK
                            self.store.save()
                            penuh += 1
                            continue
                        if kode == "COOLDOWN":
                            tunggu = parse_cooldown_wait(r)
                            self._sleep_countdown(
                                nama, "cooldown pr.social",
                                "cooldown dari pr.social", tunggu, stop,
                                target)
                            return True
                        # Kode lain: blokir tugas ini saja, lanjut lain.
                        block_task(a, tid, BLOCK_PENUH_DETIK)
                        self.store.save()
                        self.store.log(
                            f"[{nama}] start tugas {tid} ditolak "
                            f"{kode or r}, lanjut tugas lain.",
                            "error", nama)
                        self._catat_start_error(nama, kode or "ditolak")
                        penuh += 1
                        continue
                    claimed = True
                    self._catat_start_sukses()
                    if tid not in a.setdefault("claimed", []):
                        a["claimed"].append(tid)
                    a["claimed"] = a["claimed"][-100:]
                    block_task(a, tid, BLOCK_CLAIMED_DETIK)
                    a["pending"] = {"task_id": tid,
                                    "action": tugas["action"],
                                    "target": target, "clicked": False,
                                    "uncertain": False,
                                    "time": time.time()}
                    # Cap/jeda/kuota BELUM dicatat: claim/gagal sebelum
                    # klik bukan aksi. Dicatat hanya saat klik nyata.
                    self.store.save()
                    self._set_status(nama, tugas["action"], "", target)
                    tahan = int(self.store.settings.get(
                        "tahan_tugas_detik") or 0)
                    if tahan:
                        if not self._sleep_countdown(
                                nama, "tahan tugas",
                                "tahan sebelum aksi Steel", tahan, stop,
                                target):
                            clear_pending_lama(a)
                            self.store.save()
                            return True
                        self._set_status(nama, tugas["action"], "", target)
                    hasil, api_key = self._steel_rotate(
                        nama, a,
                        lambda k: steel_browser.do_action(
                            k, a, self.store.settings,
                            tugas["action"], target,
                            _deps=self._deps_steel(nama)), stop)
                    if hasil.get("status") == "key_habis":
                        # Semua key habis/penuh: pending TETAP,
                        # tugas tidak diblokir/di-skip. Tambah key
                        # di Setting lalu tugas ini dilanjut.
                        self.store.save()
                        self._set_status(
                            nama, "key habis",
                            hasil.get("info") or "key Steel habis",
                            target)
                        return False
                    if hasil.get("uncertain"):
                        # Klik mungkin terjadi: tugas diblokir 7 hari
                        # (tidak diklik ulang), pending DIBERSIHKAN,
                        # cap dicatat, akun lanjut tugas lain.
                        self._catat_cap(a, tugas["action"])
                        block_task(a, tid, BLOCK_UNCERTAIN_DETIK)
                        a["pending"] = None
                        self.store.save()
                        self._set_status(
                            nama, "macet",
                            (hasil.get("info") or "klik uncertain")
                            + " — tugas diblokir, lanjut tugas lain")
                        self.store.log(
                            f"[{nama}] klik uncertain tugas {tid}: "
                            f"{hasil.get('info')}; pending dibersihkan, "
                            "tugas diblokir 7 hari, lanjut tugas lain.",
                            "error", nama)
                        return True
                    a["pending"] = None
                    if hasil["status"] != "ok":
                        info = redact_secret(hasil.get("info") or "")
                        if hasil.get("clicked"):
                            self._catat_cap(a, tugas["action"])
                        elif hasil["status"] == "proxy_failed":
                            # Proxy gagal sebelum klik: tugas TIDAK
                            # diblokir (akun lain boleh ambil),
                            # akun ini yang dijeda di _parkir.
                            if self.store.settings.get("proxy_on"):
                                a["proxy_cek_ok"] = False
                                a["proxy_cek_time"] = int(time.time())
                                a["proxy_cek_error"] = info[:200]
                        else:
                            # Gagal sebelum klik: tidak kena cap/jeda,
                            # target ini diblokir, langsung tugas lain.
                            block_task(a, tid, BLOCK_GAGAL_DETIK)
                            if hasil["status"] in (
                                    "macet", "private", "not_found"):
                                # Skip+blacklist tugas untuk SEMUA
                                # akun (dedupe), bukan cuma akun ini.
                                with self.lock:
                                    self.full_until[str(tid)] = (
                                        time.time()
                                        + BLOCK_GAGAL_DETIK)
                        if hasil["status"] == "macet" and \
                                not hasil.get("clicked"):
                            a["macet_count"] = int(
                                a.get("macet_count") or 0) + 1
                            a["debug_terakhir"] = info[:300]
                            if a["macet_count"] >= MACET_BATAS:
                                a["macet_count"] = 0
                                a["rest_until"] = max(
                                    a.get("rest_until") or 0,
                                    time.time() + MACET_JEDA_DETIK)
                                a["rest_info"] = (
                                    f"MACET {MACET_BATAS}x beruntun, "
                                    f"jeda {MACET_JEDA_DETIK // 60} menit")
                        self._parkir(a, hasil["status"], info)
                        label = {"login": "LOGOUT",
                                 "blank": "IG BLANK",
                                 "private": "TARGET PRIVATE",
                                 "not_found": "TARGET TIDAK DITEMUKAN",
                                 "proxy_failed": (
                                     "PROXY GAGAL" if self.store.settings.get("proxy_on")
                                     else "KONEKSI IG GAGAL"),
                                 "timeout": "TIMEOUT SEBELUM KLIK",
                                 "macet": "MACET"}.get(
                                     hasil["status"],
                                     hasil["status"].upper())
                        if hasil["status"] == "suspend":
                            # Sudah tab Suspend + STOP total di _parkir;
                            # jangan timpa status SUSPEND.
                            self._set_status(nama, "SUSPEND", info, target)
                        elif hasil["status"] == "login":
                            # Sudah tab STOP/LOGOUT + STOP total di
                            # _parkir; jangan timpa status LOGOUT.
                            self._set_status(nama, "LOGOUT", info, target)
                        else:
                            self._set_status(nama, label.lower(), info, target)
                        self.store.log(
                            f"[{nama}] {tugas['action']} {target} "
                            f"GAGAL — {label}: {info} "
                            f"(percobaan {hasil.get('attempts', 1)}, "
                            f"klik={'ya' if hasil.get('clicked') else 'belum'})",
                            "error", nama)
                        self.store.save()
                        return True
                    self._catat_cap(a, tugas["action"])
                    a["macet_count"] = 0
                    a["feedback_until"] = a["feedback_count"] = 0
                    a["feedback_info"] = ""
                    hari = hari_key(time.time(), self.store.settings.get(
                        "offset_timezone_jam", 7))
                    if a.get("earn_date") != hari:
                        a["earn_date"], a["earn_today"] = hari, 0.0
                        a["reward_today"] = 0.0
                    try:
                        reward = float(row.get("reward") or 0)
                    except (TypeError, ValueError):
                        reward = 0.0
                    a["reward_today"] = round(
                        float(a.get("reward_today") or 0) + reward, 6)
                    a.setdefault("history_aksi", []).append(
                        {"t": time.time(), "action": tugas["action"],
                         "target": target, "reward": reward})
                    a["history_aksi"] = [
                        x for x in a["history_aksi"]
                        if time.time() - x.get("t", 0) < 86400]
                    if tugas["action"] == "follow" and target:
                        if target not in [f.get("target") for f in
                                          a.get("followed") or []]:
                            a.setdefault("followed", []).append(
                                {"target": target, "time": time.time()})
                    prune_queue(a)
                    if tid not in a.setdefault("queue", []):
                        a["queue"].append(tid)
                    a.setdefault("queue_ts", {})[str(tid)] = time.time()
                    a["queue"] = a["queue"][-100:]
                    a["queue_ts"] = {
                        str(t): a["queue_ts"][str(t)]
                        for t in a["queue"]
                        if str(t) in a["queue_ts"]}
                    block_task(a, tid, BLOCK_UNCERTAIN_DETIK)
                    self.store.save()
                    self._api_check(a, tid, r, stop)
                    self.store.log(
                        f"[{nama}] {tugas['action']} {target} OK — "
                        f"{redact_secret(hasil.get('info') or 'klik berhasil')} "
                        f"(percobaan {hasil.get('attempts', 1)}).",
                        "sukses", nama)
                    try:
                        self.pr.fetch_wallet(a)
                        self.store.save()
                        self.maybe_auto_wd(a)
                    except Exception:
                        pass
                    return True
                except Exception as e:
                    if claimed:
                        # Pending tidak boleh nyangkut: bersihkan +
                        # blokir tugas ini, akun lanjut tugas lain.
                        clear_pending_lama(a)
                        block_task(a, tid, BLOCK_GAGAL_DETIK)
                        self.store.save()
                    self._set_status(nama, "macet",
                                     f"{type(e).__name__}: {e}")
                    self.store.log(f"[{nama}] error tugas: "
                                   f"{type(e).__name__}: {e}",
                                   "error", nama)
                    return claimed
                finally:
                    with self.lock:
                        self.inflight.pop(tid, None)
            if penuh and ronde < 2:
                self.store.save()
                continue    # fetch lagi tanpa tugas penuh tadi
            if kuota_tunggu is not None and not penuh:
                self._set_status(
                    nama, "kuota",
                    f"kuota belum cukup, refill ~{kuota_tunggu} "
                    "detik lagi")
                return False
            self._set_status(nama, "nunggu",
                             "semua tugas penuh, istirahat")
            return False
        return False

    def _api_check(self, a, tid, start_resp, stop):
        s = self.store.settings
        jeda_lapor = int(s.get("jeda_lapor_detik") or 0)
        self._sleep(max(jeda_lapor,
                        min(30, (start_resp.get("submit_after_sec") or 5) + 2)),
                    stop)
        batas = int(s.get("batas_cek_status") or 3)
        maks_server = start_resp.get("attempts_max")
        if maks_server:
            batas = min(batas, int(maks_server))
        for _ in range(max(1, batas)):
            if stop.is_set() or not self._pace_submit(a, stop):
                return
            try:
                c = self.pr._post(a, f"/api/tasks/{tid}/api-check")
            except Exception:
                return
            if c.get("found") or c.get("status") in ("approved", "done", "ok"):
                return
            if c.get("code") == "queued" or c.get("wait_min") or \
                    c.get("status") == "pending_review":
                return
            if not self._sleep(min(30, (c.get("wait") or 3) + 2), stop):
                return

    # ----- status publik (tanpa secret) -----
    def public_status(self):
        now = time.time()
        akun = []
        for a in self.store.accounts:
            prune_queue(a, now)
            rt = self.status.get(a["nama"]) or {}
            akun.append({
                "nama": a["nama"], "tab": account_tab(a, now),
                "state": account_state(a),
                "running": a["nama"] in self.running,
                "status": rt.get("status") or account_state(a),
                "info": rt.get("info") or a.get("feedback_info")
                        or a.get("suspend_info")
                        or a.get("logout_info") or "",
                "target": rt.get("target") or "-",
                "wake_at": float(rt.get("wake_at") or 0),
                "wake_sisa_detik": max(
                    0, int(float(rt.get("wake_at") or 0) - now)),
                "balance": a.get("balance"),
                "approved": a.get("approved"),
                "siap_wd": bool((a.get("balance") or 0) > 0.10),
                "queue": len(a.get("queue") or []),
                "hari_ini": len(clean_history(a.get("history"), now)),
                "jam_ini": len([t for t in clean_history(
                    a.get("history"), now) if now - t < 3600]),
                "feedback_until": a.get("feedback_until") or 0,
                "rest_until": 0 if (
                    not self.store.settings.get("proxy_on")
                    and istirahat_proxy(a))
                    else a.get("rest_until") or 0,
                "profile_set": bool(a.get("steel_profile_id")),
                "ig_cookie_count": len(ig_cookies(a)),
                "ig_cookie_names": ig_cookie_names(a),
                "ig_full_cookie": len(a.get("ig_cookies") or []) > 2,
                "proxy_on": bool(self.store.settings.get("proxy_on")),
                "proxy_cek_ok": a.get("proxy_cek_ok")
                    if self.store.settings.get("proxy_on") else None,
                "proxy_cek_time": (a.get("proxy_cek_time") or 0)
                    if self.store.settings.get("proxy_on") else 0,
                "proxy_cek_error": (a.get("proxy_cek_error") or "")
                    if self.store.settings.get("proxy_on") else "",
                "proxy_ip": (a.get("proxy_ip") or "")
                    if self.store.settings.get("proxy_on") else "",
                "proxy_gagal": bool(
                    self.store.settings.get("proxy_on") and (
                        (a.get("proxy_until") or 0) > now
                        or a.get("proxy_cek_ok") is False)),
                "steel_sessions": a.get("steel_sessions") or 0,
                "session_idle": _session_idle_info(a["nama"]),
                "steel_last_session_id": a.get(
                    "steel_last_session_id") or "",
                "steel_credits": round(float(a.get("steel_credits") or 0), 4),
                "steel_last_info": a.get("steel_last_info") or "",
                "pending_uncertain": bool(
                    isinstance(a.get("pending"), dict)
                    and a["pending"].get("uncertain")),
                "earn_today": round(float(a.get("earn_today") or 0), 4)
                    if a.get("earn_date") == hari_key(
                        now, self.store.settings.get(
                            "offset_timezone_jam", 7)) else 0,
                "reward_today": round(float(a.get("reward_today") or 0), 4)
                    if a.get("earn_date") == hari_key(
                        now, self.store.settings.get(
                            "offset_timezone_jam", 7)) else 0,
                "follow_hari_ini": len(
                    [x for x in a.get("history_aksi") or []
                     if x.get("action") == "follow"
                     and now - x.get("t", 0) < 86400]),
                "like_hari_ini": len(
                    [x for x in a.get("history_aksi") or []
                     if x.get("action") == "like"
                     and now - x.get("t", 0) < 86400]),
                "rest_sisa_detik": max(
                    0, int(max(a.get("feedback_until") or 0,
                               0 if (not self.store.settings.get(
                                        "proxy_on")
                                     and istirahat_proxy(a))
                               else a.get("rest_until") or 0) - now)),
                "kuota": round(kuota_sekarang(
                    a, self.store.settings, now), 2)
                    if self.store.settings.get("kuota_aktif") else None,
                "followed": len(a.get("followed") or []),
            })
        total_credits = round(sum(x["steel_credits"] for x in akun), 4)
        wallet_last = float(self.store.settings.get("steel_wallet_last") or 0)
        baseline = float(self.store.settings.get(
            "steel_wallet_baseline") or 0)
        sisa_est = round(wallet_last - (total_credits - baseline), 4) \
            if wallet_last else None
        stats = {
            "total": len(akun),
            "aktif": sum(1 for x in akun if x["running"]),
            "feedback": sum(1 for x in akun if x["tab"] == "feedback"),
            "suspend": sum(1 for x in akun if x["tab"] == "suspend"),
            "logout": sum(1 for x in akun if x["tab"] == "logout"),
            "stop": sum(1 for x in akun
                        if not x["running"] and x["tab"] == "akun"),
            "macet": sum(1 for x in akun if x["status"] == "macet"),
            "siap_wd": sum(1 for x in akun if x["siap_wd"]),
            "running": bool(self.running),
            "saldo": round(sum(x["balance"] for x in akun
                               if (x["balance"] or 0) > 0), 4),
            "steel_sessions": sum(x["steel_sessions"] for x in akun),
            "steel_credits": total_credits,
            "steel_sisa_est": sisa_est,
            "earn_today": round(sum(x["earn_today"] for x in akun), 4),
            "circuit_until": int(max(self.circuit_until,
                                     self.start_backoff_until)),
            "surfing_aktif": bool(self.store.settings.get("surfing_aktif")),
            "unfollow_aktif": bool(self.store.settings.get("unfollow_aktif")),
        }
        return {"settings": public_settings(self.store.settings),
                "stats": stats, "accounts": akun,
                "wd_log": list(reversed(self.store.wd_log[-100:])),
                "events": list(reversed(self.store.events[-500:])),
                "now": now}

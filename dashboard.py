#!/usr/bin/env python3
"""Dashboard Panel Steel — layout mock profesional Yus Jas, mesin Steel.
Sidebar Ringkasan/Akun/Feedback/Suspend/Biaya Steel/Log WD/Riwayat/
Setting, stok+rotasi API key (masked), creditsUsed.
Paralel total maks 50, per API key maks 10 browser (50 akun = min 5 key).
Secret tidak dikirim ke browser kecuali file export (reauth, tanpa
API key/password proxy). Key Egi isi sendiri, hidden."""
import copy, hashlib, hmac, ipaddress, json, math, os, re, secrets, threading, time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse
import engine as eng

ENGINE = eng.Engine(); SESSIONS = {}; LOCK = threading.Lock()
PASSWORD = os.environ.get("DASHBOARD_PASSWORD", "")
try:
    PORT = int(os.environ.get("DASHBOARD_PORT", "18082"))
except ValueError:
    PORT = 0
BIND = os.environ.get("DASHBOARD_BIND", "127.0.0.1")  # default localhost/Tailscale, bukan publik
# Identitas instance buat healthcheck installer: panel-steel LAIN
# di port yang sama tidak boleh diklaim berhasil. Installer menulis
# PANEL_INSTANCE_ID acak ke .env; tanpa itu identitas dari data dir.
_INSTANCE_RAW = os.environ.get("PANEL_INSTANCE_ID") or os.path.abspath(
    os.environ.get("PANEL_DATA_DIR") or os.path.join(os.getcwd(), "data"))
INSTANCE_ID = hashlib.sha256(_INSTANCE_RAW.encode()).hexdigest()[:16]
# Folder lock akun bersama panel lama: hanya ikut kalau panel lama
# memakai PANEL_LOCK_DIR yang SAMA dan user yang sama (engine
# fail-closed kalau folder bukan milik uid proses). Default di
# dalam data dir (bukan /tmp: PrivateTmp systemd / tmpfs Docker
# mengisolasi /tmp antar instance).
LOCK_DIR = os.environ.get("PANEL_LOCK_DIR") or os.path.join(
    os.environ.get("PANEL_DATA_DIR") or "data", "account-locks")
LOGIN_GAGAL = {}; REAUTH_GAGAL={}
# Lockout: maks 10 gagal/15 menit per IP klien ASLI (X-Forwarded-For
# hanya dipercaya dari reverse proxy tepercaya, lihat _client_ip:
# di belakang proxy semua orang tampak satu IP dan penyerang bisa
# mengunci pemilik sah). Plus cap global wajar 100 gagal/15 menit
# semua IP (rotasi IP tidak bypass tanpa batas, tapi jauh di atas
# salah ketik pemilik). Selama terkunci, percobaan berikutnya
# TIDAK dicatat, jadi lockout tidak bisa diperpanjang tanpa batas
# (berakhir maks 15 menit sesudah gagal pemicu).
def _prune_gagal(tabel, now):
    # Hanya entri kedaluwarsa dibuang. TIDAK ada eviction entri aktif:
    # banjir IP unik tidak boleh menggeser catatan gagal IP lain
    # (itu membuka reset lockout). Ukuran tabel terikat cap global:
    # reservasi di bawah berhenti mencatat sesudah 100/15 menit.
    for k in list(tabel):
        v = [t for t in tabel[k] if now - t < 900]
        if v: tabel[k] = v
        else: tabel.pop(k, None)
def _reserve_gagal(tabel, ip):
    """Atomik cek+catat percobaan SEBELUM password diperiksa.
    Return timestamp reservasi, atau None kalau terkunci (per-IP
    >=10 atau global >=100 dalam 15 menit). Reservasi ikut terhitung
    selagi percobaan berjalan, jadi N request paralel tidak bisa
    semua lolos cek sebelum ada yang tercatat. Percobaan saat
    terkunci TIDAK dicatat: lockout tidak memanjang. Sukses ->
    _sukses_gagal menghapus catatan IP itu; gagal -> reservasi
    tetap jadi catatan gagal."""
    now = time.time()
    with LOCK:
        _prune_gagal(tabel, now)
        total = sum(len(v) for v in tabel.values())
        if len(tabel.get(ip, [])) >= 10 or total >= 100:
            return None
        tabel.setdefault(ip, []).append(now)
        return now
def _sukses_gagal(tabel, ip):
    with LOCK: tabel.pop(ip, None)
def _retry_after_gagal(tabel, ip):
    """Detik sampai slot lockout bebas lagi (jujur buat 429)."""
    now = time.time()
    with LOCK:
        _prune_gagal(tabel, now)
        kandidat = []
        v = sorted(tabel.get(ip, []))
        if len(v) >= 10: kandidat.append(v[-10] + 900 - now)
        semua = sorted(t for lst in tabel.values() for t in lst)
        if len(semua) >= 100: kandidat.append(semua[-100] + 900 - now)
        return max(1, int(max(kandidat))) if kandidat else 1
# Etag form setting: hash field yang tampil di form Setting/Biaya.
# Form basi (tab lama) ditolak 409, bukan menimpa setting yang lebih baru.
_ETAG_FIELDS = ("max_jam","max_hari","jeda_menit","paralel","fleet_attempt_jam",
    "fleet_attempt_hari","proxy_on","proxy_host","proxy_port","proxy_user",
    "proxy_pass_set","wd_auto","user_agent","wallet_balance_usd",
    "cost_alert_usd","steel_budget_usd","wallet_sync_at","stagger_detik",
    "steel_key_ids","fleet_stopped","fleet_stopped_at")
def settings_etag(pub):
    isi = {k: pub.get(k) for k in _ETAG_FIELDS}
    return hashlib.sha256(json.dumps(isi, sort_keys=True, default=str).encode()).hexdigest()[:32]
def _etag_cocok(body):
    with ENGINE.store.lock:
        kini = settings_etag(eng.public_settings(ENGINE.store.settings))
    return hmac.compare_digest(str(body.get("settings_etag") or ""), kini)

# ---------- schema ketat dashboard (sebelum engine) ----------
_NAMA_RE = re.compile(r"^[A-Za-z0-9._]{1,30}$")
_SETTING_KEYS = {"settings_etag", "reauth_password", "paralel", "max_jam",
    "max_hari", "jeda_menit", "fleet_attempt_jam", "fleet_attempt_hari",
    "wd_auto", "user_agent", "proxy_on", "proxy_host", "proxy_port",
    "proxy_user", "proxy_pass", "steel_api_key"}
_IMPORT_TOP_KEYS = {"app", "version", "settings", "accounts", "wd_log",
                    "deleted", "rem", "exported_at", "export_instance"}
# Setting dari file: HANYA ritme tugas non-sensitif yang boleh ikut,
# bertipe+rentang ketat. Sisanya (key/proxy/wallet/budget/canary/
# circuit/fleet/wd_auto/UA/stagger) tidak pernah dipercaya dari file
# dan dibuang di sini, bukan cuma di engine.
_IMPORT_SETTING_AMAN = {"max_jam": (1, 10), "max_hari": (1, 240),
    "jeda_menit": (2, 120), "paralel": (1, 50),
    "fleet_attempt_jam": (1, eng.FLEET_ATTEMPT_JAM_HARD),
    "fleet_attempt_hari": (1, eng.FLEET_ATTEMPT_HARI_HARD)}
def _str_ketat(v, maks, nama):
    if not isinstance(v, str) or len(v) > maks:
        raise ValueError(f"{nama} harus teks maks {maks} karakter")
    return v
def _angka_ketat(v, nama, lo=None, hi=None):
    # bool adalah subclass int: ditolak eksplisit. NaN/Infinity ditolak.
    if isinstance(v, bool) or not isinstance(v, (int, float, str)):
        raise ValueError(f"{nama} harus angka")
    try:
        x = float(v)
    except (TypeError, ValueError):
        raise ValueError(f"{nama} harus angka")
    if not math.isfinite(x) or (lo is not None and x < lo) or \
            (hi is not None and x > hi):
        raise ValueError(f"{nama} di luar rentang")
    return x
def _angka_import(v, nama, lo=None, hi=None):
    if isinstance(v, str):
        raise ValueError(f"{nama} harus angka (bukan teks)")
    return _angka_ketat(v, nama, lo, hi)
def validasi_import(text):
    """Schema import ketat di dashboard SEBELUM engine. Return
    (teks_json_bersih, info). JSON tanpa NaN/Infinity, top-level
    dikenal, akun unik (nama+sessionid), tipe/timestamp ketat
    (kejadian lampau tidak boleh masa depan, cooldown maks 7 hari),
    pending/wd_intent harus valid persis, setting hanya ritme aman,
    rem (circuit/canary/fleet_stopped) ikut dengan cap 48 jam —
    rem tidak boleh hilang diam-diam saat pindah panel. File lama
    tanpa exported_at diterima tapi diinfo; exported_at masa depan
    ditolak, file tua diperingatkan di info (credential/tombstone
    basi bisa menghidupkan state lama, merge engine tetap ketat)."""
    if not isinstance(text, str) or not text.strip():
        raise ValueError("file kosong / tidak terbaca")
    if len(text) > 32 * 1024 * 1024:
        raise ValueError("file import terlalu besar")
    def _tolak_konstanta(x):
        raise ValueError(f"konstanta JSON tidak valid: {x}")
    try:
        data = json.loads(text, parse_constant=_tolak_konstanta)
    except ValueError as e:
        raise ValueError(f"file import bukan JSON valid: {e}")
    if not isinstance(data, dict):
        raise ValueError("format import tidak dikenal (harus objek JSON)")
    asing = set(data) - _IMPORT_TOP_KEYS
    if asing:
        raise ValueError("field import tidak dikenal: " +
                         ", ".join(sorted(str(x)[:30] for x in asing)))
    now = time.time(); info = []
    if "app" in data:
        _str_ketat(data["app"], 40, "app")
        if data["app"] != "panel-steel":
            info.append(f"app file '{data['app'][:40]}' bukan panel-steel")
    if "version" in data:
        v = _angka_import(data["version"], "version", 0, 100)
        if data.get("app") == "panel-steel" and v > 3:
            raise ValueError("version export panel-steel lebih baru dari panel ini")
    if "exported_at" in data and data["exported_at"] is not None:
        ea = _angka_import(data["exported_at"], "exported_at", 0, now + 300)
        if ea and now - ea > 7 * 86400:
            info.append(f"file export sudah {int((now-ea)//86400)} hari, "
                        "credential/parkir di dalamnya bisa basi")
    else:
        info.append("file tanpa exported_at (export lama), umur file tidak terbukti")
    if "export_instance" in data and data["export_instance"] is not None:
        _str_ketat(data["export_instance"], 40, "export_instance")
    akun = data.get("accounts")
    if not isinstance(akun, list) or len(akun) > 5000:
        raise ValueError("accounts harus list maks 5000 akun")
    seen_nama, seen_sess = set(), set()
    for row in akun:
        if not isinstance(row, dict) or len(row) > 100:
            raise ValueError("baris akun import harus objek maks 100 field")
        if len(json.dumps(row, default=str)) > 256 * 1024:
            raise ValueError("baris akun import terlalu besar")
        nama = row.get("nama") or row.get("username") or ""
        if not isinstance(nama, str) or not _NAMA_RE.fullmatch(nama.strip()):
            raise ValueError("nama akun import tidak valid")
        canon = nama.strip().lower()
        if canon in seen_nama:
            raise ValueError(f"akun import dobel: {canon}")
        seen_nama.add(canon); row["nama"] = canon
        _known = set(eng.new_account(canon)) | {"username", "cookie"}
        for _k in list(row):
            if _k not in _known:
                del row[_k]  # field tak dikenal dibuang, tidak diteruskan
        if row.get("fingerprint_profiles") is not None:
            if not isinstance(row["fingerprint_profiles"], dict):
                raise ValueError("fingerprint_profiles harus objek")
            row["fingerprint_profiles"] = eng.fingerprint_profiles_bersih(
                row["fingerprint_profiles"])
        for _k in ("fingerprint_pin", "fingerprint_enrollment_candidate"):
            if row.get(_k) is not None:
                row[_k] = eng.fingerprint_bersih(row[_k])
        if row.get("device_pin") is not None:
            row["device_pin"] = eng.device_pin_bersih(row["device_pin"])
        for k in ("sessionid", "cookie_token", "cookie_kd", "cookie_door",
                  "cookie", "user_agent", "steel_profile_id",
                  "steel_profile_key_id", "feedback_info", "suspend_info",
                  "rest_info", "proxy_ip", "proxy_country",
                  "last_steel_session_id", "last_error_steel_session_id",
                  "last_steel_status", "last_steel_action", "last_error_info"):
            if k in row and row[k] is not None:
                _str_ketat(row[k], 2000 if k in ("sessionid", "cookie_token",
                           "cookie_kd", "cookie_door", "cookie") else 512, k)
        sess = str(row.get("sessionid") or "").strip()
        if sess:
            if sess in seen_sess:
                raise ValueError("sessionid import dobel antar akun")
            seen_sess.add(sess)
        for k in ("balance", "feedback_count", "proxy_salt",
                  "please_wait_count", "account_id"):
            if k in row and row[k] is not None:
                _angka_import(row[k], k, -1 if k == "balance" else 0, 1e9)
        # Timestamp kejadian lampau: masa depan = file rusak/dipalsu.
        for k in ("last_action", "last_submit", "balance_time",
                  "proxy_ip_time", "wd_error_time", "stopped_at",
                  "enabled_at", "wd_intent_at", "wd_intent_cleared_at",
                  "restored_at", "last_steel_session_at",
                  "last_error_steel_session_at"):
            if k in row and row[k] is not None:
                _angka_import(row[k], k, 0, now + 300)
        # Cooldown masa depan sah tapi terbatas (load engine cap 7 hari).
        for k in ("feedback_until", "suspend_recheck_at", "rest_until"):
            if k in row and row[k] is not None:
                _angka_import(row[k], k, 0, now + 7 * 86400 + 300)
        for k in ("enabled", "stopped", "sesi_mati", "feedback_probe",
                  "wd_armed"):
            if k in row and not isinstance(row[k], bool):
                raise ValueError(f"{k} harus boolean")
        for k in ("history", "attempt_history", "proxy_rotations",
                  "attempt_released"):
            if k in row:
                if not isinstance(row[k], list) or len(row[k]) > 2000:
                    raise ValueError(f"{k} harus list timestamp terbatas")
                for t in row[k]:
                    _angka_import(t, k, 0, now + 300)
        for k in ("queue", "claimed"):
            if k in row:
                if not isinstance(row[k], list) or len(row[k]) > 500:
                    raise ValueError(f"{k} harus list terbatas")
                for t in row[k]:
                    if isinstance(t, bool) or not isinstance(t, (int, str)) \
                            or len(str(t)) > 40:
                        raise ValueError(f"isi {k} tidak valid")
        for k in ("steel_profiles", "ua_profiles"):
            if k in row and row[k] is not None:
                if not isinstance(row[k], dict) or len(row[k]) > 50:
                    raise ValueError(f"{k} harus objek terbatas")
                for kk, vv in row[k].items():
                    if len(str(kk)) > 40 or not isinstance(vv, str) or len(vv) > 512:
                        raise ValueError(f"isi {k} tidak valid")
        for k in ("blocked_tasks", "claimed_at", "queue_at"):
            if k in row and row[k] is not None:
                if not isinstance(row[k], dict) or len(row[k]) > 2000:
                    raise ValueError(f"{k} harus objek terbatas")
                hi = now + 7 * 86400 + 300 if k == "blocked_tasks" else now + 300
                for kk, vv in row[k].items():
                    if len(str(kk)) > 40:
                        raise ValueError(f"kunci {k} tidak valid")
                    _angka_import(vv, k, 0, hi)
        if row.get("pending_task") is not None:
            p = eng.valid_pending(row["pending_task"])
            if not p:
                raise ValueError(f"pending_task {canon} tidak valid, import ditolak "
                                 "(tidak dikarantina diam-diam)")
            row["pending_task"] = p
        if row.get("wd_intent") is not None:
            w = row["wd_intent"]
            if not isinstance(w, dict) or len(w) > 20:
                raise ValueError(f"wd_intent {canon} tidak valid")
            _angka_import(w.get("amount"), "wd_intent.amount", 0.0001, 1e6)
            _angka_import(w.get("created_at"), "wd_intent.created_at", 1, now + 300)
            row["wd_intent"] = {"amount": float(w["amount"]),
                                "created_at": float(w["created_at"])}
    bersih = {"accounts": akun}
    if isinstance(data.get("settings"), dict):
        s_bersih = {}
        for k, (lo, hi) in _IMPORT_SETTING_AMAN.items():
            if k in data["settings"] and data["settings"][k] is not None:
                x = _angka_import(data["settings"][k], f"settings.{k}", lo, hi)
                if x != int(x):
                    raise ValueError(f"settings.{k} harus bilangan bulat")
                s_bersih[k] = int(x)
        bersih["settings"] = s_bersih
    elif "settings" in data:
        raise ValueError("settings import harus objek")
    if "wd_log" in data:
        if not isinstance(data["wd_log"], list) or len(data["wd_log"]) > 5000:
            raise ValueError("wd_log import harus list terbatas")
        for w in data["wd_log"]:
            if not isinstance(w, dict) or len(w) > 30:
                raise ValueError("baris wd_log import tidak valid")
            _angka_import(w.get("time"), "wd_log.time", 0, now + 300)
            _angka_import(w.get("amount"), "wd_log.amount", 0, 1e9)
            if str(w.get("status") or "") not in ("submitted", "repeated",
                                                  "unknown", "error", "skip"):
                raise ValueError("status wd_log import tidak dikenal")
            for k in ("account", "wallet_masked", "message", "code",
                      "withdrawal_id"):
                if k in w and w[k] is not None:
                    _str_ketat(w[k], 300, f"wd_log.{k}")
        bersih["wd_log"] = data["wd_log"]
    if "deleted" in data:
        if not isinstance(data["deleted"], dict) or len(data["deleted"]) > 10000:
            raise ValueError("deleted import harus objek terbatas")
        for k, v in data["deleted"].items():
            if len(str(k)) > 80 or not isinstance(v, dict) or len(v) > 100:
                raise ValueError("tombstone import tidak valid")
            if len(json.dumps(v, default=str)) > 64 * 1024:
                raise ValueError("tombstone import terlalu besar")
            # deleted_at WAJIB ada & sah: tombstone tanpa waktu
            # tidak boleh lolos lalu diabaikan engine (akun hidup lagi).
            _angka_import(v.get("deleted_at"), "deleted_at", 1, now + 300)
        bersih["deleted"] = {eng.tombstone_key(k): eng.sanitize_tombstone(v) for k, v in data["deleted"].items() if eng.tombstone_key(k)}
    if "rem" in data and data["rem"] is not None:
        r = data["rem"]
        if not isinstance(r, dict) or len(r) > 20:
            raise ValueError("rem import harus objek terbatas")
        rem = {}
        for k in ("circuit_until", "canary_until", "fleet_stopped_at",
                  "fleet_started_at"):
            if k in r and r[k] is not None:
                rem[k] = _angka_import(r[k], f"rem.{k}", 0, now + 48 * 3600 + 300)
        if r.get("canary_nama"):
            if not isinstance(r["canary_nama"], str) or \
                    not _NAMA_RE.fullmatch(r["canary_nama"].strip()):
                raise ValueError("rem.canary_nama tidak valid")
            rem["canary_nama"] = r["canary_nama"].strip().lower()
        if "canary_attempts" in r and r["canary_attempts"] is not None:
            rem["canary_attempts"] = int(_angka_import(
                r["canary_attempts"], "rem.canary_attempts", 0, 100))
        for k in ("canary_failed", "fleet_stopped"):
            if k in r:
                if not isinstance(r[k], bool):
                    raise ValueError(f"rem.{k} harus boolean")
                rem[k] = r[k]
        for k in ("fleet_stopped_at", "fleet_started_at"):
            if rem.get(k, 0) > now + 300:
                raise ValueError(f"rem.{k} masa depan tidak valid")
        bersih["rem"] = rem
    if "app" in data: bersih["app"] = data["app"]
    if "version" in data: bersih["version"] = data["version"]
    if data.get("exported_at"): bersih["exported_at"] = float(data["exported_at"])
    return json.dumps(bersih), "; ".join(info)


HTML = r"""<!doctype html><html lang="id"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Panel Steel</title><style>
:root{--bg:#0b1017;--panel:#131c2a;--panel2:#182335;--panel3:#1d2a3f;--line:#26344b;--line2:#31425f;--text:#eef4ff;--muted:#9fb0c7;--faint:#71839d;--mint:#2ee6a8;--blue:#5ea8ff;--amber:#fbbf24;--rose:#fb7185;--radius:18px;--shadow:0 18px 50px rgba(0,0,0,.28)}
*{box-sizing:border-box}body{margin:0;background:radial-gradient(900px 500px at 85% -10%,rgba(46,230,168,.10),transparent 60%),radial-gradient(800px 480px at -10% 0,rgba(94,168,255,.10),transparent 55%),var(--bg);color:var(--text);font-family:Inter,ui-sans-serif,system-ui,sans-serif}
button,input,select,textarea{font:inherit}button{cursor:pointer}
.app{min-height:100vh;display:grid;grid-template-columns:248px minmax(0,1fr)}
.sidebar{position:sticky;top:0;height:100vh;padding:22px 16px;border-right:1px solid var(--line);background:rgba(11,16,23,.86);display:flex;flex-direction:column;gap:18px;overflow:auto}
.brand{display:flex;gap:12px;align-items:center;padding:4px 6px}
.logo{width:42px;height:42px;border-radius:13px;display:grid;place-items:center;background:linear-gradient(145deg,#2ee6a8,#159a73);color:#042117;font-weight:900}
.brand h1{font-size:18px;margin:0}.brand p{margin:4px 0 0;color:var(--muted);font-size:12px}
.nav{display:grid;gap:5px}.nav button{display:flex;gap:11px;width:100%;padding:11px 12px;border:1px solid transparent;border-radius:12px;background:transparent;color:var(--muted);text-align:left;font-weight:650}
.nav button.on{background:var(--panel2);border-color:var(--line);color:var(--text)}
.nav .count{margin-left:auto;background:var(--panel3);border:1px solid var(--line2);border-radius:999px;padding:1px 7px;font-size:11px}
.side-card{margin-top:auto;padding:14px;border:1px solid var(--line);border-radius:16px;background:var(--panel)}
.side-card p{color:var(--muted);font-size:12px;line-height:1.55}
.main{min-width:0;padding:26px clamp(14px,3vw,38px) 120px}
.topbar{display:flex;gap:14px;margin-bottom:20px;flex-wrap:wrap}
.topbar h2{margin:0;font-size:clamp(24px,3vw,34px)}.topbar p{margin:6px 0 0;color:var(--muted);font-size:14px}
.top-actions{margin-left:auto;display:flex;gap:9px;flex-wrap:wrap}
.btn{border:1px solid var(--line2);background:var(--panel2);color:var(--text);border-radius:12px;padding:10px 14px;font-weight:750;font-size:13px}
.btn.primary{background:var(--mint);border-color:var(--mint);color:#05281c}
.btn.danger{background:rgba(251,113,133,.12);border-color:rgba(251,113,133,.42);color:#fecdd3}
.btn.small{padding:7px 10px;font-size:12px}.btn:disabled{opacity:.5}
.hero{display:grid;grid-template-columns:minmax(0,1.35fr) minmax(280px,.65fr);gap:16px;margin-bottom:16px}
.panel{background:linear-gradient(180deg,rgba(24,35,53,.94),rgba(19,28,42,.94));border:1px solid var(--line);border-radius:var(--radius);box-shadow:var(--shadow)}
.balance,.safety,.cost-main,.cost-note,.form-card{padding:20px}
.eyebrow{color:var(--faint);font-size:11px;font-weight:850;letter-spacing:.12em;text-transform:uppercase}
.amount{font-size:clamp(36px,5vw,56px);font-weight:900;margin:8px 0 4px}
.sub{color:var(--muted);font-size:13px;line-height:1.6}
.balance-grid,.cost-grid{display:grid;grid-template-columns:repeat(3,1fr);gap:10px;margin-top:18px}
.cost-grid{grid-template-columns:repeat(4,1fr)}
.mini{background:rgba(11,16,23,.34);border:1px solid var(--line);border-radius:14px;padding:12px}
.mini span{display:block;color:var(--muted);font-size:11px}.mini b{display:block;margin-top:4px;font-size:17px}
.safety-list{display:grid;gap:9px;margin-top:14px}
.safety-list div{display:flex;justify-content:space-between;padding:10px 11px;background:rgba(11,16,23,.32);border:1px solid var(--line);border-radius:12px;font-size:12px}
.kpis{display:grid;grid-template-columns:repeat(5,1fr);gap:12px;margin-bottom:16px}
.kpi{padding:16px;text-align:left;color:var(--text)}.kpi b{display:block;font-size:30px;margin:8px 0 2px}
.kpi .label{color:var(--muted);font-size:12px;font-weight:750}.kpi span{color:var(--faint);font-size:12px}
.dot{display:inline-block;width:9px;height:9px;border-radius:50%;margin-right:6px}
.alerts{display:grid;gap:10px;margin-bottom:16px}
.alert{display:flex;gap:12px;align-items:center;padding:14px 16px;border-radius:16px;border:1px solid}
.alert.amber{background:rgba(251,191,36,.08);border-color:rgba(251,191,36,.32)}
.alert.rose{background:rgba(251,113,133,.08);border-color:rgba(251,113,133,.32)}
.alert h3{margin:0;font-size:14px}.alert p{margin:3px 0 0;color:var(--muted);font-size:12.5px}
.alert button{margin-left:auto}
.section-head{display:flex;gap:14px;margin:22px 0 13px;flex-wrap:wrap}
.section-head h3{margin:0;font-size:21px}.section-head p{margin:4px 0 0;color:var(--muted);font-size:13px}
.section-head .btn{margin-left:auto}
.toolbar{display:flex;gap:9px;flex-wrap:wrap;align-items:center;padding:12px;margin-bottom:14px}
input,select,textarea{width:100%;background:#0d1522;border:1px solid var(--line);border-radius:12px;color:var(--text);padding:11px 12px;outline:none;margin:4px 0 10px}
select{width:auto}.search{flex:1 1 220px}.search input{margin:0}
.chips{display:flex;gap:7px;flex-wrap:wrap}
.chip{border:1px solid var(--line);background:transparent;color:var(--muted);border-radius:999px;padding:8px 11px;font-size:12px;font-weight:750}
.chip.on{background:var(--panel3);color:var(--text);border-color:var(--line2)}
.grid{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:14px}
.card{padding:18px;position:relative;overflow:hidden}
.card:before{content:"";position:absolute;left:0;top:0;bottom:0;width:3px;background:var(--mint)}
.card.warn:before{background:var(--amber)}.card.bad:before{background:var(--rose)}
.card-top{display:flex;gap:12px}.avatar{width:44px;height:44px;border-radius:14px;display:grid;place-items:center;background:#24344e;border:1px solid var(--line2);font-weight:900;flex:none}
.card h4{margin:1px 0 4px;font-size:16px;word-break:break-all}.meta{color:var(--muted);font-size:12px;line-height:1.5}
.badge{margin-left:auto;padding:5px 8px;border-radius:999px;font-size:11px;font-weight:850;white-space:nowrap;height:max-content}
.badge.green{background:rgba(46,230,168,.12);color:#7ff0c8}.badge.amber{background:rgba(251,191,36,.12);color:#fde68a}
.badge.rose{background:rgba(251,113,133,.12);color:#fecdd3}.badge.blue{background:rgba(94,168,255,.12);color:#bfdbfe}
.card-stats{display:grid;grid-template-columns:repeat(3,1fr);gap:9px;margin:16px 0}
.card-stats div{background:rgba(11,16,23,.32);border:1px solid var(--line);border-radius:13px;padding:10px}
.card-stats span{display:block;color:var(--faint);font-size:10.5px;text-transform:uppercase}
.card-stats b{display:block;margin-top:4px;font-size:15px}
.progress{height:8px;background:#0d1522;border:1px solid var(--line);border-radius:999px;overflow:hidden}
.progress i{display:block;height:100%;background:linear-gradient(90deg,#159a73,var(--mint))}
.progress-label{display:flex;justify-content:space-between;color:var(--muted);font-size:11.5px;margin:0 0 7px}
.ip{display:flex;gap:8px;flex-wrap:wrap;margin-top:13px;color:var(--muted);font-size:12px}
.ip span,.ip a{padding:6px 8px;border:1px solid var(--line);border-radius:999px}
.ip a,.bukti{color:#7ff0c8;text-decoration:none;font-weight:800}.ip a:hover,.bukti:hover{text-decoration:underline}
.actions{display:flex;gap:7px;flex-wrap:wrap;margin-top:15px}.actions .btn{flex:1}
.table-wrap{overflow:auto}.table{width:100%;border-collapse:collapse;min-width:720px}
.table th,.table td{padding:12px 14px;border-bottom:1px solid var(--line);text-align:left;font-size:13px}
.table th{color:var(--faint);font-size:11px;text-transform:uppercase}
.form-grid{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:16px}
.form-card h3{margin:0 0 5px}.form-card>p{margin:0 0 16px;color:var(--muted);font-size:13px;line-height:1.55}
label{font-size:13px;color:var(--muted);font-weight:650}.kecil{font-size:12px;color:var(--muted);line-height:1.55}
.warn{color:var(--amber);font-size:13px}.two{display:grid;grid-template-columns:1fr 1fr;gap:11px}
.cost-hero{display:grid;grid-template-columns:minmax(0,1.25fr) minmax(300px,.75fr);gap:16px;margin-bottom:16px}
.command{position:fixed;left:272px;right:24px;bottom:18px;z-index:20;display:flex;gap:9px;align-items:center;padding:12px;border:1px solid var(--line2);border-radius:18px;background:rgba(15,22,34,.94);box-shadow:var(--shadow)}
.command .state{color:var(--muted);font-size:12px;white-space:nowrap}.command .state b{color:var(--text);display:block;font-size:13px}
.command .btn{flex:1;padding:12px}
#msg{color:var(--mint);font-size:13px;margin:0 0 12px;min-height:18px}
#imp_status{font-size:13px;margin:8px 0;color:var(--mint);word-break:break-all}
#imp_status.err{color:#fecdd3}
#imp_bar_wrap{display:none;background:#0d1522;border-radius:99px;height:12px;overflow:hidden;margin:6px 0 10px}
#imp_bar{height:100%;width:0;background:var(--mint)}
.event{padding:12px 16px;border-bottom:1px solid var(--line);font-size:13px}
.event time{color:var(--faint);font-size:12px;margin-right:10px}
.empty{padding:36px;text-align:center;color:var(--muted)}
@media(max-width:1050px){.app{grid-template-columns:1fr}.sidebar{position:static;height:auto}.nav{grid-template-columns:repeat(4,1fr)}.side-card{display:none}.command{left:14px;right:14px}.hero,.cost-hero{grid-template-columns:1fr}.kpis{grid-template-columns:repeat(3,1fr)}}
@media(max-width:760px){.main{padding:18px 12px 150px}.nav{grid-template-columns:repeat(2,1fr)}.grid,.form-grid{grid-template-columns:1fr}.kpis{grid-template-columns:repeat(2,1fr)}.cost-grid{grid-template-columns:repeat(2,1fr)}.command{flex-wrap:wrap}.command .state{width:100%}.command .btn{flex:1 1 42%}}
.w-auto{width:auto}.w-full{width:100%}.mt16{margin-top:16px}.mb12{margin-bottom:12px}.mb16{margin-bottom:16px}.m60{margin:6px 0}.minw0{min-width:0}.big22{font-size:22px;font-weight:900;margin:6px 0 2px}
</style></head><body>
<div class="app">
<aside class="sidebar">
 <div class="brand"><div class="logo">PS</div><div><h1>Panel Steel</h1><p>Steel browser operations</p></div></div>
 <nav class="nav" id="nav"></nav>
 <div class="side-card" id="sideBiaya"></div>
</aside>
<main class="main">
 <header class="topbar"><div><h2 id="judul">Ringkasan operasi</h2><p id="subjudul"></p></div>
 <div class="top-actions"><button class="btn" data-act="set" data-var="tab" data-val="setting">＋ Tambah akun</button>
 <button class="btn" data-act="logout">Logout</button></div></header>
 <div id="msg"></div><div id="isi">Memuat…</div>
</main></div>
<div class="command"><div class="state" id="bawah"></div>
<button class="btn primary" data-act="aksi" data-cmd="start_all">▶ Jalankan semua</button>
<button class="btn" data-act="aksi" data-cmd="start_ulang">↻ Jalankan ulang</button>
<button class="btn" data-act="aksi" data-cmd="cek">Cek</button>
<button class="btn danger" data-act="aksi" data-cmd="stop_all">■ Stop semua</button></div>
<script>
document.addEventListener("click",e=>{const el=e.target.closest("[data-act]");if(!el)return;const a=el.dataset.act;
 if(a==="aksi")aksi(el.dataset.cmd,el.dataset.nama||"");
 else if(a==="set"){const v=el.dataset.val;if(el.dataset.var==="tab")tab=v;else if(el.dataset.var==="filter")filter=v;else if(el.dataset.var==="histCat")histCat=v;else if(el.dataset.var==="wdFilter")wdFilter=v;gambar();}
 else if(a==="hapusAkun")hapusAkun(el.dataset.nama);
 else if(a==="resetParkir")resetParkir(el.dataset.nama);
 else if(a==="resolvePending")resolvePending(el.dataset);
 else if(a==="enrollment")enrollment(el.dataset);
 else if(a==="resolveWd")resolveWd(el.dataset);
 else if(a==="resolveOrphan")resolveOrphan(el.dataset);
 else if(a==="keyHapus"){if(confirm("Hapus key ini dari stok?"))keyAksi("hapus",el.dataset.id);}
 else if(a==="keyReset")keyAksi("reset",el.dataset.id);
 else if(window[a])window[a]();});
document.addEventListener("input",e=>{const el=e.target.closest("[data-input]");if(!el)return;
 if(el.dataset.input==="cari"){cari=el.value;gambarDaftar();}
 else if(el.dataset.input==="histCari"){histCari=el.value;gambar();}});
document.addEventListener("change",e=>{const el=e.target.closest("[data-change]");if(!el)return;
 if(el.dataset.change==="pilihFile")pilihFile(el);
 else if(el.dataset.change==="urut"){urut=el.value;gambarDaftar();}});
new MutationObserver(()=>{document.querySelectorAll("[data-w]").forEach(el=>el.style.width=Math.max(0,Math.min(100,parseFloat(el.dataset.w)||0))+"%");
 document.querySelectorAll("[data-bg]").forEach(el=>el.style.background=el.dataset.bg);
 document.querySelectorAll("[data-display]").forEach(el=>el.style.display=el.dataset.display);}).observe(document.documentElement,{childList:true,subtree:true});

let csrf="",data=null,tab="dashboard",cari="",filter="semua",urut="status",wdFilter="semua",histCat="semua",histCari="";
let impFile=null,impStatus="",impErr=false,impBusy=false,impPct=-1;
const $=id=>document.getElementById(id);
const esc=s=>String(s??"").replace(/[&<>\"'`]/g,c=>({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;","`":"&#96;"}[c]));
const jsq=s=>esc(JSON.stringify(String(s??"")));
const uang=v=>"$"+Number(v||0).toFixed(4);
const bukti=(url,id,label)=>url?`<a class="bukti" href="${esc(url)}" target="_blank" rel="noopener">🎬 ${label||"Bukti video Steel"}${id?" "+esc(String(id).slice(0,8)):""}</a>`:"";
async function api(path,body){const r=await fetch(path,{method:body?"POST":"GET",
 headers:{"Content-Type":"application/json","X-CSRF":csrf},body:body?JSON.stringify(body):undefined});
 const j=await r.json().catch(()=>({}));if(j.csrf)csrf=j.csrf;
 if(j.pesan)$("msg").textContent=j.pesan;return j;}
async function muat(){data=await api("/api/status");gambar();}
async function logout(){await api("/api/logout",{});location.reload();}
function sisa(ts){if(!ts)return"";let d=Math.max(0,ts-Date.now()/1000);
 return " ("+Math.floor(d/3600)+"j "+Math.floor(d%3600/60)+"m lagi)";}
function kelas(a){if(a.tab==="suspend")return["bad","rose"];
 if(a.tab==="feedback"||String(a.status).includes("jeda"))return["warn","amber"];
 if(["macet","SESI MATI"].includes(a.status))return["bad","blue"];
 return["","green"];}
function kartu(a){const[cc,bc]=kelas(a),max=data.settings.max_hari||240;
 const pct=Math.min(100,a.hari_ini/max*100);
 return `<article class="panel card ${cc}"><div class="card-top">
 <div class="avatar">${esc(a.nama.slice(0,2).toUpperCase())}</div>
 <div class="minw0"><h4>@${esc(a.nama)}</h4><div class="meta">Status ${esc(a.status)}${a.running?" · jalan":""}${a.target&&a.target!=="-"?" · target "+esc(a.target):""}</div></div>
 <span class="badge ${bc}">${a.enabled?"":"NONAKTIF · "}${a.stopped?"STOP · ":""}${esc(a.status)}</span></div>
 <div class="card-stats"><div><span>Saldo</span><b>${a.balance>=0?uang(a.balance):"-"}</b></div>
 <div><span>Tugas 24 jam</span><b>${a.hari_ini}/${max}</b></div>
 <div><span>Antrean / Review</span><b>Q${a.queue} · A${a.approved>=0?a.approved:"-"}/R${a.review>=0?a.review:"-"}</b></div></div>
 <div class="progress-label"><span>Pemakaian cap harian</span><span>${Math.round(pct)}%</span></div>
 <div class="progress"><i data-w="${pct}"></i></div>
 <div class="ip"><span>🌐 IP proxy: ${a.proxy_ip?esc(a.proxy_ip):(a.proxy_on?"belum dicek":"proxy mati")}</span>
 <span>◈ profile Steel ${a.profile_set?"tersimpan":"belum"}</span>
 ${a.last_steel_session_url?bukti(a.last_steel_session_url,a.last_steel_session_id,"Session terakhir"):""}
 ${a.last_error_steel_session_url&&a.last_error_steel_session_id!==a.last_steel_session_id?bukti(a.last_error_steel_session_url,a.last_error_steel_session_id,"Bukti error terakhir"):""}</div>
 ${a.info?`<p class="warn">! ${esc(a.info)}${sisa(a.feedback_until||a.suspend_recheck_at||a.rest_until)}</p>`:""}
 ${a.pending_task?`<p class="warn">⏳ Pending tugas #${esc(a.pending_task.id)} (${esc(a.pending_task.action)} → ${esc(a.pending_task.target)}), state <b>${esc(a.pending_task.state)}</b>, umur ${Math.floor((a.pending_age_sec||0)/60)} menit${a.pending_manual?" — <b>perlu resolve manual</b>":" — belum lewat TTL, worker/panel lain mungkin masih memproses"}. Cek pr.social sendiri dulu; resolve tidak klik ulang, tugas diblokir 7 hari.</p>`:""}
 ${a.enrollment?`<p class="warn">◈ Fingerprint Steel beda katalog: candidate <b>${esc(a.enrollment.model)} / Android ${esc(a.enrollment.platform_version)}</b> menunggu keputusan. Setujui hanya kalau session terakhir memang akun ini; sesudah setujui pin terikat profile itu.</p>`:""}
 ${a.wd_unknown?`<p class="warn">⇩ WD belum jelas $${esc(Number(a.wd_intent_amount||0).toFixed(2))} (wd_intent tersimpan): withdraw mungkin sudah terkirim, panel tidak submit ulang. Cek saldo/wallet pr.social dulu, baru resolve manual.</p>`:""}
 <div class="actions">${a.running?`<button class="btn danger small" data-act="aksi" data-cmd="stop" data-nama="${esc(a.nama)}">■ Stop akun</button>`
  :`<button class="btn primary small" data-act="aksi" data-cmd="start" data-nama="${esc(a.nama)}">${a.tab==="akun"?"▶ Jalankan":"↻ Coba lagi"}</button>`}
 <button class="btn small" data-act="aksi" data-cmd="ganti_ip" data-nama="${esc(a.nama)}">Ganti IP</button>
 <button class="btn small" data-act="resetParkir" data-nama="${esc(a.nama)}">Reset parkir</button>
 <button class="btn small" data-act="aksi" data-cmd="toggle" data-nama="${esc(a.nama)}">${a.enabled?"Nonaktifkan":"Aktifkan"}</button>
 ${a.pending_task?`<button class="btn small danger" data-act="resolvePending" data-nama="${esc(a.nama)}" data-pid="${esc(a.pending_task.id)}" data-state="${esc(a.pending_task.state)}" data-claimed="${esc(a.pending_task.claimed_at)}">Resolve pending</button>`:""}
 ${a.enrollment?`<button class="btn small" data-act="enrollment" data-cmd="enrollment_approve" data-nama="${esc(a.nama)}" data-model="${esc(a.enrollment.model)}" data-pv="${esc(a.enrollment.platform_version)}" data-at="${esc(a.enrollment.enrollment_at)}">Setujui fingerprint</button><button class="btn small danger" data-act="enrollment" data-cmd="enrollment_clear" data-nama="${esc(a.nama)}" data-model="${esc(a.enrollment.model)}" data-pv="${esc(a.enrollment.platform_version)}" data-at="${esc(a.enrollment.enrollment_at)}">Bersihkan candidate</button>`:""}
 ${a.wd_unknown?`<button class="btn small danger" data-act="resolveWd" data-nama="${esc(a.nama)}" data-amount="${esc(a.wd_intent_amount||0)}" data-created="${esc(a.wd_intent_created_at||0)}">Resolve WD</button>`:""}
 <button class="btn small" data-act="hapusAkun" data-nama="${esc(a.nama)}">Hapus</button></div></article>`;}
function navGambar(){const st=data.stats,b=data.biaya;
 const tabs=[["dashboard","⌂","Ringkasan",""],["akun","◎","Akun",st.aktif],
 ["feedback","◷","Feedback",st.feedback],["suspend","⛔","Suspend",st.suspend],
 ["biaya","$","Biaya Steel",b.alert?"!":b.keys_sehat],["wd","⇩","Log WD",""],
 ["riwayat","≡","Riwayat",""],["setting","⚙","Setting",""]];
 $("nav").innerHTML=tabs.map(([k,i,n,c])=>`<button class="${tab===k?"on":""}" data-act="set" data-var="tab" data-val="${k}"><span>${i}</span>${n}${c!==""?`<span class="count">${c}</span>`:""}</button>`).join("");
 $("sideBiaya").innerHTML=`<div class="eyebrow">Biaya Steel</div>
 <div class="big22">${b.sisa_estimasi===null?"belum sync":uang(b.sisa_estimasi)} <span class="kecil">estimasi sisa</span></div>
 <p>Burn ${uang(b.burn_per_hari)}/hari${b.habis_hari!==null?" · habis ±"+b.habis_hari+" hari":""}<br>
 Stok key sehat: <b>${b.keys_sehat}/${b.keys.length}</b> (rotasi otomatis)</p>
 <button class="btn small w-full" data-act="set" data-var="tab" data-val="biaya">Lihat biaya & stok key</button>`;
 $("bawah").innerHTML=`<b>${st.running?"Sistem berjalan":"Sistem berhenti"}</b>${st.aktif} aktif · ${st.feedback} Feedback · ${st.suspend} Suspend`;}
function gambar(){if(!data||!data.stats)return;navGambar();
 const st=data.stats,b=data.biaya,s=data.settings;
 const judul={dashboard:["Ringkasan operasi","Pantau akun, saldo, risiko, biaya Steel, dan aktivitas."],
 akun:["Akun aktif","Akun sehat yang boleh claim tugas follow dan like."],
 feedback:["Feedback","Berhenti total sampai cooldown selesai, lalu recheck 1x."],
 suspend:["Suspend","Checkpoint terparkir, pulihkan manual satu per satu."],
 biaya:["Biaya Steel","creditsUsed tercatat, estimasi sisa, burn rate, stok + rotasi API key."],
 wd:["Log withdraw","Auto WD di atas $0.10, wallet tersamar."],
 riwayat:["Riwayat","Dipisah per kategori: sukses, error, Feedback, Suspend, WD, Biaya Steel, sistem."],
 setting:["Setting & akun","Stok API key, proxy, ritme tugas, akun, dan backup."]}[tab];
 $("judul").textContent=judul[0];$("subjudul").textContent=judul[1]+" · "+new Date().toLocaleString("id-ID");
 let h="";
 if(tab==="dashboard"){
  h=`<div class="hero"><article class="panel balance"><div class="eyebrow">Total saldo pr.social</div>
  <div class="amount">${uang(st.saldo)}</div>
  <div class="sub">${st.total} akun · follow + like · Auto WD &gt; $0.10</div>
  <div class="balance-grid"><div class="mini"><span>Siap WD</span><b>${st.siap_wd} akun</b></div>
  <div class="mini"><span>Biaya Steel hari ini</span><b>${uang(b.hari_ini)}</b></div>
  <div class="mini"><span>Session Steel tercatat</span><b>${b.sessions}</b></div></div></article>
  <article class="panel safety"><div class="eyebrow">Rem keamanan P0</div>
  <h3 class="m60">${data.circuit_until&&data.circuit_until>Date.now()/1000?"Circuit breaker AKTIF":"Fleet terkendali"}</h3>
  <div class="safety-list"><div><span>Paralel Steel (maks 50, 10/key)</span><b>${s.paralel}</b></div>
  <div><span>Attempt budget fleet/jam</span><b>${s.fleet_attempt_jam}</b></div>
  <div><span>Circuit breaker</span><b>${data.circuit_until&&data.circuit_until>Date.now()/1000?"AKTIF"+sisa(data.circuit_until):"tidak aktif"}${data.canary_nama?" · canary "+esc(data.canary_nama):""}</b></div>
  <div><span>Stok API key sehat</span><b>${b.keys_sehat}/${b.keys.length}</b></div>
  <div><span>Lock akun bersama</span><b>${esc(data.lock_dir||"-")}</b></div></div>
  <p class="sub">Panel lama hanya ikut lock kalau PANEL_LOCK_DIR sama persis + user sama. Jangan dobel jalan manual.</p></article></div>
  <div class="kpis">${[["Aktif",st.aktif,"Berjalan / antre","#2ee6a8","akun"],
   ["Jeda",st.jeda,"Istirahat antar tugas","#fbbf24","akun"],
   ["STOP",st.stop,"Berhenti / sesi mati","#fb7185","akun"],
   ["Feedback",st.feedback,"Cooldown total","#f59e0b","feedback"],
   ["Suspend",st.suspend,"Checkpoint terparkir","#e879f9","suspend"]]
   .map(([n,v,d,c,t])=>`<button class="panel kpi" data-act="set" data-var="tab" data-val="${t}"><span class="label"><span class="dot" data-bg="${c}"></span>${n}</span><b>${v}</b><span>${d}</span></button>`).join("")}</div>
  <div class="alerts">
  ${data.disk_stale?`<div class="alert rose"><div><h3>State di disk berubah oleh proses/panel lain</h3><p>Data di layar bisa stale. Start & resolve ditahan sampai panel ini sinkron (restart panel ini, atau STOP semua lalu cek ulang). Jangan jalan dobel dua panel.</p></div></div>`:""}
  ${data.state_corrupt_no_backup?`<div class="alert rose"><div><h3>State korup tanpa backup valid — panel fail-closed</h3><p>Pulihkan state.json, akun tidak jalan.</p></div></div>`:""}${data.corrupt_restored?`<div class="alert rose"><div><h3>State korup dipulihkan dari backup</h3><p>Cek akun/parkir/pending sebelum jalan.</p></div></div>`:""}
  ${b.wallet_belum_sync?`<div class="alert rose"><div><h3>Saldo Wallet Steel belum sync</h3><p>Session ditahan (fail-closed) sampai sync di Biaya Steel.</p></div></div>`:""}
  ${b.release_unknown?`<div class="alert amber"><div><h3>${b.release_unknown} session release tidak terkonfirmasi (orphan)</h3><p>Session Steel mungkin masih hidup maks 5 menit (timeout session), biaya ditagih maksimum. Daftar + link bukti di tab Biaya Steel / Riwayat; cek di app.steel.dev, jangan buat session dobel buat akun yang sama.</p></div><button class="btn small" data-act="set" data-var="tab" data-val="biaya">Lihat orphan</button></div>`:""}
  ${data.accounts.some(a=>a.pending_task)?`<div class="alert amber"><div><h3>${data.accounts.filter(a=>a.pending_task).length} akun pending tugas</h3><p>State uncertain/action_started tidak diklik ulang. Cek pr.social, lalu Resolve pending di card akun (reauth).</p></div></div>`:""}
  ${data.accounts.some(a=>a.wd_unknown)?`<div class="alert rose"><div><h3>${data.accounts.filter(a=>a.wd_unknown).length} akun WD belum jelas</h3><p>wd_intent tersimpan, panel tidak submit ulang. Cek saldo/wallet, lalu Resolve WD di card akun / tab Log WD (reauth).</p></div><button class="btn small" data-act="set" data-var="tab" data-val="wd">Log WD</button></div>`:""}
  ${b.budget_stop&&!b.wallet_belum_sync?`<div class="alert rose"><div><h3>Budget/sisa kredit Steel habis</h3><p>Session baru ditahan sampai sync/top-up.</p></div></div>`:""}
  ${b.alert?`<div class="alert amber"><div><h3>Estimasi kredit Steel menipis</h3><p>Sisa ${uang(b.sisa_estimasi)} · burn ${uang(b.burn_per_hari)}/hari. Tambah stok API key / top-up.</p></div><button class="btn small" data-act="set" data-var="tab" data-val="biaya">Biaya Steel</button></div>`:""}
  ${b.keys_sehat===0?`<div class="alert rose"><div><h3>Tidak ada API key Steel sehat</h3><p>Semua key habis/cooldown. Tambah key baru di Biaya Steel.</p></div><button class="btn small" data-act="set" data-var="tab" data-val="biaya">Tambah key</button></div>`:""}
  ${st.feedback?`<div class="alert amber"><div><h3>${st.feedback} akun Feedback cooldown</h3><p>Berhenti total, recheck 1x sesudah cooldown.</p></div><button class="btn small" data-act="set" data-var="tab" data-val="feedback">Tinjau</button></div>`:""}
  ${st.suspend?`<div class="alert rose"><div><h3>${st.suspend} akun Suspend/checkpoint</h3><p>Jangan pulihkan massal.</p></div><button class="btn small" data-act="set" data-var="tab" data-val="suspend">Tinjau</button></div>`:""}
  </div><div class="section-head"><div><h3>Akun</h3><p>Preview akun tab Akun.</p></div>
  <button class="btn" data-act="set" data-var="tab" data-val="akun">Lihat semua</button></div>
  <div class="grid">${data.accounts.filter(a=>a.tab==="akun").slice(0,6).map(kartu).join("")||'<div class="panel empty">Belum ada akun.</div>'}</div>`;
 }else if(["akun","feedback","suspend"].includes(tab)){
  h=`<div class="section-head"><div><h3>${judul[0]}</h3><p>${judul[1]}</p></div>
  <button class="btn primary" data-act="set" data-var="tab" data-val="setting">＋ Tambah / perbaiki akun</button></div>`;
  if(tab==="akun")h+=`<div class="panel toolbar"><div class="search"><input placeholder="Cari akun…" value="${esc(cari)}" data-input="cari"></div>
  <div class="chips">${[["semua","Semua"],["jeda","● Jeda"],["stop","● STOP"],["macet","● Macet"],["siap_wd","● Siap WD"],["sesi","Sesi Mati"]]
   .map(([k,n])=>`<button class="chip ${filter===k?"on":""}" data-act="set" data-var="filter" data-val="${k}">${n}</button>`).join("")}</div>
  <select data-change="urut"><option value="status">Urutkan: Status</option>
  <option value="saldo" ${urut==="saldo"?"selected":""}>Urutkan: Saldo</option>
  <option value="nama" ${urut==="nama"?"selected":""}>Urutkan: Nama</option></select></div><div id="daftar"></div>`;
  else{const list=data.accounts.filter(a=>a.tab===tab);
   h+=`<div class="grid">${list.map(kartu).join("")||'<div class="panel empty">Tidak ada akun.</div>'}</div>`;}
 }else if(tab==="biaya"){
  h=`<div class="cost-hero"><article class="panel cost-main">
  <div class="eyebrow">Estimasi sisa kredit Steel</div>
  <div class="amount">${b.sisa_estimasi===null?"—":uang(b.sisa_estimasi)}</div>
  <div class="sub">${b.wallet_sync_at?`Saldo Wallet sync terakhir ${uang(b.wallet_balance_usd)} · burn ${uang(b.burn_per_hari)}/hari${b.habis_hari!==null?" · habis ±"+b.habis_hari+" hari":""}`:"Belum sync saldo Wallet. Isi saldo resmi dari Wallet Steel di kanan."}</div>
  <div class="cost-grid">
  <div class="mini"><span>Terpakai hari ini</span><b>${uang(b.hari_ini)}</b></div>
  <div class="mini"><span>Terpakai 30 hari</span><b>${uang(b.bulan_ini)}</b></div>
  <div class="mini"><span>Session tercatat</span><b>${b.sessions}</b></div>
  <div class="mini"><span>Biaya / tugas sukses</span><b>${b.biaya_per_sukses===null?"-":uang(b.biaya_per_sukses)}</b></div></div></article>
  <article class="panel cost-note"><h3>Sync saldo Wallet</h3>
  <p class="sub">Saldo total resmi ada di Wallet dashboard Steel. Panel mencatat creditsUsed tiap session; sisa = saldo sync terakhir dikurang usage sesudahnya. Kalau Steel tidak memberi creditsUsed, biaya diestimasi durasi session.</p>
  <label>Saldo Wallet terakhir (USD)</label><input id="w_saldo" type="number" step="0.01" value="${b.wallet_balance_usd||""}" placeholder="<<< ISI SALDO WALLET STEEL DI SINI >>>">
  <label>Alert kalau sisa di bawah (USD)</label><input id="w_alert" type="number" step="0.01" value="${s.cost_alert_usd}">
  <label>Budget Steel/hari USD (0 = mati, lewat = session ditahan)</label><input id="w_budget" type="number" step="0.01" value="${s.steel_budget_usd||0}">
  <button class="btn primary" data-act="syncWallet">SYNC SALDO WALLET</button></article></div>
  <div class="section-head"><div><h3>Stok API Key Steel (${b.keys.length} key, ${b.keys_sehat} sehat)</h3>
  <p>Rotasi otomatis urut stok: key habis / insufficient / rate-limit → langsung coba key berikutnya. Key ditampilkan tersamar saja.</p></div></div>
  <div class="panel table-wrap"><table class="table"><thead><tr><th>Key</th><th>Status</th><th>Usage tercatat</th><th>Session</th><th>Error</th><th>Terakhir dipakai</th><th>Aksi</th></tr></thead><tbody>
  ${b.keys.map(k=>`<tr><td><b>${esc(k.label)}</b> ${k.aktif?'<span class="badge green">AKTIF</span>':""}<br><span class="kecil">${esc(k.masked)}</span></td>
   <td><span class="badge ${k.status==="sehat"?"green":k.status==="cooldown"?"amber":"rose"}">${esc(k.status)}${k.status==="cooldown"?sisa(k.cooldown_until):""}</span>
   ${k.last_error?`<br><span class="kecil">${esc(k.last_error)}</span>`:""}</td>
   <td>${uang(k.usage_usd)}</td><td>${k.sessions}</td><td>${k.errors}</td>
   <td>${k.last_used?new Date(k.last_used*1000).toLocaleString("id-ID"):"-"}</td>
   <td><button class="btn small" data-act="keyReset" data-id="${esc(k.id)}">Reset sehat</button>
   <button class="btn small danger" data-act="keyHapus" data-id="${esc(k.id)}">Hapus</button></td></tr>`).join("")
   ||'<tr><td colspan="7">Belum ada key. Tambah di bawah, bisa 10 sekaligus.</td></tr>'}
  </tbody></table></div>
  ${(data.orphans&&data.orphans.length)?`<div class="section-head"><div><h3>Orphan Steel (${data.orphans.length})</h3>
  <p>Release tidak terkonfirmasi: session mungkin masih hidup sampai timeout Steel maks 5 menit. Ini daftar tercatat panel, bukan bukti session masih hidup sekarang — cek link bukti di app.steel.dev.</p></div></div>
  <div class="panel table-wrap mb16"><table class="table"><thead><tr><th>Waktu</th><th>Akun</th><th>Session ID</th><th>Status</th><th>Bukti</th></tr></thead><tbody>
  ${data.orphans.slice().reverse().map(o=>`<tr><td>${o.time?new Date(o.time*1000).toLocaleString("id-ID"):"-"}</td>
   <td>${esc(o.account)}</td><td><span class="kecil">${esc(o.session_id)}</span></td>
   <td><span class="badge amber">release belum terkonfirmasi</span></td>
   <td>${bukti(o.url,o.session_id)||"-"} <button class="btn small danger" data-act="resolveOrphan" data-session="${esc(o.session_id)}" data-account="${esc(o.account)}" data-time="${esc(o.time||0)}">Resolve orphan</button></td></tr>`).join("")}
  </tbody></table></div>`:""}
  <div class="panel form-card mt16"><h3>Tambah stok API key</h3>
  <p>Tempel 1 key per baris, boleh 3, 4, 10, atau lebih sekaligus. Egi isi sendiri di sini, jangan lewat chat. Tersimpan hidden, tidak ditampilkan ulang.</p>
  <label>Label (opsional, buat semua yang ditempel)</label><input id="k_label" placeholder="contoh: stok-desember">
  <label>API key Steel (satu per baris)</label>
  <textarea id="k_teks" rows="6" placeholder="<<< TEMPEL API KEY STEEL DI SINI, SATU PER BARIS >>>"></textarea>
  <button class="btn primary" data-act="tambahKeys">TAMBAH KE STOK KEY</button></div>`;
 }else if(tab==="wd"){
  const list=data.wd_log.filter(w=>wdFilter==="semua"||w.status===wdFilter);
  h=`<div class="section-head"><div><h3>Log withdraw</h3><p>${judul[1]}</p></div>
  <button class="btn" data-act="exportWd">Export log</button></div>
  ${data.accounts.filter(a=>a.wd_unknown).map(a=>`<div class="alert rose mb12"><div>
   <h3>@${esc(a.nama)} — WD belum jelas</h3>
   <p>wd_intent tersimpan sebelum POST; hasil tidak diketahui dan panel tidak submit ulang. Cek saldo pr.social + wallet dulu. Resolve hanya sesudah yakin (reauth); sesudahnya WD tidak armed sampai saldo turun.</p></div>
   <button class="btn small danger" data-act="resolveWd" data-nama="${esc(a.nama)}" data-amount="${esc(a.wd_intent_amount||0)}" data-created="${esc(a.wd_intent_created_at||0)}">Resolve WD</button></div>`).join("")}
  <div class="chips mb12">${["semua","submitted","repeated","error","unknown"]
   .map(f=>`<button class="chip ${wdFilter===f?"on":""}" data-act="set" data-var="wdFilter" data-val="${f}">${f}</button>`).join("")}</div>
  <div class="panel table-wrap"><table class="table"><thead><tr><th>Waktu</th><th>Akun</th><th>Jumlah</th><th>Wallet</th><th>Status</th><th>Pesan</th></tr></thead><tbody>
  ${list.map(w=>`<tr><td>${new Date(w.time*1000).toLocaleString("id-ID")}</td><td>${esc(w.account)}</td>
   <td>$${esc(Number(w.amount||0).toFixed(2))}</td><td>${esc(w.wallet_masked)}</td><td><span class="badge ${w.status==="submitted"?"green":"amber"}">${esc(w.status)}</span></td>
   <td>${esc(w.message)}</td></tr>`).join("")||'<tr><td colspan="6">Belum ada WD.</td></tr>'}</tbody></table></div>`;
 }else if(tab==="riwayat"){
  const cats=[["semua","Semua"],["sukses","Sukses"],["error","Error"],["feedback","Feedback"],["suspend","Suspend"],["wd","WD"],["biaya","Biaya Steel"],["sistem","Sistem"]];
  const list=data.events.filter(e=>(histCat==="semua"||e.cat===histCat)&&(!histCari||(e.text+" "+(e.account||"")).toLowerCase().includes(histCari.toLowerCase())));
  h=`<div class="panel toolbar"><div class="search"><input placeholder="Cari riwayat/akun…" value="${esc(histCari)}" data-input="histCari"></div></div>
  <div class="chips mb12">${cats.map(([k,n])=>{
   const c=k==="semua"?data.events.length:data.events.filter(e=>e.cat===k).length;
   return `<button class="chip ${histCat===k?"on":""}" data-act="set" data-var="histCat" data-val="${k}">${n} ${c}</button>`;}).join("")}</div>
  <div class="section-head"><div><h3>Session Steel terakhir</h3>
  <p>Tiap tugas/health/recheck tercatat. Klik bukti video buat replay session di app.steel.dev (error ditandai merah).</p></div></div>
  <div class="panel table-wrap mb16"><table class="table"><thead><tr><th>Waktu</th><th>Akun</th><th>Aksi</th><th>Status</th><th>Session ID</th><th>Bukti</th></tr></thead><tbody>
  ${(data.steel_sessions||[]).map(u=>`<tr><td>${u.time?new Date(u.time*1000).toLocaleString("id-ID"):"-"}</td>
   <td>${esc(u.account)}</td><td>${esc(u.action)}</td>
   <td><span class="badge ${u.ok?"green":"rose"}">${esc(u.status||(u.ok?"ok":"error"))}</span>${u.info?`<br><span class="kecil">${esc(u.info)}</span>`:""}</td>
   <td><span class="kecil">${esc(u.session_id||"tidak ada (gagal buat session)")}</span></td>
   <td>${bukti(u.steel_session_url,u.session_id)||"-"}</td></tr>`).join("")
   ||'<tr><td colspan="6">Belum ada session Steel tercatat.</td></tr>'}
  </tbody></table></div>
  <div class="panel">${list.map(e=>`<div class="event"><time>${new Date(e.time*1000).toLocaleString("id-ID")}</time>
   <span class="badge blue">${esc(e.cat||"sistem")}</span> ${esc(e.text)}
   ${e.steel_session_url?" "+bukti(e.steel_session_url,e.steel_session_id):""}</div>`).join("")||'<div class="empty">Tidak ada riwayat.</div>'}</div>`;
 }else{
  h=`<div class="form-grid">
  <article class="panel form-card"><h3>Tambah / perbaiki akun</h3>
  <p>Username sama + sessionid baru = perbaiki sesi mati/Feedback/Suspend.</p>
  <label>1) Username IG</label><input id="f_nama" placeholder="contoh: namakamu123">
  <label>2) Cookie pr.social (token + kd; kosongkan kalau perbaiki lama)</label><textarea id="f_cookie" rows="3"></textarea>
  <label>3) Sessionid IG (Ig Hub)</label><input id="f_sessionid" type="password" placeholder="<<< TEMPEL SESSIONID IG DI SINI >>>">
  <button class="btn primary" data-act="tambah">SIMPAN AKUN</button></article>
  <article class="panel form-card"><h3>Mesin Steel & ritme tugas</h3>
  <p>Stok API key dikelola di tab Biaya Steel (rotasi otomatis). Paralel total maks 50 akun, per API key maks 10 browser bersamaan: 50 akun butuh minimal 5 API key sehat di stok.</p>
  <div class="two"><div><label>Paralel akun (50 = butuh 5 API key)</label><input id="s_paralel" type="number" min="1" max="50" value="${s.paralel}"></div>
  <div><label>Jeda antar aksi (menit)</label><input id="s_jeda" type="number" value="${s.jeda_menit}"></div>
  <div><label>Cap per jam</label><input id="s_jam" type="number" value="${s.max_jam}"></div>
  <div><label>Cap per 24 jam</label><input id="s_hari" type="number" value="${s.max_hari}"></div>
  <div><label>Attempt budget fleet/jam</label><input id="s_fleet" type="number" value="${s.fleet_attempt_jam}"></div><div><label>Attempt budget fleet/24 jam</label><input id="s_fleet_hari" type="number" value="${s.fleet_attempt_hari}"></div></div>
  <label>Custom User-Agent Steel (kosong = default Android Chrome)</label>
  <textarea id="s_user_agent" rows="3" placeholder="Mozilla/5.0 (Linux; Android 10; K) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/137.0.0.0 Mobile Safari/537.36">${esc(s.user_agent)}</textarea>
  <p>UA dipin per akun/profile + snapshot per tugas; ganti setting hanya akun baru/belum pin.</p>
  <label><input type="checkbox" id="s_wd" class="w-auto" ${s.wd_auto?"checked":""}> Auto WD &gt; $0.10</label><br><br>
  <button class="btn primary" data-act="simpanSetting">SIMPAN SETTING</button>
  <button class="btn" data-act="set" data-var="tab" data-val="biaya">Stok API Key (${data.biaya.keys.length})</button></article>
  <article class="panel form-card"><h3>Proxy sticky per akun (WAJIB)</h3>
  <p>Akun tidak jalan tanpa proxy. DataImpulse: host <b>gw.dataimpulse.com</b> port <b>823</b> (port 10000 otomatis dibetulkan ke 823). Username isi login dasar saja, panel yang menambah <b>;sessid.…;sessttl.3600</b> per akun (sessttl = detik, sticky IP 1 jam). Proxy dites sebelum session termasuk tunnel ke instagram.com, lalu egress IP+negara dibuktikan lagi dari dalam session Steel sebelum IG disentuh; gagal/beda = stop, ganti IP + coba lagi.</p>
  <label><input type="checkbox" id="s_proxy_on" class="w-auto" ${s.proxy_on?"checked":""}> Proxy NYALA (wajib)</label>
  <label>Host proxy</label><input id="s_proxy_host" value="${esc(s.proxy_host)}" placeholder="gw.dataimpulse.com">
  <label>Port proxy (DataImpulse = 823)</label><input id="s_proxy_port" type="number" value="${s.proxy_port}">
  <label>Username proxy (login dasar / login__cr.id)</label><input id="s_proxy_user" value="${esc(s.proxy_user)}">
  <label>Password proxy ${s.proxy_pass_set?"(sudah tersimpan)":""}</label>
  <input id="s_proxy_pass" type="password" placeholder="<<< ISI PASSWORD PROXY DI SINI >>>">
  <button class="btn" data-act="tesProxy">SIMPAN + TES PROXY</button></article>
  <article class="panel form-card"><h3>Backup / pindah akun</h3>
  <p class="warn">File export = akses login semua akun, jangan kirim ke siapa pun. Stok API key Steel & password proxy tidak ikut export dan dipertahankan saat import.</p>
  <button class="btn" data-act="exportAkun">EXPORT SEMUA AKUN</button>
  <label>Import backup / EXPORT AKUN AKTIF Panel Tugas</label>
  <input id="imp_file" type="file" data-change="pilihFile">
  <div id="imp_status" class="${impErr?"err":""}">${esc(impStatus)||"Belum ada file dipilih."}</div>
  <div id="imp_bar_wrap" data-display="${impPct>=0?"block":"none"}"><div id="imp_bar" data-w="${Math.max(0,impPct)}"></div></div>
  <button class="btn primary" id="imp_btn" ${impBusy?"disabled":""} data-act="importAkun">${impBusy?"MENGIMPORT…":"IMPORT FILE ITU"}</button></article>
  </div>`;
 }
 $("isi").innerHTML=h;if(tab==="akun")gambarDaftar();
}
function gambarDaftar(){let list=data.accounts.filter(a=>a.tab==="akun"&&a.nama.toLowerCase().includes(cari.toLowerCase()));
 if(filter==="jeda")list=list.filter(a=>String(a.status).toLowerCase().includes("jeda"));
 if(filter==="stop")list=list.filter(a=>!a.running);
 if(filter==="macet")list=list.filter(a=>a.status==="macet");
 if(filter==="siap_wd")list=list.filter(a=>a.siap_wd);
 if(filter==="sesi")list=list.filter(a=>a.state==="SESI MATI");
 if(urut==="nama")list.sort((x,y)=>x.nama.localeCompare(y.nama));
 if(urut==="saldo")list.sort((x,y)=>(y.balance||0)-(x.balance||0));
 if(urut==="status")list.sort((x,y)=>(y.running-x.running)||x.nama.localeCompare(y.nama));
 $("daftar").innerHTML=`<div class="grid">${list.map(kartu).join("")||'<div class="panel empty">Tidak ada akun.</div>'}</div>`;}
async function aksi(cmd,nama){let pw="";if(["toggle","ganti_ip","start_all","start_ulang","start","resolve_pending","resolve_wd"].includes(cmd)){pw=prompt("Password dashboard buat aksi ini:")||"";if(!pw)return;}await api("/api/aksi",{cmd,nama:nama||"",reauth_password:pw});muat();}
async function resolvePending(d){if(!confirm("Resolve pending "+d.nama+" tugas #"+d.pid+" state "+d.state+"? Syarat: sudah cek pr.social sendiri DAN tidak ada panel/proses lain yang menjalankan akun ini. Tugas tidak diklik ulang dan diblokir 7 hari. Kalau pending berubah sejak layar dimuat, server menolak."))return;
 const pw=prompt("Password dashboard buat resolve pending:");if(pw)await api("/api/aksi",{cmd:"resolve_pending",nama:d.nama,confirm:"RESOLVE_PENDING",expected:{id:+d.pid,state:d.state,claimed_at:+d.claimed},reauth_password:pw});muat();}
async function resolveWd(d){if(!confirm("Resolve WD "+d.nama+" $"+Number(d.amount||0).toFixed(2)+"? Syarat: sudah cek saldo/wallet (WD mungkin sudah terkirim) DAN tidak ada panel/proses lain yang menjalankan akun ini. Sesudah resolve, WD tidak armed sampai saldo turun. Kalau wd_intent berubah sejak layar dimuat, server menolak."))return;
 const pw=prompt("Password dashboard buat resolve WD:");if(pw)await api("/api/aksi",{cmd:"resolve_wd",nama:d.nama,confirm:"RESOLVE_WD",expected:{amount:+d.amount,created_at:+d.created},reauth_password:pw});muat();}
async function resolveOrphan(d){if(!confirm("Resolve orphan "+d.session+" akun "+d.account+"? Syarat: session sudah dicek di app.steel.dev, tidak hidup lagi, dan tidak ada panel lain yang memakainya."))return;
 const pw=prompt("Password dashboard buat resolve orphan:");if(pw)await api("/api/aksi",{cmd:"resolve_orphan",session_id:d.session,confirm:"RESOLVE_ORPHAN",expected:{account:d.account,time:+d.time},reauth_password:pw});muat();}
async function enrollment(d){const setuju=d.cmd==="enrollment_approve";if(!confirm((setuju?"Setujui fingerprint ":"Bersihkan candidate ")+d.model+" / Android "+d.pv+" buat "+d.nama+"?"+(setuju?" Pin ini terikat profile Steel akun ini.":" Candidate dibuang, session berikut menilai ulang.")))return;
 const pw=prompt("Password dashboard buat enrollment:");if(pw)await api("/api/aksi",{cmd:d.cmd,nama:d.nama,confirm:setuju?"ENROLLMENT_APPROVE":"ENROLLMENT_CLEAR",expected:{model:d.model,platform_version:d.pv,enrollment_at:+d.at},reauth_password:pw});muat();}
async function resetParkir(nama){const pw=prompt("Password dashboard buat reset parkir:");if(pw)await api("/api/aksi",{cmd:"reset",nama,reauth_password:pw});muat();}
async function hapusAkun(nama){if(!confirm("Hapus "+nama+"?"))return;const pw=prompt("Password dashboard buat hapus akun:");if(pw)await api("/api/aksi",{cmd:"hapus",nama,reauth_password:pw});muat();}
async function tambah(){let pw=prompt("Password dashboard (tambah/perbaiki akun):")||"";if(!pw)return;
 await api("/api/tambah",{nama:$("f_nama").value,cookie:$("f_cookie").value,sessionid:$("f_sessionid").value,reauth_password:pw});muat();}
async function tambahKeys(){const pw=prompt("Password dashboard buat tambah key:");if(!pw)return;const j=await api("/api/keys",{action:"add",teks:$("k_teks").value,label:$("k_label").value,reauth_password:pw});
 if(j.pesan)$("k_teks").value="";muat();}
async function keyAksi(action,id){const pw=prompt("Password dashboard buat aksi key:")||"";if(!pw)return;
 await api("/api/keys",{action,id,reauth_password:pw});muat();}
async function syncWallet(){const pw=prompt("Password dashboard buat sync Wallet:");if(!pw)return;await api("/api/wallet",{wallet_balance_usd:$("w_saldo").value,cost_alert_usd:$("w_alert").value,steel_budget_usd:$("w_budget").value,settings_etag:data.settings_etag||"",reauth_password:pw});muat();}
function settingBody(){return{settings_etag:data.settings_etag||"",paralel:+$("s_paralel").value,max_jam:+$("s_jam").value,
 max_hari:+$("s_hari").value,jeda_menit:+$("s_jeda").value,fleet_attempt_jam:+$("s_fleet").value,fleet_attempt_hari:+$("s_fleet_hari").value,
 wd_auto:$("s_wd").checked,user_agent:$("s_user_agent").value,
 proxy_on:$("s_proxy_on").checked,proxy_host:$("s_proxy_host").value,
 proxy_port:+$("s_proxy_port").value,proxy_user:$("s_proxy_user").value,proxy_pass:$("s_proxy_pass").value};}
async function simpanSetting(){const pw=prompt("Password dashboard buat simpan setting:");if(!pw)return;const b=settingBody();b.reauth_password=pw;await api("/api/setting",b);muat();}
async function tesProxy(){const pw=prompt("Password dashboard buat simpan+tes proxy:");if(!pw)return;const b=settingBody();b.reauth_password=pw;await api("/api/proxy-save-test",b);muat();}
async function unduh(path,nama,pw){const r=await fetch(path,{method:"POST",
 headers:{"Content-Type":"application/json","X-CSRF":csrf},body:JSON.stringify({reauth_password:pw||""})});
 if(!r.ok){let pesan="";try{pesan=(await r.json()).pesan||"";}catch(e){}
  alert("Export GAGAL ("+r.status+"): "+(pesan||"tidak ada file yang dibuat"));return;}
 const b=await r.blob(),a=document.createElement("a");a.href=URL.createObjectURL(b);a.download=nama;a.click();
 $("msg").textContent="Export terunduh: "+nama+" (snapshot saat export; file = akses login, simpan aman).";}
function capWaktu(){return new Date().toISOString().replace(/[:.]/g,"-").slice(0,19);}
async function exportAkun(){const pw=prompt("Password dashboard buat export:");if(pw)unduh("/api/export","panel-steel-backup-"+capWaktu()+".json",pw);}
async function exportWd(){const pw=prompt("Password dashboard buat export log WD:");if(pw)unduh("/api/wd-log/export","panel-steel-wd-log-"+capWaktu()+".json",pw);}
function ukuran(n){return n>=1048576?(n/1048576).toFixed(2)+" MB":Math.max(1,Math.round(n/1024))+" KB";}
function setImpStatus(t,err){impStatus=t;impErr=!!err;const el=$("imp_status");
 if(el){el.textContent=t;el.className=err?"err":"";}}
function setImpPct(p){impPct=p;const w=$("imp_bar_wrap"),b=$("imp_bar");
 if(w)w.style.display=p>=0?"block":"none";if(b)b.style.width=Math.max(0,p)+"%";}
async function pilihFile(input){const f=input.files&&input.files[0];
 if(!f){setImpStatus("Belum ada file dipilih.",true);return;}
 impFile=f;setImpPct(-1);setImpStatus("File kepilih: "+f.name+" ("+ukuran(f.size)+"), lagi dicek…");
 try{const j=JSON.parse(await f.text());
  if(!j||typeof j!=="object"||Array.isArray(j))throw new Error("bukan objek JSON");
  const asing=Object.keys(j).filter(k=>!["app","version","settings","accounts","wd_log","deleted","rem","exported_at","export_instance"].includes(k));
  if(asing.length)throw new Error("field tidak dikenal: "+asing.join(", "));
  if(!Array.isArray(j.accounts)||j.accounts.length>5000)throw new Error("accounts harus list maks 5000");
  if(j.accounts.some(a=>!a||typeof a!=="object"||!/^[A-Za-z0-9._]{1,30}$/.test(String(a.nama||a.username||"").trim())))
   throw new Error("ada nama akun tidak valid");
  const nama2=j.accounts.map(a=>String(a.nama||a.username).trim().toLowerCase());
  if(new Set(nama2).size!==nama2.length)throw new Error("ada akun dobel di file");
  let umur="tanpa exported_at (export lama, umur tidak terbukti)";
  if(j.exported_at){const ea=+j.exported_at;
   if(!isFinite(ea)||ea>Date.now()/1000+300)throw new Error("exported_at masa depan, file ditolak server");
   umur="export "+new Date(ea*1000).toLocaleString("id-ID")+(Date.now()/1000-ea>7*86400?" — SUDAH >7 HARI, credential/parkir bisa basi":"");}
  setImpStatus("✅ File siap: "+f.name+" ("+ukuran(f.size)+"), "+j.accounts.length+" akun, "+umur+". Tap IMPORT FILE ITU.");
 }catch(e){impFile=null;setImpStatus("❌ File "+f.name+" bukan JSON export ("+e.message+").",true);}}
function importAkun(){const f=impFile||($("imp_file")&&$("imp_file").files[0]);
 if(!f){setImpStatus("❌ Pilih file dulu.",true);return;}
 if(impBusy)return;
 const pw=prompt("Password dashboard buat import:");if(!pw)return;
 impBusy=true;setImpPct(0);setImpStatus("Mengirim "+f.name+"… 0%");
 const fd=new FormData();fd.append("file",f,f.name);fd.append("reauth_password",pw);
 const xhr=new XMLHttpRequest();xhr.open("POST","/api/import");xhr.timeout=120000;
 xhr.setRequestHeader("X-CSRF",csrf);
 xhr.upload.onprogress=e=>{if(e.lengthComputable){const p=Math.round(e.loaded/e.total*100);
  setImpPct(p);setImpStatus("Mengirim "+f.name+"… "+p+"%");}};
 const selesai=(t,err)=>{impBusy=false;setImpPct(err?-1:100);setImpStatus(t,err);};
 xhr.onload=()=>{let j={};try{j=JSON.parse(xhr.responseText);}catch(e){}
  if(xhr.status>=200&&xhr.status<300){impFile=null;selesai("✅ "+(j.pesan||"Import OK."));muat();}
  else selesai("❌ Import gagal ("+xhr.status+"): "+(j.pesan||"")+" File tetap kepilih.",true);};
 xhr.onerror=()=>selesai("❌ Koneksi putus. File tetap kepilih, coba lagi.",true);
 xhr.ontimeout=()=>selesai("❌ Timeout. Cek tab Akun sebelum import ulang.",true);
 xhr.send(fd);}
muat();setInterval(()=>{if(["setting","biaya"].includes(tab)||impBusy)return;
 if(!document.querySelector("textarea:focus,input:focus,select:focus"))muat();},5000);
</script>
</body></html>"""

LOGIN = """<!doctype html><html lang="id"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Login Panel Steel</title><style>
body{font-family:system-ui;background:#0b1017;color:#eef4ff;padding:24px}
input{padding:11px;border-radius:10px;width:100%;max-width:340px;background:#0d1522;color:#eef4ff;border:1px solid #26344b}
button{background:#2ee6a8;color:#05281c;border:0;border-radius:10px;padding:11px 18px;font-weight:800}
p{color:#9fb0c7;font-size:13px}</style><body>
<h2>Panel Steel</h2><form method="post" action="/login">
<label>Password dashboard<br><input type="password" name="password" autofocus></label><br><br>
<button>MASUK</button></form>
<p>Akses aman lewat HTTPS reverse proxy / Tailscale / SSH tunnel. HTTP publik tidak terenkripsi.</p>
</body></html>"""

_SETTING_SENTUH = ("steel_api_key", "steel_api_keys", "key_deleted", "proxy_host",
    "proxy_pass", "proxy_on", "proxy_port", "proxy_user", "wd_auto",
    "user_agent", "max_jam", "max_hari", "jeda_menit", "paralel",
    "fleet_attempt_jam", "fleet_attempt_hari")
def apply_setting(body):
    if not isinstance(body,dict): raise ValueError("body setting harus objek")
    asing = set(body) - _SETTING_KEYS
    if asing:
        raise ValueError("field setting tidak dikenal: " +
                         ", ".join(sorted(str(x)[:30] for x in asing)))
    for k in ("proxy_host", "proxy_user", "user_agent", "steel_api_key"):
        if k in body and body[k] is not None:
            _str_ketat(body[k], 512 if k == "user_agent" else 255, k)
    if "proxy_pass" in body and body["proxy_pass"] is not None:
        _str_ketat(body["proxy_pass"], 255, "proxy_pass")
    for k in ("proxy_on", "wd_auto"):
        if k in body and not isinstance(body[k], bool):
            raise ValueError(f"{k} harus boolean")
    for k in ("paralel", "max_jam", "max_hari", "jeda_menit",
              "fleet_attempt_jam", "fleet_attempt_hari", "proxy_port"):
        if k in body and body[k] is not None:
            x = _angka_ketat(body[k], k)
            if x != int(x):
                raise ValueError(f"{k} harus bilangan bulat")
    _sensitif=("proxy_on","proxy_host","proxy_port","proxy_user","proxy_pass","user_agent","steel_api_key")
    if any(k in body and body.get(k) not in (None,"") for k in _sensitif):
        _hidup=[n for n,t in list(getattr(ENGINE,"threads",{}).items())
                if t is not None and t.is_alive()]
        if _hidup:
            raise ValueError("worker masih jalan ("+", ".join(sorted(_hidup)[:5])+
                "): STOP SEMUA dulu sebelum ganti proxy/UA/API key, supaya tugas yang sudah claim tidak terbakar")
    with ENGINE.store.lock:
        return _apply_setting_locked(body)
def _apply_setting_locked(body):
    s = ENGINE.store.settings
    # Validasi yang bisa gagal SEBELUM mutasi apa pun: dulu add_keys
    # jalan duluan, lalu cek host proxy gagal -> key baru tertinggal
    # di memori dan ikut tersimpan pada save berikutnya padahal
    # setting dilaporkan ditolak.
    # Partial setting: cek tujuan berubah walau proxy_host tidak
    # hadir (body cuma proxy_port/proxy_user) — password lama
    # tidak boleh terkirim ke tujuan baru (Yus 09:15).
    if "proxy_host" in body:
        host_baru = str(body.get("proxy_host") or "").strip()
        if host_baru and ("://" in host_baru or "@" in host_baru or
                          "/" in host_baru or any(c.isspace() for c in host_baru)):
            raise ValueError("host proxy tidak valid (tanpa skema/@/path/spasi)")
    _tujuan_berubah = (
        ("proxy_host" in body and
         str(body.get("proxy_host") or "").strip().lower() != str(s.get("proxy_host") or "").lower()) or
        ("proxy_port" in body and body.get("proxy_port") is not None and
         int(float(body["proxy_port"])) != int(s.get("proxy_port") or 0)) or
        ("proxy_user" in body and
         str(body.get("proxy_user") or "").strip() != str(s.get("proxy_user") or "").strip()))
    if _tujuan_berubah and s.get("proxy_pass") \
            and not str(body.get("proxy_pass") or "").strip():
        raise ValueError("tujuan proxy (host/port/user) berubah: isi ulang password proxy (password lama tidak dikirim ke tujuan baru)")
    if "user_agent" in body and str(body.get("user_agent") or "").strip():
        if eng.clean_user_agent(body.get("user_agent")) != \
                " ".join(str(body["user_agent"]).split()):
            raise ValueError("user_agent tidak valid (harus UA Android Chrome Mobile), setting ditolak")
    for k, lo, hi in (("proxy_port",1,65535),("max_jam",1,10),("max_hari",1,240),
                      ("jeda_menit",2,120),("fleet_attempt_jam",1,eng.FLEET_ATTEMPT_JAM_HARD),
                      ("fleet_attempt_hari",1,eng.FLEET_ATTEMPT_HARI_HARD),
                      ("paralel",1,eng.PARALEL_HARD_CAP)):
        if body.get(k) is not None and not (lo <= int(float(body[k])) <= hi):
            raise ValueError(f"{k} di luar rentang {lo}-{hi}, setting ditolak (tidak di-clamp diam-diam)")
    # Snapshot hanya field yang disentuh form ini. Gagal simpan /
    # exception di tengah -> field itu kembali persis; field runtime
    # lain (fleet history, canary, circuit, budget) tidak ikut
    # di-rollback dashboard.
    _snap = {k: copy.deepcopy(s.get(k)) for k in _SETTING_SENTUH}
    try:
        if str(body.get("steel_api_key") or "").strip():
            eng.add_keys(s, str(body["steel_api_key"]).strip())
        if "proxy_host" in body:
            s["proxy_host"] = str(body.get("proxy_host") or "").strip()
        if str(body.get("proxy_pass") or "").strip():
            s["proxy_pass"] = str(body["proxy_pass"]).strip()
        # Partial: hanya field yang hadir yang diubah.
        if "proxy_on" in body: s["proxy_on"]=bool(body.get("proxy_on"))
        if "wd_auto" in body: s["wd_auto"]=bool(body.get("wd_auto"))
        if "user_agent" in body:
            s["user_agent"] = eng.clean_user_agent(body.get("user_agent"))
        if "proxy_user" in body:
            s["proxy_user"] = str(body.get("proxy_user") or "").strip()
        for k, lo, hi in (("proxy_port",1,65535),("max_jam",1,10),("max_hari",1,240),
                          ("jeda_menit",2,120),
                          ("fleet_attempt_jam",1,eng.FLEET_ATTEMPT_JAM_HARD),("fleet_attempt_hari",1,eng.FLEET_ATTEMPT_HARI_HARD)):
            if body.get(k) is not None:
                s[k] = max(lo, min(hi, int(float(body[k]))))
        if body.get("paralel") is not None:
            s["paralel"] = max(1, min(eng.PARALEL_HARD_CAP, int(float(body["paralel"]))))
        # DataImpulse port 10000 -> 823 (sticky sessid), host dibersihkan.
        eng.normalize_settings(s)
        eng.ensure_key_pool(s)
        if not ENGINE.store.save():
            raise ValueError("state gagal disimpan (fail-closed), setting tidak diubah")
    except Exception:
        for k, v in _snap.items(): s[k] = v
        raise
    n = len(s.get("steel_api_keys") or [])
    return f"Setting tersimpan. Stok API key Steel: {n} key (rotasi otomatis)."

def _fingerprint_state():
    """(sha256 isi, mtime_ns, size, inode) state.json, None kalau
    tidak ada, 'rusak' kalau tidak terbaca/terlalu besar. Hash isi,
    bukan mtime saja: tulis ulang ukuran sama + mtime sama (granular
    filesystem / utime) tetap terdeteksi berubah."""
    try:
        st = os.stat(ENGINE.store.path)
        if st.st_size > 64 * 1024 * 1024: return "rusak"
        with open(ENGINE.store.path, "rb") as f: raw = f.read()
        return (hashlib.sha256(raw).hexdigest(), st.st_mtime_ns,
                st.st_size, st.st_ino)
    except FileNotFoundError:
        return None
    except OSError:
        return "rusak"
def _disk_state():
    """(data_disk_atau_None, fingerprint). Parse gagal -> ('rusak', fp).
    Isi mengandung secret: hanya dipakai banding di memori, tidak
    pernah dikirim/dilog."""
    fp = _fingerprint_state()
    if fp is None or fp == "rusak": return fp, fp
    try:
        with open(ENGINE.store.path, encoding="utf-8") as f:
            data = json.load(f)
        return (data if isinstance(data, dict) else "rusak"), fp
    except Exception:
        return "rusak", fp
def _disk_stale():
    """True kalau state di disk berubah sejak load/save proses ini
    (proses/panel lain menulis). mtime saja tidak cukup buat export
    (lihat _snapshot_disk_cocok), tapi buat banner + tahan start/
    resolve ini sinyal fail-closed yang murah."""
    fp = _fingerprint_state()
    st = ENGINE.store
    if fp is None:
        return bool(getattr(st, "_state_pernah_ada", False) or
                    getattr(st, "_disk_hash", ""))
    if fp == "rusak":
        return True
    _hash = getattr(st, "_disk_hash", "")
    if not _hash:
        return bool(getattr(st, "_state_pernah_ada", False) or
                    getattr(st, "_snapshot_accounts", None))
    return fp[0] != _hash
def _snapshot_disk_cocok():
    """(cocok, alasan, fingerprint). Disk dibandingkan ke snapshot
    persisten terakhir proses ini (_snapshot_accounts/settings):
    - disk beda dari snapshot = proses lain menulis sejak save kita
      -> memori stale, export/resolve dari memori tidak jujur.
    - memori boleh beda dari disk (mutasi belum tersimpan): itu
      bukan stale, snapshot yang jadi patokan, bukan memori kini.
    wd_log/deleted: entri disk harus sudah dikenal memori (entri
    disk yang tidak dikenal = tulisan proses lain)."""
    data, fp = _disk_state()
    st = ENGINE.store
    if data is None:
        if getattr(st, "_snapshot_accounts", None) or \
                getattr(st, "_state_pernah_ada", False) or getattr(st, "_disk_hash", ""):
            return False, "state.json hilang dari disk", fp
        return True, "", fp
    if not ENGINE.store._valid_state(data):
        return False, "state.json di disk schema tidak valid", fp
    if data == "rusak":
        return False, "state.json di disk tidak terbaca/korup", fp
    snap_a = getattr(st, "_snapshot_accounts", None)
    if isinstance(snap_a, dict):
        disk_a = {}
        for row in data.get("accounts") or []:
            if isinstance(row, dict) and row.get("nama"):
                disk_a[str(row["nama"]).lower()] = row
        if set(disk_a) != set(snap_a):
            return False, "daftar akun di disk beda (proses lain menulis)", fp
        # Banding field relevan saja: load mensanitasi state legacy
        # (default/clamp/karantina) sehingga baris disk mentah bisa
        # beda dari snapshot tanpa ada proses lain menulis.
        def _relevan(r):
            r = r or {}
            return {
                "sessionid": r.get("sessionid") or "",
                "cookie_token": r.get("cookie_token") or "",
                "cookie_kd": r.get("cookie_kd") or "",
                "pending": eng.valid_pending(r.get("pending_task")),
                "wd_intent": r.get("wd_intent") or None,
                "wd_armed": r.get("wd_armed") is not False,
                "stopped": bool(r.get("stopped")),
                "enabled": r.get("enabled") is not False,
                "sesi_mati": bool(r.get("sesi_mati")),
                "feedback_until": float(r.get("feedback_until") or 0),
                "feedback_count": int(float(r.get("feedback_count") or 0)),
                "suspend_recheck_at": float(r.get("suspend_recheck_at") or 0),
                "rest_until": float(r.get("rest_until") or 0),
                "balance": float(r.get("balance") if r.get("balance") is not None else -1),
                "blocked": r.get("blocked_tasks") or {},
                "history": sorted(set(r.get("history") or [])),
                "attempt": sorted(set(r.get("attempt_history") or [])),
                "queue": sorted(str(x) for x in r.get("queue") or []),
                "claimed": sorted(str(x) for x in r.get("claimed") or []),
                "proxy_salt": int(float(r.get("proxy_salt") or 0)),
                "profiles": r.get("steel_profiles") or {},
                "feedback_probe": bool(r.get("feedback_probe")),
                "pending_cleared_at": float(r.get("pending_cleared_at") or 0),
                "pending_cleared_id": int(float(r.get("pending_cleared_id") or 0)),
                "pending_cleared_map": r.get("pending_cleared_map") or {},
                "attempt_released": sorted(set(r.get("attempt_released") or [])),
                "proxy_rotations": sorted(set(r.get("proxy_rotations") or [])),
                "steel_profile_id": r.get("steel_profile_id") or "",
                "cookie_door": r.get("cookie_door") or "",
                "steel_profile_key_id": r.get("steel_profile_key_id") or "",
                "ua_profiles": r.get("ua_profiles") or {},
                "fingerprint_profiles": eng.fingerprint_profiles_bersih(r.get("fingerprint_profiles")),
                "enrollment": eng.fingerprint_bersih(r.get("fingerprint_enrollment_candidate")),
                "approved": r.get("approved"), "review": r.get("review"),
                "proxy_ip": r.get("proxy_ip") or "",
                "last_action": float(r.get("last_action") or 0),
                "last_submit": float(r.get("last_submit") or 0),
            }
        for nama, row in disk_a.items():
            if _relevan(row) != _relevan(snap_a.get(nama)):
                return False, f"akun {nama} di disk beda (proses lain menulis)", fp
    snap_s = getattr(st, "_snapshot_settings", None)
    if isinstance(snap_s, dict) and isinstance(data.get("settings"), dict):
        disk_s = copy.deepcopy(data["settings"])
        eng.normalize_settings(disk_s)
        for k in ("max_jam", "max_hari", "jeda_menit", "paralel",
                  "fleet_attempt_jam", "fleet_attempt_hari", "proxy_on",
                  "proxy_host", "proxy_port", "proxy_user", "proxy_pass",
                  "wd_auto", "user_agent", "wallet_balance_usd",
                  "wallet_sync_at", "cost_alert_usd", "steel_budget_usd",
                  "circuit_until", "canary_nama", "canary_until",
                  "canary_attempts", "canary_failed", "fleet_stopped"):
            if k in disk_s and disk_s[k] != snap_s.get(k):
                return False, f"setting {k} di disk beda (proses lain menulis)", fp
        def _keys(s):
            return sorted((str(r.get("id")), str(r.get("status")),
                           bool(r.get("enabled", True)),
                           float(r.get("cooldown_until") or 0))
                          for r in (s.get("steel_api_keys") or [])
                          if isinstance(r, dict))
        if _keys(disk_s) != _keys(snap_s):
            return False, "stok API key di disk beda (proses lain menulis)", fp
    mem_wd = {(w.get("time"), w.get("account"), w.get("amount"),
               w.get("status")) for w in st.wd_log if isinstance(w, dict)}
    for w in data.get("wd_log") or []:
        if isinstance(w, dict) and (w.get("time"), w.get("account"),
                w.get("amount"), w.get("status")) not in mem_wd:
            return False, "wd_log di disk ada entri tak dikenal (proses lain menulis)", fp
    for k, v in (data.get("deleted") or {}).items():
        mem = (st.deleted or {}).get(k)
        if not isinstance(mem, dict) or \
                float(mem.get("deleted_at") or 0) < float((v or {}).get("deleted_at") or 0):
            return False, "tombstone di disk tak dikenal (proses lain menulis)", fp
    return True, "", fp


class Handler(BaseHTTPRequestHandler):
    timeout = 15  # per-recv; total header/body dibatasi deadline di bawah
    def log_message(self, *a): pass
    def _peer_ip(self):
        raw = self.client_address[0] if self.client_address else ""
        try:
            ip = ipaddress.ip_address(str(raw).strip())
        except ValueError:
            return None
        if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
            ip = ip.ipv4_mapped
        return ip
    def _proxy_tepercaya(self):
        """Header X-Forwarded-* hanya dipercaya kalau PEER TCP-nya
        memang reverse proxy tepercaya, bukan sekadar bind loopback
        atau env TRUST_PROXY: bind publik + TRUST_PROXY=1 dulu membuat
        klien publik langsung bisa memalsukan XFF sesukanya.
        - peer loopback = proxy/tunnel lokal (cloudflared/nginx
          sehost): dipercaya.
        - peer private (Docker bridge/LAN proxy) hanya bila
          DASHBOARD_TRUST_PROXY=1 eksplisit.
        - peer publik: tidak pernah, header diabaikan."""
        ip = self._peer_ip()
        if ip is None: return False
        _allow = os.environ.get("DASHBOARD_TRUSTED_PROXIES", "").strip()
        if _allow:
            if os.environ.get("DASHBOARD_TRUST_PROXY") != "1":
                return False
            for _cidr in _allow.split(","):
                try:
                    _net = ipaddress.ip_network(_cidr.strip(), strict=False)
                except ValueError:
                    continue
                if _net.prefixlen < (16 if _net.version == 4 else 48):
                    continue  # CIDR terlalu lebar tidak dipercaya
                if ip in _net:
                    return True
            return False
        if ip.is_loopback:
            return BIND in ("127.0.0.1","::1","localhost") or os.environ.get("DASHBOARD_TRUST_PROXY")=="1"
        return os.environ.get("DASHBOARD_TRUST_PROXY") == "1" and ip.is_private
    def _https(self):
        if not self._proxy_tepercaya():
            return False
        # Ambil hop TERAKHIR: itu yang ditambah proxy tepercaya
        # terdekat. Elemen pertama bisa disisipi klien sebelum proxy
        # (X-Forwarded-Proto: https dari HTTP polos).
        proto = (self.headers.get("X-Forwarded-Proto") or "").rsplit(",", 1)[-1].strip().lower()
        return proto == "https"
    def _cookie_secure(self):
        return self._https() or os.environ.get("DASHBOARD_COOKIE_SECURE") == "1"
    def _client_ip(self):
        """IP klien buat lockout. X-Forwarded-For hanya dari peer
        proxy tepercaya (lihat _proxy_tepercaya) dan yang diambil
        hop TERAKHIR (ditambah proxy terdekat), BUKAN elemen
        pertama: klien bisa mengirim 'X-Forwarded-For: <IP korban>'
        lalu proxy menambahkan IP asli di belakangnya — elemen
        pertama = spoof buat mengunci korban / rotasi identitas
        bypass per-IP. Nilai harus IP valid dan dikanonikkan
        (representasi lain dari IP sama tidak jadi identitas baru).
        Trade-off jujur: rantai >1 proxy, hop terakhir adalah proxy
        sebelumnya, jadi lockout per-IP bisa berbagi antar klien di
        belakang proxy itu; cap global tetap membatasi."""
        ip = self._peer_ip()
        langsung = str(ip) if ip else "?"
        if not self._proxy_tepercaya():
            return langsung
        xff = (self.headers.get("X-Forwarded-For") or "").rsplit(",", 1)[-1].strip()
        try:
            klien = ipaddress.ip_address(xff)
        except ValueError:
            return langsung
        if isinstance(klien, ipaddress.IPv6Address) and klien.ipv4_mapped:
            klien = klien.ipv4_mapped
        return str(klien)
    def handle_one_request(self):
        # Slow-drip header: total baca request-line+header maks 30 detik,
        # bukan 15 detik per byte. Timer dibatalkan saat do_GET/do_POST
        # mulai (header selesai); body punya deadline total sendiri.
        timer = threading.Timer(30, self._tutup_paksa); timer.daemon = True
        self._hdr_timer = timer; timer.start()
        try: super().handle_one_request()
        finally: timer.cancel()
    def _tutup_paksa(self):
        try: self.connection.shutdown(2)
        except Exception: pass
        try: self.connection.close()
        except Exception: pass
    def _kirim(self, code, body, ctype="application/json", headers=None):
        data = body if isinstance(body, bytes) else body.encode()
        self.send_response(code); self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Panel", "panel-steel")
        if self._https():
            self.send_header("Strict-Transport-Security", "max-age=31536000; includeSubDomains")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        nonce=getattr(self,"_nonce","") or secrets.token_urlsafe(16)
        self.send_header("Content-Security-Policy",f"default-src 'self'; script-src 'nonce-{nonce}'; script-src-attr 'none'; style-src 'nonce-{nonce}'; style-src-attr 'none'; img-src 'self' data:; object-src 'none'; base-uri 'none'; frame-ancestors 'none'")
        for k, v in (headers or {}).items(): self.send_header(k, v)
        self.end_headers(); self.wfile.write(data)
    def _session(self):
        for bagian in (self.headers.get("Cookie") or "").split(";"):
            if "=" in bagian:
                k, v = bagian.strip().split("=", 1)
                if k == "panel_steel":
                    with LOCK:
                        s = SESSIONS.get(v)
                        if s and time.time() - s["created"] < 86400 and time.time()-s.get("last",s["created"])<1800:
                            s["last"]=time.time(); return v, s
                        if s: SESSIONS.pop(v,None)
        return None, None
    def do_GET(self):
        if getattr(self, "_hdr_timer", None): self._hdr_timer.cancel()
        path = urlparse(self.path).path
        if path == "/healthz":  # identitas panel+instance buat healthcheck, tanpa data
            return self._kirim(200, json.dumps(
                {"app": "panel-steel", "ok": True, "instance": INSTANCE_ID}))
        token, sess = self._session()
        if path == "/api/status":
            if not sess: return self._kirim(401, json.dumps({"pesan":"login dulu"}))
            # Di bawah store.lock: snapshot konsisten, tidak torn oleh
            # worker yang mengubah akun/setting di tengah jalan.
            with ENGINE.store.lock:
                out = ENGINE.public_status()
                out["settings_etag"] = settings_etag(out.get("settings") or {})
                # Orphan Steel (release tidak terkonfirmasi) +
                # identitas lock: status jelas di UI, bukan ditebak.
                try:
                    out["orphans"] = ENGINE.orphan_sessions()
                except Exception:
                    out["orphans"] = []
                out["lock_dir"] = LOCK_DIR
                out["instance"] = INSTANCE_ID
                # Proses/panel lain menulis state: data di layar bisa
                # stale. UI menampilkan banner; start/resolve dari
                # snapshot stale ditahan server (STOP tetap boleh).
                out["disk_stale"] = _disk_stale()
                _wd_created = {a["nama"]: float((a.get("wd_intent") or {}).get("created_at") or 0)
                               if isinstance(a.get("wd_intent"), dict) else 0
                               for a in ENGINE.store.accounts}
                for _a in out.get("accounts") or []:
                    _a["wd_intent_created_at"] = _wd_created.get(_a.get("nama"), 0)
            out["csrf"] = sess["csrf"]
            return self._kirim(200, json.dumps(out))
        if not sess:
            self._nonce=secrets.token_urlsafe(16)
            return self._kirim(200, LOGIN.replace("<style>",f'<style nonce="{self._nonce}">'), "text/html; charset=utf-8")
        self._nonce=secrets.token_urlsafe(16)
        html=HTML.replace("<style>",f'<style nonce="{self._nonce}">').replace("<script>",f'<script nonce="{self._nonce}">')
        return self._kirim(200, html, "text/html; charset=utf-8")
    def handle_expect_100(self):
        self.close_connection=True
        self.send_response_only(417); self.end_headers(); return False
    def do_POST(self):
        if getattr(self, "_hdr_timer", None): self._hdr_timer.cancel()
        path = urlparse(self.path).path
        if self.headers.get("Transfer-Encoding"):
            self.close_connection=True
            return self._kirim(400, json.dumps({"pesan":"Transfer-Encoding tidak didukung"}))
        try: panjang = int(self.headers.get("Content-Length") or 0)
        except ValueError: return self._kirim(400, json.dumps({"pesan":"Content-Length tidak valid"}))
        if panjang < 0: return self._kirim(400, json.dumps({"pesan":"Content-Length negatif"}))
        # Limit SEBELUM baca body: login 64KB, import 32MB hanya sesudah
        # sesi+CSRF valid, endpoint lain 1MB.
        if path=="/login": batas=64*1024
        elif path=="/api/import":
            _t,_sess=self._session()
            if not _sess or not hmac.compare_digest(self.headers.get("X-CSRF") or "", _sess["csrf"]):
                self.close_connection=True
                return self._kirim(401, json.dumps({"pesan":"sesi/CSRF tidak valid"}))
            batas=32*1024*1024
        else:
            _t,_sess=self._session()
            if not _sess or not hmac.compare_digest(self.headers.get("X-CSRF") or "", _sess["csrf"]):
                self.close_connection=True
                return self._kirim(401, json.dumps({"pesan":"sesi/CSRF tidak valid"}))
            batas=1024*1024
        if panjang > batas:
            self.close_connection=True
            return self._kirim(413, json.dumps({"pesan":f"body terlalu besar (maks {batas//1024} KB)"}))
        # Slow-drip body: deadline TOTAL (bukan per-recv), jadi kirim
        # 1 byte/14 detik tetap putus. Import besar diberi 180 detik.
        deadline = time.time() + (180 if path == "/api/import" else 60)
        potongan = []
        sisa = panjang
        while sisa > 0:
            tunggu = deadline - time.time()
            if tunggu <= 0:
                self.close_connection = True
                return self._kirim(408, json.dumps({"pesan":"body terlalu lambat (timeout total)"}))
            self.connection.settimeout(min(15, tunggu))
            try: chunk = self.rfile.read1(min(65536, sisa))
            except Exception:
                self.close_connection = True
                return self._kirim(408, json.dumps({"pesan":"body putus/timeout"}))
            if not chunk:
                self.close_connection = True
                return self._kirim(400, json.dumps({"pesan":"body tidak lengkap"}))
            potongan.append(chunk); sisa -= len(chunk)
        self.connection.settimeout(30)
        raw = b"".join(potongan)
        if path == "/login":
            ip = self._client_ip()
            if _reserve_gagal(LOGIN_GAGAL, ip) is None:
                tunggu = _retry_after_gagal(LOGIN_GAGAL, ip)
                return self._kirim(429,
                    f"Login terkunci sementara (maks 10 gagal/15 menit per IP, "
                    f"100 global — bisa juga karena serangan dari IP lain). "
                    f"Coba lagi dalam ±{max(1, tunggu//60)} menit; percobaan "
                    f"selama terkunci tidak memperpanjang lockout.",
                    "text/html; charset=utf-8",
                    headers={"Retry-After": str(tunggu)})
            pw = (parse_qs(raw.decode(errors="ignore")).get("password") or [""])[0]
            if PASSWORD and hmac.compare_digest(pw.encode(), PASSWORD.encode()):
                _sukses_gagal(LOGIN_GAGAL, ip)
                token = secrets.token_urlsafe(32); now = time.time()
                with LOCK:
                    # Buang yang kedaluwarsa/idle dulu; sesi AKTIF tidak
                    # diusir sembarangan — login baru ditolak kalau penuh.
                    for k in [k for k, s in SESSIONS.items()
                              if now-s["created"] >= 86400 or now-s.get("last", s["created"]) >= 1800]:
                        SESSIONS.pop(k, None)
                    penuh = len(SESSIONS) >= 5
                    if not penuh:
                        SESSIONS[token] = {"csrf":secrets.token_urlsafe(24),"created":now,"last":now}
                if penuh:
                    return self._kirim(429, "Sesi login penuh (5 aktif). Logout dari sesi lain / tunggu idle 30 menit.",
                                       "text/html; charset=utf-8")
                ENGINE.store.log("Login dashboard berhasil.", "sistem")
                secure = "; Secure" if self._cookie_secure() else ""
                return self._kirim(302, b"", headers={"Location":"/",
                    "Set-Cookie":f"panel_steel={token}; HttpOnly; SameSite=Lax; Path=/; Max-Age=86400{secure}"})
            # Reservasi di awal sudah tercatat sebagai gagal ini.
            ENGINE.store.log("Login dashboard GAGAL.", "sistem")
            time.sleep(1)
            return self._kirim(401, "Password salah. <a href='/'>Coba lagi</a>", "text/html; charset=utf-8")
        token, sess = self._session()
        if not sess or not hmac.compare_digest(self.headers.get("X-CSRF") or "", sess["csrf"]):
            return self._kirim(401, json.dumps({"pesan":"sesi/CSRF tidak valid"}))
        ctype = self.headers.get("Content-Type") or ""
        if ctype.startswith("multipart/form-data"):
            try:
                fields = eng.parse_multipart_form(raw, ctype)
                nama_file, isi = fields.get("file") or (None, b"")
                body = {"reauth_password": (fields.get("reauth_password") or (None, b""))[1]
                        .decode("utf-8", "ignore"),
                        "filename": nama_file or "", "text": isi.decode("utf-8")}
            except UnicodeDecodeError:
                return self._kirim(400, json.dumps({"pesan":"file bukan teks JSON"}))
            except ValueError as e:
                return self._kirim(400, json.dumps({"pesan":str(e)}))
        else:
            try: body = json.loads(raw or b"{}")
            except Exception: return self._kirim(400, json.dumps({"pesan":"JSON tidak valid"}))
            if not isinstance(body,dict): return self._kirim(400, json.dumps({"pesan":"body harus objek JSON"}))
        ip = self._client_ip()
        # Reauth hanya dihitung/diperiksa untuk aksi yang memang
        # membutuhkannya. Dulu password basi di body aksi tanpa
        # reauth (stop/cek/logout) ikut tercatat gagal dan bisa
        # mengunci pemilik; sebaliknya saat terkunci pesan lama
        # "password salah" padahal password bisa benar.
        _cmd = body.get("cmd") if path == "/api/aksi" else None
        butuh_reauth = path in ("/api/tambah", "/api/keys", "/api/wallet",
                                "/api/setting", "/api/proxy-save-test",
                                "/api/export", "/api/wd-log/export",
                                "/api/import") or _cmd in (
            "toggle", "ganti_ip", "start_all", "start_ulang", "start",
            "hapus", "reset", "resolve_pending", "resolve_wd",
            "resolve_orphan")
        reauth = False
        if butuh_reauth:
            if _reserve_gagal(REAUTH_GAGAL, ip) is None:
                tunggu = _retry_after_gagal(REAUTH_GAGAL, ip)
                return self._kirim(429, json.dumps({"pesan":
                    f"Aksi berpassword terkunci sementara (maks 10 gagal/"
                    f"15 menit per IP, 100 global). Coba lagi dalam "
                    f"±{max(1, tunggu//60)} menit; percobaan selama "
                    f"terkunci tidak memperpanjang lockout."}),
                    headers={"Retry-After": str(tunggu)})
            reauth = bool(PASSWORD) and hmac.compare_digest(
                str(body.get("reauth_password") or "").encode(),
                PASSWORD.encode())
            if reauth: _sukses_gagal(REAUTH_GAGAL, ip)
            # Gagal/kosong: reservasi tetap tercatat sebagai gagal.
        try:
            if path == "/api/logout":
                with LOCK: SESSIONS.pop(token, None)
                secure = "; Secure" if self._cookie_secure() else ""
                return self._kirim(200, json.dumps({"pesan":"Logout."}),
                    headers={"Set-Cookie":f"panel_steel=; HttpOnly; SameSite=Lax; Path=/; Max-Age=0{secure}"})
            elif path == "/api/tambah":
                if not reauth: return self._kirim(403, json.dumps({"pesan":"password dashboard salah"}))
                if _disk_stale(): return self._kirim(409, json.dumps({"pesan":"Aksi ditahan: state disk berubah oleh proses lain, restart panel ini untuk sinkron."}))
                if not isinstance(body.get("nama"), str) or \
                        not _NAMA_RE.fullmatch(body["nama"].strip()):
                    return self._kirim(400, json.dumps({"pesan":"username IG tidak valid"}))
                for _k in ("cookie", "sessionid"):
                    if body.get(_k) is not None and \
                            (not isinstance(body[_k], str) or len(body[_k]) > 20000):
                        return self._kirim(400, json.dumps({"pesan":f"{_k} harus teks terbatas"}))
                a = ENGINE.add_account(body.get("nama"), body.get("cookie"), body.get("sessionid"), reauth=reauth)
                pesan = f"[{a['nama']}] tersimpan ({eng.account_state(a)})."
            elif path == "/api/keys":
                if not reauth: return self._kirim(403, json.dumps({"pesan":"password dashboard salah"}))
                if _disk_stale(): return self._kirim(409, json.dumps({"pesan":"Aksi ditahan: state disk berubah oleh proses lain, restart panel ini untuk sinkron."}))
                act = body.get("action")
                if act not in ("add", "hapus", "reset"):
                    return self._kirim(400, json.dumps({"pesan":"perintah key tidak dikenal"}))
                if act == "add" and (not isinstance(body.get("teks"), str) or
                                     len(body.get("teks") or "") > 20000 or
                                     not isinstance(body.get("label") or "", str) or
                                     len(body.get("label") or "") > 40):
                    return self._kirim(400, json.dumps({"pesan":"teks/label key tidak valid"}))
                if act in ("hapus", "reset") and not re.fullmatch(
                        r"[A-Za-z0-9_-]{1,40}", str(body.get("id") or "")):
                    return self._kirim(400, json.dumps({"pesan":"id key tidak valid"}))
                if act == "add":
                    baru, total = ENGINE.tambah_keys(body.get("teks"), body.get("label"))
                    pesan = (f"Stok API key: +{baru} baru, total {total} key. "
                             "Rotasi otomatis kalau key aktif habis/rate-limit."
                             if baru else "Tidak ada key baru (kosong/duplikat/terlalu pendek).")
                elif act == "hapus":
                    if not reauth: return self._kirim(403, json.dumps({"pesan":"password dashboard salah"}))
                    pesan = ENGINE.hapus_key(str(body.get("id") or ""), reauth=reauth)
                elif act == "reset":
                    pesan = ENGINE.reset_key(str(body.get("id") or ""), reauth=reauth)
                else:
                    pesan = "perintah key tidak dikenal"
            elif path == "/api/wallet":
                if not reauth: return self._kirim(403, json.dumps({"pesan":"password dashboard salah"}))
                if _disk_stale(): return self._kirim(409, json.dumps({"pesan":"Aksi ditahan: state disk berubah oleh proses lain, restart panel ini untuk sinkron."}))
                s = ENGINE.store.settings
                try:
                    saldo = _angka_ketat(body.get("wallet_balance_usd"),
                                         "wallet_balance_usd", 0, 1e9)
                    alert = _angka_ketat(body.get("cost_alert_usd"),
                                         "cost_alert_usd", 0, 1e9)
                    budget = _angka_ketat(body.get("steel_budget_usd") or 0,
                                          "steel_budget_usd", 0, 1e9)
                except ValueError:
                    return self._kirim(400, json.dumps({"pesan":"saldo Wallet tidak valid, sync ditolak"}))
                with ENGINE.store.lock:
                    if not _etag_cocok(body):
                        return self._kirim(409, json.dumps({"pesan":"Form Biaya basi (setting berubah di tempat lain). Data dimuat ulang, cek lalu simpan lagi."}))
                    _snap_w = {k: s.get(k) for k in ("wallet_balance_usd",
                        "cost_alert_usd", "steel_budget_usd", "wallet_sync_at")}
                    try:
                        s["wallet_balance_usd"]=saldo; s["cost_alert_usd"]=alert; s["steel_budget_usd"]=budget
                        s["wallet_sync_at"] = time.time()
                        if not ENGINE.store.save():
                            raise ValueError("state gagal disimpan")
                    except Exception:
                        # Rollback field Wallet saja: sync gagal tidak
                        # boleh ikut tersimpan pada save berikutnya.
                        s.update(_snap_w)
                        return self._kirim(500, json.dumps({"pesan":"state gagal disimpan, saldo Wallet tidak diubah"}))
                b = eng.biaya_summary(ENGINE.store)
                sisa = b.get("sisa_estimasi")
                pesan = ("Saldo Wallet tersync. Estimasi sisa kredit "
                         + (f"${sisa:.4f}." if sisa is not None else "belum terhitung."))
            elif path == "/api/aksi":
                cmd, nama = body.get("cmd"), body.get("nama") or ""
                if cmd not in ("start", "stop", "start_all", "start_ulang",
                               "stop_all", "hapus", "toggle", "reset",
                               "ganti_ip", "cek", "resolve_pending",
                               "resolve_wd", "resolve_orphan",
                               "enrollment_approve", "enrollment_clear"):
                    return self._kirim(400, json.dumps({"pesan":"perintah tidak dikenal"}))
                if nama and (not isinstance(nama, str) or
                             not _NAMA_RE.fullmatch(nama.strip())):
                    return self._kirim(400, json.dumps({"pesan":"nama akun tidak valid"}))
                if cmd in ("toggle","ganti_ip","start_all","start_ulang","start","hapus","reset","resolve_pending","resolve_wd","resolve_orphan","enrollment_approve","enrollment_clear") and not reauth:
                    return self._kirim(403, json.dumps({"pesan":"password dashboard salah"}))
                nama = nama.strip().lower() if isinstance(nama, str) else ""
                # --- safe-resolve eksplisit: confirm token + expected
                # snapshot dari layar. Pending/wd/orphan berubah sejak
                # layar dimuat (worker/panel lain) -> 409, tidak ada
                # yang di-resolve dari data basi.
                if cmd in ("resolve_pending", "resolve_wd", "resolve_orphan",
                           "enrollment_approve", "enrollment_clear"):
                    if _disk_stale():
                        return self._kirim(409, json.dumps({"pesan":
                            "State disk berubah oleh proses/panel lain (stale). Restart panel ini untuk sinkron, lalu cek lagi sebelum resolve."}))
                    token = {"resolve_pending": "RESOLVE_PENDING",
                             "resolve_wd": "RESOLVE_WD",
                             "resolve_orphan": "RESOLVE_ORPHAN",
                             "enrollment_approve": "ENROLLMENT_APPROVE",
                             "enrollment_clear": "ENROLLMENT_CLEAR"}[cmd]
                    exp = body.get("expected")
                    if body.get("confirm") != token or not isinstance(exp, dict):
                        return self._kirim(400, json.dumps({"pesan":
                            "Resolve ditolak: konfirmasi eksplisit + snapshot "
                            "expected wajib (muat ulang layar, cek lagi, lalu resolve)."}))
                    disk, _fp = _disk_state()
                    if disk is None and (getattr(ENGINE.store, "_state_pernah_ada", False)
                                         or getattr(ENGINE.store, "_disk_hash", "")):
                        return self._kirim(409, json.dumps({"pesan":
                            "Resolve ditolak: state.json hilang dari disk (fail-closed). "
                            "Pulihkan/restart panel dulu."}))
                    if any(isinstance(exp.get(k), (str, bool)) for k in
                           ("claimed_at", "amount", "created_at", "time",
                            "enrollment_at") if k in exp):
                        return self._kirim(400, json.dumps({"pesan":
                            "Resolve ditolak: expected harus angka, bukan teks. Muat ulang layar."}))
                    if disk == "rusak":
                        return self._kirim(409, json.dumps({"pesan":
                            "Resolve ditolak: state.json di disk tidak terbaca. "
                            "Pulihkan/restart panel dulu."}))
                    disk_akun = None
                    if isinstance(disk, dict):
                        disk_akun = next((r for r in disk.get("accounts") or []
                                          if isinstance(r, dict) and
                                          str(r.get("nama") or "").lower() == nama), None)
                        if nama and disk_akun is None:
                            return self._kirim(409, json.dumps({"pesan":
                                "Resolve ditolak: akun tidak ada di state disk "
                                "(dihapus/proses lain). Restart panel ini untuk sinkron."}))
                    a = ENGINE.store.find(nama) if nama else None
                    _snap_r = None
                    if cmd == "resolve_pending":
                        p = eng.valid_pending((a or {}).get("pending_task"))
                        if not p:
                            return self._kirim(409, json.dumps({"pesan":"Tidak ada pending kini (sudah berubah/selesai). Muat ulang layar."}))
                        if exp.get("id") != p["id"] or exp.get("state") != p["state"] or \
                                abs(float(exp.get("claimed_at") or 0) - p["claimed_at"]) > 0.001:
                            return self._kirim(409, json.dumps({"pesan":"Pending berubah sejak layar dimuat, resolve ditolak. Cek ulang pending kini."}))
                        if disk_akun is not None:
                            pd = eng.valid_pending(disk_akun.get("pending_task"))
                            if pd != p:
                                return self._kirim(409, json.dumps({"pesan":"Pending di disk beda dari layar (proses/panel lain). Resolve ditolak, restart panel ini untuk sinkron."}))
                        _snap_r = (a, {k: copy.deepcopy(a.get(k)) for k in
                                       ("pending_task", "blocked_tasks",
                                        "rest_until", "rest_info",
                                        "pending_cleared_at", "pending_cleared_id",
                                        "pending_cleared_map")})
                    elif cmd == "resolve_wd":
                        w = (a or {}).get("wd_intent")
                        if not isinstance(w, dict):
                            return self._kirim(409, json.dumps({"pesan":"Tidak ada wd_intent kini (sudah berubah/selesai). Muat ulang layar."}))
                        if abs(float(exp.get("amount") or 0) - float(w.get("amount") or 0)) > 0.0001 or \
                                abs(float(exp.get("created_at") or 0) - float(w.get("created_at") or 0)) > 0.001:
                            return self._kirim(409, json.dumps({"pesan":"wd_intent berubah sejak layar dimuat, resolve ditolak. Cek ulang saldo/wallet."}))
                        if disk_akun is not None:
                            wd = disk_akun.get("wd_intent")
                            if not isinstance(wd, dict) or \
                                    abs(float(wd.get("amount") or 0) - float(w.get("amount") or 0)) > 0.0001 or \
                                    abs(float(wd.get("created_at") or 0) - float(w.get("created_at") or 0)) > 0.001:
                                return self._kirim(409, json.dumps({"pesan":"wd_intent di disk beda dari layar (proses/panel lain). Resolve ditolak, restart panel ini untuk sinkron."}))
                        _snap_r = (a, {k: copy.deepcopy(a.get(k)) for k in
                                       ("wd_intent", "wd_armed",
                                        "wd_intent_cleared_at", "wd_error_time")})
                    elif cmd in ("enrollment_approve", "enrollment_clear"):
                        a = ENGINE.store.find(nama) if nama else None
                        _c = eng.fingerprint_bersih((a or {}).get("fingerprint_enrollment_candidate"))
                        if not _c:
                            return self._kirim(409, json.dumps({"pesan":"Tidak ada enrollment candidate kini. Muat ulang layar."}))
                        if abs(float(exp.get("enrollment_at") or 0) - float((a or {}).get("fingerprint_enrollment_at") or 0)) > 0.001 or \
                                str(exp.get("model") or "") != _c["model"] or \
                                str(exp.get("platform_version") or "") != _c["platform_version"]:
                            return self._kirim(409, json.dumps({"pesan":"Candidate berubah sejak layar dimuat, enrollment ditolak."}))
                        _snap_r = (a, {k: copy.deepcopy(a.get(k)) for k in
                                       ("steel_profiles","steel_profile_id","steel_profile_key_id",
                                        "ua_profiles","fingerprint_profiles","fingerprint_pin",
                                        "device_pin","fingerprint_enrollment_candidate",
                                        "fingerprint_enrollment_at")})
                    else:  # resolve_orphan
                        sid = str(body.get("session_id") or "")
                        kini = next((o for o in ENGINE.orphan_sessions()
                                     if (o.get("session_id") == sid if sid else
                                         (not o.get("session_id") and
                                          str(o.get("account") or "") == str(exp.get("account") or "") and
                                          abs(float(o.get("time") or 0) - float(exp.get("time") or 0)) <= 0.001))), None)
                        if not kini:
                            return self._kirim(409, json.dumps({"pesan":"Orphan tidak ada kini (sudah di-resolve/berubah). Muat ulang layar."}))
                        if str(exp.get("account") or "") != str(kini.get("account") or "") or \
                                abs(float(exp.get("time") or 0) - float(kini.get("time") or 0)) > 0.001:
                            return self._kirim(409, json.dumps({"pesan":"Orphan berubah sejak layar dimuat, resolve ditolak. Cek ulang di app.steel.dev."}))
                        if isinstance(disk, dict):
                            _rows = [u for u in disk.get("steel_usage") or []
                                     if isinstance(u, dict) and
                                     (eng.clean_steel_session_id(u.get("session_id")) == sid if sid else
                                      (not eng.clean_steel_session_id(u.get("session_id")) and
                                       str(u.get("account") or "") == str(kini.get("account") or "") and
                                       abs(float(u.get("time") or 0) - float(kini.get("time") or 0)) <= 0.001)) and
                                     (u.get("release_unknown") or u.get("orphan_possible")) and not u.get("orphan_resolved")]
                            cocok = len(_rows) == 1 and \
                                str(_rows[0].get("account") or "") == str(kini.get("account") or "") and \
                                abs(float(_rows[0].get("time") or 0) - float(kini.get("time") or 0)) <= 0.001
                            if not cocok:
                                return self._kirim(409, json.dumps({"pesan":"Orphan di disk beda dari layar (proses/panel lain). Resolve ditolak, restart panel ini untuk sinkron."}))
                        _snap_r = ("usage", copy.deepcopy(ENGINE.store.steel_usage))
                    try:
                        pesan = {"resolve_pending": lambda: ENGINE.resolve_pending(nama, reauth=reauth, expected=exp),
                                 "resolve_wd": lambda: ENGINE.resolve_wd_intent(nama, reauth=reauth, expected=exp),
                                 "resolve_orphan": lambda: ENGINE.resolve_orphan(body.get("session_id"), reauth=reauth, expected=exp),
                                 "enrollment_approve": lambda: ENGINE.resolve_enrollment(nama, reauth=reauth, expected=exp, approve=True),
                                 "enrollment_clear": lambda: ENGINE.resolve_enrollment(nama, reauth=reauth, expected=exp, approve=False)}[cmd]()
                    except Exception as e:
                        # Save exception (bukan False): engine belum
                        # tentu rollback. Kembalikan snapshot dashboard
                        # supaya resolve gagal tidak ikut tersimpan
                        # pada save berikutnya.
                        if _snap_r and _snap_r[0] == "usage":
                            ENGINE.store.steel_usage = _snap_r[1]
                        elif _snap_r and ENGINE.store.find(nama) is _snap_r[0]:
                            _snap_r[0].update(_snap_r[1])
                        return self._kirim(500, json.dumps({"pesan":
                            f"Resolve gagal ({type(e).__name__}), state dikembalikan, tidak ada yang di-resolve."}))
                elif cmd in ("start", "start_all", "start_ulang"):
                    # Start atomik terhadap quiesce dari sisi cmd:
                    # pegang _mutation_lock engine selama start, jadi
                    # import/resolve/reset (quiesce) tidak bisa mulai
                    # di tengah start_all yang sudah membuka fleet /
                    # membersihkan STOP. Quiesce yang sudah jalan ->
                    # start ditahan utuh tanpa efek samping, bukan
                    # separuh jalan lalu ditahan.
                    if _disk_stale():
                        return self._kirim(409, json.dumps({"pesan":
                            "Start ditahan: state di disk berubah oleh proses/panel lain, "
                            "data layar bisa stale. Restart panel ini (atau STOP semua lalu cek ulang) sebelum start."}))
                    _mlock = getattr(ENGINE, "_mutation_lock", None)
                    if _mlock is not None and not _mlock.acquire(timeout=2):
                        return self._kirim(409, json.dumps({"pesan":
                            "Start ditahan: mutasi/import/resolve lagi jalan (quiesce). "
                            "Tidak ada akun yang dijalankan, coba lagi sebentar."}))
                    try:
                        pesan = {"start": lambda: ENGINE.start(nama, reauth=reauth),
                                 "start_all": lambda: ENGINE.start_all(reauth=reauth),
                                 "start_ulang": lambda: ENGINE.start_ulang(reauth=reauth)}[cmd]()
                    finally:
                        if _mlock is not None: _mlock.release()
                elif cmd in ("hapus", "reset", "ganti_ip") or (
                        cmd == "toggle" and
                        (ENGINE.store.find(nama) or {}).get("enabled") is False):
                    # Aksi permisif/destruktif dari snapshot stale
                    # ditahan. Menonaktifkan/STOP (restriktif) tetap
                    # boleh kapan pun.
                    if _disk_stale():
                        return self._kirim(409, json.dumps({"pesan":
                            "Aksi ditahan: state di disk berubah oleh proses/panel lain, "
                            "data layar bisa stale. Restart panel ini untuk sinkron dulu."}))
                    pesan = {"hapus": lambda: ENGINE.delete_account(nama, reauth=reauth),
                             "reset": lambda: ENGINE.reset_parkir(nama, reauth=reauth),
                             "ganti_ip": lambda: ENGINE.ganti_ip(nama, reauth=reauth),
                             "toggle": lambda: ENGINE.toggle_enabled(nama, reauth=reauth)}[cmd]()
                else:
                    pesan = {"stop": lambda: ENGINE.stop(nama),
                             "stop_all": ENGINE.stop_all,
                             "toggle": lambda: ENGINE.toggle_enabled(nama, reauth=reauth),
                             "cek": ENGINE.cek}[cmd]()
            elif path == "/api/setting":
                if not reauth: return self._kirim(403, json.dumps({"pesan":"password dashboard salah"}))
                if _disk_stale(): return self._kirim(409, json.dumps({"pesan":"Aksi ditahan: state disk berubah oleh proses lain, restart panel ini untuk sinkron."}))
                with ENGINE.store.lock:  # cek etag + simpan atomik thd perubahan lain
                    if not _etag_cocok(body):
                        return self._kirim(409, json.dumps({"pesan":"Form Setting basi (setting berubah di tempat lain). Data dimuat ulang, cek lalu simpan lagi."}))
                    pesan = apply_setting(body)
            elif path == "/api/proxy-save-test":
                if not reauth: return self._kirim(403, json.dumps({"pesan":"password dashboard salah"}))
                if _disk_stale(): return self._kirim(409, json.dumps({"pesan":"Aksi ditahan: state disk berubah oleh proses lain, restart panel ini untuk sinkron."}))
                with ENGINE.store.lock:
                    if not _etag_cocok(body):
                        return self._kirim(409, json.dumps({"pesan":"Form Setting basi (setting berubah di tempat lain). Data dimuat ulang, cek lalu simpan lagi."}))
                    apply_setting(body)
                # Setting SUDAH tersimpan sebelum tes (nama tombol
                # SIMPAN + TES): hasil tes apa pun, pesan harus jujur
                # bahwa setting tidak di-rollback oleh tes gagal.
                with ENGINE.store.lock:
                    s = copy.deepcopy(ENGINE.store.settings)
                kurang = eng.proxy_missing(s)
                if kurang:
                    pesan = ("Setting tersimpan, tapi proxy WAJIB belum lengkap: "
                             + ", ".join(kurang))
                elif not ENGINE._debit_external(None,"dashboard_proxy_test"):
                    pesan = "Setting tersimpan. Tes proxy ditahan attempt budget fleet (proxy belum terbukti)."
                else:
                    url = eng.proxy_url(s, "tes")
                    ok, ip, info = eng.test_proxy_url(url, timeout=20, debit_hook=lambda: ENGINE._debit_external(None,"dashboard_proxy_country"))
                    pesan = (f"Setting tersimpan. Tes proxy OK ({s['proxy_host']}:"
                             f"{s['proxy_port']}), IP keluar {ip}"
                             if ok else
                             f"Setting TETAP tersimpan, tes proxy GAGAL: {info}. "
                             "Akun tetap tidak jalan sampai proxy terbukti.")
            elif path == "/api/export":
                if not reauth: return self._kirim(403, json.dumps({"pesan":"password salah"}))
                st = ENGINE.store
                if getattr(st, "state_corrupt_no_backup", False):
                    return self._kirim(409, json.dumps({"pesan":"Export ditolak: state korup tanpa backup valid. Pulihkan state.json dulu. Tidak ada file dibuat."}))
                # Snapshot konsisten: store.lock dipegang selama
                # fingerprint+export+validasi (export_data flock
                # lintas proses + deepcopy di bawah lock yang sama).
                # Sebelum: disk harus cocok snapshot persisten kita
                # (proses lain menulis = memori stale, mtime saja
                # tidak cukup). Sesudah: fingerprint hash isi harus
                # sama persis, kalau berubah hasil dibuang.
                with st.lock:
                    cocok, alasan, fp_awal = _snapshot_disk_cocok()
                    if not cocok:
                        return self._kirim(409, json.dumps({"pesan":
                            f"Export ditolak: {alasan}. Restart panel ini untuk sinkron, lalu export lagi. Tidak ada file dibuat."}))
                    try:
                        data_export = ENGINE.export_data()
                    except ValueError as e:
                        return self._kirim(409, json.dumps({"pesan":
                            f"Export ditolak: {e}. Tidak ada file dibuat."}))
                    if _fingerprint_state() != fp_awal or \
                            getattr(st, "state_corrupt_no_backup", False):
                        return self._kirim(409, json.dumps({"pesan":"Export ditolak: state berubah selagi export dibuat (proses lain menulis). Coba lagi. Tidak ada file dibuat."}))
                    data_export["exported_at"] = time.time()
                    data_export["export_instance"] = INSTANCE_ID
                    isi = json.dumps(data_export, indent=1)
                    cek = json.loads(isi)  # validasi hasil sebelum dikirim
                    _sensitif = {"steel_api_key", "steel_api_keys", "proxy_pass",
                                 "wallet_balance_usd", "wallet_sync_at"}
                    def _ada_sensitif(x):
                        if isinstance(x, dict):
                            return bool(_sensitif & set(x)) or any(_ada_sensitif(v) for v in x.values())
                        if isinstance(x, list):
                            return any(_ada_sensitif(v) for v in x)
                        return False
                    _nama_cek = [a.get("nama") for a in cek.get("accounts") or []
                                 if isinstance(a, dict)]
                    if cek.get("app") != "panel-steel" or \
                            not isinstance(cek.get("accounts"), list) or \
                            len(_nama_cek) != len(cek["accounts"]) or \
                            len(set(_nama_cek)) != len(_nama_cek) or \
                            any(not n or not _NAMA_RE.fullmatch(str(n)) for n in _nama_cek) or \
                            _ada_sensitif(cek):
                        return self._kirim(500, json.dumps({"pesan":"Export ditolak: hasil export tidak valid / memuat field sensitif. Tidak ada file dibuat."}))
                ENGINE.store.log("Export semua akun dari dashboard.", "sistem")
                return self._kirim(200, isi,
                    headers={"Content-Disposition":"attachment; filename=panel-steel-backup.json",
                             "X-Exported-At": str(int(data_export["exported_at"]))})
            elif path == "/api/wd-log/export":
                if not reauth: return self._kirim(403, json.dumps({"pesan":"password salah"}))
                if getattr(ENGINE.store, "state_corrupt_no_backup", False):
                    return self._kirim(409, json.dumps({"pesan":"Export ditolak: state korup tanpa backup valid. Tidak ada file dibuat."}))
                with ENGINE.store.lock:
                    cocok, alasan, fp_awal = _snapshot_disk_cocok()
                    if not cocok:
                        return self._kirim(409, json.dumps({"pesan":
                            f"Export log WD ditolak: {alasan}. Restart panel ini untuk sinkron. Tidak ada file dibuat."}))
                    _wd = copy.deepcopy(list(reversed(ENGINE.store.wd_log)))
                    _wd_unknown = sum(1 for a in ENGINE.store.accounts
                                      if a.get("wd_intent"))
                    if _fingerprint_state() != fp_awal:
                        return self._kirim(409, json.dumps({"pesan":"Export log WD ditolak: state berubah selagi export (proses lain menulis). Coba lagi. Tidak ada file dibuat."}))
                # Header memberi tahu ada WD unknown yang belum
                # resolve (log saja tidak membuktikan WD selesai).
                return self._kirim(200, json.dumps(_wd, indent=1),
                    headers={"Content-Disposition":"attachment; filename=panel-steel-wd-log.json",
                             "X-WD-Unknown": str(_wd_unknown),
                             "X-Exported-At": str(int(time.time()))})
            elif path == "/api/import":
                if not reauth:
                    return self._kirim(403, json.dumps({"pesan":"password dashboard salah"}))
                if _disk_stale(): return self._kirim(409, json.dumps({"pesan":"Import ditahan: state disk berubah oleh proses lain, restart panel ini untuk sinkron."}))
                try:
                    # Schema ketat dashboard dulu, baru engine.
                    teks_bersih, info_import = validasi_import(body.get("text") or "")
                    baru, ganti = ENGINE.import_data(teks_bersih)
                except ValueError as e:
                    return self._kirim(400, json.dumps({"pesan":str(e)}))
                pesan = (f"Import OK: {baru} akun baru, {ganti} diganti. "
                         "Stok API key + proxy + wallet lama dipertahankan; "
                         "rem circuit/canary/fleet dari file diterapkan ketat."
                         + (f" Catatan file: {info_import}." if info_import else ""))
            else:
                return self._kirim(404, json.dumps({"pesan":"tidak ketemu"}))
        except ValueError as e:
            pesan = str(e)
        except Exception as e:
            # Jujur gagal, bukan koneksi putus tanpa pesan. Detail
            # exception tidak dikirim (bisa memuat path/secret).
            return self._kirim(500, json.dumps({"pesan":
                f"Aksi gagal di server ({type(e).__name__}). "
                "Cek status akun sebelum mengulang aksi yang sama."}))
        return self._kirim(200, json.dumps({"pesan": pesan}))

class Server(ThreadingHTTPServer):
    daemon_threads=True; request_queue_size=64
    _sem=threading.BoundedSemaphore(32)
    def process_request(self,request,client_address):
        if not self._sem.acquire(timeout=5):
            try: request.close()
            except Exception: pass
            return
        try: super().process_request(request,client_address)
        except Exception: self._sem.release(); raise
    def process_request_thread(self,request,client_address):
        try:
            request.settimeout(30); super().process_request_thread(request,client_address)
        finally: self._sem.release()
def main():
    if not PASSWORD or "ISI_PASSWORD" in PASSWORD:
        print("DASHBOARD_PASSWORD belum diisi di .env — dashboard MATI."); raise SystemExit(1)
    if len(PASSWORD) < 12:
        print("PERINGATAN: DASHBOARD_PASSWORD < 12 karakter. Ganti lewat RESET_PASSWORD=1 bash install.sh")
    _tp = os.environ.get("DASHBOARD_TRUSTED_PROXIES", "").strip()
    if _tp:
        for _cidr in _tp.split(","):
            try:
                _net = ipaddress.ip_network(_cidr.strip(), strict=False)
            except ValueError:
                print("DASHBOARD_TRUSTED_PROXIES tidak valid — dashboard MATI.")
                raise SystemExit(1)
            if _net.prefixlen < (16 if _net.version == 4 else 48):
                print("DASHBOARD_TRUSTED_PROXIES terlalu lebar (min /16 v4, /48 v6) — dashboard MATI.")
                raise SystemExit(1)
    if os.environ.get("DASHBOARD_TRUST_PROXY") == "1" and \
            BIND not in ("127.0.0.1", "::1", "localhost") and not _tp:
        print("DASHBOARD_TRUST_PROXY=1 + bind non-loopback wajib DASHBOARD_TRUSTED_PROXIES (CIDR proxy) — dashboard MATI.")
        raise SystemExit(1)
    if not (1 <= PORT <= 65535):
        print(f"DASHBOARD_PORT tidak valid: {PORT} — dashboard MATI."); raise SystemExit(1)
    print(f"Panel Steel jalan di http://{BIND}:{PORT} instance={INSTANCE_ID} lock_dir={LOCK_DIR}")
    Server((BIND, PORT), Handler).serve_forever()

if __name__ == "__main__":
    main()

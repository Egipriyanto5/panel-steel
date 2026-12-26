"""Aksi IG lewat Steel cloud browser (model Kernel).

Alur per aksi:
1. POST https://api.steel.dev/v1/sessions
   header Steel-Api-Key: <diisi Egi di Setting, tidak dilog>
   body persistProfile=true, userAgent custom dari Setting
   (default Android Chrome), profileId per akun (kalau sudah ada),
   proxyUrl sticky per akun WAJIB (proxy mati/belum lengkap =
   session tidak dibuat), timeout 900000 (15 mnt)
2. Playwright connect_over_cdp(websocketUrl dari respons).
   Profile returned wajib ada + sama dengan profile yang diminta
   (kalau ada); page restore non-blank = STOP (IG tidak disentuh
   lebih lanjut). Context profile dipakai apa adanya (bukan
   new_context yang membuang profile), lalu emulasi mobile/touch
   CDP (device metrics + touch) diterapkan ke page bersih.
3. Readback fingerprint di about:blank (UA persis pin +
   userAgentData platform/mobile/model/platformVersion/arch/
   bitness/fullVersionList + viewport/screen/DPR/touch):
   mismatch/hilang = STOP, cookie belum di-inject, IG belum
   disentuh. Hint tidak difabrikasi: emulasi hanya metrics/touch,
   client-hints tetap dibaca apa adanya dan fail-closed.
4. Inject cookie sessionid IG ke context (profile Steel menyimpan
   cookie sesudah release; inject ulang tiap session supaya
   sessionid terbaru dari dashboard selalu yang dipakai)
5. Buka halaman target, klasifikasi dialog/alert/status yang
   benar-benar visible (termasuk fixed), verifikasi login dari
   indikator nav/identitas (bukan tautologi halaman target),
   klik Follow/Like hanya di header/article yang terikat
   username/shortcode target.
6. SELALU release: POST /v1/sessions/{id}/release
   (profile tersimpan saat release; profileId respons disimpan akun)

Deadline total satu session/CDP 180 detik sejak mulai (release
punya budget cleanup sendiri yang terbatas). Timeout session di
sisi Steel dipotong ke 5 menit di sini (orphan create/release
tidak hidup 15 menit). Semua hasil membawa ua_effective/ua_match
supaya usage mencatat UA efektif, bukan hanya pin yang diminta.

Egress dibuktikan DARI DALAM session Steel sebelum cookie
di-inject / IG disentuh: IP + negara keluar browser harus cocok
dengan hasil tes proxy engine (proxy_ip/proxy_country akun yang
sama, salt snapshot yang sama). Tidak terbukti/beda = stop
pra-IG (proxy_failed, engine boleh rotasi IP + ulangi 1x).
Snapshot proxy/settings dibekukan (allowlist data polos)
di awal _jalankan:
perubahan setting live di tengah tugas tidak mengubah session
yang sedang dibuat. Evaluate klasifikasi yang gagal BUKAN "ok".

Kontrak hasil eksplisit di semua jalur: status/clicked/uncertain/
session_id/profile_id/returned_profile_id/profile_bind_allowed/
profile_requires_engine_cas/release_unknown/orphan_possible/
steel_create_failed/ua_effective/ua_match/login_verified/
egress_ip/egress_country/egress_verified/device_pin/fingerprint/
fingerprint_pin/cost_usd (finite). profile_id HANYA profile
expected yang returned-nya terverifikasi sama DAN gate bind
di bawah lolos; profile baru (first-bind, expected kosong)
hanya keluar sebagai returned_profile_id, dengan
profile_requires_engine_cas=True hanya bila gate CAS lolos,
supaya engine lama tidak auto-bind tanpa CAS atomik (cek slot
kosong + tidak diklaim akun lain + simpan fingerprint pin, di
bawah lock yang sama).
Create 2xx malformed/non-JSON/websocket/session-id tidak valid =
orphan_possible=release_unknown=True, steel_create_failed=False
(tidak boleh rotasi/retry), cost orphan maksimum finite.
Health/action "ok" hanya bila login_verified=ua_match=
egress_verified=True.

Flag profile_bind_allowed/profile_requires_engine_cas hanya
keluar bila status persis "ok" + tidak uncertain/stopped +
release_ok (HTTP 2xx + bukti persistence tidak bertentangan) +
returned/session valid + tanpa orphan/release_unknown/
create_failed/mismatch/missing + fingerprint_verified ketat
terhadap pin parent + egress/login terverifikasi holder;
selain itu returned_profile_id audit saja
(profile_returned_audit_only, profile_id kosong). Finalize:
holder parent otoritatif, status ok di-downgrade dulu,
uncertain/stopped di-OR semua sumber, gate CAS terakhir.
Transport Steel di subprocess worker hard-deadline (parent
membunuh grup tepat di deadline, termasuk slow-drip header/
body <1024 byte; tanpa redirect, body stream ber-cap, budget
positif ter-cap, api_key hanya stdin, env minimal), websocket
hanya wss host persis api/connect.steel.dev dengan
ws_session_id wajib sama session, bukti release dicek rekursif
nested, payload allowlist persis dengan proxyUrl http
sticky_user persis salt int snapshot sebelum POST. Fase
Playwright/CDP sesudah create berjalan di subprocess killable
(stdin/stdout nonblocking ber-cap, env allowlist minimal +
fd STOP saja, tanpa api_key, stderr dibuang, callback
stop/snapshot single-flight + STOP control channel + cek
final, kill grup terkonfirmasi leader+grup kosong): release budget
20 detik sesudahnya di parent; kill/crash sesudah create =
uncertain + orphan_possible + release_unknown + cost maksimum,
tanpa fallback in-process. Child tidak bisa mengganti
fingerprint_pin/device_pin parent.
Mismatch fingerprint yang HANYA beda model/platformVersion/
device katalog (verifikasi lain lolos, architecture arm/arm64/
aarch64 dikanonikkan, pin bukan pin tersimpan) keluar sebagai
fingerprint_enrollment_candidate audit-only terikat profile/
key/UA/seed pin: ua_match tetap False, tidak auto-trust/bind.
Snapshot akun/settings allowlist data polos saja: lock/Event
(_lock_lost)/callable (_stop_check) tidak pernah di-deepcopy;
data allowlist non-polos = kontrak macet pra-create,
orphan_possible=False.
"""
import base64
import hashlib
import ipaddress
import json
import math
import os
import random
import re
import selectors
import signal
import subprocess
import sys
import threading
import time
from urllib.parse import parse_qs, quote, unquote, urlparse

import requests

from engine import STEEL_BASE, ProxyError, account_user_agent, \
    classify_key_error, classify_page, ds_user_id_from_sessionid, \
    steel_payload, sticky_user

_DEADLINE_TOTAL_S = 180
# Timeout session Steel maksimum dari sisi browser: deadline kita
# 180 detik + release 20 detik, jadi 5 menit sudah longgar.
# Orphan (create/release tidak terkonfirmasi) mati sendiri <=5
# menit di server Steel, bukan 15 menit bawaan payload engine.
_STEEL_TIMEOUT_MS_MAKS = 300_000
# Biaya maksimum orphan yang ditagihkan ke usage bila credits
# tidak diketahui dan release/create tidak terkonfirmasi:
# session penuh 5 menit pada tarif estimasi $0.10/jam, dibulatkan
# ke atas. Bukan tebakan murah durasi lokal.
_ORPHAN_COST_USD = 0.01
_VIEWPORT = {"width": 412, "height": 915}
# Fingerprint pin deterministik dari account/profile/UA: katalog
# device+model+platformVersion yang koheren, dipilih hash
# sha256(nama|profile-atau-key|ua_pin). Pin tersimpan engine
# (fingerprint_profiles[<profile_id>|<key_id>] / fingerprint_pin)
# menang; pin tersimpan rusak/tidak lengkap = None (fail-closed,
# jangan diam-diam ganti). UA non-reduced (Android 13; SM-...)
# memin model/platformVersion dari UA itu sendiri. Readback
# client-hints wajib sama persis pin ini; Steel tidak bisa
# dipaksa modelnya dari payload engine sekarang, jadi mismatch
# = stop pra-IG sampai engine menyimpan pin hasil enrollment
# terkontrol per profile (CAS bareng first-bind) atau Steel
# mendukung pemilihan device. Itu disengaja fail-closed.
_FINGERPRINT_CATALOG = (
    {"model": "Pixel 8", "platform_version": "14.0.0",
     "width": 412, "height": 915, "dpr": 2.625},
    {"model": "Pixel 7", "platform_version": "13.0.0",
     "width": 412, "height": 892, "dpr": 2.625},
    {"model": "SM-S918B", "platform_version": "13.0.0",
     "width": 393, "height": 873, "dpr": 2.75},
    {"model": "SM-A546B", "platform_version": "13.0.0",
     "width": 360, "height": 800, "dpr": 3.0},
    {"model": "Pixel 6", "platform_version": "12.0.0",
     "width": 393, "height": 851, "dpr": 2.75},
)
_DEVICES = tuple({k: e[k] for k in ("width", "height", "dpr")}
                 for e in _FINGERPRINT_CATALOG)
_ID_RE = re.compile(r"[A-Za-z0-9_-]{4,80}")
_RELEASE_BUDGET_S = 20
# Batas keras transport: body Steel, payload worker, dan stdout
# worker tidak pernah dibaca tanpa cap (slow-drip/flood tidak
# boleh menahan deadline atau memakan memori parent).
_HTTP_BODY_CAP = 262_144
_HTTP_PAYLOAD_CAP = 131_072
# Body 256 KiB menjadi base64 ~350 KiB di stdout worker transport.
_HTTP_STDOUT_CAP = 524_288
_CDP_PAYLOAD_CAP = 1_048_576
_CDP_STDOUT_CAP = 1_048_576
# Websocket CDP hanya wss ke host Steel persis yang terbukti dipakai
# API/connect, bukan wildcard subdomain. Host lain (termasuk
# subdomain look-alike, IP, localhost, userinfo) ditolak sebelum
# cookie/sessionid dikirim ke endpoint mana pun. Session id di
# websocketUrl wajib ada dan sama dengan session create.
_STEEL_WS_HOSTS = frozenset(("api.steel.dev", "connect.steel.dev"))
_STEEL_API_HOST = "api.steel.dev"
# Control channel STOP parent->worker CDP: hanya nomor fd pipe di
# env worker (bukan secret), isinya literal STOP/EOF.
_STOP_FD_ENV = "PANEL_STEEL_STOP_FD"
_CONTROL_STOP_FD = None
_CONTROL_STOPPED = False
# Snapshot allowlist: hanya field data yang benar-benar dipakai
# steel_payload/account_user_agent/fingerprint/egress/inject di
# file ini. Field lain akun/settings (termasuk _lock_lost Event,
# lock, _stop_check callable, objek engine apa pun) tidak ikut
# dibekukan/dikirim ke subprocess CDP.
_SNAPSHOT_ACCOUNT_KEYS = (
    "nama", "sessionid", "_steel_key_id", "steel_profiles",
    "steel_profile_id", "steel_profile_key_id", "_proxy_snapshot",
    "_proxy_salt_snapshot", "proxy_salt", "proxy_ip",
    "proxy_country", "proxy_ip_salt", "_egress_proof",
    "_ua_snapshot", "ua_profiles", "user_agent",
    "fingerprint_profiles", "fingerprint_pin", "device_pin",
)
_SNAPSHOT_SETTINGS_KEYS = (
    "proxy_on", "proxy_host", "proxy_port", "proxy_user",
    "proxy_pass", "user_agent",
)
_SNAPSHOT_DENY_KEYS = frozenset(
    ("_lock_lost", "_stop_check", "_click_attempted", "_inject_info"))


class _SnapshotError(ValueError):
    """Data allowlist snapshot bukan data polos: macet pra-create."""


def _plain_data_copy(v, _depth=0, _seen=None):
    """Deepcopy data polos saja (dict kunci str/list/tuple/str/
    int/float/bool/None). Lock/Event/callable/objek lain, kunci
    non-str, siklus, atau nesting dalam = _SnapshotError, bukan
    TypeError deepcopy yang lolos tanpa kontrak."""
    if v is None or isinstance(v, (str, bool, int, float)):
        return v
    if _depth > 12:
        raise _SnapshotError("snapshot nesting terlalu dalam")
    _seen = set() if _seen is None else _seen
    if id(v) in _seen:
        raise _SnapshotError("snapshot data bersiklus")
    if isinstance(v, dict):
        _seen.add(id(v))
        try:
            out = {}
            for k, item in v.items():
                if not isinstance(k, str) or k in _SNAPSHOT_DENY_KEYS:
                    raise _SnapshotError(
                        "snapshot kunci non-data/lock/callable")
                out[k] = _plain_data_copy(item, _depth + 1, _seen)
            return out
        finally:
            _seen.discard(id(v))
    if isinstance(v, (list, tuple)):
        _seen.add(id(v))
        try:
            return [_plain_data_copy(item, _depth + 1, _seen)
                    for item in v]
        finally:
            _seen.discard(id(v))
    raise _SnapshotError(
        f"snapshot bukan data polos: {type(v).__name__}")


def _snapshot_allowlist(mapping, keys):
    """Bekukan hanya keys allowlist yang ada, sebagai data polos.
    Mapping bukan dict / nilai allowlist non-polos (mis. Event di
    dalam fingerprint_profiles) = _SnapshotError."""
    if mapping is None:
        mapping = {}
    if not isinstance(mapping, dict):
        raise _SnapshotError("snapshot bukan dict")
    return {k: _plain_data_copy(mapping[k]) for k in keys
            if k in mapping and k not in _SNAPSHOT_DENY_KEYS}


def _valid_steel_id(v):
    return isinstance(v, str) and bool(_ID_RE.fullmatch(v))


def _salt_int(v):
    """Salt proxy wajib int persis (bool/float/string ditolak),
    dalam rentang wajar. Return int atau None."""
    if type(v) is not int or not (0 <= v <= 1_000_000_000):
        return None
    return v


def _control_stop_requested():
    """STOP/EOF dari control channel parent di worker CDP.
    Nonblocking, sekali STOP tetap STOP. Tanpa fd (parent/unit)
    bukan stop."""
    global _CONTROL_STOPPED
    if _CONTROL_STOPPED:
        return True
    if _CONTROL_STOP_FD is None:
        return False
    try:
        data = os.read(_CONTROL_STOP_FD, 64)
    except BlockingIOError:
        return False
    except Exception:
        _CONTROL_STOPPED = True
        return True
    if data == b"" or b"STOP" in data:
        _CONTROL_STOPPED = True
        return True
    return False


def _expected_profile(account):
    """Profile yang benar-benar diminta steel_payload untuk key
    aktif (replikasi ikatan key-nya): profile returned Steel wajib
    sama dengan ini kalau tidak kosong."""
    a = account or {}
    kid = a.get("_steel_key_id") or ""
    profiles = a.get("steel_profiles") or {}
    pid = profiles.get(kid) if kid and isinstance(profiles, dict) else ""
    if not pid and kid and a.get("steel_profile_key_id") == kid:
        pid = a.get("steel_profile_id")
    return str(pid or "")


def _profile_decision(expected, returned_raw):
    """Keputusan bind profile, murni/testable. profile_id hanya
    expected yang returned-nya sama persis (terverifikasi).
    First-bind (expected kosong, returned valid): profile_id
    kosong, bind tidak diizinkan dari sini, engine wajib CAS.
    Mismatch/missing/invalid: fail-closed, tidak bind apa pun."""
    expected_raw = str(expected or "")
    returned = str(returned_raw or "") if _valid_steel_id(
        str(returned_raw or "")) else ""
    expected_valid = expected_raw if _valid_steel_id(expected_raw) else ""
    verified = bool(expected_valid and returned == expected_valid)
    first_bind = bool(not expected_raw and returned)
    return {
        "expected_profile_id": expected_valid,
        "returned_profile_id": returned,
        "profile_id": expected_valid if verified else "",
        "profile_bind_allowed": verified,
        "profile_requires_engine_cas": first_bind,
        "profile_first_bind": first_bind,
        "profile_mismatch": bool(expected_raw and returned and
                                 not verified),
        "profile_missing": not returned,
    }


def _stop_ok(source):
    """Stop-check fail-closed: callable, dict akun berisi
    _stop_check, atau None (tidak ada stop-check = boleh).
    Exception dari stop-check = berhenti."""
    fn = source.get("_stop_check") if isinstance(source, dict) else source
    if fn is None:
        return True
    if not callable(fn):
        return False
    try:
        return bool(fn())
    except Exception:
        return False


def _sisa_ms(deadline, cap_ms=None):
    """Sisa deadline total (ms), dibatasi cap bila diberikan.
    deadline None = cap saja (default 10000) untuk pemanggil
    unit/mock; jalur _jalankan selalu meneruskan deadline asli."""
    if deadline is None:
        return int(cap_ms) if cap_ms is not None else 10000
    sisa = int((float(deadline) - time.time()) * 1000)
    if cap_ms is not None:
        sisa = min(sisa, int(cap_ms))
    return max(0, sisa)


def _deadline_ok(deadline, min_ms=1):
    return deadline is None or _sisa_ms(deadline) >= int(min_ms)


def _set_page_timeout(page, deadline, cap_ms=10000):
    """Default timeout Playwright mengikuti sisa deadline total
    sebelum evaluate/locator. False = deadline habis, operasi
    tidak boleh dimulai. Catatan: page.evaluate sync tidak punya
    parameter timeout sendiri; cek-sebelum + default timeout ini
    yang membatasi, evaluate yang sudah hang tidak bisa diputus
    dari thread yang sama (risiko sisa, lihat laporan)."""
    if not _deadline_ok(deadline):
        return False
    try:
        page.set_default_timeout(max(1, _sisa_ms(deadline, cap_ms)))
    except Exception:
        pass
    return True


def _finite_cost(v, default=0.0):
    try:
        x = float(v)
    except (TypeError, ValueError):
        return float(default)
    if not math.isfinite(x):
        return float(default)
    return max(0.0, min(10000.0, x))


def _device_valid(w, h, dpr):
    return (320 <= w <= 480 and 640 <= h <= 1000 and h > w and
            1.75 <= dpr <= 4.0)


def _arch_canonical(v):
    """Arsitektur client-hints/pin dikanonikkan: Chrome Android
    melaporkan "arm" + bitness 64, pin enrollment lama bisa
    menyimpan "arm64"/"aarch64" untuk keluarga yang sama persis.
    Ketiganya satu nilai kanonis "arm64"; nilai lain = ""."""
    arch = str(v or "").strip().lower()
    return "arm64" if arch in ("arm", "arm64", "aarch64") else ""


def _pin_tersimpan_normal(kandidat):
    """Normalisasi satu pin tersimpan, atau None bila tidak
    lengkap/konflik internal. architecture/bitness wajib eksplisit
    (tidak difabrikasi dari default), device nested vs top-level
    yang beda = konflik, platform/mobile yang ada wajib Android/
    True, angka bool/string tidak menyamar jadi device."""
    if not isinstance(kandidat, dict):
        return None
    dev = kandidat.get("device")
    if dev is not None and not isinstance(dev, dict):
        return None
    dev = dev or {}
    nilai = {}
    for kunci in ("width", "height", "dpr"):
        dari_dev, dari_top = dev.get(kunci), kandidat.get(kunci)
        if dari_dev is not None and dari_top is not None and \
                dari_dev != dari_top:
            return None
        nilai[kunci] = dari_dev if dari_dev is not None else dari_top
    if isinstance(nilai["width"], bool) or \
            isinstance(nilai["height"], bool) or \
            isinstance(nilai["dpr"], bool):
        return None
    try:
        width, height = int(nilai["width"]), int(nilai["height"])
        dpr = float(nilai["dpr"])
    except (TypeError, ValueError):
        return None
    if float(width) != float(nilai["width"]) or \
            float(height) != float(nilai["height"]) or \
            not math.isfinite(dpr):
        return None
    model = str(kandidat.get("model") or "").strip()
    pv_top = str(kandidat.get("platform_version") or "").strip()
    pv_camel = str(kandidat.get("platformVersion") or "").strip()
    if pv_top and pv_camel and pv_top != pv_camel:
        return None
    architecture = _arch_canonical(kandidat.get("architecture"))
    bitness = str(kandidat.get("bitness") or "").strip()
    if not model or not (pv_top or pv_camel) or not architecture or \
            bitness != "64":
        return None
    if "platform" in kandidat and kandidat.get("platform") != "Android":
        return None
    if "mobile" in kandidat and kandidat.get("mobile") is not True:
        return None
    return {"model": model,
            "platform_version": pv_top or pv_camel,
            "architecture": architecture, "bitness": bitness,
            "width": width, "height": height, "dpr": dpr}


def _fingerprint_pin(account, settings=None, profile_id=""):
    """Pin fingerprint lengkap, atau None bila rusak/konflik.

    Seed katalog terikat UA pin + profile_id + _steel_key_id
    (bukan nama akun yang bisa berubah, bukan profile-atau-key
    yang ambigu): profile sama di key/project lain, atau UA
    berubah, menghasilkan seed lain. Kunci pin tersimpan
    konsisten: profile diketahui -> hanya kunci profile itu
    (pin kunci key/global untuk profile lain tidak dipakai);
    profile belum diketahui (first-bind) -> kunci key saja.
    fingerprint_pin global/device_pin legacy yang konflik dengan
    pin terpilih = None, bukan diam-diam salah satu menang.
    Pin tersimpan yang membawa ua/seed/profile/key wajib cocok
    ikatan saat ini."""
    a = account or {}
    if not isinstance(a, dict):
        return None
    try:
        ua_pin = account_user_agent(a, settings or {})
    except Exception:
        ua_pin = ""
    key_id = str(a.get("_steel_key_id") or "").strip()
    profile = str(profile_id or _expected_profile(a) or "").strip()
    if not ua_pin or not key_id:
        return None
    if profile and not _valid_steel_id(profile):
        return None
    if profile_id and str(profile_id).strip() != profile:
        return None
    ua_hash = hashlib.sha256(ua_pin.encode()).hexdigest()
    seed = "\0".join(("steel-fingerprint-v2", key_id, profile, ua_pin))
    seed_hash = hashlib.sha256(seed.encode()).hexdigest()
    base = _FINGERPRINT_CATALOG[int(seed_hash, 16) %
                                len(_FINGERPRINT_CATALOG)]
    model = base["model"]
    platform_version = base["platform_version"]
    width, height, dpr = base["width"], base["height"], base["dpr"]
    architecture, bitness, sumber = "arm64", "64", "katalog"
    # UA non-reduced memin model + versi Android-nya sendiri.
    m_android = re.search(r"Android\s+(\d+)(?:\.\d+)?\s*;\s*([^;)]+)",
                          ua_pin)
    if m_android:
        android_pin = int(m_android.group(1))
        model_pin = m_android.group(2).strip()
        if model_pin and model_pin.upper() != "K":
            model = model_pin
            sumber = "ua"
        if android_pin > 10:
            platform_version = f"{android_pin}.0.0"
            sumber = "ua"
    # Kunci konsisten: satu kunci otoritatif saja.
    kunci_pin = profile or key_id
    fp = a.get("fingerprint_profiles")
    if fp is not None and not isinstance(fp, dict):
        return None
    kandidat = fp.get(kunci_pin) if isinstance(fp, dict) else None
    if kandidat is not None and not isinstance(kandidat, dict):
        return None
    global_pin = a.get("fingerprint_pin")
    if global_pin is not None and not isinstance(global_pin, dict):
        return None
    terpilih = None
    if kandidat is not None:
        terpilih = _pin_tersimpan_normal(kandidat)
        if terpilih is None:
            return None
        # Ikatan yang tersimpan di pin wajib sama konteks ini.
        for field, mau in (("profile_id", profile),
                           ("steel_key_id", key_id),
                           ("_steel_key_id", key_id),
                           ("ua_sha256", ua_hash),
                           ("seed_sha256", seed_hash)):
            ada = kandidat.get(field)
            if ada not in (None, "") and str(ada) != mau:
                return None
        if kandidat.get("ua_pin") not in (None, "") and \
                kandidat.get("ua_pin") != ua_pin:
            return None
    if global_pin is not None:
        normal_global = _pin_tersimpan_normal(global_pin)
        if normal_global is None:
            return None
        for field, mau in (("steel_key_id", key_id),
                           ("_steel_key_id", key_id),
                           ("ua_sha256", ua_hash),
                           ("seed_sha256", seed_hash)):
            ada = global_pin.get(field)
            if ada not in (None, "") and str(ada) != mau:
                return None
        if global_pin.get("ua_pin") not in (None, "") and \
                global_pin.get("ua_pin") != ua_pin:
            return None
        if terpilih is not None and normal_global != terpilih:
            return None
        if terpilih is None and profile:
            # Global tanpa ikatan profile tidak boleh jadi pin
            # profile yang sudah diketahui (bisa pin profile lain).
            if str(global_pin.get("profile_id") or "") != profile:
                return None
            terpilih = normal_global
        elif terpilih is None:
            terpilih = normal_global
    if terpilih is not None:
        model = terpilih["model"]
        platform_version = terpilih["platform_version"]
        width, height, dpr = (terpilih["width"], terpilih["height"],
                              terpilih["dpr"])
        architecture, bitness = (terpilih["architecture"],
                                 terpilih["bitness"])
        sumber = "pin"
    if a.get("device_pin") is not None:
        # Legacy device_pin: hanya device, dan tidak boleh konflik
        # dengan device pin lengkap terpilih.
        if not isinstance(a.get("device_pin"), dict):
            return None
        dev = a["device_pin"]
        if any(isinstance(dev.get(k), bool)
               for k in ("width", "height", "dpr")):
            return None
        try:
            dw, dh, ddpr = (int(dev.get("width")),
                            int(dev.get("height")),
                            float(dev.get("dpr")))
        except (TypeError, ValueError):
            return None
        if terpilih is not None and (dw, dh, ddpr) != (width, height, dpr):
            return None
        width, height, dpr = dw, dh, ddpr
        sumber = "pin"
    if len(model) < 2 or model.upper() == "K":
        return None
    m_pv = re.fullmatch(r"(\d+)\.(\d+)\.(\d+)", platform_version)
    if not m_pv or not (10 <= int(m_pv.group(1)) <= 20):
        return None
    if not _device_valid(width, height, dpr):
        return None
    if not architecture or bitness != "64":
        return None
    m_chrome = re.search(r"Chrome/(\d+)", ua_pin)
    return {
        "model": model, "platform_version": platform_version,
        "platform": "Android", "mobile": True,
        "architecture": architecture, "bitness": bitness,
        "width": width, "height": height, "dpr": dpr,
        "device": {"width": width, "height": height, "dpr": dpr},
        "ua_pin": ua_pin, "ua_sha256": ua_hash,
        "profile_id": profile, "steel_key_id": key_id,
        "pin_key": kunci_pin,
        "chrome_major": m_chrome.group(1) if m_chrome else "",
        "sumber": sumber, "seed_sha256": seed_hash,
    }


def _device_pin(account, settings=None, profile_id=""):
    """Device (viewport/DPR) dari fingerprint pin akun ini."""
    pin = _fingerprint_pin(account, settings, profile_id)
    if pin is None:
        return None
    return {"width": pin["width"], "height": pin["height"],
            "dpr": pin["dpr"], "sumber": pin["sumber"]}

# Visible yang benar: rect > 0 + checkVisibility + rantai ancestor
# display/visibility/opacity. offsetParent TIDAK dipakai: elemen
# position:fixed/sticky offsetParent-nya null padahal tampil penuh
# (dialog feedback/alert IG umumnya fixed).
_JS_VIS = """
const vis = e => {
  try {
    if (!e || !e.isConnected) return false;
    const r = e.getBoundingClientRect();
    if (!(r.width > 0 && r.height > 0)) return false;
    if (e.checkVisibility) {
      try {
        if (!e.checkVisibility({checkOpacity: true,
                                checkVisibilityCSS: true})) return false;
      } catch (_) {
        try { if (!e.checkVisibility()) return false; } catch (__) {}
      }
    }
    let n = e;
    while (n && n.nodeType === 1) {
      const s = getComputedStyle(n);
      if (s.display === 'none' || s.visibility === 'hidden' ||
          s.visibility === 'collapse' ||
          parseFloat(s.opacity || '1') === 0) return false;
      n = n.parentElement;
    }
    return true;
  } catch (_) { return false; }
};
const inv = e => {
  const r = e.getBoundingClientRect();
  return r.bottom > 0 && r.right > 0 &&
         r.top < innerHeight && r.left < innerWidth;
};
// Tidak ter-occlusion: minimal satu titik sampel di irisan rect x
// viewport benar-benar mengenai elemen itu sendiri, turunannya,
// atau ancestor-nya (svg di dalam button / span di dalam tombol).
// Overlay/dialog lain di atasnya membuat elementFromPoint mengenai
// overlay -> false. Rect di luar viewport juga false.
const hit = e => {
  try {
    const r = e.getBoundingClientRect();
    const x0 = Math.max(r.left, 0), x1 = Math.min(r.right, innerWidth);
    const y0 = Math.max(r.top, 0), y1 = Math.min(r.bottom, innerHeight);
    if (!(x1 > x0 && y1 > y0)) return false;
    const pts = [[0.5, 0.5], [0.25, 0.25], [0.75, 0.25],
                 [0.25, 0.75], [0.75, 0.75]];
    for (const [fx, fy] of pts) {
      const x = Math.min(innerWidth - 1, Math.max(0, x0 + (x1 - x0) * fx));
      const y = Math.min(innerHeight - 1, Math.max(0, y0 + (y1 - y0) * fy));
      const top = document.elementFromPoint(x, y);
      if (top && (top === e || e.contains(top) || top.contains(e))) {
        return true;
      }
    }
    return false;
  } catch (_) { return false; }
};
// Terlihat sebagian di viewport + tidak ter-occlusion (elemen besar:
// header/article/main/dialog yang memang lebih tinggi dari layar).
const seen = e => vis(e) && inv(e) && hit(e);
// Terlihat PENUH di viewport + tidak ter-occlusion (kontrol kecil:
// tombol, ikon nav, indikator login, state sesudah klik).
const seenFull = e => {
  if (!vis(e)) return false;
  const r = e.getBoundingClientRect();
  return r.top >= -2 && r.left >= -2 &&
         r.bottom <= innerHeight + 2 && r.right <= innerWidth + 2 &&
         hit(e);
};
const igHost = h => ['instagram.com', 'www.instagram.com']
  .includes(String(h || '').toLowerCase());
const seg = href => {
  try {
    // Link identitas hanya https hostname IG persis (relatif hanya
    // sah bila halaman sendiri IG). Host lain/look-alike, http,
    // userinfo, dan port non-443 tidak pernah jadi bukti target.
    if (!igHost(location.hostname)) return [];
    const u = new URL(href, location.href);
    if (u.protocol !== 'https:' || !igHost(u.hostname) ||
        u.username || u.password ||
        (u.port && u.port !== '443')) return [];
    return u.pathname.split('/').filter(Boolean);
  } catch (_) { return []; }
};
// Overlay besar tanpa role dialog (feedback/suspend IG bisa
// berupa div fixed/absolute polos): lebar >=55% layar, tinggi
// >=20% layar, terlihat + tidak ter-occlusion, bukan shell
// aplikasi (yang memuat main/nav/article) dan bukan
// nav/header/footer. Absolute hanya dihitung kalau benar-benar
// melayang di atas konten viewport (z-index >= 10 atau menutup
// tengah layar), supaya blok konten absolute biasa di dalam
// halaman tidak ikut terklasifikasi.
const isOverlay = e => {
  try {
    if (!e || e.nodeType !== 1) return false;
    if (['NAV', 'HEADER', 'FOOTER', 'MAIN', 'ARTICLE'].includes(e.tagName)) {
      return false;
    }
    const role = (e.getAttribute('role') || '').toLowerCase();
    if (['navigation', 'banner', 'contentinfo', 'main'].includes(role)) {
      return false;
    }
    const cs = getComputedStyle(e);
    if (cs.position !== 'fixed' && cs.position !== 'absolute') return false;
    const r = e.getBoundingClientRect();
    if (r.width < innerWidth * 0.55 || r.height < innerHeight * 0.2) {
      return false;
    }
    if (cs.position === 'absolute') {
      const z = parseInt(cs.zIndex, 10);
      const tengah = r.left < innerWidth / 2 && r.right > innerWidth / 2 &&
                     r.top < innerHeight / 2 && r.bottom > innerHeight / 2;
      if (!(z >= 10 || tengah)) return false;
      // Overlay di dalam article/header = konten post, bukan dialog.
      if (e.closest('article,header')) return false;
    }
    if (e.querySelector('main,article,nav,video')) return false;
    return seen(e);
  } catch (_) { return false; }
};
const inOverlay = e => {
  let n = e;
  while (n && n.nodeType === 1) {
    const role = (n.getAttribute && n.getAttribute('role') || '').toLowerCase();
    if (role === 'dialog' || role === 'alertdialog' ||
        n.getAttribute('aria-modal') === 'true' || isOverlay(n)) {
      return true;
    }
    n = n.parentElement;
  }
  return false;
};
// Post bersarang/saran bukan host post target: article di dalam
// article lain, aside/complementary, atau wadah berlabel
// suggested/recommended/related/saran (atribut atau heading
// langsung wadah itu) selalu dikeluarkan dari scope Like.
const inNestedArticle = (e, root) => {
  let n = e && e.parentElement;
  while (n && n !== root) {
    if (n.tagName === 'ARTICLE') return true;
    n = n.parentElement;
  }
  return false;
};
const suggestedText = s => /^(suggested|recommended|related|more posts|saran|disarankan|rekomendasi|postingan terkait|lihat lainnya)\b/i
  .test(String(s || '').trim());
const inSuggested = (e, root) => {
  let n = e;
  while (n && n.nodeType === 1 && n !== root) {
    if (n.tagName === 'ASIDE' ||
        (n.getAttribute('role') || '').toLowerCase() === 'complementary') {
      return true;
    }
    if (suggestedText(n.getAttribute('aria-label')) ||
        suggestedText(n.getAttribute('data-testid'))) return true;
    for (const h of n.children || []) {
      if (/^H[1-6]$/.test(h.tagName) &&
          suggestedText(h.textContent)) return true;
    }
    n = n.parentElement;
  }
  return false;
};
// Shortcode permalink dari href, atau '' bila bukan link post.
const postCode = href => {
  const s = seg(href);
  for (let i = 0; i + 1 < s.length; i++) {
    if (['p', 'reel', 'reels', 'tv'].includes(s[i].toLowerCase())) {
      return s[i + 1];
    }
  }
  return '';
};
// Link identitas host: di article host itu sendiri (bukan nested/
// suggested/komentar/header/footer/nav/aside/dialog/overlay),
// shortcode persis target, dan link/media benar-benar seen
// (di viewport + tidak ter-occlusion), bukan sekadar vis+inv.
const hostPostLink = (a, article, target) => {
  if (!a || a.closest('article') !== article) return false;
  if (a.closest('header,footer,nav,aside,ul,li') ||
      inNestedArticle(a, article) || inSuggested(a, article) ||
      inOverlay(a)) return false;
  if (postCode(a.getAttribute('href')) !== target) return false;
  return seen(a) ||
    [...a.querySelectorAll('img,video')].some(x => seen(x));
};
// Recheck identitas ikon Like/Unlike dalam satu evaluate yang sama
// dengan klik (atomik anti-TOCTOU): hostname IG persis, token unik
// node ini, scope article unik persis satu, bukan header/overlay/
// nested/suggested/komentar, host link target seen, action-bar
// koheren tanpa permalink post lain. Return token atau ''.
const likeIconOk = (e, target, kind) => {
  try {
    if (!e || !e.isConnected || !igHost(location.hostname) ||
        location.protocol !== 'https:') return '';
    const token = e.getAttribute('data-panel-like-token') || '';
    if (!token || e.getAttribute('data-panel-like') !== kind) {
      return '';
    }
    const sama = document.querySelectorAll(
      '[data-panel-like-token="' + token + '"]');
    if (sama.length !== 1 || sama[0] !== e) return '';
    const labels = kind === 'like' ? ['Like', 'Suka']
                                   : ['Unlike', 'Batal Suka'];
    if (!labels.includes(
          (e.getAttribute('aria-label') || '').trim())) return '';
    const scopes = document.querySelectorAll(
      'article[data-panel-scope="1"]');
    const article = e.closest('article');
    if (!article || scopes.length !== 1 || scopes[0] !== article ||
        !seen(article) || article.closest('header,aside,nav,footer') ||
        inNestedArticle(article, null) ||
        inSuggested(article, null) || inOverlay(article) ||
        inOverlay(e) ||
        e.closest('header,ul,li,footer,nav,aside') ||
        inNestedArticle(e, article) ||
        inSuggested(e, article) || !seenFull(e)) return '';
    const host = [...article.querySelectorAll('a[href]')]
      .some(a => hostPostLink(a, article, target));
    if (!host) return '';
    const barLabels = ['Comment', 'Komentar', 'Share', 'Bagikan'];
    let n = e.parentElement;
    while (n && n !== article) {
      if (n.querySelector(
            'article,ul,li,header,footer,nav,aside') ||
          inSuggested(n, article) || inOverlay(n)) return '';
      const kodeLain = [...n.querySelectorAll('a[href]')]
        .map(a => postCode(a.getAttribute('href')))
        .filter(kode => kode && kode !== target);
      if (kodeLain.length) return '';
      const labelsBar = [...n.querySelectorAll('svg[aria-label]')]
        .map(x => (x.getAttribute('aria-label') || '').trim());
      if (labelsBar.some(x => barLabels.includes(x))) {
        return seen(n) ? token : '';
      }
      n = n.parentElement;
    }
    return '';
  } catch (_) { return ''; }
};
// Teks elemen tanpa caption/bio/komentar: kalau elemen memuat
// article/header (post modal), hanya teks di luar article/header/
// nav/aside/footer yang diambil.
const txt = e => {
  try {
    if (!e.querySelector('article')) {
      return (e.innerText || e.getAttribute('aria-label') || '').trim();
    }
    const walker = document.createTreeWalker(e, NodeFilter.SHOW_TEXT);
    const parts = [];
    let node;
    while ((node = walker.nextNode())) {
      const p = node.parentElement;
      if (!p || p.closest('article,nav,aside,footer')) continue;
      const t = (node.nodeValue || '').trim();
      if (t) parts.push(t);
    }
    return parts.join(' ').trim();
  } catch (_) { return ''; }
};
"""


class SteelError(Exception):
    """Error create Steel dengan kontrak orphan eksplisit.
    orphan_possible=True berarti session bisa sudah terbuat di
    server tanpa bukti lengkap: release_unknown=True,
    steel_create_failed=False (engine tidak boleh rotasi/retry).
    session_id/returned_profile_id yang sempat terbaca valid
    dibawa supaya _jalankan tetap mencoba release."""

    def __init__(self, pesan, status_code=0, orphan_possible=False,
                 release_unknown=False, steel_create_failed=True,
                 session_id="", returned_profile_id="", stopped=False):
        super().__init__(pesan)
        self.status_code = int(status_code or 0)
        self.key_error = classify_key_error(f"{status_code} {pesan}")
        self.orphan_possible = bool(orphan_possible)
        self.release_unknown = bool(release_unknown or orphan_possible)
        self.steel_create_failed = bool(steel_create_failed) and \
            not self.orphan_possible
        self.session_id = session_id if _valid_steel_id(
            str(session_id or "")) else ""
        self.returned_profile_id = returned_profile_id if \
            _valid_steel_id(str(returned_profile_id or "")) else ""
        self.stopped = bool(stopped)


def _credits(data):
    """creditsUsed dari respons Steel (session/release), kalau ada.
    Diperlakukan sebagai biaya USD tercatat; tidak ada = estimasi
    durasi $0.10/jam di _jalankan, ditandai credits_used None."""
    if not isinstance(data, dict):
        return None
    # Hanya field biaya eksplisit level atas / billing; jangan rekursi
    # ke angka acak. NaN/Infinity/negatif ditolak.
    for src in (data, data.get("billing") if isinstance(data.get("billing"), dict) else {}):
        for k in ("creditsUsed", "credits_used", "costUsd", "cost_usd"):
            try:
                if src.get(k) is not None:
                    v = float(src[k])
                    if math.isfinite(v) and 0 <= v < 10000:
                        return v
            except (TypeError, ValueError):
                pass
    return None


def _budget_s(v, maks_s):
    """Budget detik positif finite ter-cap, atau None. Bool,
    NaN/Infinity, nol/negatif, dan string bukan budget."""
    if isinstance(v, bool):
        return None
    try:
        budget = float(v)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(budget) or budget <= 0:
        return None
    return min(float(maks_s), budget)


def _timeout_total(budget_s, maks_s):
    """(connect, read) requests yang JUMLAHNYA <= budget.
    timeout float tunggal di requests berlaku per fase
    (connect lalu read), jadi total bisa 2x budget/deadline.
    Tidak ada minimum yang diam-diam melebihi budget kecil."""
    total = _budget_s(budget_s, maks_s)
    if total is None:
        return (0.001, 0.001)
    connect = min(5.0, total / 3.0)
    return (connect, total - connect)


def _steel_api_url(path):
    """URL API hanya https://api.steel.dev persis (STEEL_BASE
    engine tidak boleh mengarahkan API key ke host lain)."""
    try:
        p = urlparse(str(STEEL_BASE or ""))
        port = p.port
    except Exception:
        return ""
    if p.scheme != "https" or (p.hostname or "").lower() != \
            _STEEL_API_HOST or p.username or p.password or \
            port not in (None, 443) or p.query or p.fragment or \
            p.path not in ("", "/"):
        return ""
    return f"https://{_STEEL_API_HOST}/{str(path).lstrip('/')}"


def _websocket_valid(ws):
    """(ok, session_id): hanya wss ke host persis allowlist
    _STEEL_WS_HOSTS (bukan wildcard subdomain), port 443/absen,
    tanpa userinfo/fragment/kontrol/backslash. Session id dari
    path /sessions/<id> atau query sessionId/session_id WAJIB ada,
    valid, dan semua kemunculannya sama; pemanggil menolak id
    yang beda session create."""
    if not isinstance(ws, str) or not ws or len(ws) > 2048 or \
            any(ord(c) <= 32 or ord(c) == 127 for c in ws) or \
            "\\" in ws:
        return False, ""
    try:
        p = urlparse(ws)
        port = p.port
    except Exception:
        return False, ""
    host = (p.hostname or "").lower()
    if p.scheme != "wss" or host not in _STEEL_WS_HOSTS or \
            p.username or p.password or \
            port not in (None, 443) or p.fragment:
        return False, ""
    ids = []
    m = re.search(r"/sessions/([A-Za-z0-9_-]{4,80})(?:/|$)", p.path)
    if "/sessions/" in p.path and not m:
        return False, ""
    if m:
        ids.append(m.group(1))
    try:
        query = parse_qs(p.query, keep_blank_values=True)
    except Exception:
        return False, ""
    for kunci in ("sessionId", "session_id"):
        for nilai in query.get(kunci) or []:
            if not _valid_steel_id(nilai):
                return False, ""
            ids.append(nilai)
    if not ids or len(set(ids)) > 1:
        return False, ""
    return True, ids[0]


def _proxy_url_valid(proxy_url, account, settings):
    """proxyUrl payload wajib persis URL sticky engine untuk
    snapshot ini: skema http saja, username persis
    sticky_user(proxy_user snapshot, nama akun, salt int persis),
    password/host/port snapshot, encoding kanonis engine, tanpa
    path/query/fragment. Perbandingan string utuh terhadap
    rekonstruksi engine menolak user sticky akun/salt lain,
    skema https/socks, dan encoding/userinfo alternatif.
    Nilai URL/password tidak dilog."""
    if not isinstance(proxy_url, str) or not proxy_url or \
            len(proxy_url) > 4096 or \
            any(ord(c) <= 32 or ord(c) == 127 for c in proxy_url) or \
            "\\" in proxy_url:
        return False
    a = account or {}
    if not isinstance(a, dict):
        return False
    nama = a.get("nama")
    if not isinstance(nama, str) or not nama.strip():
        return False
    snap = a.get("_proxy_snapshot")
    if snap is not None and not isinstance(snap, dict):
        return False
    sumber = snap if isinstance(snap, dict) else (settings or {})
    if not isinstance(sumber, dict) or not sumber.get("proxy_on"):
        return False
    if isinstance(snap, dict) and not all(
            k in snap for k in ("proxy_on", "proxy_host", "proxy_port",
                                "proxy_user", "proxy_pass")):
        return False
    # Salt: snapshot proxy wajib salt snapshot; tanpa snapshot
    # pakai proxy_salt akun (absen = 0 seperti engine). Tipe
    # wajib int persis di semua jalur.
    if isinstance(snap, dict):
        if "_proxy_salt_snapshot" not in a:
            return False
        salt = _salt_int(a.get("_proxy_salt_snapshot"))
    elif "_proxy_salt_snapshot" in a:
        salt = _salt_int(a.get("_proxy_salt_snapshot"))
    elif "proxy_salt" in a:
        salt = _salt_int(a.get("proxy_salt"))
    else:
        salt = 0
    if salt is None:
        return False
    if "proxy_salt" in a and _salt_int(a.get("proxy_salt")) is None:
        return False
    host_mau, port_mau = _proxy_host_port_local(sumber)
    user_mau = _clean_local(sumber.get("proxy_user"))
    pass_mau = str(sumber.get("proxy_pass") or "").strip()
    if not host_mau or not (0 < port_mau < 65536) or \
            not user_mau or not pass_mau:
        return False
    try:
        mau = (f"http://{quote(sticky_user(user_mau, nama, salt), safe=';._-,')}"
               f":{quote(pass_mau, safe='')}@{host_mau}:{port_mau}")
    except Exception:
        return False
    return proxy_url == mau

class _TransportPreStartError(ConnectionError):
    """Worker transport gagal spawn sebelum POST apa pun."""


def _transport_request_valid(url, headers, payload, budget_s):
    """Validasi request transport sebelum spawn/POST: URL API
    persis, header allowlist tanpa CRLF, payload objek JSON
    ber-cap, budget positif ter-cap."""
    budget = _budget_s(budget_s, 60)
    if budget is None or not isinstance(url, str) or \
            not isinstance(headers, dict):
        return None
    try:
        p = urlparse(url)
        port = p.port
    except Exception:
        return None
    if p.scheme != "https" or (p.hostname or "").lower() != \
            _STEEL_API_HOST or p.username or p.password or \
            port not in (None, 443) or p.query or p.fragment or \
            not re.fullmatch(
                r"/v1/sessions(?:/[A-Za-z0-9_-]{4,80}/release)?",
                p.path or ""):
        return None
    if set(headers) - {"Steel-Api-Key", "Content-Type"}:
        return None
    api_key = headers.get("Steel-Api-Key")
    if not isinstance(api_key, str) or not api_key.strip() or \
            len(api_key) > 4096 or \
            any(ord(c) <= 32 or ord(c) == 127 for c in api_key):
        return None
    if "Content-Type" in headers and \
            headers.get("Content-Type") != "application/json":
        return None
    if payload is not None:
        if not isinstance(payload, dict):
            return None
        try:
            if len(json.dumps(payload).encode("utf-8")) > \
                    _HTTP_PAYLOAD_CAP:
                return None
        except (TypeError, ValueError):
            return None
    return budget


def _post_steel_json_direct(url, headers, payload, budget_s):
    """POST requests di dalam worker transport saja. Return
    (status, body_bytes, body_too_large). Tanpa redirect, stream
    ber-cap, timeout connect+read <= budget dan deadline
    monotonic dicek tiap chunk. Ini BUKAN hard deadline sendiri:
    header/body slow-drip <1024 byte bisa menahan requests.post/
    iter_content melewati budget, karena itu pemanggil produksi
    selalu lewat subprocess parent yang membunuh worker tepat di
    deadline (_post_steel_json)."""
    budget = _transport_request_valid(url, headers, payload, budget_s)
    if budget is None:
        raise ValueError("request transport Steel tidak valid")
    batas = time.monotonic() + budget
    kwargs = {"headers": headers, "allow_redirects": False,
              "stream": True,
              "timeout": _timeout_total(budget, budget)}
    if payload is not None:
        kwargs["json"] = payload
    r = requests.post(url, **kwargs)
    try:
        try:
            status = int(r.status_code)
        except Exception:
            status = 0
        headers_resp = getattr(r, "headers", None) or {}
        try:
            panjang = headers_resp.get("Content-Length")
            if panjang is not None and int(panjang) > _HTTP_BODY_CAP:
                return status, b"", True
        except (TypeError, ValueError):
            return status, b"", True
        potongan = []
        total = 0
        for chunk in r.iter_content(chunk_size=1024):
            if time.monotonic() >= batas:
                raise TimeoutError("deadline monotonic body Steel")
            if not chunk:
                continue
            if isinstance(chunk, str):
                chunk = chunk.encode()
            total += len(chunk)
            if total > _HTTP_BODY_CAP:
                return status, b"", True
            potongan.append(chunk)
            if time.monotonic() >= batas:
                raise TimeoutError("deadline monotonic body Steel")
        return status, b"".join(potongan), False
    finally:
        try:
            r.close()
        except Exception:
            pass


def _steel_transport_worker_main():
    """Worker transport: JSON stdin -> direct POST -> satu JSON
    stdout. API key/payload hanya stdin, tanpa log/traceback."""
    try:
        sumber = getattr(sys.stdin, "buffer", sys.stdin)
        mentah = sumber.read(_HTTP_PAYLOAD_CAP + 8192)
        if isinstance(mentah, str):
            mentah = mentah.encode("utf-8")
        if len(mentah) > _HTTP_PAYLOAD_CAP + 8192:
            raise ValueError("payload transport melebihi cap")
        req = json.loads(mentah.decode("utf-8"))
        if not isinstance(req, dict) or \
                set(req) - {"url", "headers", "payload", "budget_s"}:
            raise ValueError("request transport tidak lengkap")
        status, body, terlalu_besar = _post_steel_json_direct(
            req.get("url"), req.get("headers"), req.get("payload"),
            req.get("budget_s"))
        hasil = {"status": status,
                 "body_b64": base64.b64encode(body).decode("ascii"),
                 "too_large": bool(terlalu_besar)}
    except Exception as e:
        hasil = {"error_type": type(e).__name__}
    sys.stdout.write(json.dumps(hasil) + "\n")
    sys.stdout.flush()
    return 0


def _post_steel_json(url, headers, payload, budget_s):
    """POST Steel hard-deadline lewat subprocess transport.

    Return (status, data_dict, json_ok, body_too_large,
    body_empty). Worker menjalankan requests tanpa redirect +
    stream ber-cap; parent mempolling stdin/stdout nonblocking
    dan SIGKILL grup worker tepat di deadline monotonic budget,
    termasuk slow-drip header/body <1024 byte yang tidak pernah
    menyelesaikan satu chunk requests. Kill grup dikonfirmasi
    leader+grup mati. API key/payload hanya stdin pipe, env
    allowlist minimal, stderr dibuang, argv tanpa secret.
    Spawn gagal = _TransportPreStartError (belum POST); deadline/
    crash/network sesudah spawn = exception ambigu pemanggil."""
    budget = _transport_request_valid(url, headers, payload, budget_s)
    if budget is None:
        raise ValueError("budget/URL/header/payload Steel tidak valid")
    hasil = _run_subprocess_json(
        {"url": url, "headers": headers, "payload": payload,
         "budget_s": budget},
        time.time() + budget,
        worker_arg="--steel-transport-worker",
        payload_cap=_HTTP_PAYLOAD_CAP + 8192,
        stdout_cap=_HTTP_STDOUT_CAP)
    if hasil.get("pre_start_error"):
        raise _TransportPreStartError(
            str(hasil["pre_start_error"])[:120])
    if hasil.get("killed"):
        raise TimeoutError(
            "deadline hard transport Steel: " +
            str(hasil.get("kill_reason") or "killed")[:80])
    if hasil.get("crash_error"):
        raise ConnectionError(
            "worker transport Steel crash: " +
            str(hasil["crash_error"])[:80])
    if set(hasil) - {"status", "body_b64", "too_large", "error_type"}:
        raise ConnectionError("hasil worker transport tidak dikenal")
    if hasil.get("error_type"):
        tipe = str(hasil["error_type"])[:60]
        if "Timeout" in tipe:
            raise TimeoutError(f"transport Steel timeout: {tipe}")
        raise ConnectionError(f"transport Steel gagal: {tipe}")
    status = hasil.get("status")
    terlalu_besar = hasil.get("too_large")
    if isinstance(status, bool) or not isinstance(status, int) or \
            not (0 <= status <= 999) or \
            not isinstance(terlalu_besar, bool) or \
            not isinstance(hasil.get("body_b64"), str):
        raise ConnectionError("hasil worker transport rusak")
    try:
        body = base64.b64decode(hasil["body_b64"], validate=True)
    except Exception:
        raise ConnectionError("body worker transport rusak") from None
    if len(body) > _HTTP_BODY_CAP or (terlalu_besar and body):
        raise ConnectionError("body worker transport melebihi cap")
    if terlalu_besar:
        return status, {}, False, True, False
    if not body.strip():
        return status, {}, False, False, True
    try:
        data = json.loads(body.decode("utf-8"))
    except Exception:
        return status, {}, False, False, False
    if not isinstance(data, dict):
        return status, {}, False, False, False
    return status, data, True, False, False

def create_session(api_key, account, settings, timeout=60,
                   stop_check=None):
    """POST create Steel. Kegagalan pra-POST (API key kosong,
    stop, budget/payload/snapshot/proxyUrl/timeout payload tidak
    valid) BUKAN orphan. Sesudah POST terkirim, respons ambigu
    apa pun (network/deadline slow-drip, body > cap, 408/5xx/
    3xx, 2xx malformed/non-JSON/websocket tidak valid/session
    id tidak valid/beda websocket) = orphan_possible +
    release_unknown, steel_create_failed=False, tanpa retry.
    Redirect tidak pernah diikuti (API key tidak bocor ke host
    redirect dan create tidak terduplikasi diam-diam)."""
    if not isinstance(api_key, str) or not api_key.strip() or \
            any(ord(c) <= 32 or ord(c) == 127 for c in api_key):
        raise SteelError("API key Steel belum diisi di Setting",
                         steel_create_failed=False)
    budget = _budget_s(timeout, 60)
    if budget is None:
        raise SteelError("budget timeout create Steel tidak valid, "
                         "session tidak dibuat",
                         steel_create_failed=False)
    if not _stop_ok(stop_check):
        raise SteelError("dihentikan tepat sebelum create session Steel",
                         steel_create_failed=False, stopped=True)
    try:
        payload = steel_payload(account, settings)
    except ProxyError:
        raise
    except Exception as e:
        raise SteelError(
            f"payload Steel tidak valid sebelum POST: {type(e).__name__}",
            steel_create_failed=False) from None
    if not isinstance(payload, dict):
        raise SteelError("payload Steel bukan objek sebelum POST, "
                         "session tidak dibuat",
                         steel_create_failed=False)
    # Payload allowlist persis: field ekstra apa pun (konfigurasi
    # session/proxy/stealth lain) ditolak pra-POST, bukan diteruskan.
    if set(payload) - {"persistProfile", "timeout", "userAgent",
                       "profileId", "proxyUrl"} or \
            not {"persistProfile", "timeout", "userAgent",
                 "proxyUrl"} <= set(payload):
        raise SteelError("payload Steel di luar allowlist sebelum POST, "
                         "session tidak dibuat",
                         steel_create_failed=False)
    payload = dict(payload)
    # Payload wajib terikat snapshot akun ini: profile/UA/proxy
    # tidak boleh menyimpang dari yang diminta akun beku.
    expected = _expected_profile(account)
    if expected and not _valid_steel_id(expected):
        raise SteelError("profile snapshot tidak valid, session "
                         "tidak dibuat", steel_create_failed=False)
    if expected:
        if payload.get("profileId") != expected:
            raise SteelError("payload Steel profileId beda profile snapshot, "
                             "session tidak dibuat",
                             steel_create_failed=False)
    elif "profileId" in payload:
        raise SteelError("payload Steel profileId tanpa profile snapshot, "
                         "session tidak dibuat",
                         steel_create_failed=False)
    try:
        ua_mau = account_user_agent(account, settings)
    except Exception:
        ua_mau = ""
    if payload.get("persistProfile") is not True or not ua_mau or \
            payload.get("userAgent") != ua_mau or \
            not _proxy_url_valid(payload.get("proxyUrl"),
                                 account, settings):
        raise SteelError("payload Steel tidak lengkap/tidak terikat "
                         "snapshot sebelum POST, session tidak dibuat",
                         steel_create_failed=False)
    # Timeout session payload wajib int positif, lalu di-cap
    # (orphan maksimum 5 mnt). Nol/negatif/bool/string/float
    # ditolak pra-POST, bukan dinormalisasi diam-diam.
    timeout_payload = payload.get("timeout")
    if isinstance(timeout_payload, bool) or \
            not isinstance(timeout_payload, int) or \
            timeout_payload <= 0:
        raise SteelError("timeout payload Steel tidak positif, "
                         "session tidak dibuat",
                         steel_create_failed=False)
    payload["timeout"] = min(timeout_payload, _STEEL_TIMEOUT_MS_MAKS)
    url = _steel_api_url("/v1/sessions")
    if not url:
        raise SteelError("base API Steel tidak valid, session "
                         "tidak dibuat", steel_create_failed=False)
    if not _stop_ok(stop_check):
        raise SteelError("dihentikan tepat sebelum create session Steel",
                         steel_create_failed=False, stopped=True)
    try:
        status, data, json_ok, terlalu_besar, _kosong = \
            _post_steel_json(
                url,
                {"Steel-Api-Key": api_key,
                 "Content-Type": "application/json"},
                payload, budget)
    except _TransportPreStartError as e:
        # Spawn worker gagal sebelum POST: bukan orphan.
        raise SteelError(
            f"worker transport Steel tidak mulai: {e}",
            steel_create_failed=False) from None
    except Exception as e:
        # POST bisa sudah sampai server: orphan, jangan retry/rotasi.
        raise SteelError(
            f"create session Steel tidak terkonfirmasi: {type(e).__name__}",
            0, orphan_possible=True, release_unknown=True,
            steel_create_failed=False) from None
    session_id = str(data.get("id") or "") if _valid_steel_id(
        str(data.get("id") or "")) else ""
    returned = str(data.get("profileId") or "") if _valid_steel_id(
        str(data.get("profileId") or "")) else ""
    ws = str(data.get("websocketUrl") or "")
    ws_ok, ws_session_id = _websocket_valid(ws)
    if terlalu_besar:
        raise SteelError(
            "create session Steel body respons melebihi cap, "
            "hasil tidak terkonfirmasi", status,
            orphan_possible=True, release_unknown=True,
            steel_create_failed=False)
    if status >= 400:
        # 408/5xx ambigu (session bisa terbuat); 4xx lain termasuk
        # 401/402/403/429 adalah penolakan definitif create.
        orphan = status >= 500 or status == 408
        pesan = str(data.get("message") or data.get("error")
                    or data.get("code") or status)[:160] if json_ok \
            else f"HTTP {status} bukan JSON"
        raise SteelError(f"Steel buat session gagal: {pesan}", status,
                         orphan_possible=orphan,
                         release_unknown=orphan,
                         steel_create_failed=not orphan,
                         session_id=session_id or ws_session_id,
                         returned_profile_id=returned)
    if not (200 <= status < 300):
        raise SteelError(f"Steel HTTP {status} ambigu sesudah POST",
                         status, orphan_possible=True,
                         release_unknown=True, steel_create_failed=False,
                         session_id=session_id or ws_session_id,
                         returned_profile_id=returned)
    masalah = []
    if not json_ok:
        masalah.append("respons 2xx bukan JSON objek")
    if not ws_ok:
        masalah.append("websocketUrl tidak valid")
    if not session_id:
        masalah.append("session id tidak valid")
    if not ws_session_id or ws_session_id != session_id:
        masalah.append("session id websocketUrl hilang/beda session")
    if masalah:
        raise SteelError(
            "create session Steel malformed: " + "; ".join(masalah),
            status, orphan_possible=True, release_unknown=True,
            steel_create_failed=False,
            session_id=session_id or ws_session_id,
            returned_profile_id=returned)
    return data


def _release_bukti_ok(data, json_ok, body_empty, session_id,
                      expected_profile_id=""):
    """Bukti persistence release dari body 2xx. Body kosong =
    bukti HTTP 2xx saja (credits boleh absen). Body JSON yang
    ada wajib tidak bertentangan DI MANA PUN nested-nya (rekursif
    semua dict/list, bukan hanya top/session): success/released/
    persisted eksplisit wajib True, status/state eksplisit wajib
    keadaan akhir release, sessionId/profileId eksplisit wajib
    sama session/profile yang dilepas, error/errors eksplisit =
    gagal. Generic id dicek sebagai session id kecuali di bawah
    wadah profile/user/account (di sana id = profile id dan wajib
    sama expected bila expected ada). Body non-JSON tidak kosong,
    nesting terlalu dalam, atau node terlalu banyak bukan bukti."""
    if body_empty:
        return True
    if not json_ok or not isinstance(data, dict):
        return False
    akhir = {"released", "completed", "complete", "success",
             "succeeded", "closed", "terminated", "ended",
             "persisted", "ok"}
    sukses_keys = {"success", "ok", "released", "is_released",
                   "isReleased", "persisted", "profilePersisted",
                   "profile_persisted", "persistence"}
    tumpukan = [(data, 0, "")]
    node = 0
    while tumpukan:
        src, depth, wadah = tumpukan.pop()
        node += 1
        if node > 2000 or depth > 12:
            return False
        if isinstance(src, list):
            tumpukan.extend((item, depth + 1, wadah)
                            for item in src
                            if isinstance(item, (dict, list)))
            continue
        if not isinstance(src, dict):
            continue
        for kunci, nilai in src.items():
            if kunci in sukses_keys and nilai is not True:
                return False
            if kunci in ("status", "state"):
                if isinstance(nilai, int) and \
                        not isinstance(nilai, bool):
                    if not (200 <= nilai < 300):
                        return False
                elif not isinstance(nilai, str) or \
                        nilai.strip().lower() not in akhir:
                    return False
            if kunci in ("error", "errors") and nilai:
                return False
            if kunci in ("sessionId", "session_id"):
                if str(nilai or "") != session_id:
                    return False
            if kunci in ("profileId", "profile_id"):
                nilai_s = str(nilai or "")
                if not _valid_steel_id(nilai_s):
                    return False
                if expected_profile_id and \
                        nilai_s != expected_profile_id:
                    return False
            if kunci == "id":
                nilai_s = str(nilai or "")
                if wadah in ("profile", "user", "account", "owner"):
                    if not _valid_steel_id(nilai_s):
                        return False
                    if expected_profile_id and \
                            nilai_s != expected_profile_id:
                        return False
                elif nilai_s != session_id:
                    return False
            if isinstance(nilai, (dict, list)):
                tumpukan.append((nilai, depth + 1, str(kunci)))
    return True

def _release_session_status(api_key, session_id, timeout=20,
                            expected_profile_id=""):
    """(ok, credits, http_status): ok hanya HTTP 2xx + bukti
    persistence tidak bertentangan (lihat _release_bukti_ok);
    1xx/3xx/4xx/5xx, redirect, body > cap, slow-drip melewati
    budget monotonic, atau status body masih live = tidak ok.
    Retry 1x hanya network/deadline/408/429/5xx/bukti status
    belum akhir, selalu di dalam budget total yang sama;
    401/403/404/3xx tidak di-retry."""
    sid = str(session_id or "")
    budget = _budget_s(timeout, _RELEASE_BUDGET_S)
    if not _valid_steel_id(sid) or not isinstance(api_key, str) or \
            not api_key.strip() or \
            any(ord(c) <= 32 or ord(c) == 127 for c in api_key) or \
            budget is None:
        return False, None, 0
    if expected_profile_id and not _valid_steel_id(
            str(expected_profile_id)):
        return False, None, 0
    url = _steel_api_url(f"/v1/sessions/{sid}/release")
    if not url:
        return False, None, 0
    batas = time.monotonic() + budget
    status = 0
    for percobaan in range(2):
        sisa = batas - time.monotonic()
        if sisa <= 0:
            break
        if percobaan:
            # Backoff di dalam budget monotonic yang sama dan
            # selalu menyisakan waktu percobaan berikutnya.
            jeda = min(2.0, max(0.0, (sisa - 0.5) / 2.0))
            if jeda > 0:
                time.sleep(jeda)
            sisa = batas - time.monotonic()
            if sisa <= 0:
                break
        try:
            status, data, json_ok, terlalu_besar, kosong = \
                _post_steel_json(
                    url, {"Steel-Api-Key": api_key}, None, sisa)
        except Exception:
            status = 0
            continue
        if terlalu_besar:
            continue
        if 200 <= status < 300:
            if _release_bukti_ok(data, json_ok, kosong, sid,
                                 str(expected_profile_id or "")):
                return True, _credits(data), status
            # Status body belum akhir/bertentangan: satu retry
            # release yang sama di dalam budget, lalu fail-closed.
            continue
        if status not in (408, 429) and status < 500:
            break
    return False, None, status  # timeout session Steel (<=5 mnt) pengaman terakhir


def release_session(api_key, session_id, timeout=20):
    """Kompatibilitas: creditsUsed kalau ada, selain itu None."""
    return _release_session_status(api_key, session_id, timeout)[1]


def _inject_cookies(context, account, deadline=None, stop_check=None):
    # Context cookies/add_cookies tidak punya timeout: cek
    # stop+deadline tepat sebelum tiap operasi.
    if not _stop_ok(stop_check) or not _deadline_ok(deadline, 500):
        return False
    ds = ds_user_id_from_sessionid(account["sessionid"])
    # Profile restore milik akun lain tidak boleh dicampur cookie
    # akun ini: ds_user_id lama yang beda (atau ada tapi sessionid
    # baru tidak bisa dibuktikan ds-nya) = stop sebelum IG.
    try:
        lama = {c.get("name"): c.get("value")
                for c in context.cookies("https://www.instagram.com")}
    except Exception:
        return False
    ds_lama = str(lama.get("ds_user_id") or "")
    if ds_lama and ds_lama != ds:
        account["_inject_info"] = ("profile Steel ds_user_id beda akun, "
                                   "stop sebelum inject/IG")
        return False
    sid_lama = str(lama.get("sessionid") or "")
    if sid_lama and ds_user_id_from_sessionid(sid_lama) not in ("", ds):
        account["_inject_info"] = ("profile Steel sessionid beda akun, "
                                   "stop sebelum inject/IG")
        return False
    cookies = [{"name": "sessionid", "value": account["sessionid"],
                "domain": ".instagram.com", "path": "/",
                "httpOnly": True, "secure": True}]
    if ds:
        cookies.append({"name": "ds_user_id", "value": ds,
                        "domain": ".instagram.com", "path": "/",
                        "secure": True})
    if not _stop_ok(stop_check) or not _deadline_ok(deadline, 500):
        return False
    context.add_cookies(cookies)
    # Verifikasi inject benar-benar masuk (nilai tidak dilog/dilaporkan).
    if not _deadline_ok(deadline):
        return False
    try:
        masuk = {c.get("name"): c.get("value")
                 for c in context.cookies("https://www.instagram.com")}
    except Exception:
        return False
    if masuk.get("sessionid") != account["sessionid"]:
        return False
    if ds and masuk.get("ds_user_id") != ds:
        return False
    return True


def _page_text(page, deadline=None):
    """Teks body, atau None kalau evaluate gagal/deadline habis
    (BUKAN string kosong yang bisa dibaca sebagai halaman bersih)."""
    if not _set_page_timeout(page, deadline):
        return None
    try:
        teks = page.evaluate(
            "() => document.body ? document.body.innerText : ''")
    except Exception:
        return None
    return teks if isinstance(teks, str) else None


def _url_path(url):
    """URL tanpa query/fragment: query (?next=/accounts/login/,
    ?q=challenge...) tidak boleh memicu regex klasifikasi."""
    try:
        p = urlparse(str(url or ""))
    except Exception:
        return ""
    if p.scheme in ("chrome-error", "about"):
        return f"{p.scheme}://{p.netloc}{p.path}"
    return f"{p.scheme}://{p.netloc}{p.path}" if p.netloc else p.path


def _classify(teks, url=""):
    """Klasifikasi hanya dari teks scope + path sistem IG.
    Path target (username/shortcode) tidak diteruskan: username
    'challenge...'/'suspended...' atau shortcode berisi kata kunci
    tidak boleh memicu suspend/feedback. Query/fragment dibuang.
    Angka 429 polos di teks scope (jumlah follower dsb) dibuang
    kecuali konteks HTTP/rate-limit yang eksplisit."""
    teks = str(teks or "")
    if not _is_rate_teks(teks):
        teks = re.sub(r"\b429\b", "", teks)
    try:
        p = urlparse(str(url or ""))
    except Exception:
        p = None
    path = ""
    if p is not None and p.netloc.lower() in (
            "instagram.com", "www.instagram.com", ""):
        seg = [x.lower() for x in p.path.split("/") if x]
        if seg and seg[0] in ("accounts", "challenge", "checkpoint"):
            path = "/" + "/".join(seg) + "/"
    return classify_page(teks, path)


def _sanitize_teks(teks):
    """Buang query/fragment dari teks exception sebelum regex."""
    return re.sub(r"[?#][^\s'\"\)\]]*", "", str(teks or ""))


_RATE_TEKS = re.compile(
    r"too many requests|rate.?limit"
    r"|http(?:/\d(?:\.\d)?)?\s*[:=]?\s*429\b"
    r"|status(?:\s*code)?\D{0,10}\b429\b"
    r"|error\s*code\D{0,10}\b429\b"
    r"|\b429\b.{0,30}too many", re.I)


def _is_rate_teks(teks):
    """429 dengan konteks HTTP, bukan angka 429 polos di
    shortcode/username/query."""
    return bool(_RATE_TEKS.search(_sanitize_teks(teks)))


# Varian SOCKS/underscore dari fix Egi 08:47. Tetap butuh konteks
# proxy/socks/tunnel + kata gagal eksplisit; kata "proxy" polos di
# caption tidak cukup. Pemanggil teks halaman juga mewajibkan teks
# pendek + bukan konten terbukti, jadi false-positive terbatas.
_PROXY_EKSPLISIT = re.compile(
    r"err_(proxy|tunnel|socks)\w*|407\s+proxy|proxy\s+authentication"
    r"|proxy.{0,30}(connection[\s_]+(failed|refused|closed|timed?[\s_]*out)"
    r"|connect[\s_]+(failed|refused)|tunnel[\s_]+failed"
    r"|refused\s+(the\s+)?connection)"
    r"|socks.{0,30}(connection[\s_]+failed|handshake[\s_]+failed|refused)",
    re.I)


def _is_proxy_teks(teks):
    """Proxy failed HANYA dari kode error proxy eksplisit.
    chrome-error polos, ERR_NAME_NOT_RESOLVED, ERR_CONNECTION_*,
    ERR_TIMED_OUT, kata 'proxy' di caption/exception generik BUKAN
    bukti proxy mati -> tidak rotasi IP palsu."""
    return bool(_PROXY_EKSPLISIT.search(_sanitize_teks(teks)))


def _scoped_text(page, deadline=None):
    """Teks yang boleh memicu klasifikasi suspend/feedback/429:
    dialog/alertdialog/aria-modal, alert/status/banner di luar
    article/header, overlay fixed besar TANPA role, dan heading
    di main/overlay di luar header/article. Semua wajib seen
    (di viewport + tidak ter-occlusion); caption/bio/komentar,
    saran di aside, dan teks post modal di dalam article tidak
    ikut. Dialog yang ter-occlusion overlay lain tidak dihitung
    (overlay di atasnya yang dihitung)."""
    if not _set_page_timeout(page, deadline):
        return None
    try:
        teks = page.evaluate("""() => {
          %s
          const out = [];
          const push = e => {
            const t = txt(e).slice(0, 2000);
            if (t && !out.includes(t)) out.push(t);
          };
          document.querySelectorAll(
              '[role=dialog],[role=alertdialog],[aria-modal="true"]')
            .forEach(e => { if (seen(e)) push(e); });
          document.querySelectorAll(
              '[role=alert],[role=status],[role=banner]')
            .forEach(e => {
              if (seen(e) && !e.closest('article,header')) push(e);
            });
          // Overlay fixed besar tanpa role: ambil yang paling dalam
          // saja (backdrop + kartu tidak dobel), bukan shell app.
          const overlays = [...document.querySelectorAll('body div,body section,body aside')]
            .filter(isOverlay)
            .filter(e => !e.querySelector(
              '[role=dialog],[role=alertdialog],[aria-modal="true"]'));
          overlays.filter(e => !overlays.some(
              o => o !== e && e.contains(o))).forEach(push);
          document.querySelectorAll('h1,h2').forEach(e => {
            if (seen(e) &&
                !e.closest('header,article,nav,aside,footer,' +
                           '[role=dialog],[role=alertdialog]') &&
                (e.closest('main,[role=main]') || inOverlay(e))) {
              push(e);
            }
          });
          return out.join('\\n');
        }""" % _JS_VIS)
    except Exception:
        # Evaluate gagal BUKAN halaman bersih: pemanggil wajib
        # memperlakukan None sebagai tidak terklasifikasi (stop),
        # bukan "ok".
        return None
    return teks if isinstance(teks, str) else None


def _classify_scoped(page, deadline=None):
    """Klasifikasi halaman sekarang. Return status classify_page,
    atau "evaluate_error" kalau teks scope tidak terbaca —
    tidak pernah "ok" dari kegagalan evaluate."""
    teks = _scoped_text(page, deadline=deadline)
    if teks is None:
        return "evaluate_error"
    return _classify(teks, page.url)


def _ua_readback(page, account, settings, device=None,
                 fingerprint_pin=None, deadline=None):
    """Fingerprint efektif, fail-closed. Semua sinyal wajib cocok
    dengan fingerprint pin deterministik account/profile/UA
    (model/platformVersion/device persis) + pin Android Chrome
    mobile: UA persis, userAgentData platform/mobile, client-hints
    high-entropy lengkap, navigator.platform/vendor, viewport
    persis yang diset, screen portrait mobile, touch + pointer
    coarse. Sinyal hilang/beda = mismatch, bukan lolos."""
    pin = fingerprint_pin if fingerprint_pin is not None else \
        _fingerprint_pin(account, settings)
    if not _set_page_timeout(page, deadline):
        d = {"_deadline_habis": True}
        try:
            return _ua_readback_selesai(d, account, settings, device, pin)
        except Exception:
            return {"ua": "", "ua_match": False,
                    "ua_mismatch": ["deadline total sebelum readback fingerprint"],
                    "device_pin": None, "fingerprint": {},
                    "fingerprint_pin": pin}
    try:
        d = page.evaluate("""async () => {
          const uad = navigator.userAgentData || null;
          let hi = null, hiErr = '';
          try {
            if (uad && uad.getHighEntropyValues) {
              hi = await uad.getHighEntropyValues(
                ['platform', 'mobile', 'model', 'platformVersion',
                 'architecture', 'bitness', 'uaFullVersion',
                 'fullVersionList']);
            }
          } catch (e) { hiErr = String((e && e.name) || e); }
          return {
            ua: navigator.userAgent || '',
            platform: uad ? (uad.platform || '') : null,
            mobile: uad ? uad.mobile : null,
            brands: uad ? (uad.brands || null) : null,
            hi: hi, hi_err: hiErr,
            nav_platform: navigator.platform || '',
            vendor: navigator.vendor || '',
            w: innerWidth, h: innerHeight,
            screen_w: (screen && screen.width) || 0,
            screen_h: (screen && screen.height) || 0,
            avail_w: (screen && screen.availWidth) || 0,
            avail_h: (screen && screen.availHeight) || 0,
            orientation: (screen && screen.orientation &&
                          screen.orientation.type) || '',
            dpr: window.devicePixelRatio || 0,
            touch: navigator.maxTouchPoints || 0,
            coarse: !!(window.matchMedia &&
                       matchMedia('(pointer: coarse)').matches),
            hover_none: !!(window.matchMedia &&
                           matchMedia('(hover: none)').matches),
          };
        }""") or {}
    except Exception:
        d = {}
    return _ua_readback_selesai(d, account, settings, device, pin)


def _ua_readback_selesai(d, account, settings, device, pin):
    if not isinstance(d, dict):
        d = {}
    mau = account_user_agent(account, settings)
    d["ua_pin"] = mau
    alasan = []
    kode_alasan = []

    def tambah(kode, pesan):
        kode_alasan.append(kode)
        alasan.append(pesan)
    if d.pop("_deadline_habis", False):
        tambah("lain", "deadline total sebelum readback fingerprint")
    if pin is None:
        tambah("lain", "fingerprint pin tersimpan rusak/tidak lengkap")
    if not d.get("ua") or d.get("ua") != mau:
        tambah("lain", "userAgent tidak sama pin")
    if d.get("platform") != "Android":
        tambah("lain", "userAgentData.platform bukan Android")
    if d.get("mobile") is not True:
        tambah("lain", "userAgentData.mobile bukan true")
    m = re.search(r"Chrome/(\d+)", mau)
    major = m.group(1) if m else ""
    if not major:
        tambah("lain", "pin UA tanpa versi Chrome")
    # Pin reduced UA Chrome Android: "Android 10; K" — model asli
    # dan platformVersion asli hanya ada di client-hints. Pin
    # non-reduced (Android 13; SM-...) wajib cocok persis dengan
    # hints. Dua-duanya fail-closed, tidak ada yang boleh hilang.
    m_android = re.search(r"Android\s+(\d+)(?:\.\d+)?\s*;\s*([^;)]+)", mau)
    android_pin = int(m_android.group(1)) if m_android else 0
    model_pin = m_android.group(2).strip() if m_android else ""
    if not m_android or android_pin < 10 or not model_pin:
        tambah("lain", "pin UA Android/model tidak terbaca")
    brands = d.get("brands")
    if not isinstance(brands, list) or not brands:
        tambah("lain", "client hints brands kosong")
    else:
        per_brand = {str(b.get("brand") or ""): str(b.get("version") or "")
                     for b in brands if isinstance(b, dict)}
        for nama_brand in ("Chromium", "Google Chrome"):
            if per_brand.get(nama_brand, "").split(".")[0] != major:
                tambah("lain", 
                    f"client hints brand {nama_brand} hilang/versi beda pin")
    hi = d.get("hi")
    if not isinstance(hi, dict) or d.get("hi_err"):
        tambah("lain", "client hints high-entropy tidak terbaca")
    else:
        for kunci in ("platform", "mobile", "model", "platformVersion",
                      "architecture", "bitness", "uaFullVersion",
                      "fullVersionList"):
            if kunci not in hi or hi.get(kunci) in (None, "", []):
                tambah("lain", f"client hints {kunci} hilang")
        if hi.get("platform") != "Android":
            tambah("lain", "client hints platform bukan Android")
        if hi.get("mobile") is not True:
            tambah("lain", "client hints mobile bukan true")
        arch = _arch_canonical(hi.get("architecture"))
        if not arch:
            tambah("lain", "client hints architecture bukan arm/arm64/aarch64")
        elif pin is not None and arch != _arch_canonical(
                pin.get("architecture")):
            tambah("lain", "client hints architecture beda fingerprint pin")
        # Chrome Android modern (pin Chrome sekarang) 64-bit;
        # bitness 32/hilang tidak konsisten dengan pin ini.
        if str(hi.get("bitness") or "") != "64":
            tambah("lain", "client hints bitness bukan 64")
        elif pin is not None and str(hi.get("bitness")) != pin["bitness"]:
            tambah("lain", "client hints bitness beda fingerprint pin")
        model = str(hi.get("model") or "").strip()
        norm = lambda s: re.sub(r"[^a-z0-9]", "", s.lower())
        if len(model) < 2 or model.upper() == "K":
            tambah("lain", "client hints model kosong/placeholder K")
        elif model_pin and model_pin.upper() != "K" and \
                norm(model) != norm(model_pin):
            tambah("lain", "client hints model beda model pin UA")
        elif pin is not None and norm(model) != norm(pin["model"]):
            tambah("model_pin", "client hints model beda fingerprint pin "
                          "account/profile/UA")
        pv = str(hi.get("platformVersion") or "").strip()
        m_pv = re.fullmatch(r"(\d+)\.(\d+)\.(\d+)", pv)
        if not m_pv or not (10 <= int(m_pv.group(1)) <= 20):
            tambah("lain", "client hints platformVersion tidak valid")
        elif android_pin > 10 and int(m_pv.group(1)) != android_pin:
            tambah("lain", "client hints platformVersion beda Android pin")
        elif pin is not None and pv != pin["platform_version"]:
            tambah("platform_version_pin", "client hints platformVersion beda fingerprint "
                          "pin account/profile/UA")
        full = str(hi.get("uaFullVersion") or "")
        if not re.fullmatch(r"\d+\.\d+\.\d+\.\d+", full) or \
                full.split(".")[0] != major:
            tambah("lain", "client hints uaFullVersion tidak cocok pin")
        fvl = hi.get("fullVersionList")
        if not isinstance(fvl, list) or not fvl:
            tambah("lain", "client hints fullVersionList hilang")
        else:
            per_full = {str(b.get("brand") or ""):
                        str(b.get("version") or "")
                        for b in fvl if isinstance(b, dict)}
            for nama_brand in ("Chromium", "Google Chrome"):
                v = per_full.get(nama_brand, "")
                if v != full or not re.fullmatch(r"\d+\.\d+\.\d+\.\d+", v):
                    tambah("lain", 
                        f"client hints fullVersionList {nama_brand} "
                        "hilang/beda uaFullVersion")
    navp = str(d.get("nav_platform") or "")
    if not (navp.startswith("Linux") and
            any(x in navp.lower()
                for x in ("armv8", "arm64", "aarch64"))):
        tambah("lain", "navigator.platform bukan Linux arm64")
    if d.get("vendor") != "Google Inc.":
        tambah("lain", "navigator.vendor bukan Google Inc.")
    try:
        w, h = int(d.get("w") or 0), int(d.get("h") or 0)
        sw, sh = int(d.get("screen_w") or 0), int(d.get("screen_h") or 0)
        aw = int(d.get("avail_w") or 0)
        ah = int(d.get("avail_h") or 0)
        touch = int(d.get("touch") or 0)
        dpr = float(d.get("dpr") or 0)
    except (TypeError, ValueError):
        w = h = sw = sh = aw = ah = touch = 0
        dpr = 0.0
    mau_device = device or (pin["device"] if pin else None) or \
        _device_pin(account, settings) or _DEVICES[0]
    if pin is not None and (int(mau_device["width"]),
                            int(mau_device["height"])) != \
            (pin["width"], pin["height"]):
        tambah("device_pin", "device emulasi beda fingerprint pin")
    if (w, h) != (mau_device["width"], mau_device["height"]):
        tambah("device_pin", f"viewport {w}x{h} bukan pin device akun "
                      f"{mau_device['width']}x{mau_device['height']}")
    # Screen wajib sama viewport yang diemulasi (bukan screen
    # desktop yang viewport-nya saja dikecilkan), portrait, dan
    # avail konsisten dengan screen.
    if not (abs(sw - w) <= 2 and abs(sh - h) <= 2 and sh > sw):
        tambah("device_pin", f"screen {sw}x{sh} tidak sama viewport portrait")
    if not (abs(aw - sw) <= 2 and 0 < ah <= sh + 2 and ah >= sh - 160):
        tambah("lain", f"screen avail {aw}x{ah} tidak konsisten")
    if not str(d.get("orientation") or "").startswith("portrait"):
        tambah("lain", "screen orientation bukan portrait")
    if touch <= 0:
        tambah("lain", "maxTouchPoints 0")
    if d.get("coarse") is not True:
        tambah("lain", "pointer bukan coarse")
    if d.get("hover_none") is not True:
        tambah("lain", "hover bukan none (bukan sentuh mobile)")
    # DPR wajib sama pin device akun (bukan sekadar rentang):
    # DPR 1 = desktop/emulator polos untuk viewport ini.
    if abs(dpr - float(mau_device["dpr"])) > 0.01:
        tambah("device_pin", f"devicePixelRatio {dpr} bukan pin device "
                      f"{mau_device['dpr']}")
    # Fingerprint efektif dicatat lengkap apa adanya buat usage/
    # CAS pin berikutnya (model/platformVersion dari client-hints
    # Steel, bukan yang kita karang), berdampingan pin yang
    # diharapkan supaya mismatch bisa diaudit tanpa menebak.
    hi = d.get("hi") if isinstance(d.get("hi"), dict) else {}
    d["device_pin"] = {k: mau_device[k] for k in ("width", "height", "dpr")}
    d["fingerprint_pin"] = pin
    d["fingerprint"] = {
        "model": str(hi.get("model") or "")[:60],
        "platform_version": str(hi.get("platformVersion") or "")[:20],
        "platform": str(hi.get("platform") or d.get("platform") or "")[:20],
        "mobile": hi.get("mobile") if "mobile" in hi else d.get("mobile"),
        "architecture": _arch_canonical(hi.get("architecture")),
        "bitness": str(hi.get("bitness") or "")[:8],
        "ua_full_version": str(hi.get("uaFullVersion") or "")[:32],
        "full_version_list": hi.get("fullVersionList") or [],
        "brands": d.get("brands") or [],
        "ua_pin": mau, "ua_effective": str(d.get("ua") or "")[:512],
        "nav_platform": navp[:60], "vendor": str(d.get("vendor") or "")[:40],
        "viewport": f"{w}x{h}", "screen": f"{sw}x{sh}",
        "avail": f"{aw}x{ah}",
        "orientation": str(d.get("orientation") or "")[:32],
        "dpr": dpr, "touch": touch,
        "coarse": d.get("coarse") is True,
        "hover_none": d.get("hover_none") is True,
        "device_pin": dict(d["device_pin"]),
        "pin": ({k: pin[k] for k in ("model", "platform_version",
                                     "platform", "mobile",
                                     "architecture", "bitness",
                                     "width", "height", "dpr", "sumber")}
                if pin else None),
    }
    # Kandidat enrollment HANYA bila seluruh mismatch adalah
    # model/platformVersion/device terhadap pin katalog/UA
    # (bukan pin tersimpan), model+platformVersion/device yang
    # diusulkan koheren dengan satu entri katalog, dan SEMUA
    # verifikasi lain lolos (UA/platform/mobile/brands/arch/
    # bitness/fullVersion/nav/vendor/avail/orientation/touch/
    # pointer/hover). Kandidat audit saja: ua_match tetap False,
    # tidak auto-trust, engine wajib enrollment terkontrol+CAS.
    kandidat = None
    kode_set = set(kode_alasan)
    if alasan and pin is not None and pin.get("sumber") != "pin" and \
            kode_set <= {"model_pin", "platform_version_pin",
                         "device_pin"}:
        model_rb = str(hi.get("model") or "").strip()
        pv_rb = str(hi.get("platformVersion") or "").strip()
        norm = lambda s: re.sub(r"[^a-z0-9]", "", s.lower())
        entri_model = next(
            (e for e in _FINGERPRINT_CATALOG
             if norm(e["model"]) == norm(model_rb) and
             e["platform_version"] == pv_rb), None)
        device_rb = {"width": w, "height": h, "dpr": dpr}
        entri_device = next(
            (e for e in _FINGERPRINT_CATALOG
             if e["width"] == w and e["height"] == h and
             abs(e["dpr"] - dpr) <= 0.01 and
             abs(sw - w) <= 2 and abs(sh - h) <= 2), None)
        device_pin_rb = (
            (w, h) == (pin["width"], pin["height"]) and
            abs(dpr - float(pin["dpr"])) <= 0.01 and
            abs(sw - w) <= 2 and abs(sh - h) <= 2)
        device_usulan = None
        if kode_set & {"model_pin", "platform_version_pin"}:
            # Viewport saat ini diemulasi ke pin lama, jadi device
            # usulan adalah device katalog model/pv readback;
            # readback device wajib pin lama (emulasi) atau
            # device katalog itu sendiri, bukan device ketiga.
            if entri_model is not None and (
                    device_pin_rb or
                    (entri_device is not None and
                     entri_device["model"] == entri_model["model"])):
                device_usulan = {k: entri_model[k] for k in
                                 ("width", "height", "dpr")}
        elif kode_set == {"device_pin"} and entri_device is not None \
                and norm(model_rb) == norm(pin["model"]) and \
                pv_rb == pin["platform_version"]:
            device_usulan = {k: entri_device[k] for k in
                             ("width", "height", "dpr")}
        if device_usulan is not None:
            kandidat = {
                "model": model_rb,
                "platform_version": pv_rb,
                "platform": "Android", "mobile": True,
                "architecture": pin["architecture"],
                "bitness": pin["bitness"],
                "device": device_usulan,
                "width": device_usulan["width"],
                "height": device_usulan["height"],
                "dpr": device_usulan["dpr"],
                "diff": sorted(kode_set),
                "pin_sumber": pin.get("sumber") or "",
                # Audit-only dan terikat konteks pin parent:
                # kandidat tidak pernah jadi pin/profile bind
                # dari jalur ini; engine hanya boleh memakainya
                # lewat enrollment terkontrol + CAS dengan
                # profile/key/UA/seed yang sama persis.
                "audit_only": True,
                "auto_trust": False,
                "requires_engine_cas": True,
                "profile_id": pin.get("profile_id") or "",
                "steel_key_id": pin.get("steel_key_id") or "",
                "pin_key": pin.get("pin_key") or "",
                "ua_sha256": pin.get("ua_sha256") or "",
                "seed_sha256": pin.get("seed_sha256") or "",
            }
    d["fingerprint_enrollment_candidate"] = kandidat
    d["fingerprint"]["enrollment_candidate"] = kandidat
    d["ua_match"] = not alasan
    d["ua_mismatch"] = list(dict.fromkeys(alasan))
    return d


def _viewport_bukti_independen(page, cdp, device, deadline=None):
    """Bukti viewport di luar JS halaman (innerWidth yang baru
    saja kita set lewat emulasi = tautologis kalau sendirian):
    CDP Page.getLayoutMetrics (layout viewport renderer) +
    ukuran PNG screenshot about:blank (hasil render nyata,
    viewport x DPR). Keduanya wajib cocok pin device.
    Deadline dicek sebelum CDP send + screenshot; screenshot
    timeout eksplisit sisa deadline. Return (ok, info)."""
    if not _deadline_ok(deadline, 500):
        return False, "deadline total sebelum bukti viewport independen"
    try:
        metrik = cdp.send("Page.getLayoutMetrics") or {}
    except Exception:
        return False, "CDP getLayoutMetrics gagal"
    css = metrik.get("cssLayoutViewport") or metrik.get("layoutViewport") \
        or {}
    visual = metrik.get("cssVisualViewport") or metrik.get("visualViewport") \
        or {}
    try:
        lw = float(css.get("clientWidth") or 0)
        lh = float(css.get("clientHeight") or 0)
        vw = float(visual.get("clientWidth") or 0)
        vh = float(visual.get("clientHeight") or 0)
    except (TypeError, ValueError):
        return False, "CDP layout metrics tidak terbaca"
    if abs(lw - device["width"]) > 1 or abs(lh - device["height"]) > 1:
        return False, f"CDP layout viewport {lw}x{lh} bukan pin device"
    if vw and (abs(vw - device["width"]) > 1 or
               abs(vh - device["height"]) > 1):
        return False, f"CDP visual viewport {vw}x{vh} bukan pin device"
    if not _deadline_ok(deadline, 500):
        return False, "deadline total sebelum screenshot bukti viewport"
    try:
        png = page.screenshot(type="png",
                              timeout=max(1, _sisa_ms(deadline, 10000)))
    except Exception:
        return False, "screenshot bukti viewport gagal"
    # IHDR PNG: width/height big-endian di byte 16..24.
    if not isinstance(png, (bytes, bytearray)) or len(png) < 24 or \
            png[:8] != b"\x89PNG\r\n\x1a\n":
        return False, "screenshot bukti viewport bukan PNG"
    sw = int.from_bytes(png[16:20], "big")
    sh = int.from_bytes(png[20:24], "big")
    mau_w = round(device["width"] * device["dpr"])
    mau_h = round(device["height"] * device["dpr"])
    if abs(sw - mau_w) > 2 or abs(sh - mau_h) > 2:
        return False, (f"screenshot render {sw}x{sh} bukan viewport x DPR "
                       f"pin ({mau_w}x{mau_h})")
    return True, f"CDP layout + screenshot {sw}x{sh} cocok pin device"


def _loc_seen(loc, full=True, scroll=False, deadline=None):
    """Satu locator benar-benar terlihat: Playwright visible +
    rect (penuh untuk kontrol kecil) di viewport + elementFromPoint
    tidak ter-occlusion overlay lain. scroll=True hanya untuk
    kandidat yang akan diklik (scroll dulu, baru nilai occlusion
    di posisi klik); cek state tidak menggeser halaman.
    Deadline dicek sebelum tiap operasi locator; timeout
    is_visible/scroll/bounding_box eksplisit sisa deadline."""
    if not _deadline_ok(deadline):
        return False
    try:
        try:
            terlihat = loc.is_visible(
                timeout=max(1, _sisa_ms(deadline, 2000)))
        except TypeError:
            if not _deadline_ok(deadline):
                return False
            terlihat = loc.is_visible()
        if not terlihat:
            return False
        if scroll:
            if not _deadline_ok(deadline):
                return False
            try:
                loc.scroll_into_view_if_needed(
                    timeout=max(1, _sisa_ms(deadline, 1500)))
            except Exception:
                return False
        if not _deadline_ok(deadline):
            return False
        try:
            box = loc.bounding_box(
                timeout=max(1, _sisa_ms(deadline, 2000)))
        except TypeError:
            if not _deadline_ok(deadline):
                return False
            box = loc.bounding_box()
        if not box or box.get("width", 0) <= 0 or box.get("height", 0) <= 0:
            return False
        if not _deadline_ok(deadline):
            return False
        page = getattr(loc, "page", None)
        if page is not None:
            _set_page_timeout(page, deadline, 5000)
        fn = "seenFull" if full else "seen"
        return bool(loc.evaluate(
            "e => { %s return %s(e); }" % (_JS_VIS, fn)))
    except Exception:
        return False


def _visible_candidates(loc, cap=20, scroll=False, deadline=None,
                        stop_check=None):
    """SEMUA kandidat seenFull, atau None bila hitungan tidak
    lengkap/ambigu: count > cap (tidak pernah dipotong diam-diam
    lalu kandidat ke-cap+1 yang ambigu terlewat), count gagal,
    atau stop/deadline di tengah scan. [] hanya berarti benar-
    benar 0 kandidat seenFull dari scan lengkap."""
    if not _stop_ok(stop_check) or not _deadline_ok(deadline):
        return None
    try:
        n = int(loc.count())
    except Exception:
        return None
    if n < 0 or n > int(cap):
        return None
    out = []
    for i in range(n):
        if not _stop_ok(stop_check) or not _deadline_ok(deadline):
            return None
        cand = loc.nth(i)
        if _loc_seen(cand, full=True, scroll=scroll, deadline=deadline):
            out.append(cand)
    if not _stop_ok(stop_check) or not _deadline_ok(deadline):
        return None
    return out


def _first_visible(loc, cap=20, scroll=False, deadline=None):
    """Kandidat pertama yang seenFull — bukan .first buta.
    Scan tidak lengkap/>cap = None. Bukan untuk state/klik:
    keduanya wajib unik (_unique_visible/_state_count)."""
    kandidat = _visible_candidates(loc, cap=cap, scroll=scroll,
                                   deadline=deadline)
    return kandidat[0] if kandidat else None


def _unique_visible(loc, cap=20, scroll=False, deadline=None,
                    stop_check=None):
    """Kandidat klik wajib tepat satu yang seenFull dari scan
    lengkap semua kandidat; 0, >1, atau >cap = None."""
    kandidat = _visible_candidates(loc, cap=cap, scroll=scroll,
                                   deadline=deadline,
                                   stop_check=stop_check)
    return kandidat[0] if kandidat is not None and \
        len(kandidat) == 1 else None


def _state_count(loc, cap=20, scroll=False, deadline=None,
                 stop_check=None):
    """Jumlah kandidat state seenFull: int, atau None bila scan
    tidak lengkap/>cap. State hanya terbukti bila tepat 1."""
    kandidat = _visible_candidates(loc, cap=cap, scroll=scroll,
                                   deadline=deadline,
                                   stop_check=stop_check)
    return None if kandidat is None else len(kandidat)


def _visible(loc, deadline=None):
    return _first_visible(loc, deadline=deadline) is not None


def _like_action_bar(scope, deadline=None, target=""):
    """Tag Like/Unlike HANYA di action-bar host post di dalam
    article scope unik. Return (like_loc, unlike_loc, counts)
    atau None.

    Ikon wajib: closest article == scope (bukan nested article),
    di luar header/ul/li (komentar)/footer/nav/aside/dialog/
    overlay dan wadah suggested/recommended, dan action-bar
    ancestor terkecilnya memuat Comment/Share tanpa memuat
    nested article/ul/li/header/aside/suggested atau permalink
    post lain (host link target saja yang boleh). Like komentar,
    caption, saran, post bersarang, atau ikon lepas tidak ditag.
    Tiap ikon tertag membawa token unik sekali-pakai untuk
    recheck identitas anti-TOCTOU sebelum klik/state."""
    if scope is None or not _deadline_ok(deadline):
        return None
    page = getattr(scope, "page", None)
    if page is not None and not _set_page_timeout(page, deadline, 5000):
        return None
    token_prefix = f"{random.getrandbits(64):016x}"
    try:
        counts = scope.evaluate("""(e, arg) => {
          const target = arg[0], tokenPrefix = arg[1];
          %s
          const scopes = document.querySelectorAll(
            'article[data-panel-scope="1"]');
          if (!igHost(location.hostname) ||
              location.protocol !== 'https:' || !target ||
              scopes.length !== 1 || scopes[0] !== e ||
              e.closest('header,aside,nav,footer') ||
              inNestedArticle(e, null) || inSuggested(e, null) ||
              inOverlay(e) ||
              ![...e.querySelectorAll('a[href]')]
                .some(a => hostPostLink(a, e, target))) return null;
          e.querySelectorAll('[data-panel-like],[data-panel-like-token]')
            .forEach(x => {
              x.removeAttribute('data-panel-like');
              x.removeAttribute('data-panel-like-token');
            });
          const label = x =>
            (x.getAttribute('aria-label') || '').trim();
          const likeLabels = ['Like', 'Suka'];
          const unlikeLabels = ['Unlike', 'Batal Suka'];
          const barLabels = ['Comment', 'Komentar', 'Share',
                             'Bagikan'];
          const icons = [...e.querySelectorAll('svg[aria-label]')];
          const inBar = icon => {
            if (icon.closest('article') !== e ||
                icon.closest('header,ul,li,footer,nav,aside') ||
                inNestedArticle(icon, e) ||
                inSuggested(icon, e) || inOverlay(icon)) return false;
            let n = icon.parentElement;
            while (n && n !== e) {
              if (n.querySelector(
                    'article,ul,li,header,footer,nav,aside')) {
                return false;
              }
              if (inSuggested(n, e) || inOverlay(n)) return false;
              const kodeLain = [...n.querySelectorAll('a[href]')]
                .map(a => postCode(a.getAttribute('href')))
                .filter(kode => kode && kode !== target);
              if (kodeLain.length) return false;
              const labels = [...n.querySelectorAll(
                'svg[aria-label]')].map(label);
              if (labels.some(x => barLabels.includes(x)) &&
                  labels.some(x => likeLabels.includes(x) ||
                                   unlikeLabels.includes(x))) {
                return seen(n);
              }
              n = n.parentElement;
            }
            return false;
          };
          let like = 0, unlike = 0;
          for (const icon of icons) {
            const l = label(icon);
            if (!likeLabels.includes(l) &&
                !unlikeLabels.includes(l)) continue;
            if (!inBar(icon)) continue;
            if (likeLabels.includes(l)) {
              icon.setAttribute('data-panel-like', 'like');
              icon.setAttribute('data-panel-like-token',
                                tokenPrefix + '-like-' + like);
              like++;
            } else {
              icon.setAttribute('data-panel-like', 'unlike');
              icon.setAttribute('data-panel-like-token',
                                tokenPrefix + '-unlike-' + unlike);
              unlike++;
            }
          }
          return {like: like, unlike: unlike};
        }""" % _JS_VIS, [str(target or ""), token_prefix])
    except Exception:
        return None
    if not isinstance(counts, dict) or \
            any(isinstance(counts.get(k), bool) or
                not isinstance(counts.get(k), int)
                for k in ("like", "unlike")):
        return None
    counts = {"like": counts["like"], "unlike": counts["unlike"]}
    if counts["like"] < 0 or counts["unlike"] < 0:
        return None
    return (scope.locator('svg[data-panel-like="like"]'),
            scope.locator('svg[data-panel-like="unlike"]'), counts)


def _recheck_like_icon(ikon, target, kind, deadline=None):
    """Recheck identitas ikon untuk state (anti-TOCTOU antara
    scan kandidat dan state dipakai): likeIconOk JS bersama
    membuktikan hostname IG persis, token unik node ini, scope
    article unik persis satu, label/seenFull, host link target,
    bukan header/overlay/nested/suggested/komentar, action-bar
    koheren. Return token, atau ""."""
    if ikon is None or not target or kind not in ("like", "unlike") or \
            not _deadline_ok(deadline):
        return ""
    page = getattr(ikon, "page", None)
    if page is not None and not _set_page_timeout(page, deadline, 5000):
        return ""
    try:
        hasil = ikon.evaluate("""(e, arg) => {
          %s
          const token = likeIconOk(e, arg[0], arg[1]);
          return {ok: !!token, token: token};
        }""" % _JS_VIS, [str(target), kind])
    except Exception:
        return ""
    if not isinstance(hasil, dict) or hasil.get("ok") is not True:
        return ""
    token = str(hasil.get("token") or "")
    return token if re.fullmatch(
        r"[0-9a-f]{16}-" + kind + r"-\d+", token) else ""


def _klik_like_atomik(ikon, target, deadline=None, timeout_ms=5000):
    """Recheck + klik Like dalam SATU evaluate sinkron: tidak ada
    celah TOCTOU antara validasi terakhir dan klik (DOM/token/
    scope tidak bisa bergeser ke ikon lain di antaranya).
    likeIconOk membuktikan hostname IG, token+scope unik, host
    link, bukan header/overlay/nested/suggested/komentar, dan
    action-bar; klik hanya tombol kecil pembungkus ikon itu
    (seenFull, article sama) atau ikonnya sendiri.
    Return True hanya bila JS melaporkan klik sesudah validasi;
    False bila validasi gagal (belum klik). Exception evaluate
    diteruskan: klik bisa sudah terjadi, pemanggil uncertain."""
    if ikon is None or not target or not _deadline_ok(deadline):
        return False
    page = getattr(ikon, "page", None)
    if page is not None and not _set_page_timeout(
            page, deadline, max(1, min(int(timeout_ms), 5000))):
        return False
    hasil = ikon.evaluate("""(e, arg) => {
      %s
      const token = likeIconOk(e, arg[0], 'like');
      if (!token) return {ok: false, token: '', clicked: false};
      const article = e.closest('article');
      let klik = e.closest('button,[role="button"],a');
      if (klik && klik !== e) {
        const r = klik.getBoundingClientRect();
        if (!klik.contains(e) || klik.closest('article') !== article ||
            klik.closest('header,ul,li,footer,nav,aside') ||
            inOverlay(klik) || !seenFull(klik) ||
            r.width > 96 || r.height > 96) klik = e;
      } else {
        klik = e;
      }
      klik.click();
      return {ok: true, token: token, clicked: true};
    }""" % _JS_VIS, [str(target)])
    if not isinstance(hasil, dict) or hasil.get("ok") is not True or \
            hasil.get("clicked") is not True:
        return False
    token = str(hasil.get("token") or "")
    return bool(re.fullmatch(r"[0-9a-f]{16}-like-\d+", token))

def _dismiss_dialogs(page, account=None, deadline=None):
    """Tutup dialog jinak saja (Not Now / cookie). Yang diklik
    wajib elemen BUTTON eksplisit berlabel persis, seenFull, di
    dalam dialog/banner/overlay fixed — bukan container/div
    role=button, bukan tombol sejenis di konten utama.
    Stop+deadline dicek tiap dialog/tombol dan tepat sebelum
    klik; sinyal global dicek sebelum dismiss (dialog
    feedback/suspend/429/login tidak pernah disembunyikan) dan
    di-recheck sesudah tiap dismiss."""
    ada = False
    for teks in ("Not Now", "Nanti Saja", "Allow all cookies",
                 "Allow essential and optional cookies",
                 "Decline optional cookies"):
        if not _stop_ok(account) or not _deadline_ok(deadline):
            return ada
        try:
            btns = page.get_by_role("button", name=teks, exact=True)
            if not _deadline_ok(deadline):
                return ada
            n = int(btns.count())
            if n > 10:
                continue
        except Exception:
            continue
        for i in range(n):
            if not _stop_ok(account) or not _deadline_ok(deadline):
                return ada
            try:
                btn = btns.nth(i)
                if not _loc_seen(btn, full=True, deadline=deadline):
                    continue
                if not _set_page_timeout(page, deadline, 5000):
                    return ada
                info = btn.evaluate("""e => {
                  %s
                  let n = e;
                  while (n && n.nodeType === 1) {
                    const role = (n.getAttribute('role') || '').toLowerCase();
                    if (role === 'dialog' || role === 'alertdialog' ||
                        role === 'banner' ||
                        n.getAttribute('aria-modal') === 'true' ||
                        isOverlay(n) ||
                        (getComputedStyle(n).position === 'fixed' &&
                         !['NAV', 'HEADER', 'FOOTER'].includes(n.tagName) &&
                         !n.querySelector('main,article,nav'))) {
                      return {tag: e.tagName,
                              label: ((e.innerText || e.getAttribute('aria-label') || '')
                                      .replace(/\\s+/g, ' ').trim()),
                              wadah: txt(n).slice(0, 2000)};
                    }
                    n = n.parentElement;
                  }
                  return null;
                }""" % _JS_VIS)
                if not isinstance(info, dict):
                    continue
                # Tombol eksplisit saja: BUTTON berlabel persis,
                # bukan container yang memuat teks itu.
                if info.get("tag") != "BUTTON" or \
                        str(info.get("label") or "") != teks:
                    continue
                if _classify(info.get("wadah") or "", "") != "ok":
                    continue
                if _classify_scoped(page, deadline=deadline) != "ok":
                    return ada
                if not _stop_ok(account) or not _deadline_ok(deadline):
                    return ada
                if not _loc_seen(btn, full=True, deadline=deadline):
                    continue
                btn.click(timeout=max(1, _sisa_ms(deadline, 2000)))
                ada = True
                tunggu = max(0, min(800, _sisa_ms(deadline) - 500))
                if tunggu > 0:
                    if not _stop_ok(account):
                        return ada
                    page.wait_for_timeout(tunggu)
                # Recheck sinyal sesudah dismiss: dialog yang baru
                # muncul/terungkap tidak boleh ikut ditutup.
                if _classify_scoped(page, deadline=deadline) != "ok":
                    return ada
                break
            except Exception:
                continue
    return ada


def _scope(page, kind, target, deadline=None):
    """Header/article yang TERIKAT target secara unik.
    header: link /<username>/ seenFull atau heading persis
    username seenFull di dalam header itu (leaf span/div lemah
    tidak cukup). article: host link /p|reel|tv/<code>/ seen
    (shortcode case-sensitive) milik article host itu sendiri,
    bukan link nested article/suggested/komentar/header/footer,
    dan article-nya sendiri bukan nested/suggested.
    matched != 1 (tidak ketemu ATAU ambigu, termasuk dialog +
    main sama-sama cocok) = None fail-closed, tidak ada ranking
    pemenang."""
    target = str(target or "").strip()
    if kind not in ("header", "article") or not target:
        return None
    if not _set_page_timeout(page, deadline):
        return None
    try:
        n = page.evaluate("""([kind, target]) => {
          %s
          document.querySelectorAll('[data-panel-scope]')
            .forEach(e => e.removeAttribute('data-panel-scope'));
          const t = target.toLowerCase();
          // Scope wajib seen (di viewport + tidak ter-occlusion
          // overlay/dialog lain); ikatan header wajib seenFull,
          // ikatan article wajib media/link seen (link timestamp
          // di bawah fold tidak membuktikan article ini tampil).
          if (!igHost(location.hostname) ||
              location.protocol !== 'https:') return 0;
          const matched = [...document.querySelectorAll(kind)]
            .filter(seen).filter(el => {
              if (inOverlay(el) ||
                  el.closest('[role="dialog"],[role="alertdialog"]')) {
                return false;
              }
              if (kind === 'header') {
                if (el.closest('article,aside,nav,footer') ||
                    inSuggested(el, null)) return false;
                const link = [...el.querySelectorAll('a[href]')].some(a => {
                  const s = seg(a.getAttribute('href'));
                  return s.length === 1 && s[0].toLowerCase() === t &&
                         seenFull(a);
                });
                const heading = [...el.querySelectorAll('h1,h2')].some(e =>
                  seenFull(e) &&
                  (e.textContent || '').trim().toLowerCase() === t);
                return link || heading;
              }
              if (el.closest('header,aside,nav,footer') ||
                  inNestedArticle(el, null) ||
                  inSuggested(el, null) || inOverlay(el)) {
                return false;
              }
              return [...el.querySelectorAll('a[href]')]
                .some(a => hostPostLink(a, el, target));
            });
          if (matched.length !== 1) return matched.length;
          matched[0].setAttribute('data-panel-scope', '1');
          return 1;
        }""" % _JS_VIS, [kind, target])
    except Exception:
        return None
    if n != 1:
        return None
    if not _deadline_ok(deadline):
        return None
    loc = page.locator(f'{kind}[data-panel-scope="1"]')
    try:
        if int(loc.count()) != 1:
            return None
    except Exception:
        return None
    # Scope besar tidak wajib penuh di viewport, tapi wajib seen.
    return loc if _loc_seen(loc, full=False, deadline=deadline) else None


def _candidates_across(locators, scroll=False, deadline=None,
                       stop_check=None):
    """Kandidat seenFull dari SEMUA label/varian digabung, atau
    None bila satu label saja scan-nya tidak lengkap/>cap.
    State/klik hanya sah bila total gabungan tepat satu:
    Following+Requested, Like+Suka, dsb tidak boleh menang
    duluan hanya karena labelnya dicek lebih awal."""
    out = []
    for loc in locators:
        kandidat = _visible_candidates(
            loc, scroll=scroll, deadline=deadline,
            stop_check=stop_check)
        if kandidat is None:
            return None
        out.extend(kandidat)
    return out


def _klik_follow(page, account=None, target="", timeout_ms=5000,
                 deadline=None):
    if not _stop_ok(account) or not _deadline_ok(deadline):
        return None
    scope = _scope(page, "header", target, deadline=deadline)
    if scope is None:
        return None
    state = _candidates_across(
        [scope.get_by_role("button", name=teks, exact=True)
         for teks in ("Following", "Requested", "Mengikuti",
                      "Diminta", f"Following {target}",
                      f"Requested {target}")],
        deadline=deadline, stop_check=account)
    if state is None or len(state) > 1:
        return None
    if len(state) == 1:
        return "sudah follow"
    kandidat = _candidates_across(
        [scope.get_by_role("button", name=teks, exact=True)
         for teks in ("Follow", "Follow Back", "Ikuti",
                      "Ikuti Balik", f"Follow {target}",
                      f"Follow Back {target}")],
        scroll=True, deadline=deadline, stop_check=account)
    if kandidat is not None and len(kandidat) == 1:
        btn = kandidat[0]
        # Scroll bisa memicu dialog feedback: klasifikasi ulang
        # + stop/deadline/occlusion ulang tepat sebelum klik.
        if _classify_scoped(page, deadline=deadline) != "ok":
            return None
        if not _stop_ok(account) or not _deadline_ok(deadline):
            return None
        if not _loc_seen(btn, full=True, scroll=True,
                         deadline=deadline):
            return None
        if not _stop_ok(account) or not _deadline_ok(deadline):
            return None
        if account is not None:
            account["_click_attempted"] = True
        btn.click(timeout=max(1, min(int(timeout_ms),
                                     _sisa_ms(deadline))))
        return "klik follow"
    return None


def _klik_like(page, account=None, target="", timeout_ms=5000,
               deadline=None):
    if not _stop_ok(account) or not _deadline_ok(deadline):
        return None
    scope = _scope(page, "article", target, deadline=deadline)
    if scope is None:
        return None
    # Hanya action-bar post: Unlike/Like komentar di article yang
    # sama tidak pernah jadi state/klik post ini.
    bar = _like_action_bar(scope, deadline=deadline, target=target)
    if bar is None:
        return None
    like_loc, unlike_loc, counts = bar
    if counts["like"] > 20 or counts["unlike"] > 20:
        return None
    unlike = _visible_candidates(unlike_loc, scroll=True,
                                  deadline=deadline,
                                  stop_check=account)
    if unlike is None or len(unlike) > 1:
        return None
    if len(unlike) == 1:
        # Unlike action-bar unik; Like action-bar yang juga tampil
        # adalah state ambigu, bukan "sudah like".
        like_state = _state_count(like_loc, deadline=deadline,
                                  stop_check=account)
        if like_state is None or like_state > 0:
            return None
        if not _recheck_like_icon(unlike[0], target, "unlike",
                                  deadline=deadline):
            return None
        return "sudah like"
    kandidat = _visible_candidates(like_loc, scroll=True,
                                   deadline=deadline,
                                   stop_check=account)
    if kandidat is None or len(kandidat) != 1:
        return None
    ikon = kandidat[0]
    if _classify_scoped(page, deadline=deadline) != "ok":
        return None
    if not _stop_ok(account) or not _deadline_ok(deadline):
        return None
    if not _loc_seen(ikon, full=True, scroll=True,
                     deadline=deadline):
        return None
    if not _stop_ok(account) or not _deadline_ok(deadline):
        return None
    # Anti-TOCTOU atomik: recheck identitas node/scope unik/
    # host-link/action-bar dan klik terjadi dalam satu evaluate
    # sinkron yang sama, bukan recheck lalu locator klik terpisah
    # yang bisa bergeser ke ikon lain bila DOM berubah.
    if account is not None:
        account["_click_attempted"] = True
    if not _klik_like_atomik(ikon, target, deadline=deadline,
                             timeout_ms=timeout_ms):
        if account is not None:
            account["_click_attempted"] = False
        return None
    return "klik like"

def _login_indicators(page, nama, deadline=None):
    """Indikator login kuat dari chrome aplikasi, bukan konten
    halaman target: link profil sendiri di nav (di luar
    main/article — link di header profil target/komentar tidak
    dihitung), ikon nav terautentikasi, CTA Log in/Sign up,
    tombol Edit profile (bukti kepemilikan halaman sendiri)."""
    if not _set_page_timeout(page, deadline):
        return None
    try:
        d = page.evaluate("""(nama) => {
          %s
          const t = String(nama || '').toLowerCase();
          const own = a => {
            const s = seg(a.getAttribute('href'));
            return s.length === 1 && s[0].toLowerCase() === t;
          };
          // Chrome aplikasi = <nav> atau bar fixed atas/bawah yang
          // tipis, bukan main/article/dialog/overlay/saran. Link
          // profil sendiri di komentar/saran/footer tidak dihitung.
          const inChrome = e => {
            if (e.closest('main,article,aside,footer') || inOverlay(e)) {
              return false;
            }
            if (e.closest('nav,[role=navigation]')) return true;
            const er = e.getBoundingClientRect();
            if (er.top <= 100 || er.bottom >= innerHeight - 100) {
              return true;
            }
            let n = e.parentElement;
            while (n && n.nodeType === 1) {
              if (getComputedStyle(n).position === 'fixed') {
                const r = n.getBoundingClientRect();
                if (r.height > 0 && r.height <= 160 &&
                    (r.top <= 2 || r.bottom >= innerHeight - 2)) {
                  return true;
                }
              }
              n = n.parentElement;
            }
            return false;
          };
          const navProfile = [...document.querySelectorAll('a[href]')]
            .some(a => seenFull(a) && own(a) && inChrome(a));
          const labelMap = {
            'home': 'home', 'beranda': 'home',
            'search': 'search', 'cari': 'search',
            'explore': 'explore', 'jelajahi': 'explore',
            'reels': 'reels',
            'messages': 'messages', 'pesan': 'messages',
            'direct': 'messages', 'kirim pesan': 'messages',
            'direct messages': 'messages', 'inbox': 'messages',
            'notifications': 'notifications',
            'notifikasi': 'notifications', 'activity': 'notifications',
            'aktivitas': 'notifications',
            'new post': 'new_post', 'create': 'new_post',
            'create post': 'new_post', 'new reel': 'new_post',
            'buat postingan baru': 'new_post', 'buat': 'new_post',
            'profile': 'profile', 'profil': 'profile',
          };
          const icons = new Set();
          document.querySelectorAll('svg[aria-label]').forEach(s => {
            if (!seenFull(s) || !inChrome(s)) return;
            const k = labelMap[(s.getAttribute('aria-label') || '')
                               .trim().toLowerCase()];
            if (k) icons.add(k);
          });
          const ctaTeks = ['log in', 'login', 'masuk', 'sign up',
                           'daftar', 'create new account',
                           'buat akun baru'];
          const loginCta = [...document.querySelectorAll('a[href],button')]
            .some(e => {
              if (!vis(e) || !inv(e) || e.closest('article')) return false;
              const s = e.tagName === 'A' ? seg(e.getAttribute('href')) : [];
              if (s.length >= 2 && s[0] === 'accounts' &&
                  ['login', 'signup'].includes(s[1].toLowerCase())) {
                return true;
              }
              return ctaTeks.includes(
                (e.innerText || e.textContent || '').trim().toLowerCase());
            });
          const passwordField = [...document.querySelectorAll(
              'input[type=password]')].some(e => vis(e) && inv(e));
          // Edit profile hanya bukti kepemilikan kalau di header
          // yang terikat username sendiri + seenFull, bukan teks
          // sama di dialog/saran/footer.
          const editProfile = [...document.querySelectorAll('a[href],button')]
            .some(e => {
              if (!seenFull(e) || inOverlay(e)) return false;
              if (!['edit profile', 'edit profil'].includes(
                    (e.innerText || e.textContent || '')
                      .trim().toLowerCase())) return false;
              const head = e.closest('header');
              if (!head || !seen(head)) return false;
              return [...head.querySelectorAll('h1,h2,span,div,a')]
                .some(x => seenFull(x) && x.children.length === 0 &&
                      (x.textContent || '').trim().toLowerCase() === t);
            });
          return {nav_profile: navProfile, icons: [...icons],
                  login_cta: loginCta || passwordField,
                  edit_profile: editProfile};
        }""" % _JS_VIS, nama)
    except Exception:
        return None
    return d if isinstance(d, dict) else None


def _target_from_url(url, aksi):
    seg = [x for x in urlparse(str(url or "")).path.split("/") if x]
    if aksi == "like":
        for i, s in enumerate(seg[:-1]):
            if s.lower() in ("p", "reel", "reels", "tv"):
                return seg[i + 1]
        return ""
    return seg[0] if seg else ""


def _verify_login_target(page, account, url, aksi, deadline=None):
    """(ok,info): login wajib indikator kuat (nav profil sendiri +
    ikon Home + ikon nav lain; health: Edit profile + nav),
    target cocok path URL (query diabaikan), dan scope
    header/article terikat target benar-benar ada. Indikator
    tidak terbaca = gagal, bukan lolos."""
    nama = str(account.get("nama") or "").strip()
    if not nama:
        return False, "login IG tidak terverifikasi (nama akun kosong)"
    ind = _login_indicators(page, nama, deadline=deadline)
    if ind is None:
        return False, "login IG tidak terverifikasi (indikator tidak terbaca)"
    if ind.get("login_cta"):
        return False, "login IG tidak terverifikasi (CTA log in/sign up tampil)"
    icons = set(ind.get("icons") or [])
    # Home/Search/Explore/Reels juga ada saat logged-out; wajib
    # ikon khusus terautentikasi (messages/notifications/new
    # post/profile) + link profil sendiri di chrome nav.
    auth_icons = icons & {"messages", "notifications", "new_post",
                          "profile"}
    nav_kuat = "home" in icons and bool(auth_icons) and \
        bool(ind.get("nav_profile"))
    if aksi is None:
        # Health: Edit profile di header terikat nama sendiri +
        # nav terautentikasi penuh. Login hilang (profil publik
        # logged-out, CTA/password, nav tanpa profil sendiri)
        # ditolak, bukan ok dari tautologi URL sendiri.
        if not (ind.get("edit_profile") and nav_kuat):
            return False, ("login IG tidak terverifikasi (indikator "
                           "pemilik profil/nav tidak lengkap)")
    elif not nav_kuat:
        return False, ("login IG tidak terverifikasi (link profil "
                       "sendiri di nav/ikon auth tidak lengkap)")
    p = urlparse(page.url or "")
    if p.scheme != "https" or p.netloc.lower() not in (
            "instagram.com", "www.instagram.com"):
        return False, "login IG tidak terverifikasi (URL bukan instagram.com)"
    seg_raw = [x for x in p.path.split("/") if x]
    seg = [x.lower() for x in seg_raw]
    target = _target_from_url(url, aksi)
    if not target:
        return False, "target tidak terbaca dari URL tugas"
    if aksi == "like":
        cocok = any(seg[i] in ("p", "reel", "reels", "tv") and
                    seg_raw[i + 1] == target
                    for i in range(len(seg_raw) - 1))
        if not cocok:
            return False, "target like tidak cocok URL"
        if _scope(page, "article", target, deadline=deadline) is None:
            return False, "article terikat shortcode target tidak ketemu"
    else:
        # Follow boleh mendarat di tab profil target; health wajib
        # persis profil sendiri. Redirect ke accounts/explore dsb
        # ditolak di sini (seg pertama bukan target).
        tab = {"reels", "tagged", "saved", "channel"}
        if seg[:1] != [target.lower()] or \
                (len(seg) > 1 and (aksi is None or seg[1] not in tab
                                   or len(seg) > 2)):
            return False, "target follow/health tidak cocok URL"
        if _scope(page, "header", target, deadline=deadline) is None:
            return False, "header terikat username target tidak ketemu"
    return True, ""


def _main_state(page, deadline=None):
    """Keadaan konten utama: teks/media/tombol visible di main.
    None = tidak terbaca/bentuk rusak (bukan blank)."""
    if not _set_page_timeout(page, deadline):
        return None
    try:
        d = page.evaluate("""() => {
          %s
          const main = document.querySelector('main,[role=main]');
          const mainVis = !!(main && seen(main));
          if (!mainVis) return {main_vis: false, teks: 0, media: 0,
                                tombol: 0, spinner: false};
          return {
            main_vis: true,
            teks: (main.innerText || '').trim().length,
            media: [...main.querySelectorAll('img,video')]
                     .filter(seen).length,
            tombol: [...main.querySelectorAll('button,a[href]')]
                      .filter(seen).length,
            spinner: [...main.querySelectorAll(
                        '[role=progressbar],[aria-busy="true"]')]
                       .some(seen),
          };
        }""" % _JS_VIS)
    except Exception:
        return None
    if not isinstance(d, dict):
        return None
    # Bentuk hasil evaluate wajib persis: string "false"/angka
    # negatif/float/bool tidak boleh menyamar jadi keadaan main.
    if not isinstance(d.get("main_vis"), bool) or \
            not isinstance(d.get("spinner"), bool):
        return None
    for kunci in ("teks", "media", "tombol"):
        nilai = d.get(kunci)
        if isinstance(nilai, bool) or not isinstance(nilai, int) \
                or nilai < 0:
            return None
    return d


def _is_blank(page, deadline=None):
    """Tri-state: True=blank terbukti (main seen tapi kosong/
    spinner), False=ada konten, None=tidak terbaca. None BUKAN
    blank: pemanggil wajib macet/evaluate_error, bukan
    blank_render (retry+rotasi IP bisa menutupi login wall).
    Main tidak seen juga None, bukan True: login/suspend wall
    tanpa <main> tidak boleh jadi blank; teks error proxy
    eksplisit ditangani pemanggil sebelum gate ini."""
    st = _main_state(page, deadline=deadline)
    if st is None or st["main_vis"] is not True:
        return None
    konten = bool(st["media"] or st["tombol"])
    if st["spinner"] and not konten:
        return True
    return st["teks"] < 20 and not konten


def _state_sesudah(page, aksi, target="", deadline=None):
    # Scope diikat ulang ke target: node bisa diganti IG sesudah
    # klik, dan state di header/article lain tidak membuktikan
    # apa-apa. State wajib UNIK dari scan lengkap semua kandidat
    # (>cap/>1/scan gagal = tidak terbukti), Like hanya Unlike
    # action-bar post (bukan Unlike komentar).
    scope = _scope(page, "header" if aksi == "follow" else "article",
                   target, deadline=deadline)
    if scope is None:
        return False
    if aksi == "follow":
        kandidat = _candidates_across(
            [scope.get_by_role("button", name=teks, exact=True)
             for teks in ("Following", "Requested", "Mengikuti",
                          "Diminta", f"Following {target}",
                          f"Requested {target}")],
            deadline=deadline)
        return kandidat is not None and len(kandidat) == 1
    bar = _like_action_bar(scope, deadline=deadline, target=target)
    if bar is None:
        return False
    like_loc, unlike_loc, counts = bar
    if counts["like"] > 20 or counts["unlike"] > 20:
        return False
    unlike = _visible_candidates(unlike_loc, deadline=deadline)
    like = _state_count(like_loc, deadline=deadline)
    return bool(unlike is not None and len(unlike) == 1 and
                like == 0 and
                _recheck_like_icon(unlike[0], target, "unlike",
                                   deadline=deadline))

def _clean_local(v):
    return re.sub(r"\s+", "", str(v or ""))


def _proxy_host_port_local(settings):
    """Mirror engine._proxy_host_port (kontrak snapshot/proof):
    host boleh URL/host:port, DataImpulse dinormalkan gw:823."""
    s = settings or {}
    host = _clean_local(s.get("proxy_host")).lower()
    host = re.sub(r"^[a-z][a-z0-9+.-]*://", "", host).split("/")[0]
    host = host.rsplit("@", 1)[-1]
    try:
        port = int(s.get("proxy_port") or 0)
    except (TypeError, ValueError):
        port = 0
    m = re.match(r"^(.+):(\d{1,5})$", host)
    if m and not host.startswith("["):
        host = m.group(1)
        if not port:
            port = int(m.group(2))
    if "dataimpulse" in host:
        return "gw.dataimpulse.com", 823
    return host, port


def _proxy_password_sha256(settings):
    """Hash password proxy efektif (strip, seperti proxy_url
    engine). Nilai password sendiri tidak pernah keluar."""
    pw = str((settings or {}).get("proxy_pass") or "").strip()
    return hashlib.sha256(pw.encode()).hexdigest() if pw else ""


def _snapshot_error(account_beku, settings_beku, live_account=None,
                    live_settings=None):
    """Snapshot immutable wajib konsisten + tidak berubah.
    Return "" bila aman, selain itu alasan stop pra-create/pra-IG.
    Snapshot proxy ada = payload/UA/profile dari snapshot beku,
    bukan settings live; settings/akun live yang berubah dari
    beku di tengah tugas = fail-closed (password lama tidak
    dikirim ke tujuan baru, profile/UA tidak berganti diam-diam)."""
    a = account_beku or {}
    s = settings_beku or {}
    snap = a.get("_proxy_snapshot")
    if snap is not None:
        if not isinstance(snap, dict) or not all(
                k in snap for k in ("proxy_on", "proxy_host", "proxy_port",
                                    "proxy_user", "proxy_pass")):
            return "snapshot proxy tidak lengkap, session tidak dibuat"
        if not snap.get("proxy_on") or \
                not _proxy_host_port_local(snap)[0] or \
                not (0 < _proxy_host_port_local(snap)[1] < 65536) or \
                not _clean_local(snap.get("proxy_user")) or \
                not str(snap.get("proxy_pass") or "").strip():
            return "snapshot proxy mati/belum lengkap, session tidak dibuat"
        if "_proxy_salt_snapshot" not in a:
            return "snapshot salt proxy hilang, session tidak dibuat"
        if _salt_int(a.get("_proxy_salt_snapshot")) is None:
            return "snapshot salt proxy bukan int persis, session tidak dibuat"
        # Settings beku yang membawa field proxy wajib sama persis
        # snapshot (host/port ternormalkan, user bersih, password
        # efektif, on/off): beda = snapshot berubah/tidak terikat.
        if any(k in s for k in ("proxy_on", "proxy_host", "proxy_port",
                                "proxy_user", "proxy_pass")):
            if bool(s.get("proxy_on")) != bool(snap.get("proxy_on")) or \
                    _proxy_host_port_local(s) != _proxy_host_port_local(snap) or \
                    _clean_local(s.get("proxy_user")) != \
                    _clean_local(snap.get("proxy_user")) or \
                    str(s.get("proxy_pass") or "").strip() != \
                    str(snap.get("proxy_pass") or "").strip():
                return ("snapshot proxy beda settings tugas (berubah/"
                        "password tidak terikat), session dibatalkan")
    for kunci_salt in ("proxy_salt", "proxy_ip_salt"):
        if kunci_salt in a and _salt_int(a.get(kunci_salt)) is None:
            return (f"snapshot {kunci_salt} bukan int persis, "
                    "session tidak dibuat")
    if a.get("_ua_snapshot"):
        try:
            ua_pin = account_user_agent(a, s)
        except Exception:
            ua_pin = ""
        if ua_pin != a.get("_ua_snapshot"):
            return ("snapshot UA tidak terikat pin akun/profile/key, "
                    "session dibatalkan")
    # Perbandingan live memakai salinan data polos yang sama:
    # lock/Event/callable yang muncul di field terbanding adalah
    # perubahan snapshot (fail-closed), bukan crash deepcopy.
    try:
        if live_account is not None:
            if not isinstance(live_account, dict):
                return "snapshot akun live bukan dict, stop fail-closed"
            for kunci in ("nama", "sessionid",
                          "_proxy_snapshot", "_proxy_salt_snapshot",
                          "proxy_salt", "proxy_ip", "proxy_country",
                          "proxy_ip_salt",
                          "_ua_snapshot", "_egress_proof",
                          "steel_profiles", "steel_profile_id",
                          "steel_profile_key_id", "ua_profiles",
                          "user_agent", "_steel_key_id",
                          "fingerprint_profiles", "fingerprint_pin",
                          "device_pin"):
                if _plain_data_copy(live_account.get(kunci)) != \
                        _plain_data_copy(a.get(kunci)):
                    return (f"snapshot akun berubah di tengah tugas "
                            f"({kunci}), stop fail-closed")
        if live_settings is not None:
            if not isinstance(live_settings, dict):
                return "settings live bukan dict, stop fail-closed"
            for kunci in ("proxy_on", "proxy_host", "proxy_port",
                          "proxy_user", "proxy_pass", "user_agent"):
                if kunci in live_settings or kunci in s:
                    if _plain_data_copy(live_settings.get(kunci)) != \
                            _plain_data_copy(s.get(kunci)):
                        return ("settings live berubah dari snapshot "
                                f"tugas ({kunci}), stop fail-closed")
    except _SnapshotError:
        return ("snapshot live berisi lock/Event/callable/non-data, "
                "stop fail-closed")
    return ""


def _egress_expected(account, settings=None):
    """Expected egress wajib lengkap + terikat snapshot.
    Return (ok, ip, negara, info). Expected kosong, salt beda,
    proof basi, host/port/user beda, atau password tidak terikat
    (proof tanpa password_sha256 yang sama snapshot) = gagal
    SEBELUM endpoint egress dibuka. Engine wajib mengisi
    _egress_proof.password_sha256 = sha256(proxy_pass.strip())
    snapshot yang dites; proof lama tanpa field itu ditolak."""
    a = account or {}
    snap = a.get("_proxy_snapshot")
    if not isinstance(snap, dict):
        return False, "", "", ("egress tidak terikat snapshot proxy, "
                               "stop sebelum IG")
    err = _snapshot_error(a, settings or {})
    if err:
        return False, "", "", err
    proof = a.get("_egress_proof")
    if not isinstance(proof, dict) or not proof:
        return False, "", "", ("bukti egress proxy engine kosong, "
                               "stop sebelum IG")
    try:
        ip = str(ipaddress.ip_address(str(proof.get("ip") or "").strip()))
    except ValueError:
        return False, "", "", ("expected egress IP kosong/tidak valid, "
                               "stop sebelum IG")
    negara = str(proof.get("country") or "").strip().upper()
    if negara and not re.fullmatch(r"[A-Z]{2}", negara):
        return False, "", "", ("expected egress negara tidak "
                               "valid, stop sebelum IG")
    salt_proof = _salt_int(proof.get("salt"))
    salt_snap = _salt_int(a.get("_proxy_salt_snapshot"))
    if salt_proof is None or salt_snap is None:
        return False, "", "", ("salt bukti egress hilang/bukan int "
                               "persis, stop sebelum IG")
    if salt_proof != salt_snap:
        return False, "", "", ("salt bukti egress beda snapshot tugas, "
                               "stop sebelum IG")
    # Catatan proxy_ip akun wajib sama proof + salt sama.
    try:
        ip_akun = str(ipaddress.ip_address(
            str(a.get("proxy_ip") or "").strip()))
    except (TypeError, ValueError):
        return False, "", "", ("expected egress akun kosong/salt hilang, "
                               "stop sebelum IG")
    salt_akun = _salt_int(a.get("proxy_ip_salt"))
    if salt_akun is None:
        return False, "", "", ("expected egress akun salt bukan int "
                               "persis, stop sebelum IG")
    if ip_akun != ip or salt_akun != salt_snap or \
            str(a.get("proxy_country") or "").strip().upper() != negara:
        return False, "", "", ("expected egress akun beda bukti/salt "
                               "snapshot, stop sebelum IG")
    host, port = _proxy_host_port_local(snap)
    port_proof = proof.get("port") if type(proof.get("port")) is int \
        else 0
    if str(proof.get("host") or "") != host or port_proof != port or \
            _clean_local(proof.get("user")) != \
            _clean_local(snap.get("proxy_user")):
        return False, "", "", ("bukti egress host/port/user beda "
                               "snapshot proxy, stop sebelum IG")
    hash_proof = str(proof.get("password_sha256") or
                     proof.get("proxy_pass_sha256") or
                     proof.get("pass_sha256") or "").strip().lower()
    if not hash_proof or hash_proof != _proxy_password_sha256(snap):
        return False, "", "", ("password proxy tidak terikat bukti "
                               "egress snapshot, stop sebelum IG")
    try:
        umur = time.time() - float(proof.get("time"))
    except (TypeError, ValueError):
        return False, "", "", ("waktu bukti egress hilang, stop sebelum IG")
    if not math.isfinite(umur) or umur < -300 or umur > 1080:
        return False, "", "", ("bukti egress basi/dari masa depan, "
                               "stop sebelum IG")
    return True, ip, negara, ""


def _egress_dalam_session(page, account, deadline, settings=None,
                          stop_check=None):
    """Buktikan egress DARI DALAM session Steel sebelum cookie
    di-inject/IG disentuh. Expected wajib dari _egress_expected
    (proof terikat snapshot+salt+password); hasil dalam session
    wajib sama persis IP+negara expected. Stop+deadline dicek
    tepat sebelum tiap goto, timeout goto eksplisit sisa
    deadline. Return (ok, ip, negara, info). Gagal/beda = pra-IG.
    Catatan jujur: kunjungan ini masuk history profile Steel
    (tanpa cookie IG, belum di-inject)."""
    ok_exp, mau_ip, mau_negara, info_exp = _egress_expected(
        account, settings)
    if not ok_exp:
        return False, "", "", info_exp
    ip = negara = ""
    for endpoint in ("https://ipapi.co/json/",):
        if not _stop_ok(stop_check):
            return False, "", "", "dihentikan tepat sebelum goto bukti egress"
        if _sisa_ms(deadline, 20000) < 3000:
            return False, "", "", "deadline sebelum bukti egress Steel"
        try:
            resp = page.goto(endpoint, wait_until="domcontentloaded",
                             timeout=max(1000, _sisa_ms(deadline, 20000) - 2000))
            if resp is not None and int(resp.status) >= 400:
                continue
            teks = _page_text(page, deadline=deadline)
            if not teks:
                continue
            import json as _json
            data = _json.loads(teks)
            if isinstance(data, dict):
                ip = str(data.get("ip") or "").strip()
                negara = str(data.get("country_code") or
                             data.get("country") or "").strip().upper()
        except Exception:
            continue
        if ip:
            break
    if not ip:
        # Fallback: IP dari ipify, negara dari ipapi per-IP.
        try:
            if _sisa_ms(deadline, 20000) >= 3000:
                if not _stop_ok(stop_check):
                    return False, "", "", \
                        "dihentikan tepat sebelum goto bukti egress"
                page.goto("https://api.ipify.org",
                          wait_until="domcontentloaded",
                          timeout=max(1000, _sisa_ms(deadline, 15000) - 2000))
                ip = (_page_text(page, deadline=deadline) or "").strip()
            if ip and _sisa_ms(deadline, 15000) >= 3000:
                if not _stop_ok(stop_check):
                    return False, "", "", \
                        "dihentikan tepat sebelum goto bukti egress"
                # IP hasil endpoint wajib valid sebelum masuk URL.
                ip_valid = str(ipaddress.ip_address(ip))
                page.goto(f"https://ipapi.co/{ip_valid}/country/",
                          wait_until="domcontentloaded",
                          timeout=max(1000, _sisa_ms(deadline, 10000) - 1000))
                negara = (_page_text(page, deadline=deadline) or
                          "").strip().upper()
        except Exception:
            pass
    try:
        ip = str(ipaddress.ip_address(ip)) if ip else ""
    except ValueError:
        ip = ""
    if not ip:
        return False, ip, negara, ("egress Steel tidak terbukti "
                                   "(IP dari dalam session kosong)")
    if ip != mau_ip:
        return False, ip, negara, (f"egress Steel {ip} beda IP expected "
                                   f"{mau_ip} snapshot, stop sebelum IG")
    # Negara best-effort: kosong di salah satu sisi tidak menahan
    # (ipapi sering gagal); hanya beda nyata dua-duanya ada = stop.
    if not re.fullmatch(r"[A-Z]{2}", negara or ""):
        negara = mau_negara
    elif mau_negara and negara != mau_negara:
        return False, ip, negara, (f"egress Steel negara {negara} beda "
                                   f"expected {mau_negara}, stop sebelum IG")
    return True, ip, negara, "egress Steel terbukti dari dalam session"


def _fingerprint_verified_strict(h, d):
    """fingerprint_verified ketat untuk gate CAS/bind.

    Bukan sekadar ua_match + model ada: holder ua_match wajib
    True, kandidat enrollment wajib None, dan readback
    fingerprint wajib cocok field-per-field dengan fingerprint
    pin PARENT di holder (model/platformVersion/architecture
    kanonis arm64/bitness/platform/mobile/UA efektif=device
    viewport/screen/DPR/touch/pointer/hover). Pin/device yang
    tidak lengkap atau beda satu field saja = False."""
    if h.get("ua_match") is not True:
        return False
    if d.get("fingerprint_enrollment_candidate") is not None:
        return False
    pin = h.get("fingerprint_pin")
    fp = h.get("fingerprint")
    if not isinstance(pin, dict) or not isinstance(fp, dict):
        return False
    if fp.get("enrollment_candidate") is not None:
        return False
    norm = lambda x: re.sub(r"[^a-z0-9]", "", str(x or "").lower())
    try:
        width, height = int(pin.get("width")), int(pin.get("height"))
        dpr = float(pin.get("dpr"))
        fp_dpr = float(fp.get("dpr"))
    except (TypeError, ValueError):
        return False
    device = {"width": width, "height": height, "dpr": dpr}
    if pin.get("device") != device or h.get("device_pin") != device or \
            fp.get("device_pin") != device:
        return False
    if not pin.get("model") or norm(fp.get("model")) != norm(pin.get("model")):
        return False
    if fp.get("platform_version") != pin.get("platform_version") or \
            fp.get("platform") != "Android" or \
            pin.get("platform") != "Android" or \
            fp.get("mobile") is not True or pin.get("mobile") is not True:
        return False
    if not _arch_canonical(pin.get("architecture")) or \
            _arch_canonical(fp.get("architecture")) != \
            _arch_canonical(pin.get("architecture")) or \
            str(fp.get("bitness") or "") != "64" or \
            str(pin.get("bitness") or "") != "64":
        return False
    ua_pin = pin.get("ua_pin") or ""
    if not ua_pin or h.get("ua_pin") != ua_pin or \
            fp.get("ua_pin") != ua_pin or \
            fp.get("ua_effective") != ua_pin or \
            h.get("ua_effective") != ua_pin:
        return False
    if fp.get("viewport") != f"{width}x{height}" or \
            fp.get("screen") != f"{width}x{height}" or \
            abs(fp_dpr - dpr) > 0.01:
        return False
    touch = fp.get("touch")
    if isinstance(touch, bool) or not isinstance(touch, int) or \
            touch <= 0 or fp.get("coarse") is not True or \
            fp.get("hover_none") is not True:
        return False
    pin_fp = fp.get("pin")
    if pin_fp is not None:
        if not isinstance(pin_fp, dict) or \
                norm(pin_fp.get("model")) != norm(pin.get("model")) or \
                pin_fp.get("platform_version") != \
                pin.get("platform_version") or \
                _arch_canonical(pin_fp.get("architecture")) != \
                _arch_canonical(pin.get("architecture")):
            return False
    return True


def _finalize_contract(d, holder, aksi=None):
    """Kontrak hasil eksplisit + gate ok/CAS, murni/testable.

    Urutan wajib: (1) holder parent OTORITATIF untuk session/
    profile/UA/login/egress/fingerprint/pin/device/kandidat/
    release_ok — nilai sejenis di d (hasil child/cabang) tidak
    pernah menimpa/mengisi holder yang kosong; flag bahaya
    (uncertain/stopped/orphan/release_unknown) di-OR dari semua
    sumber dan tidak pernah dibersihkan downgrade. (2) Status
    ok di-DOWNGRADE dulu bila bukti holder tidak lengkap.
    (3) Gate CAS/bind dihitung TERAKHIR dari status hasil
    downgrade: hanya status persis ok + tidak uncertain/stopped
    + release_ok holder + returned/session valid + tanpa orphan/
    release_unknown/create_failed/mismatch/missing/evaluate/
    snapshot/proxy error + fingerprint_verified ketat pin parent
    + egress/login/UA holder. Satu saja gagal = returned
    audit-only, kedua flag False, profile_id kosong."""
    d = dict(d or {})
    h = holder or {}
    if d.get("status") == "evaluate_error":
        d["status"] = "macet"
        d["evaluate_error"] = True
        d["info"] = (str(d.get("info") or "") +
                     " (evaluate klasifikasi gagal, bukan ok)")[:240]
    d["status"] = str(d.get("status") or "macet")
    d["clicked"] = bool(d.get("clicked"))
    # Uncertain/stopped OR semua sumber, tidak pernah di-clear.
    d["uncertain"] = bool(d.get("uncertain") or h.get("uncertain") or
                          d["status"] == "uncertain")
    if d["status"] == "uncertain":
        d["uncertain"] = True
    d["stopped"] = bool(d.get("stopped") or h.get("stopped"))
    # --- Holder otoritatif ---
    returned_raw = str(h.get("returned_profile_id") or "")
    d["returned_profile_id"] = returned_raw if \
        _valid_steel_id(returned_raw) else ""
    expected_raw = str(h.get("expected_profile_id") or "")
    d["expected_profile_id"] = expected_raw if \
        _valid_steel_id(expected_raw) else ""
    d["profile_first_bind"] = bool(
        not d["expected_profile_id"] and d["returned_profile_id"])
    d["profile_mismatch"] = bool(
        h.get("profile_mismatch") or
        (d["expected_profile_id"] and d["returned_profile_id"] and
         d["returned_profile_id"] != d["expected_profile_id"]))
    d["profile_missing"] = bool(
        h.get("profile_missing") or
        (d["expected_profile_id"] and not d["returned_profile_id"]))
    sid = h.get("session_id") or ""
    d["session_id"] = sid if _valid_steel_id(str(sid)) else ""
    d["orphan_possible"] = bool(h.get("orphan_possible") or
                                d.get("orphan_possible"))
    d["release_unknown"] = bool(h.get("release_unknown") or
                                d.get("release_unknown") or
                                d["orphan_possible"])
    d["steel_create_failed"] = bool(
        d.get("steel_create_failed") or h.get("steel_create_failed")) \
        and not d["orphan_possible"]
    d["ua_pin"] = h.get("ua_pin") or ""
    d["user_agent"] = d["ua_pin"]
    d["ua_effective"] = h.get("ua_effective") or ""
    d["ua_match"] = bool(h.get("ua_match") is True and
                         d["ua_effective"] and
                         (not d["ua_pin"] or
                          d["ua_effective"] == d["ua_pin"]))
    if h.get("ua_platform"):
        d["ua_platform"] = h["ua_platform"]
    if h.get("ua_mobile") is not None:
        d["ua_mobile"] = h["ua_mobile"]
    d["login_verified"] = h.get("login_verified") is True
    d["egress_ip"] = h.get("egress_ip") or ""
    d["egress_country"] = h.get("egress_country") or ""
    d["egress_verified"] = bool(
        h.get("egress_verified") is True and d["egress_ip"])
    d["device_pin"] = h.get("device_pin")
    d["fingerprint"] = h.get("fingerprint") or {}
    d["fingerprint_pin"] = h.get("fingerprint_pin")
    kandidat = h.get("fingerprint_enrollment_candidate")
    d["fingerprint_enrollment_candidate"] = \
        kandidat if isinstance(kandidat, dict) else None
    d["release_ok"] = h.get("release_ok") is True
    d["fingerprint_verified"] = _fingerprint_verified_strict(h, d)
    # --- Downgrade ok dulu, sebelum gate apa pun ---
    if d["status"] == "ok" and (
            d["uncertain"] or d["stopped"] or
            d["fingerprint_enrollment_candidate"] is not None or
            d.get("evaluate_error") or d.get("snapshot_error") or
            d.get("proxy_failed") or
            not (d["login_verified"] and d["ua_match"] and
                 d["egress_verified"])):
        if d["clicked"] or d["uncertain"]:
            d["status"] = "uncertain"
            d["uncertain"] = True
        else:
            d["status"] = "macet"
            # uncertain tetap OR dari sumber (tidak di-clear).
        d["info"] = (str(d.get("info") or "") +
                     " (gate ok gagal: login/UA/egress belum "
                     "semuanya terverifikasi holder)")[:240]
    # Cost finite + orphan maksimum, sebelum gate terakhir.
    if "cost_usd" not in d or d.get("cost_usd") is None:
        d["cost_usd"] = _ORPHAN_COST_USD if (
            d["orphan_possible"] or d["release_unknown"]) else 0.0
    d["cost_usd"] = round(_finite_cost(
        d.get("cost_usd"),
        _ORPHAN_COST_USD if d["orphan_possible"] else 0.0), 4)
    if d["orphan_possible"] or d["release_unknown"]:
        d["cost_usd"] = round(max(d["cost_usd"], _ORPHAN_COST_USD), 4)
    d.setdefault("credits_used", None)
    d["cost_estimasi"] = bool(d.get("cost_estimasi", True))
    # --- Gate CAS/bind terakhir, dari status sesudah downgrade ---
    gate_bind = bool(
        d["status"] == "ok" and not d["uncertain"] and
        not d["stopped"] and
        not d.get("evaluate_error") and
        not d.get("snapshot_error") and
        not d.get("proxy_failed") and
        d["release_ok"] and d["returned_profile_id"] and
        d["session_id"] and
        not d["orphan_possible"] and not d["release_unknown"] and
        not d["steel_create_failed"] and
        not d["profile_mismatch"] and
        not d["profile_missing"] and
        d["fingerprint_verified"] and d["ua_match"] and
        d["egress_verified"] and d["login_verified"])
    verified_expected = bool(
        d["expected_profile_id"] and
        d["returned_profile_id"] == d["expected_profile_id"])
    d["profile_bind_allowed"] = bool(gate_bind and verified_expected)
    d["profile_requires_engine_cas"] = bool(
        gate_bind and d["profile_first_bind"])
    d["profile_id"] = d["expected_profile_id"] if \
        d["profile_bind_allowed"] else ""
    d["profile_returned_audit_only"] = bool(
        d["returned_profile_id"] and
        not d["profile_bind_allowed"] and
        not d["profile_requires_engine_cas"])
    return d

def _kill_process_group(proc, timeout_s=2.0):
    """SIGKILL grup proses worker dan KONFIRMASI leader mati/
    ter-reap DAN grup benar-benar kosong dalam timeout monotonic.
    Leader mati saja tidak cukup: cucu proses yang masih hidup di
    grup (menahan pipe/session) membuat kill belum terkonfirmasi.
    Return False = kill tidak terkonfirmasi (pemanggil uncertain)."""
    batas = time.monotonic() + max(0.0, float(timeout_s))
    while True:
        try:
            leader_mati = proc.poll() is not None
        except Exception:
            return False
        grup_ada = True
        try:
            os.killpg(proc.pid, 0)
        except ProcessLookupError:
            grup_ada = False
        except PermissionError:
            grup_ada = True
        except Exception:
            grup_ada = not leader_mati
        if leader_mati and not grup_ada:
            return True
        if not grup_ada and not leader_mati:
            try:
                proc.kill()
            except Exception:
                pass
        if grup_ada:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                grup_ada = False
                if leader_mati:
                    return True
            except Exception:
                try:
                    if proc.poll() is None:
                        proc.kill()
                except Exception:
                    pass
        sisa = batas - time.monotonic()
        if sisa <= 0:
            try:
                return proc.poll() is not None and not grup_ada
            except Exception:
                return False
        try:
            proc.wait(timeout=min(0.05, sisa))
        except Exception:
            time.sleep(min(0.01, max(0.0, batas - time.monotonic())))


def _env_worker_minimal(folder, stop_fd=None):
    """Env worker allowlist saja: secret/API key/proxy env parent
    tidak pernah diwariskan ke subprocess. Satu-satunya tambahan
    opsional nomor fd control channel STOP (bukan secret)."""
    env = {k: os.environ[k] for k in
           ("PATH", "LANG", "LC_ALL", "TZ", "TMPDIR",
            "SSL_CERT_FILE", "SSL_CERT_DIR")
           if os.environ.get(k)}
    env["HOME"] = folder
    env["PYTHONPATH"] = folder
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["PYTHONNOUSERSITE"] = "1"
    if stop_fd is not None:
        env[_STOP_FD_ENV] = str(int(stop_fd))
    return env

class _CallbackChecker:
    """Stop/snapshot callback single-flight di thread daemon.

    Callback yang lambat/hang tidak memblokir polling deadline/
    stdin/stdout parent: parent tetap membunuh child tepat di
    deadline monotonic. Hanya satu callback berjalan pada satu
    waktu; hasil dikonsumsi parent, callback berikutnya baru
    diajukan sesudah hasil sebelumnya diambil."""

    def __init__(self, stop_account, snapshot_check):
        self._stop_account = stop_account
        self._snapshot_check = snapshot_check
        self._lock = threading.Lock()
        self._pending = False
        self._result = None

    def submit(self):
        with self._lock:
            if self._pending or self._result is not None:
                return
            self._pending = True
        threading.Thread(target=self._run, daemon=True).start()

    def _run(self):
        reason = ""
        try:
            if self._stop_account is not None and \
                    not _stop_ok(self._stop_account):
                reason = "stop"
            elif self._snapshot_check is not None:
                err = self._snapshot_check()
                if err:
                    reason = f"snapshot berubah: {err}"[:100]
        except Exception:
            reason = "snapshot check gagal"
        with self._lock:
            self._pending = False
            self._result = reason

    def poll_result(self):
        """None = belum ada hasil; "" = aman; lain = alasan kill."""
        with self._lock:
            result = self._result
            self._result = None
            return result

    def sibuk(self):
        with self._lock:
            return self._pending or self._result is not None


def _run_subprocess_json(payload, deadline, worker_arg,
                         payload_cap, stdout_cap,
                         stop_account=None, snapshot_check=None,
                         control_stop=False, label="worker"):
    """Jalankan worker JSON killable sampai deadline hard.

    Payload hanya lewat stdin pipe nonblocking ber-cap: tidak di
    argv, env (allowlist minimal), file, atau log; stderr
    dibuang, stdout nonblocking ber-cap wajib tepat satu baris
    JSON. Deadline epoch dikonversi sekali ke monotonic parent;
    stop/snapshot callback single-flight di thread terpisah
    sehingga callback hang tidak memblokir polling/kill, dan
    satu cek final wajib lolos sebelum hasil normal diterima.
    control_stop=True (CDP): parent punya control channel pipe
    ke worker; stop/snapshot menulis STOP supaya worker berhenti
    kooperatif sebelum inject/klik, grace singkat terbatas
    deadline, hasil stopped tanpa klik diterima, selain itu
    SIGKILL grup + konfirmasi leader+grup mati. Deadline/crash/
    output>cap juga kill grup terkonfirmasi. Spawn gagal sebelum
    worker mulai = pre_start_error."""
    if worker_arg not in ("--steel-cdp-worker",
                          "--steel-transport-worker"):
        return {"pre_start_error": "worker tidak dikenal"}
    try:
        sisa_awal = float(deadline) - time.time()
    except (TypeError, ValueError):
        return {"pre_start_error": f"deadline {label} tidak valid"}
    if not math.isfinite(sisa_awal) or sisa_awal <= 0:
        return {"pre_start_error": f"deadline habis sebelum {label}"}
    batas = time.monotonic() + sisa_awal
    checker = _CallbackChecker(stop_account, snapshot_check)
    ada_checker = stop_account is not None or snapshot_check is not None
    if ada_checker:
        checker.submit()
        while True:
            hasil_cek = checker.poll_result()
            if hasil_cek is not None:
                if hasil_cek:
                    return {"pre_start_error":
                            f"dihentikan sebelum {label}"
                            if hasil_cek == "stop" else hasil_cek}
                break
            if time.monotonic() >= batas:
                return {"pre_start_error":
                        f"deadline habis sebelum {label}"}
            time.sleep(0.005)
    try:
        payload_bytes = json.dumps(payload).encode("utf-8")
    except (TypeError, ValueError):
        return {"pre_start_error": f"payload {label} bukan JSON"}
    if len(payload_bytes) > int(payload_cap):
        return {"pre_start_error": f"payload {label} melebihi cap"}
    folder = os.path.dirname(os.path.abspath(__file__))
    stop_r = stop_w = None
    if control_stop:
        try:
            stop_r, stop_w = os.pipe()
            os.set_blocking(stop_w, False)
        except Exception:
            for fd in (stop_r, stop_w):
                if fd is not None:
                    try:
                        os.close(fd)
                    except Exception:
                        pass
            return {"pre_start_error":
                    "control channel STOP tidak bisa dibuat"}
    popen_kwargs = {
        "stdin": subprocess.PIPE, "stdout": subprocess.PIPE,
        "stderr": subprocess.DEVNULL, "cwd": folder,
        "env": _env_worker_minimal(folder, stop_fd=stop_r),
        "start_new_session": True}
    if control_stop:
        popen_kwargs["pass_fds"] = (stop_r,)
    try:
        proc = subprocess.Popen(
            [sys.executable, "-m", "steel_browser", worker_arg],
            **popen_kwargs)
    except Exception as e:
        for fd in (stop_r, stop_w):
            if fd is not None:
                try:
                    os.close(fd)
                except Exception:
                    pass
        return {"pre_start_error":
                f"spawn worker gagal: {type(e).__name__}"}
    if stop_r is not None:
        try:
            os.close(stop_r)
        except Exception:
            pass
        stop_r = None

    def kirim_stop():
        if stop_w is not None:
            try:
                os.write(stop_w, b"STOP\n")
            except Exception:
                pass

    def tutup_control():
        nonlocal stop_w
        if stop_w is not None:
            try:
                os.close(stop_w)
            except Exception:
                pass
            stop_w = None

    selector = selectors.DefaultSelector()
    keluaran = bytearray()
    offset = 0
    stdin_open = True
    stdout_eof = False
    alasan_kill = ""
    crash_error = ""
    control_reason = ""
    control_batas = None
    exit_sejak = None
    cek_terakhir = 0.0
    try:
        os.set_blocking(proc.stdin.fileno(), False)
        os.set_blocking(proc.stdout.fileno(), False)
        selector.register(proc.stdout, selectors.EVENT_READ, "stdout")
        selector.register(proc.stdin, selectors.EVENT_WRITE, "stdin")
    except Exception:
        kirim_stop()
        terkonfirmasi = _kill_process_group(proc)
        selector.close()
        tutup_control()
        return {"crash_error": "pipe worker tidak bisa nonblocking",
                "killed": True, "kill_confirmed": terkonfirmasi,
                "kill_unconfirmed": not terkonfirmasi}
    try:
        while True:
            sekarang = time.monotonic()
            if sekarang >= batas:
                alasan_kill = control_reason or \
                    f"deadline hard {label}"
                break
            if control_batas is not None and sekarang >= control_batas:
                alasan_kill = control_reason
                break
            if not control_reason:
                hasil_cek = checker.poll_result()
                if hasil_cek:
                    if control_stop:
                        # STOP kooperatif dulu, grace singkat di
                        # dalam deadline yang sama; worker yang
                        # mengabaikan tetap dibunuh grupnya.
                        control_reason = hasil_cek
                        control_batas = min(batas, sekarang + 0.4)
                        kirim_stop()
                    else:
                        alasan_kill = hasil_cek
                        break
                elif ada_checker and sekarang - cek_terakhir >= 0.05:
                    checker.submit()
                    cek_terakhir = sekarang
            if proc.poll() is not None:
                if exit_sejak is None:
                    exit_sejak = sekarang
                if stdout_eof:
                    break
                if sekarang - exit_sejak >= 1.0:
                    # Leader mati tapi pipe stdout ditahan proses
                    # lain di grup: bunuh grup, nilai output yang
                    # sudah terkumpul apa adanya.
                    _kill_process_group(proc)
                    break
            tunggu = min(0.05, max(0.0, batas - sekarang))
            if control_batas is not None:
                tunggu = min(tunggu,
                             max(0.0, control_batas - sekarang))
            try:
                events = selector.select(timeout=tunggu)
            except Exception:
                crash_error = "selector pipe worker gagal"
                break
            for key, _mask in events:
                if key.data == "stdin" and stdin_open:
                    try:
                        tertulis = os.write(
                            proc.stdin.fileno(),
                            payload_bytes[offset:offset + 65536])
                        offset += tertulis
                    except BlockingIOError:
                        tertulis = 0
                    except Exception:
                        crash_error = "stdin worker gagal"
                        break
                    if offset >= len(payload_bytes):
                        try:
                            selector.unregister(proc.stdin)
                        except Exception:
                            pass
                        try:
                            proc.stdin.close()
                        except Exception:
                            pass
                        stdin_open = False
                elif key.data == "stdout" and not stdout_eof:
                    try:
                        chunk = os.read(proc.stdout.fileno(), 65536)
                    except BlockingIOError:
                        chunk = None
                    except Exception:
                        crash_error = "stdout worker gagal"
                        break
                    if chunk == b"":
                        stdout_eof = True
                        try:
                            selector.unregister(proc.stdout)
                        except Exception:
                            pass
                    elif chunk:
                        keluaran.extend(chunk)
                        if len(keluaran) > int(stdout_cap):
                            crash_error = "output worker melebihi cap"
                            break
            if crash_error:
                break
            if proc.poll() is not None and stdout_eof:
                break
    finally:
        selector.close()
        if stdin_open:
            try:
                proc.stdin.close()
            except Exception:
                pass
    if alasan_kill or crash_error:
        kirim_stop()
        terkonfirmasi = _kill_process_group(proc)
        try:
            proc.stdout.close()
        except Exception:
            pass
        tutup_control()
        if crash_error:
            return {"crash_error": crash_error, "killed": True,
                    "kill_reason": crash_error,
                    "kill_confirmed": terkonfirmasi,
                    "kill_unconfirmed": not terkonfirmasi}
        return {"killed": True, "kill_reason": alasan_kill,
                "kill_confirmed": terkonfirmasi,
                "kill_unconfirmed": not terkonfirmasi}
    if ada_checker and not control_reason:
        # Cek final stop/snapshot sebelum hasil normal diterima,
        # bukan hanya callback yang kebetulan sedang berjalan.
        if not checker.sibuk():
            checker.submit()
        while True:
            hasil_cek = checker.poll_result()
            if hasil_cek is not None:
                if hasil_cek:
                    kirim_stop()
                    terkonfirmasi = _kill_process_group(proc)
                    try:
                        proc.stdout.close()
                    except Exception:
                        pass
                    tutup_control()
                    return {"killed": True,
                            "kill_reason": hasil_cek,
                            "kill_confirmed": terkonfirmasi,
                            "kill_unconfirmed": not terkonfirmasi}
                break
            if time.monotonic() >= batas:
                kirim_stop()
                terkonfirmasi = _kill_process_group(proc)
                try:
                    proc.stdout.close()
                except Exception:
                    pass
                tutup_control()
                return {"killed": True,
                        "kill_reason": f"deadline hard {label}",
                        "kill_confirmed": terkonfirmasi,
                        "kill_unconfirmed": not terkonfirmasi}
            time.sleep(0.005)
    # Normal/control-stop: leader wajib benar-benar berakhir.
    if proc.poll() is None:
        kirim_stop()
        terkonfirmasi = _kill_process_group(proc)
        try:
            proc.stdout.close()
        except Exception:
            pass
        tutup_control()
        return {"crash_error": "worker tidak berakhir sesudah stdout EOF",
                "killed": True, "kill_confirmed": terkonfirmasi,
                "kill_unconfirmed": not terkonfirmasi}
    try:
        proc.stdout.close()
    except Exception:
        pass
    tutup_control()
    if proc.returncode != 0:
        if control_reason:
            terkonfirmasi = _kill_process_group(proc)
            return {"killed": True, "kill_reason": control_reason,
                    "kill_confirmed": terkonfirmasi,
                    "kill_unconfirmed": not terkonfirmasi}
        return {"crash_error":
                f"worker exit {proc.returncode} tanpa hasil sah"}
    try:
        teks = bytes(keluaran).decode("utf-8")
    except Exception:
        return {"crash_error": "output worker bukan UTF-8"}
    baris = [b for b in teks.splitlines() if b.strip()]
    if len(baris) != 1:
        return {"crash_error":
                f"worker output {len(baris)} baris, wajib satu JSON"}
    try:
        hasil = json.loads(baris[0])
    except ValueError:
        return {"crash_error": "output worker bukan JSON"}
    if not isinstance(hasil, dict):
        return {"crash_error": "output worker bukan objek JSON"}
    if control_reason:
        # Hasil STOP kooperatif hanya diterima bila worker benar-
        # benar berhenti sebelum klik dan bukan status ok.
        result = hasil.get("result")
        if not isinstance(result, dict) or \
                hasil.get("exception") or \
                hasil.get("click_attempted") is not False or \
                result.get("status") == "ok" or \
                result.get("stopped") is not True or \
                result.get("clicked"):
            terkonfirmasi = _kill_process_group(proc)
            return {"killed": True, "kill_reason": control_reason,
                    "kill_confirmed": terkonfirmasi,
                    "kill_unconfirmed": not terkonfirmasi}
        hasil["control_stop_reason"] = control_reason
    return hasil


def _run_cdp_subprocess(payload, deadline, stop_account=None,
                        snapshot_check=None):
    """Worker CDP killable + STOP control channel (lihat
    _run_subprocess_json)."""
    return _run_subprocess_json(
        payload, deadline, worker_arg="--steel-cdp-worker",
        payload_cap=_CDP_PAYLOAD_CAP, stdout_cap=_CDP_STDOUT_CAP,
        stop_account=stop_account, snapshot_check=snapshot_check,
        control_stop=True, label="CDP")

_HOLDER_CDP_KEYS = (
    "ua_effective", "ua_match", "ua_platform", "ua_mobile",
    "login_verified", "egress_ip", "egress_country",
    "egress_verified", "fingerprint",
    "fingerprint_enrollment_candidate")


def _run_cdp_isolated(session, account_beku, settings_beku, url,
                      aksi, deadline, holder, pin, device,
                      live_account, snapshot_check):
    """Bungkus subprocess CDP + validasi hasil child. Child tidak
    bisa mengubah session/profile/release/orphan holder parent,
    dan tidak bisa mengganti fingerprint_pin/device_pin/ua_pin
    parent (pin otoritatif parent dipertahankan; child yang
    mengembalikan pin/device berbeda = crash_error fail-closed).
    Hasil non-data polos = crash_error. Pesan exception child
    dibersihkan dari nilai secret payload sebelum naik."""
    payload = {
        "session": {k: session.get(k) for k in
                    ("id", "profileId", "websocketUrl")},
        "account": account_beku, "settings": settings_beku,
        "url": url, "aksi": aksi, "deadline": float(deadline),
        "holder": holder, "pin": pin, "device": device,
    }
    hasil = _run_cdp_subprocess(
        payload, deadline, stop_account=live_account,
        snapshot_check=snapshot_check)
    if hasil.get("pre_start_error") or hasil.get("killed") or \
            hasil.get("crash_error"):
        return hasil
    try:
        holder_child = _plain_data_copy(hasil.get("holder") or {})
        result = _plain_data_copy(hasil.get("result") or {})
        exception = _plain_data_copy(hasil.get("exception") or {})
    except _SnapshotError:
        return {"crash_error": "hasil worker bukan data polos"}
    if not isinstance(holder_child, dict) or \
            not isinstance(result, dict) or \
            not isinstance(exception, dict):
        return {"crash_error": "hasil worker tidak lengkap"}
    # Pin parent tidak bisa diganti child: nilai berbeda yang
    # dikembalikan child adalah pelanggaran kontrak, bukan pin
    # baru yang dipercaya untuk gate CAS.
    for kunci, nilai_parent in (
            ("fingerprint_pin", pin),
            ("device_pin", ({k: device[k]
                             for k in ("width", "height", "dpr")}
                            if isinstance(device, dict) else None)),
            ("ua_pin", holder.get("ua_pin"))):
        if kunci in holder_child and \
                holder_child.get(kunci) != nilai_parent:
            return {"crash_error":
                    f"worker mencoba mengganti {kunci} parent"}
    for kunci in _HOLDER_CDP_KEYS:
        if kunci in holder_child:
            holder[kunci] = holder_child[kunci]
    holder["fingerprint_pin"] = pin
    if isinstance(device, dict):
        holder["device_pin"] = {k: device[k] for k in
                                ("width", "height", "dpr")}
    # Kunci otoritatif parent/holder tidak diterima dari result
    # child (finalize holder otoritatif juga menegakkannya).
    for kunci in ("profile_id", "returned_profile_id",
                  "expected_profile_id", "profile_bind_allowed",
                  "profile_requires_engine_cas", "profile_first_bind",
                  "profile_mismatch", "profile_missing",
                  "profile_returned_audit_only", "session_id",
                  "release_ok", "release_unknown",
                  "orphan_possible", "steel_create_failed",
                  "fingerprint_pin", "device_pin", "ua_pin",
                  "ua_effective", "ua_match", "login_verified",
                  "egress_ip", "egress_country", "egress_verified",
                  "fingerprint", "fingerprint_enrollment_candidate",
                  "fingerprint_verified"):
        result.pop(kunci, None)
    if exception:
        pesan = str(exception.get("message") or
                    exception.get("type") or "exception CDP")
        rahasia = [str(account_beku.get("sessionid") or ""),
                   str(settings_beku.get("proxy_pass") or ""),
                   str((account_beku.get("_proxy_snapshot") or {})
                       .get("proxy_pass") or ""),
                   str(session.get("websocketUrl") or "")]
        for nilai in rahasia:
            if nilai:
                pesan = pesan.replace(nilai, "[redacted]")
        exception = {"type": str(exception.get("type") or ""),
                     "message": _sanitize_teks(pesan)[:200]}
    control_reason = str(hasil.get("control_stop_reason") or "")
    if control_reason.startswith("snapshot"):
        result["snapshot_error"] = True
        result["info"] = control_reason[:240]
    return {"result": result, "exception": exception,
            "click_attempted": bool(hasil.get("click_attempted")),
            "control_stop_reason": control_reason}


def _cdp_worker_main():
    """Worker subprocess: JSON stdin -> _fase_cdp -> JSON stdout.
    Tanpa log/traceback; payload rusak = JSON error generik.
    Control channel STOP fd dari env minimal dibaca nonblocking
    oleh _stop_ok account selama fase CDP."""
    global _CONTROL_STOP_FD, _CONTROL_STOPPED
    try:
        stop_fd_raw = os.environ.get(_STOP_FD_ENV)
        if stop_fd_raw is not None:
            stop_fd = int(stop_fd_raw)
            if stop_fd < 3:
                raise ValueError("fd STOP tidak valid")
            os.fstat(stop_fd)
            os.set_blocking(stop_fd, False)
            _CONTROL_STOP_FD = stop_fd
            _CONTROL_STOPPED = False
        sumber = getattr(sys.stdin, "buffer", sys.stdin)
        mentah = sumber.read(_CDP_PAYLOAD_CAP + 1)
        if isinstance(mentah, str):
            mentah = mentah.encode("utf-8")
        if len(mentah) > _CDP_PAYLOAD_CAP:
            raise ValueError("payload melebihi cap")
        payload = json.loads(mentah.decode("utf-8"))
        if not isinstance(payload, dict):
            raise ValueError("payload bukan objek")
        session = payload["session"]
        account = payload["account"]
        settings = payload["settings"]
        holder = payload["holder"]
        if not all(isinstance(x, dict) for x in
                   (session, account, settings, holder)):
            raise ValueError("payload tidak lengkap")
        ws_ok, ws_sid = _websocket_valid(session.get("websocketUrl"))
        if not ws_ok or ws_sid != str(session.get("id") or ""):
            raise ValueError("websocket tidak valid/beda session")
        if _snapshot_error(account, settings):
            raise ValueError("snapshot worker tidak konsisten")
        hasil = _fase_cdp(
            session, account, settings, str(payload.get("url") or ""),
            payload.get("aksi"), float(payload["deadline"]),
            holder, payload.get("pin"), payload.get("device"))
    except Exception as e:
        hasil = {"exception": {"type": type(e).__name__,
                               "message": "worker CDP gagal"},
                 "holder": {}, "click_attempted": False}
    sys.stdout.write(json.dumps(hasil) + "\n")
    sys.stdout.flush()
    return 0


def _fase_cdp(session, account_beku, settings_beku, url, aksi,
              deadline, holder, pin, device):
    """Fase Playwright/CDP saja, dijalankan di subprocess worker
    (lihat _run_cdp_subprocess). Create/release Steel tetap di
    parent: session_id diketahui parent, release budget parent
    sesudah deadline hard/kill. Di sini account adalah salinan
    snapshot beku tanpa _lock_lost; _stop_check internal membaca
    control channel STOP parent (stop/snapshot live), dan parent
    tetap membunuh grup bila worker mengabaikan STOP.
    Return dict JSON-able {result|exception, holder,
    click_attempted}; exception tidak lolos sebagai traceback."""
    account = dict(account_beku or {})
    account["_click_attempted"] = False
    account.pop("_lock_lost", None)
    if _CONTROL_STOP_FD is not None:
        account["_stop_check"] = \
            lambda: not _control_stop_requested()
    else:
        account.pop("_stop_check", None)

    def sisa_ms(cap_ms):
        return _sisa_ms(deadline, cap_ms)

    def sisa_total_ms():
        return _sisa_ms(deadline)

    def set_timeout(page, cap_ms=10000):
        return _set_page_timeout(page, deadline, cap_ms)

    def snapshot_berubah():
        # Parent mempolling snapshot live vs beku dan mengirim
        # STOP/membunuh subprocess ini bila berubah; di sini
        # konsistensi internal snapshot beku dicek ulang apa
        # adanya (salt int, proxy/UA terikat).
        return _snapshot_error(account_beku, settings_beku)

    def selesai(d):
        d = dict(d or {})
        d.setdefault("clicked", bool(account.get("_click_attempted")))
        if _control_stop_requested():
            d["stopped"] = True
            if d.get("status") == "ok":
                d["status"] = "uncertain" if d.get("clicked") \
                    else "macet"
                if d.get("clicked"):
                    d["uncertain"] = True
        return {"result": d, "holder": holder,
                "click_attempted": bool(
                    account.get("_click_attempted"))}

    try:
        from playwright.sync_api import sync_playwright
        with sync_playwright() as pw:
            if sisa_ms(30000) < 1000 or not _stop_ok(account):
                return selesai({"status": "macet",
                                "info": "deadline/stop sebelum connect CDP",
                                "clicked": False})
            browser = pw.chromium.connect_over_cdp(
                session["websocketUrl"], timeout=sisa_ms(30000))
            try:
                # Context profile wajib ada: new_context membuang
                # profile (cookie/storage) dan menyembunyikan restore
                # gagal. Page restore non-blank berarti profile sudah
                # menyentuh situs (mungkin IG) sebelum readback:
                # stop fail-closed, jangan inject/klik. Close hanya
                # bila deadline masih longgar; release server-side
                # di finally luar adalah pengaman utama.
                if not browser.contexts:
                    return selesai({"status": "macet",
                                    "info": "context profile Steel hilang, stop sebelum inject cookie/IG",
                                    "clicked": False})
                context = browser.contexts[0]
                restore_urls = []
                for ctx in list(browser.contexts):
                    for pg in list(ctx.pages):
                        u = str(pg.url or "")
                        if u and not u.startswith(("about:blank", "data:")):
                            restore_urls.append(_url_path(u)[:80])
                if sisa_total_ms() > 5000:
                    for ctx in list(browser.contexts[1:]):
                        if sisa_total_ms() <= 5000:
                            break
                        try:
                            ctx.close()
                        except Exception:
                            pass
                    for pg in list(context.pages):
                        if sisa_total_ms() <= 5000:
                            break
                        try:
                            pg.close()
                        except Exception:
                            pass
                if restore_urls:
                    return selesai({"status": "macet",
                                    "profile_restore_touched": True,
                                    "info": "profile restore membuka page non-blank sebelum readback, stop sebelum inject/klik: "
                                            + restore_urls[0],
                                    "clicked": False})
                if not _stop_ok(account) or not _deadline_ok(deadline, 5000):
                    return selesai({"status": "macet",
                                    "info": "deadline/stop sebelum buat page Steel",
                                    "clicked": False})
                page = context.new_page()
                set_timeout(page, 15000)
                # Emulasi mobile/touch di context profile yang sama:
                # device metrics (viewport/screen/DPR/orientation)
                # + touch. Client-hints TIDAK difabrikasi di sini;
                # readback sesudah ini yang memutuskan fail-closed.
                # CDP send tidak punya timeout: cek sebelum tiap send.
                try:
                    if not _deadline_ok(deadline, 3000):
                        raise TimeoutError("deadline sebelum CDP emulasi")
                    cdp = context.new_cdp_session(page)
                    if not _deadline_ok(deadline, 3000):
                        raise TimeoutError("deadline sebelum CDP emulasi")
                    cdp.send("Emulation.setDeviceMetricsOverride", {
                        "width": device["width"],
                        "height": device["height"],
                        "deviceScaleFactor": device["dpr"],
                        "mobile": True,
                        "screenWidth": device["width"],
                        "screenHeight": device["height"],
                        "screenOrientation": {"type": "portraitPrimary",
                                              "angle": 0},
                    })
                    if not _deadline_ok(deadline, 3000):
                        raise TimeoutError("deadline sebelum CDP touch")
                    cdp.send("Emulation.setTouchEmulationEnabled", {
                        "enabled": True, "maxTouchPoints": 5})
                except Exception:
                    return selesai({"status": "macet",
                                    "info": "emulasi mobile/touch CDP gagal, stop sebelum inject cookie/IG",
                                    "clicked": False})
                if not _stop_ok(account):
                    return selesai({"status": "macet", "stopped": True,
                                    "info": "dihentikan tepat sebelum goto about:blank",
                                    "clicked": False})
                try:
                    page.goto("about:blank",
                              timeout=max(1, sisa_ms(15000)))
                except Exception:
                    return selesai({"status": "macet",
                                    "info": "about:blank gagal, fingerprint tidak terbaca, stop sebelum inject cookie/IG",
                                    "clicked": False})
                if not str(page.url or "").startswith("about:blank"):
                    return selesai({"status": "macet",
                                    "info": "page tidak di about:blank, stop sebelum inject cookie/IG",
                                    "clicked": False})
                # UA/fingerprint readback SEBELUM inject + IG.
                ua_info = _ua_readback(page, account_beku, settings_beku,
                                       device=device,
                                       fingerprint_pin=pin,
                                       deadline=deadline)
                holder["ua_effective"] = str(ua_info.get("ua") or "")[:512]
                holder["ua_match"] = ua_info.get("ua_match") is True
                holder["ua_platform"] = str(ua_info.get("platform") or "")
                holder["ua_mobile"] = ua_info.get("mobile")
                holder["fingerprint"] = ua_info.get("fingerprint") or {}
                holder["fingerprint_enrollment_candidate"] = \
                    ua_info.get("fingerprint_enrollment_candidate")
                if ua_info.get("ua_match") is not True:
                    alasan = "; ".join(ua_info.get("ua_mismatch") or
                                       ["fingerprint tidak cocok"])
                    return selesai({"status": "macet",
                                    "info": f"fingerprint UA/viewport/touch tidak cocok, stop sebelum inject cookie/IG: {alasan}"[:240],
                                    "clicked": False})
                # Viewport tidak tautologis: bukti CDP layout +
                # screenshot render, di luar innerWidth JS.
                vp_ok, vp_info = _viewport_bukti_independen(
                    page, cdp, device, deadline=deadline)
                if not vp_ok:
                    holder["ua_match"] = False
                    return selesai({"status": "macet",
                                    "info": f"bukti viewport independen gagal, stop sebelum inject cookie/IG: {vp_info}"[:240],
                                    "clicked": False})
                err_snap = snapshot_berubah()
                if err_snap:
                    return selesai({"status": "macet",
                                    "snapshot_error": True,
                                    "info": err_snap[:240],
                                    "clicked": False})
                if not _stop_ok(account):
                    return selesai({"status": "macet", "stopped": True,
                                    "info": "dihentikan sebelum bukti egress/IG",
                                    "clicked": False})
                # Egress dari dalam session, sebelum cookie/IG.
                eg_ok, eg_ip, eg_negara, eg_info = _egress_dalam_session(
                    page, account_beku, deadline,
                    settings=settings_beku,
                    stop_check=lambda: _stop_ok(account))
                holder["egress_ip"] = eg_ip
                holder["egress_country"] = eg_negara
                holder["egress_verified"] = bool(eg_ok)
                if not eg_ok:
                    return selesai({"status": "macet", "proxy_failed": True,
                                    "egress_verified": False,
                                    "info": eg_info[:240],
                                    "clicked": False})
                err_snap = snapshot_berubah()
                if err_snap:
                    holder["egress_verified"] = False
                    return selesai({"status": "macet",
                                    "snapshot_error": True,
                                    "info": err_snap[:240],
                                    "clicked": False})
                if not _stop_ok(account):
                    return selesai({"status": "macet", "stopped": True,
                                    "info": "dihentikan tepat sebelum goto about:blank sesudah egress",
                                    "clicked": False})
                try:
                    page.goto("about:blank", timeout=max(1, sisa_ms(10000)))
                except Exception:
                    return selesai({"status": "macet",
                                    "info": "about:blank sesudah bukti egress gagal, stop sebelum inject cookie/IG",
                                    "clicked": False})
                if not str(page.url or "").startswith("about:blank"):
                    return selesai({"status": "macet",
                                    "info": "page tidak kembali ke about:blank sesudah bukti egress, stop sebelum IG",
                                    "clicked": False})
                if not _stop_ok(account):
                    return selesai({"status": "macet", "stopped": True,
                                    "info": "dihentikan sebelum inject cookie/IG",
                                    "clicked": False})
                # Readback kedua tepat sebelum inject (transplantasi
                # fix Egi 08:47): fingerprint dibuktikan ulang
                # sesudah navigasi egress + about:blank, perubahan
                # UA/viewport selama egress tidak lolos. Viewport
                # independen dan snapshot dicek ulang juga, lalu
                # stop tepat sebelum inject.
                ua_info2 = _ua_readback(page, account_beku, settings_beku,
                                        device=device,
                                        fingerprint_pin=pin,
                                        deadline=deadline)
                holder["ua_effective"] = str(ua_info2.get("ua") or "")[:512]
                holder["ua_match"] = ua_info2.get("ua_match") is True
                holder["ua_platform"] = str(ua_info2.get("platform") or "")
                holder["ua_mobile"] = ua_info2.get("mobile")
                holder["fingerprint"] = ua_info2.get("fingerprint") or {}
                holder["fingerprint_enrollment_candidate"] = \
                    ua_info2.get("fingerprint_enrollment_candidate")
                if ua_info2.get("ua_match") is not True:
                    alasan = "; ".join(ua_info2.get("ua_mismatch") or
                                       ["fingerprint berubah sesudah egress"])
                    return selesai({"status": "macet",
                                    "info": f"fingerprint berubah sesudah egress, stop sebelum inject cookie/IG: {alasan}"[:240],
                                    "clicked": False})
                vp_ok, vp_info = _viewport_bukti_independen(
                    page, cdp, device, deadline=deadline)
                if not vp_ok:
                    holder["ua_match"] = False
                    return selesai({"status": "macet",
                                    "info": f"bukti viewport independen sesudah egress gagal, stop sebelum inject cookie/IG: {vp_info}"[:240],
                                    "clicked": False})
                err_snap = snapshot_berubah()
                if err_snap:
                    return selesai({"status": "macet",
                                    "snapshot_error": True,
                                    "info": err_snap[:240],
                                    "clicked": False})
                if not _stop_ok(account):
                    return selesai({"status": "macet", "stopped": True,
                                    "info": "dihentikan sebelum inject cookie/IG",
                                    "clicked": False})
                # Cookie inject HANYA sesudah readback kedua+egress lolos.
                try:
                    inject_ok = _inject_cookies(
                        context, account_beku, deadline=deadline,
                        stop_check=lambda: _stop_ok(account))
                except Exception:
                    inject_ok = False
                if not inject_ok:
                    return selesai({"status": "macet",
                                    "info": account_beku.get("_inject_info") or
                                            "inject cookie gagal/tidak terverifikasi, stop sebelum IG",
                                    "clicked": False})
                if sisa_ms(60000) < 20000:
                    return selesai({"status": "macet",
                                    "info": "deadline total sebelum buka IG",
                                    "clicked": False})
                err_snap = snapshot_berubah()
                if err_snap:
                    return selesai({"status": "macet",
                                    "snapshot_error": True,
                                    "info": err_snap[:240],
                                    "clicked": False})
                if not _stop_ok(account):
                    return selesai({"status": "macet", "stopped": True,
                                    "info": "dihentikan tepat sebelum goto IG",
                                    "clicked": False})
                set_timeout(page, 15000)
                try:
                    # Sisakan cadangan sesudah load untuk klasifikasi/
                    # verifikasi/klik di dalam deadline total.
                    resp = page.goto(
                        url, wait_until="domcontentloaded",
                        timeout=max(1000, sisa_ms(60000) - 15000))
                except Exception as e:
                    # Exception pra-klik tidak pernah jadi feedback/
                    # suspend dari teks exception, dan chrome-error/
                    # network generik tidak jadi proxy_failed palsu.
                    teks = _sanitize_teks(f"{type(e).__name__}: {e}")
                    if _is_rate_teks(teks):
                        return selesai({"status": "rate_limit",
                                        "info": "HTTP 429 saat buka IG (bukan proxy/blank)",
                                        "clicked": False})
                    if _is_proxy_teks(teks):
                        return selesai({"status": "macet",
                                        "proxy_failed": True,
                                        "info": f"proxy failed saat buka IG: {teks[:140]}",
                                        "clicked": False})
                    return selesai({"status": "macet",
                                    "network_error": True,
                                    "info": f"gagal buka IG sebelum klik (bukan proxy/feedback): {teks[:140]}",
                                    "clicked": False})
                try:
                    http_status = int(resp.status) if resp is not None else 0
                except Exception:
                    http_status = 0
                if http_status == 429:
                    return selesai({"status": "rate_limit",
                                    "info": "HTTP 429 dari IG (bukan proxy/blank)",
                                    "clicked": False})
                tunggu = min(random.randint(2500, 4500),
                             max(0, sisa_total_ms() - 12000))
                if tunggu > 0:
                    if not _stop_ok(account):
                        return selesai({"status": "macet", "stopped": True,
                                        "info": "dihentikan sesudah goto IG sebelum klasifikasi/klik",
                                        "clicked": False})
                    page.wait_for_timeout(tunggu)
                set_timeout(page)
                # Popup page lain ditutup bila deadline longgar:
                # tidak ada page kedua yang menyentuh IG di luar
                # emulasi/klasifikasi page ini.
                if sisa_total_ms() > 5000:
                    for pg in list(context.pages):
                        if pg is not page and sisa_total_ms() > 5000:
                            try:
                                pg.close()
                            except Exception:
                                pass
                if str(page.url or "").startswith(
                        ("chrome-error:", "about:", "data:")):
                    teks_page = (_page_text(page, deadline=deadline)
                                 or "")[:500]
                    if _is_proxy_teks(teks_page):
                        return selesai({"status": "macet",
                                        "proxy_failed": True,
                                        "info": "proxy failed di session Steel (halaman error browser)",
                                        "clicked": False})
                    return selesai({"status": "macet",
                                    "network_error": True,
                                    "info": "halaman error browser sebelum klik (bukan proxy/feedback/blank)",
                                    "clicked": False})
                # Klasifikasi scope dialog/overlay/alert/heading,
                # BUKAN teks penuh, URL sistem saja tanpa query.
                status = _classify_scoped(page, deadline=deadline)
                if status != "ok":
                    return selesai({"status": status,
                                    "info": f"halaman IG: {status} di {_url_path(page.url)[:80]}",
                                    "clicked": False})
                if http_status >= 400:
                    return selesai({"status": "macet",
                                    "http_status": http_status,
                                    "info": f"HTTP {http_status} dari IG sebelum klik (bukan proxy/blank/feedback)",
                                    "clicked": False})
                teks_page = _page_text(page, deadline=deadline)
                if teks_page is None:
                    return selesai({"status": "macet",
                                    "evaluate_error": True,
                                    "info": "evaluate teks halaman gagal sebelum klik (bukan ok/blank/proxy)",
                                    "clicked": False})
                _blank_awal = _is_blank(page, deadline=deadline)
                if (len(teks_page.strip()) < 500 and
                        _is_proxy_teks(teks_page) and
                        _blank_awal is not False):
                    # Teks proxy eksplisit + bukan konten terbukti
                    # (blank True atau main tak terbaca None, mis.
                    # halaman error proxy tanpa <main>).
                    return selesai({"status": "macet",
                                    "proxy_failed": True,
                                    "info": "proxy failed di session Steel (teks error proxy eksplisit)",
                                    "clicked": False})
                if _blank_awal is None:
                    return selesai({"status": "macet",
                                    "evaluate_error": True,
                                    "info": "keadaan konten utama tidak terbaca sebelum klik (bukan blank/proxy)",
                                    "clicked": False})
                # Dialog jinak ditutup (stop/deadline/sinyal dicek
                # di dalam, recheck sesudah tiap dismiss), lalu
                # klasifikasi ULANG di sini juga.
                _dismiss_dialogs(page, account, deadline=deadline)
                status = _classify_scoped(page, deadline=deadline)
                if status != "ok":
                    return selesai({"status": status,
                                    "info": f"sesudah dismiss dialog: {status} di {_url_path(page.url)[:80]}",
                                    "clicked": False})
                _blank_dismiss = _is_blank(page, deadline=deadline)
                if _blank_dismiss is None:
                    return selesai({"status": "macet",
                                    "evaluate_error": True,
                                    "info": "keadaan konten utama tidak terbaca sesudah dismiss dialog (bukan blank)",
                                    "clicked": False})
                if _blank_dismiss:
                    tunggu = min(1500, max(0, sisa_total_ms() - 8000))
                    if tunggu > 0:
                        if not _stop_ok(account):
                            return selesai({"status": "macet",
                                            "stopped": True,
                                            "info": "dihentikan sebelum tunggu render IG",
                                            "clicked": False})
                        page.wait_for_timeout(tunggu)
                    status = _classify_scoped(page, deadline=deadline)
                    if status != "ok":
                        return selesai({"status": status,
                                        "info": f"sesudah tunggu render: {status}",
                                        "clicked": False})
                    _blank_akhir = _is_blank(page, deadline=deadline)
                    if _blank_akhir is None:
                        return selesai({"status": "macet",
                                        "evaluate_error": True,
                                        "info": "keadaan konten utama tidak terbaca sesudah tunggu render (bukan blank)",
                                        "clicked": False})
                    if _blank_akhir:
                        return selesai({"status": "blank_render",
                                        "info": "konten utama IG blank/kosong sebelum klik",
                                        "clicked": False})
                set_timeout(page)
                if not _stop_ok(account):
                    return selesai({"status": "macet", "stopped": True,
                                    "info": "dihentikan sebelum verifikasi login/target",
                                    "clicked": False})
                okv, infov = _verify_login_target(
                    page, account, url, aksi, deadline=deadline)
                if not okv:
                    return selesai({"status": "login" if "login" in infov else "macet",
                                    "info": infov, "clicked": False})
                holder["login_verified"] = True
                if aksi is None:
                    # Gate ok di _finalize_contract: login+UA+egress.
                    return selesai({"status": "ok",
                                    "login_verified": True,
                                    "info": "halaman IG bersih, login terverifikasi indikator kuat",
                                    "clicked": False})
                if not _stop_ok(account):
                    return selesai({"status": "macet", "stopped": True,
                                    "info": "dihentikan tepat sebelum klik",
                                    "clicked": False})
                err_snap = snapshot_berubah()
                if err_snap:
                    return selesai({"status": "macet",
                                    "snapshot_error": True,
                                    "info": err_snap[:240],
                                    "clicked": False})
                if sisa_total_ms() < 8000:
                    return selesai({"status": "macet",
                                    "info": "deadline total session sebelum klik",
                                    "clicked": False})
                account["_click_attempted"] = False
                target = _target_from_url(url, aksi)
                set_timeout(page, 5000)
                try:
                    hasil = (_klik_follow(
                                 page, account, target,
                                 timeout_ms=sisa_ms(5000),
                                 deadline=deadline)
                             if aksi == "follow" else
                             _klik_like(page, account, target,
                                        timeout_ms=sisa_ms(5000),
                                        deadline=deadline))
                except Exception as e:
                    if not account.get("_click_attempted"):
                        return selesai({"status": "macet",
                                        "clicked": False,
                                        "info": f"exception sebelum klik: {type(e).__name__}"})
                    return selesai({"status": "uncertain",
                                    "uncertain": True, "clicked": True,
                                    "info": f"exception saat/sesudah klik, tidak retry: {type(e).__name__}"})
                if not hasil:
                    status = _classify_scoped(page, deadline=deadline)
                    if status != "ok":
                        return selesai({"status": status,
                                        "info": f"sesudah buka target: {status}",
                                        "clicked": False})
                    return selesai({"status": "macet",
                                    "info": f"tombol {aksi} tidak ketemu/ambigu di scope target "
                                            "(target hilang/private/scope tidak unik?)",
                                    "clicked": False})
                tunggu = min(random.randint(2500, 4000),
                             max(0, sisa_total_ms() - 5000))
                if tunggu > 0 and _stop_ok(account):
                    page.wait_for_timeout(tunggu)
                set_timeout(page, 5000)
                # Klasifikasi DULU sesudah klik, baru dismiss dialog
                # jinak, lalu klasifikasi ulang.
                status = _classify_scoped(page, deadline=deadline)
                if status == "ok":
                    _dismiss_dialogs(page, account, deadline=deadline)
                    status = _classify_scoped(page, deadline=deadline)
                if status != "ok":
                    return selesai({"status": status,
                                    "info": f"sesudah {hasil}: {status}",
                                    "clicked": hasil.startswith("klik"),
                                    "uncertain": hasil.startswith("klik")})
                if hasil.startswith("klik") and not _state_sesudah(
                        page, aksi, target, deadline=deadline):
                    return selesai({"status": "uncertain",
                                    "uncertain": True, "clicked": True,
                                    "info": "state sesudah klik tidak terverifikasi di scope target unik, tidak klik ulang"})
                return selesai({"status": "ok", "info": hasil,
                                "clicked": hasil.startswith("klik")})
            finally:
                # Lewat deadline: jangan tambah hang di close lokal,
                # release Steel di finally luar yang mematikan
                # session server-side dalam budget cleanup terbatas.
                if sisa_total_ms() > 5000:
                    try:
                        browser.close()
                    except Exception:
                        pass
    except Exception as e:
        return {"exception": {
                    "type": type(e).__name__,
                    "message": _sanitize_teks(
                        f"{type(e).__name__}: {e}")[:200]},
                "holder": holder,
                "click_attempted": bool(
                    account.get("_click_attempted"))}


def _jalankan(api_key, account, settings, url, aksi=None):
    """Buka url di Steel; aksi None = health check saja.
    Return kontrak eksplisit (lihat _finalize_contract):
    profile_id hanya expected terverifikasi, returned profile
    first-bind hanya returned_profile_id + CAS flag."""
    session = None
    mulai = time.time()
    deadline = mulai + _DEADLINE_TOTAL_S
    kotak = []
    fase = ["create"]
    # Snapshot immutable allowlist data polos: _lock_lost Event,
    # lock, dan _stop_check callable di akun live tidak pernah
    # di-deepcopy/dikirim; stop-check tetap live dari account
    # asli di parent. Data allowlist non-polos/rusak = kontrak
    # macet pra-create, orphan_possible=False, tanpa exception
    # lolos ke engine.
    holder_awal = {"ua_pin": "", "ua_effective": "",
                   "ua_match": False, "profile_id": "",
                   "returned_profile_id": "",
                   "expected_profile_id": "",
                   "profile_first_bind": False,
                   "profile_mismatch": False,
                   "profile_missing": False, "session_id": "",
                   "release_ok": False, "release_unknown": False,
                   "orphan_possible": False,
                   "steel_create_failed": False,
                   "login_verified": False, "egress_ip": "",
                   "egress_country": "", "egress_verified": False,
                   "device_pin": None, "fingerprint": {},
                   "fingerprint_pin": None,
                   "fingerprint_enrollment_candidate": None}
    if not isinstance(account, dict):
        return _finalize_contract(
            {"status": "macet", "snapshot_error": True,
             "info": "snapshot akun bukan dict, session tidak dibuat",
             "clicked": False, "orphan_possible": False,
             "release_unknown": False,
             "steel_create_failed": False, "cost_usd": 0.0},
            holder_awal, aksi=aksi)
    try:
        settings_beku = _snapshot_allowlist(
            settings, _SNAPSHOT_SETTINGS_KEYS)
        account_beku = _snapshot_allowlist(
            account, _SNAPSHOT_ACCOUNT_KEYS)
        expected_awal = _expected_profile(account_beku)
        pin = _fingerprint_pin(account_beku, settings_beku,
                               expected_awal)
        device = ({"width": pin["width"], "height": pin["height"],
                   "dpr": pin["dpr"], "sumber": pin["sumber"]}
                  if pin else None)
        try:
            ua_pin = account_user_agent(account_beku, settings_beku)
        except Exception:
            ua_pin = ""
    except Exception as e:
        return _finalize_contract(
            {"status": "macet", "snapshot_error": True,
             "info": ("snapshot akun/settings tidak valid sebelum "
                      f"create: {type(e).__name__}, session tidak "
                      "dibuat")[:240],
             "clicked": False, "orphan_possible": False,
             "release_unknown": False,
             "steel_create_failed": False, "cost_usd": 0.0},
            holder_awal, aksi=aksi)
    holder = {"ua_pin": ua_pin, "ua_effective": "", "ua_match": False,
              "ua_platform": "", "ua_mobile": None,
              "profile_id": "", "returned_profile_id": "",
              "expected_profile_id": expected_awal
              if _valid_steel_id(expected_awal) else "",
              "profile_bind_allowed": False,
              "profile_requires_engine_cas": False,
              "profile_first_bind": False,
              "profile_mismatch": False, "profile_missing": False,
              "session_id": "", "release_unknown": False,
              "orphan_possible": False, "steel_create_failed": False,
              "login_verified": False,
              "egress_ip": "", "egress_country": "",
              "egress_verified": False,
              "device_pin": ({k: device[k]
                              for k in ("width", "height", "dpr")}
                             if device else None),
              "release_ok": False,
              "fingerprint": {}, "fingerprint_pin": pin,
              "fingerprint_enrollment_candidate": None}
    account["_click_attempted"] = False
    account.pop("_inject_info", None)

    def sisa_ms(cap_ms):
        return _sisa_ms(deadline, cap_ms)

    def sisa_total_ms():
        return _sisa_ms(deadline)

    def set_timeout(page, cap_ms=10000):
        return _set_page_timeout(page, deadline, cap_ms)

    def snapshot_berubah():
        return _snapshot_error(account_beku, settings_beku,
                               account, settings)

    def selesai(d):
        d = dict(d or {})
        d.setdefault("clicked", bool(account.get("_click_attempted")))
        d = _finalize_contract(d, holder, aksi=aksi)
        kotak.append(d)
        return d

    try:
        if sisa_ms(60000) < 5000:
            return selesai({"status": "macet",
                            "info": "deadline total sebelum buat session Steel",
                            "clicked": False})
        if device is None or pin is None:
            return selesai({"status": "macet",
                            "info": "fingerprint pin tersimpan rusak/tidak lengkap, stop sebelum buat session Steel/IG",
                            "clicked": False})
        err_snap = snapshot_berubah()
        if err_snap:
            return selesai({"status": "macet", "snapshot_error": True,
                            "proxy_config_error": True,
                            "info": err_snap[:240], "clicked": False})
        if not _stop_ok(account):
            return selesai({"status": "macet", "stopped": True,
                            "info": "dihentikan tepat sebelum create session Steel",
                            "clicked": False})
        session = create_session(
            api_key, account_beku, settings_beku,
            timeout=sisa_ms(60000) / 1000.0,
            stop_check=lambda: _stop_ok(account))
        fase[0] = "session"
        if not isinstance(session, dict):
            holder["orphan_possible"] = True
            holder["release_unknown"] = True
            session = None
            return selesai({"status": "macet",
                            "info": "respons create session bukan objek, orphan mungkin, tidak retry",
                            "clicked": False})
        # Profile returned: mismatch/missing fail-closed sebelum
        # CDP/IG. First-bind boleh lanjut memakai session ini,
        # tapi profile_id tetap kosong + CAS flag: engine lama
        # tidak auto-bind, engine baru wajib CAS atomik.
        decision = _profile_decision(expected_awal,
                                     session.get("profileId"))
        holder.update({k: decision[k] for k in (
            "profile_id", "returned_profile_id", "expected_profile_id",
            "profile_bind_allowed", "profile_requires_engine_cas",
            "profile_first_bind", "profile_mismatch",
            "profile_missing")})
        profile_id = holder["profile_id"]  # hanya expected terverifikasi
        sid_raw = str(session.get("id") or "")
        if _valid_steel_id(sid_raw):
            holder["session_id"] = sid_raw
        if decision["profile_missing"]:
            return selesai({"status": "macet",
                            "info": "profileId Steel tidak dikembalikan/tidak valid, stop sebelum IG",
                            "clicked": False})
        if decision["profile_mismatch"]:
            return selesai({"status": "macet",
                            "info": "profileId Steel beda profile yang diminta, stop sebelum IG",
                            "clicked": False})
        if not _valid_steel_id(sid_raw):
            # Session id tidak valid = orphan: pakai id websocket
            # hanya untuk release di finally, tetap stop + flag.
            _ws_ok, ws_sid = _websocket_valid(
                session.get("websocketUrl"))
            holder["orphan_possible"] = True
            holder["release_unknown"] = True
            if ws_sid:
                session = dict(session, id=ws_sid)
                holder["session_id"] = ws_sid
            return selesai({"status": "macet",
                            "info": "session id Steel tidak valid, orphan mungkin, stop sebelum IG, tidak retry",
                            "clicked": False})
        ws_ok, ws_sid = _websocket_valid(session.get("websocketUrl"))
        if not ws_ok or ws_sid != sid_raw:
            holder["orphan_possible"] = True
            holder["release_unknown"] = True
            return selesai({"status": "macet",
                            "info": "websocketUrl Steel tidak valid/beda session id, orphan mungkin, stop sebelum IG, tidak retry",
                            "clicked": False})
        if decision["profile_first_bind"]:
            # Pin dihitung ulang deterministik dengan profile
            # returned: session berikutnya (sesudah CAS engine)
            # mengharapkan fingerprint yang sama persis.
            pin = _fingerprint_pin(account_beku, settings_beku,
                                   holder["returned_profile_id"])
            if pin is None:
                return selesai({"status": "macet",
                                "info": "fingerprint pin first-bind rusak, stop sebelum IG",
                                "clicked": False})
            device = {"width": pin["width"], "height": pin["height"],
                      "dpr": pin["dpr"], "sumber": pin["sumber"]}
            holder["fingerprint_pin"] = pin
            holder["device_pin"] = {k: device[k] for k in
                                    ("width", "height", "dpr")}
        err_snap = snapshot_berubah()
        if err_snap:
            return selesai({"status": "macet", "snapshot_error": True,
                            "info": err_snap[:240], "clicked": False})
        if not _stop_ok(account):
            return selesai({"status": "macet", "stopped": True,
                            "info": "dihentikan sebelum connect CDP/IG",
                            "clicked": False})
        cdp_out = _run_cdp_isolated(
            session, account_beku, settings_beku, url, aksi,
            deadline, holder, pin, device, account,
            snapshot_berubah)
        if cdp_out.get("pre_start_error"):
            return selesai({
                "status": "macet", "clicked": False,
                "info": ("subprocess CDP tidak mulai (fail-closed, "
                         "tanpa fallback in-process): " +
                         str(cdp_out["pre_start_error"])[:120])})
        if cdp_out.get("killed") or cdp_out.get("crash_error"):
            # Kill/crash sesudah create: klik tidak diketahui,
            # profile persistence tidak terbukti dari fase ini.
            # Parent tetap release dalam budget-nya; flag orphan/
            # release_unknown preset tidak dibersihkan release
            # sukses, cost maksimum di finally, tidak retry.
            holder["orphan_possible"] = True
            holder["release_unknown"] = True
            account["_click_attempted"] = True
            alasan = str(cdp_out.get("kill_reason") or
                         cdp_out.get("crash_error") or "crash")
            return selesai({
                "status": "uncertain", "uncertain": True,
                "clicked": True,
                "stopped": alasan == "stop",
                "orphan_possible": True,
                "release_unknown": True,
                "steel_create_failed": False,
                "info": ("subprocess CDP dibunuh/crash sesudah "
                         f"create ({alasan[:80]}), hasil tidak "
                         "diketahui, tidak retry")[:240]})
        if cdp_out.get("exception"):
            exc = cdp_out["exception"]
            account["_click_attempted"] = bool(
                cdp_out.get("click_attempted"))
            raise RuntimeError(
                str(exc.get("message") or exc.get("type") or
                    "exception fase CDP")[:200])
        account["_click_attempted"] = bool(
            cdp_out.get("click_attempted"))
        return selesai(cdp_out.get("result") or
                       {"status": "macet", "clicked": False,
                        "info": "hasil subprocess CDP kosong"})
    except ProxyError as e:
        # Proxy wajib mati/belum lengkap = config pra-POST, session
        # tidak dibuat, bukan orphan; rotasi IP tidak memperbaiki.
        return selesai({"status": "macet", "info": str(e),
                        "proxy_failed": False, "proxy_config_error": True,
                        "steel_create_failed": False, "clicked": False})
    except SteelError as e:
        # Kontrak orphan dari create_session diteruskan apa adanya:
        # orphan/malformed = steel_create_failed False, tidak
        # rotasi/retry; session id yang terbaca tetap di-release
        # di finally. 401/403/429 definitif = urusan key Steel.
        if e.session_id and not session:
            session = {"id": e.session_id}
            holder["session_id"] = e.session_id
        if e.returned_profile_id:
            holder["returned_profile_id"] = e.returned_profile_id
            if not expected_awal:
                # Audit saja: gate finalize yang memutuskan CAS,
                # dan jalur error ini tidak pernah lolos gate.
                holder["profile_first_bind"] = True
            elif e.returned_profile_id != expected_awal:
                holder["profile_mismatch"] = True
        holder["orphan_possible"] = bool(e.orphan_possible)
        holder["release_unknown"] = bool(e.release_unknown)
        holder["steel_create_failed"] = bool(e.steel_create_failed)
        d = {"status": "macet", "info": str(e),
             "steel_create_failed": bool(e.steel_create_failed),
             "steel_http_status": e.status_code,
             "orphan_possible": bool(e.orphan_possible),
             "release_unknown": bool(e.release_unknown),
             "stopped": bool(e.stopped),
             "proxy_failed": bool(_is_proxy_teks(str(e)) and
                                  e.status_code not in (401, 402, 403, 429)
                                  and not e.orphan_possible),
             "key_error": e.key_error, "clicked": False}
        return selesai(d)
    except Exception as e:
        teks = _sanitize_teks(f"{type(e).__name__}: {e}")
        if account.get("_click_attempted"):
            return selesai({"status": "uncertain", "uncertain": True,
                            "clicked": True,
                            "info": f"exception sesudah klik, tidak retry: {teks[:140]}"})
        if _is_rate_teks(teks):
            return selesai({"status": "rate_limit", "clicked": False,
                            "info": "HTTP 429 saat buka IG (bukan proxy/blank)"})
        if _is_proxy_teks(teks) and session:
            return selesai({"status": "macet", "proxy_failed": True,
                            "info": teks[:200], "clicked": False})
        d = {"status": "macet", "clicked": False,
             "info": (f"deadline total session/CDP {_DEADLINE_TOTAL_S} detik: "
                      if time.time() >= deadline else
                      "exception sebelum klik: ") + teks[:140]}
        if fase[0] == "create" and not session:
            # Exception tak terduga di fase create: POST bisa saja
            # terkirim, perlakukan orphan (tidak retry/rotasi).
            holder["orphan_possible"] = True
            holder["release_unknown"] = True
            d["orphan_possible"] = True
            d["release_unknown"] = True
            d["steel_create_failed"] = False
        return selesai(d)
    finally:
        # Release budget cleanup sendiri maks 20 detik total.
        # Release gagal = release_unknown + orphan_possible.
        # Flag orphan preset (create malformed) TIDAK dibersihkan
        # oleh release sukses: engine tetap tidak boleh retry.
        rel_ok, credits, rel_status = (False, None, 0)
        if session:
            rel_ok, credits, rel_status = _release_session_status(
                api_key, session.get("id"),
                timeout=_RELEASE_BUDGET_S,
                expected_profile_id=holder.get(
                    "returned_profile_id") or "")
            holder["release_ok"] = bool(rel_ok)
            if credits is None:
                credits = _credits(session)
            if not rel_ok:
                holder["release_unknown"] = True
                holder["orphan_possible"] = True
        if kotak:
            d = kotak[0]
            if session and not rel_ok and rel_status:
                d["release_http_status"] = rel_status
            sid = str((session or {}).get("id") or
                      holder.get("session_id") or "")
            holder["session_id"] = sid if _valid_steel_id(sid) else ""
            durasi = max(0.0, time.time() - mulai)
            orphan = bool(holder.get("orphan_possible") or
                          d.get("orphan_possible") or
                          holder.get("release_unknown") or
                          d.get("release_unknown"))
            if credits is not None:
                cost = _finite_cost(credits)
                if orphan:
                    cost = max(cost, _ORPHAN_COST_USD)
            elif session or orphan:
                # Orphan/release tidak terkonfirmasi ditagih
                # session penuh maksimum (<=5 menit), finite.
                cost = max(round(durasi / 3600 * 0.10, 4),
                           _ORPHAN_COST_USD if orphan else 0.0)
            else:
                cost = 0.0
            d["credits_used"] = credits
            d["cost_usd"] = round(_finite_cost(cost), 4)
            d["cost_estimasi"] = credits is None
            # Finalisasi ulang sesudah release: kontrak eksplisit
            # + gate ok/bind/CAS (release_ok baru diketahui di
            # sini) + cost orphan maksimum finite. Hasil ditulis
            # IN-PLACE ke d: return selesai(...) di cabang mana
            # pun sudah mengikat objek d ini, dict baru di kotak
            # saja akan terbuang dan gate tidak pernah lolos.
            final = _finalize_contract(d, holder, aksi=aksi)
            final["credits_used"] = credits
            final["cost_estimasi"] = credits is None
            if session and not rel_ok and rel_status:
                final["release_http_status"] = rel_status
            d.clear()
            d.update(final)
            kotak[0] = d


def do_action(api_key, account, settings, action, target):
    url = target if action == "like" else \
        f"https://www.instagram.com/{target}/"
    return _jalankan(api_key, account, settings, url, aksi=action)


def health_check(api_key, account, settings):
    return _jalankan(api_key, account, settings,
                     f"https://www.instagram.com/{account['nama']}/",
                     aksi=None)


if __name__ == "__main__" and \
        "--steel-cdp-worker" in sys.argv[1:]:
    raise SystemExit(_cdp_worker_main())

if __name__ == "__main__" and \
        "--steel-transport-worker" in sys.argv[1:]:
    raise SystemExit(_steel_transport_worker_main())

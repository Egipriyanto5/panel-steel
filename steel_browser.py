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
Snapshot proxy/settings dibekukan (deepcopy) di awal _jalankan:
perubahan setting live di tengah tugas tidak mengubah session
yang sedang dibuat. Evaluate klasifikasi yang gagal BUKAN "ok".

Kontrak hasil eksplisit di semua jalur: status/clicked/uncertain/
session_id/profile_id/returned_profile_id/profile_bind_allowed/
profile_requires_engine_cas/release_unknown/orphan_possible/
steel_create_failed/ua_effective/ua_match/login_verified/
egress_ip/egress_country/egress_verified/device_pin/fingerprint/
fingerprint_pin/cost_usd (finite). profile_id HANYA profile
expected yang returned-nya terverifikasi sama; profile baru
(first-bind, expected kosong) hanya keluar sebagai
returned_profile_id dengan profile_bind_allowed=False +
profile_requires_engine_cas=True, supaya engine lama tidak
auto-bind tanpa CAS atomik (cek slot kosong + tidak diklaim akun
lain + simpan fingerprint pin, di bawah lock yang sama).
Create 2xx malformed/non-JSON/websocket/session-id tidak valid =
orphan_possible=release_unknown=True, steel_create_failed=False
(tidak boleh rotasi/retry), cost orphan maksimum finite.
Health/action "ok" hanya bila login_verified=ua_match=
egress_verified=True.
"""
import copy
import hashlib
import ipaddress
import math
import random
import re
import time
from urllib.parse import urlparse

import requests

from engine import STEEL_BASE, ProxyError, account_user_agent, \
    classify_key_error, classify_page, ds_user_id_from_sessionid, \
    steel_payload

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


def _valid_steel_id(v):
    return isinstance(v, str) and bool(_ID_RE.fullmatch(v))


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


def _fingerprint_pin(account, settings=None, profile_id=""):
    """Pin fingerprint lengkap deterministik account/profile/UA,
    atau None bila pin tersimpan rusak/tidak lengkap."""
    a = account or {}
    try:
        ua_pin = account_user_agent(a, settings or {})
    except Exception:
        ua_pin = ""
    nama = str(a.get("nama") or "").strip().lower()
    profile = str(profile_id or _expected_profile(a) or
                  a.get("_steel_key_id") or "")
    seed = f"{nama}|{profile}|{ua_pin}"
    seed_hash = hashlib.sha256(seed.encode()).hexdigest()
    base = _FINGERPRINT_CATALOG[int(seed_hash, 16) %
                                len(_FINGERPRINT_CATALOG)]
    model = base["model"]
    platform_version = base["platform_version"]
    width, height, dpr = base["width"], base["height"], base["dpr"]
    architecture, bitness, sumber = "arm", "64", "katalog"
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
    # Pin tersimpan engine menang, wajib lengkap.
    kandidat = None
    fp = a.get("fingerprint_profiles")
    if isinstance(fp, dict):
        for kunci in (profile, a.get("_steel_key_id") or "",
                      _expected_profile(a)):
            if kunci and isinstance(fp.get(kunci), dict):
                kandidat = fp[kunci]
                break
    if kandidat is None and isinstance(a.get("fingerprint_pin"), dict):
        kandidat = a["fingerprint_pin"]
    if isinstance(kandidat, dict):
        dev = kandidat.get("device") if isinstance(
            kandidat.get("device"), dict) else kandidat
        try:
            width = int(dev.get("width")); height = int(dev.get("height"))
            dpr = float(dev.get("dpr"))
        except (TypeError, ValueError):
            return None
        model = str(kandidat.get("model") or "").strip()
        platform_version = str(kandidat.get("platform_version") or
                               kandidat.get("platformVersion") or "").strip()
        architecture = str(kandidat.get("architecture") or "arm").strip().lower()
        bitness = str(kandidat.get("bitness") or "64").strip()
        sumber = "pin"
        if not model or not platform_version:
            return None
    elif isinstance(a.get("device_pin"), dict):
        # Legacy device_pin saja: device menang, model/pv katalog/UA.
        dev = a["device_pin"]
        try:
            width = int(dev.get("width")); height = int(dev.get("height"))
            dpr = float(dev.get("dpr"))
        except (TypeError, ValueError):
            return None
        sumber = "pin"
    if len(model) < 2 or model.upper() == "K":
        return None
    m_pv = re.fullmatch(r"(\d+)\.(\d+)\.(\d+)", platform_version)
    if not m_pv or not (10 <= int(m_pv.group(1)) <= 20):
        return None
    if not _device_valid(width, height, dpr):
        return None
    if architecture not in ("arm", "arm64", "aarch64") or bitness != "64":
        return None
    m_chrome = re.search(r"Chrome/(\d+)", ua_pin)
    return {
        "model": model, "platform_version": platform_version,
        "platform": "Android", "mobile": True,
        "architecture": architecture, "bitness": bitness,
        "width": width, "height": height, "dpr": dpr,
        "device": {"width": width, "height": height, "dpr": dpr},
        "ua_pin": ua_pin,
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
const seg = href => {
  try {
    return new URL(href, location.href).pathname.split('/').filter(Boolean);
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


def _timeout_total(budget_s, maks_s):
    """(connect, read) requests yang JUMLAHNYA <= budget.
    timeout float tunggal di requests berlaku per fase
    (connect lalu read), jadi total bisa 2x budget/deadline."""
    total = max(1.0, min(float(maks_s), float(budget_s or maks_s)))
    connect = max(0.5, min(5.0, total / 3.0))
    return (connect, max(0.5, total - connect))


def _websocket_valid(ws):
    """(ok, session_id_dari_path): ws/wss + host, tanpa spasi/
    kontrol. Path /sessions/<id> kalau ada wajib id valid."""
    ws = str(ws or "")
    if not ws or any(ord(c) <= 32 or ord(c) == 127 for c in ws):
        return False, ""
    try:
        p = urlparse(ws)
    except Exception:
        return False, ""
    if p.scheme not in ("ws", "wss") or not p.netloc or not p.hostname:
        return False, ""
    m = re.search(r"/sessions/([A-Za-z0-9_-]{4,80})(?:[/?#]|$)", ws)
    return True, (m.group(1) if m else "")


def create_session(api_key, account, settings, timeout=60,
                   stop_check=None):
    """POST create Steel. Kegagalan pra-POST (API key kosong,
    stop, payload/snapshot tidak valid) BUKAN orphan. Sesudah
    POST terkirim, respons ambigu apa pun (network, 408/5xx/3xx,
    2xx malformed/non-JSON/websocket tidak valid/session id
    tidak valid/beda websocket) = orphan_possible +
    release_unknown, steel_create_failed=False, tanpa retry."""
    if not str(api_key or "").strip():
        raise SteelError("API key Steel belum diisi di Setting",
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
    # Payload wajib terikat snapshot akun ini: profile/UA/proxy
    # tidak boleh menyimpang dari yang diminta akun beku.
    expected = _expected_profile(account)
    if str(payload.get("profileId") or "") != expected:
        raise SteelError("payload Steel profileId beda profile snapshot, "
                         "session tidak dibuat", steel_create_failed=False)
    if payload.get("persistProfile") is not True or \
            not str(payload.get("userAgent") or "") or \
            not str(payload.get("proxyUrl") or ""):
        raise SteelError("payload Steel tidak lengkap sebelum POST, "
                         "session tidak dibuat", steel_create_failed=False)
    # Cap timeout session di sisi browser (orphan maksimum 5 mnt),
    # apa pun yang payload engine minta.
    try:
        payload["timeout"] = min(int(payload.get("timeout") or
                                     _STEEL_TIMEOUT_MS_MAKS),
                                 _STEEL_TIMEOUT_MS_MAKS)
    except (TypeError, ValueError):
        payload["timeout"] = _STEEL_TIMEOUT_MS_MAKS
    if not _stop_ok(stop_check):
        raise SteelError("dihentikan tepat sebelum create session Steel",
                         steel_create_failed=False, stopped=True)
    try:
        r = requests.post(
            STEEL_BASE + "/v1/sessions",
            headers={"Steel-Api-Key": api_key,
                     "Content-Type": "application/json"},
            json=payload,
            timeout=_timeout_total(timeout, 60))
    except Exception as e:
        # POST bisa sudah sampai server: orphan, jangan retry/rotasi.
        raise SteelError(
            f"create session Steel tidak terkonfirmasi: {type(e).__name__}",
            0, orphan_possible=True, release_unknown=True,
            steel_create_failed=False) from None
    try:
        status = int(r.status_code)
    except Exception:
        status = 0
    data = None
    json_ok = True
    try:
        data = r.json()
    except Exception:
        json_ok = False
    if not isinstance(data, dict):
        json_ok = False
        data = {}
    session_id = str(data.get("id") or "") if _valid_steel_id(
        str(data.get("id") or "")) else ""
    returned = str(data.get("profileId") or "") if _valid_steel_id(
        str(data.get("profileId") or "")) else ""
    ws = str(data.get("websocketUrl") or "")
    ws_ok, ws_session_id = _websocket_valid(ws)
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
    if ws_session_id and session_id and ws_session_id != session_id:
        masalah.append("session id beda websocketUrl")
    if masalah:
        raise SteelError(
            "create session Steel malformed: " + "; ".join(masalah),
            status, orphan_possible=True, release_unknown=True,
            steel_create_failed=False,
            session_id=session_id or ws_session_id,
            returned_profile_id=returned)
    return data


def _release_session_status(api_key, session_id, timeout=20):
    """(ok, credits, http_status): release sukses TANPA field
    credits tetap ok (bukan release_unknown palsu yang menahan
    penyimpanan profile). Retry 1x hanya untuk network/5xx/429;
    401/403/404 tidak di-retry dan ok=False (profile persistence
    tidak terbukti). timeout = budget total cleanup, dicek
    sebelum tiap percobaan, timeout requests eksplisit."""
    sid = str(session_id or "")
    if not _valid_steel_id(sid) or not str(api_key or "").strip():
        return False, None, 0
    batas = time.time() + max(1.0, min(20.0, float(timeout or 20)))
    status = 0
    for percobaan in range(2):
        sisa = batas - time.time()
        if sisa <= 0:
            break
        if percobaan:
            # Backoff kecil di dalam budget yang sama, bukan retry
            # membabi buta ke endpoint yang baru saja 429/5xx.
            jeda = min(2.0, max(0.0, sisa - 2.0))
            if jeda > 0:
                time.sleep(jeda)
            sisa = batas - time.time()
            if sisa <= 0:
                break
        try:
            r = requests.post(f"{STEEL_BASE}/v1/sessions/{sid}/release",
                              headers={"Steel-Api-Key": api_key},
                              timeout=_timeout_total(sisa, 15))
            status = int(r.status_code)
            if status < 400:
                try:
                    return True, _credits(r.json()), status
                except Exception:
                    return True, None, status
            if status not in (408, 429) and status < 500:
                break
        except Exception:
            status = 0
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


_PROXY_EKSPLISIT = re.compile(
    r"err_(proxy|tunnel)\w*|407\s+proxy|proxy\s+authentication"
    r"|proxy.{0,30}(connection\s+(failed|refused|closed|timed?\s*out)"
    r"|connect\s+(failed|refused)|tunnel\s+failed|refused\s+the\s+connection)"
    r"|socks.{0,30}(connection\s+failed|handshake\s+failed|refused)",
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
    if d.pop("_deadline_habis", False):
        alasan.append("deadline total sebelum readback fingerprint")
    if pin is None:
        alasan.append("fingerprint pin tersimpan rusak/tidak lengkap")
    if not d.get("ua") or d.get("ua") != mau:
        alasan.append("userAgent tidak sama pin")
    if d.get("platform") != "Android":
        alasan.append("userAgentData.platform bukan Android")
    if d.get("mobile") is not True:
        alasan.append("userAgentData.mobile bukan true")
    m = re.search(r"Chrome/(\d+)", mau)
    major = m.group(1) if m else ""
    if not major:
        alasan.append("pin UA tanpa versi Chrome")
    # Pin reduced UA Chrome Android: "Android 10; K" — model asli
    # dan platformVersion asli hanya ada di client-hints. Pin
    # non-reduced (Android 13; SM-...) wajib cocok persis dengan
    # hints. Dua-duanya fail-closed, tidak ada yang boleh hilang.
    m_android = re.search(r"Android\s+(\d+)(?:\.\d+)?\s*;\s*([^;)]+)", mau)
    android_pin = int(m_android.group(1)) if m_android else 0
    model_pin = m_android.group(2).strip() if m_android else ""
    if not m_android or android_pin < 10 or not model_pin:
        alasan.append("pin UA Android/model tidak terbaca")
    brands = d.get("brands")
    if not isinstance(brands, list) or not brands:
        alasan.append("client hints brands kosong")
    else:
        per_brand = {str(b.get("brand") or ""): str(b.get("version") or "")
                     for b in brands if isinstance(b, dict)}
        for nama_brand in ("Chromium", "Google Chrome"):
            if per_brand.get(nama_brand, "").split(".")[0] != major:
                alasan.append(
                    f"client hints brand {nama_brand} hilang/versi beda pin")
    hi = d.get("hi")
    if not isinstance(hi, dict) or d.get("hi_err"):
        alasan.append("client hints high-entropy tidak terbaca")
    else:
        for kunci in ("platform", "mobile", "model", "platformVersion",
                      "architecture", "bitness", "uaFullVersion",
                      "fullVersionList"):
            if kunci not in hi or hi.get(kunci) in (None, "", []):
                alasan.append(f"client hints {kunci} hilang")
        if hi.get("platform") != "Android":
            alasan.append("client hints platform bukan Android")
        if hi.get("mobile") is not True:
            alasan.append("client hints mobile bukan true")
        arch = str(hi.get("architecture") or "").lower()
        if arch not in ("arm", "arm64", "aarch64"):
            alasan.append("client hints architecture bukan arm/arm64")
        elif pin is not None and arch != pin["architecture"]:
            alasan.append("client hints architecture beda fingerprint pin")
        # Chrome Android modern (pin Chrome sekarang) 64-bit;
        # bitness 32/hilang tidak konsisten dengan pin ini.
        if str(hi.get("bitness") or "") != "64":
            alasan.append("client hints bitness bukan 64")
        elif pin is not None and str(hi.get("bitness")) != pin["bitness"]:
            alasan.append("client hints bitness beda fingerprint pin")
        model = str(hi.get("model") or "").strip()
        norm = lambda s: re.sub(r"[^a-z0-9]", "", s.lower())
        if len(model) < 2 or model.upper() == "K":
            alasan.append("client hints model kosong/placeholder K")
        elif model_pin and model_pin.upper() != "K" and \
                norm(model) != norm(model_pin):
            alasan.append("client hints model beda model pin UA")
        elif pin is not None and norm(model) != norm(pin["model"]):
            alasan.append("client hints model beda fingerprint pin "
                          "account/profile/UA")
        pv = str(hi.get("platformVersion") or "").strip()
        m_pv = re.fullmatch(r"(\d+)\.(\d+)\.(\d+)", pv)
        if not m_pv or not (10 <= int(m_pv.group(1)) <= 20):
            alasan.append("client hints platformVersion tidak valid")
        elif android_pin > 10 and int(m_pv.group(1)) != android_pin:
            alasan.append("client hints platformVersion beda Android pin")
        elif pin is not None and pv != pin["platform_version"]:
            alasan.append("client hints platformVersion beda fingerprint "
                          "pin account/profile/UA")
        full = str(hi.get("uaFullVersion") or "")
        if not re.fullmatch(r"\d+\.\d+\.\d+\.\d+", full) or \
                full.split(".")[0] != major:
            alasan.append("client hints uaFullVersion tidak cocok pin")
        fvl = hi.get("fullVersionList")
        if not isinstance(fvl, list) or not fvl:
            alasan.append("client hints fullVersionList hilang")
        else:
            per_full = {str(b.get("brand") or ""):
                        str(b.get("version") or "")
                        for b in fvl if isinstance(b, dict)}
            for nama_brand in ("Chromium", "Google Chrome"):
                v = per_full.get(nama_brand, "")
                if v != full or not re.fullmatch(r"\d+\.\d+\.\d+\.\d+", v):
                    alasan.append(
                        f"client hints fullVersionList {nama_brand} "
                        "hilang/beda uaFullVersion")
    navp = str(d.get("nav_platform") or "")
    if not (navp.startswith("Linux") and
            any(x in navp.lower()
                for x in ("armv8", "arm64", "aarch64"))):
        alasan.append("navigator.platform bukan Linux arm64")
    if d.get("vendor") != "Google Inc.":
        alasan.append("navigator.vendor bukan Google Inc.")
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
        alasan.append("device emulasi beda fingerprint pin")
    if (w, h) != (mau_device["width"], mau_device["height"]):
        alasan.append(f"viewport {w}x{h} bukan pin device akun "
                      f"{mau_device['width']}x{mau_device['height']}")
    # Screen wajib sama viewport yang diemulasi (bukan screen
    # desktop yang viewport-nya saja dikecilkan), portrait, dan
    # avail konsisten dengan screen.
    if not (abs(sw - w) <= 2 and abs(sh - h) <= 2 and sh > sw):
        alasan.append(f"screen {sw}x{sh} tidak sama viewport portrait")
    if not (abs(aw - sw) <= 2 and 0 < ah <= sh + 2 and ah >= sh - 160):
        alasan.append(f"screen avail {aw}x{ah} tidak konsisten")
    if not str(d.get("orientation") or "").startswith("portrait"):
        alasan.append("screen orientation bukan portrait")
    if touch <= 0:
        alasan.append("maxTouchPoints 0")
    if d.get("coarse") is not True:
        alasan.append("pointer bukan coarse")
    if d.get("hover_none") is not True:
        alasan.append("hover bukan none (bukan sentuh mobile)")
    # DPR wajib sama pin device akun (bukan sekadar rentang):
    # DPR 1 = desktop/emulator polos untuk viewport ini.
    if abs(dpr - float(mau_device["dpr"])) > 0.01:
        alasan.append(f"devicePixelRatio {dpr} bukan pin device "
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
        "architecture": str(hi.get("architecture") or "")[:20],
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
    """Semua kandidat seenFull (di viewport penuh, tidak
    ter-occlusion), stop+deadline dicek tiap kandidat."""
    if not _stop_ok(stop_check) or not _deadline_ok(deadline):
        return []
    try:
        n = min(int(loc.count()), cap)
    except Exception:
        return []
    out = []
    for i in range(n):
        if not _stop_ok(stop_check) or not _deadline_ok(deadline):
            break
        cand = loc.nth(i)
        if _loc_seen(cand, full=True, scroll=scroll, deadline=deadline):
            out.append(cand)
    return out


def _first_visible(loc, cap=20, scroll=False, deadline=None):
    """Kandidat pertama yang seenFull — bukan .first buta, bukan
    elemen di bawah fold/di balik dialog yang is_visible-nya
    tetap true. Hanya untuk cek state, bukan klik ambigu."""
    kandidat = _visible_candidates(loc, cap=cap, scroll=scroll,
                                   deadline=deadline)
    return kandidat[0] if kandidat else None


def _unique_visible(loc, cap=20, scroll=False, deadline=None,
                    stop_check=None):
    """Kandidat klik wajib tepat satu yang seenFull; 0 atau >1
    (ambigu, mis. Like komentar vs Like post) = None."""
    kandidat = _visible_candidates(loc, cap=cap, scroll=scroll,
                                   deadline=deadline,
                                   stop_check=stop_check)
    return kandidat[0] if len(kandidat) == 1 else None


def _visible(loc, deadline=None):
    return _first_visible(loc, deadline=deadline) is not None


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
            n = min(int(btns.count()), 10)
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
    tidak cukup). article: link /p|reel|tv/<code>/ visible
    (shortcode case-sensitive) di dalam article itu.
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
          const matched = [...document.querySelectorAll(kind)]
            .filter(seen).filter(el => {
              if (kind === 'header') {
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
              return [...el.querySelectorAll('a[href]')].some(a => {
                const s = seg(a.getAttribute('href'));
                const kode = (s.length >= 2 &&
                      ['p','reel','reels','tv'].includes(s[0].toLowerCase()) &&
                      s[1] === target) ||
                    (s.length >= 3 &&
                      ['p','reel','reels','tv'].includes(s[1].toLowerCase()) &&
                      s[2] === target);
                if (!kode) return false;
                // Media bisa tertutup UI player (tombol play) yang
                // bukan turunan link: ikatan identitas cukup
                // vis+di viewport, article-nya sendiri wajib seen
                // dan ikon Like wajib seenFull sebelum klik.
                return (vis(a) && inv(a)) ||
                       [...a.querySelectorAll('img,video')]
                         .some(x => vis(x) && inv(x));
              });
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


def _klik_follow(page, account=None, target="", timeout_ms=5000,
                 deadline=None):
    if not _stop_ok(account) or not _deadline_ok(deadline):
        return None
    scope = _scope(page, "header", target, deadline=deadline)
    if scope is None:
        return None
    for teks in ("Following", "Requested", "Mengikuti", "Diminta",
                 f"Following {target}", f"Requested {target}"):
        if not _stop_ok(account) or not _deadline_ok(deadline):
            return None
        if _visible(scope.get_by_role("button", name=teks, exact=True),
                    deadline=deadline):
            return "sudah follow"
    for teks in ("Follow", "Follow Back", "Ikuti", "Ikuti Balik",
                 f"Follow {target}", f"Follow Back {target}"):
        if not _stop_ok(account) or not _deadline_ok(deadline):
            return None
        btn = _unique_visible(
            scope.get_by_role("button", name=teks, exact=True),
            scroll=True, deadline=deadline, stop_check=account)
        if btn is not None:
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
    for label in ("Unlike", "Batal Suka"):
        if not _stop_ok(account) or not _deadline_ok(deadline):
            return None
        if _visible(scope.locator(f'svg[aria-label="{label}"]'),
                    deadline=deadline):
            return "sudah like"
    for label in ("Like", "Suka"):
        if not _stop_ok(account) or not _deadline_ok(deadline):
            return None
        ikon = _unique_visible(
            scope.locator(f'svg[aria-label="{label}"]'),
            scroll=True, deadline=deadline, stop_check=account)
        if ikon is not None:
            if _classify_scoped(page, deadline=deadline) != "ok":
                return None
            if not _stop_ok(account) or not _deadline_ok(deadline):
                return None
            if not _loc_seen(ikon, full=True, scroll=True,
                             deadline=deadline):
                return None
            if not _stop_ok(account) or not _deadline_ok(deadline):
                return None
            if account is not None:
                account["_click_attempted"] = True
            ikon.click(timeout=max(1, min(int(timeout_ms),
                                          _sisa_ms(deadline))))
            return "klik like"
    return None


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
    None = tidak terbaca (fail-closed sebagai blank)."""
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
    return d if isinstance(d, dict) else None


def _is_blank(page, deadline=None):
    """Blank = konten utama kosong, bukan sekadar teks body pendek:
    nav/footer saja tidak menyelamatkan main yang kosong/spinner."""
    st = _main_state(page, deadline=deadline)
    if st is None or not st.get("main_vis"):
        # Tanpa main yang seen (halaman login/suspend sudah
        # terklasifikasi sebelum cek ini) = blank, teks nav/footer
        # tidak menyelamatkan.
        return True
    konten = bool(int(st.get("media") or 0) or int(st.get("tombol") or 0))
    if st.get("spinner") and not konten:
        return True
    return int(st.get("teks") or 0) < 20 and not konten


def _state_sesudah(page, aksi, target="", deadline=None):
    labels = ("Following", "Requested", "Mengikuti", "Diminta") \
        if aksi == "follow" else ("Unlike", "Batal Suka")
    # Scope diikat ulang ke target: node bisa diganti IG sesudah klik,
    # dan state di header/article lain tidak membuktikan apa-apa.
    scope = _scope(page, "header" if aksi == "follow" else "article",
                   target, deadline=deadline)
    if scope is None:
        return False
    for teks in labels:
        loc = (scope.get_by_role("button", name=teks, exact=True)
               if aksi == "follow"
               else scope.locator(f'svg[aria-label="{teks}"]'))
        if _visible(loc, deadline=deadline):
            return True
    return False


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
        try:
            int(a.get("_proxy_salt_snapshot"))
        except (TypeError, ValueError):
            return "snapshot salt proxy tidak valid, session tidak dibuat"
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
    if a.get("_ua_snapshot"):
        try:
            ua_pin = account_user_agent(a, s)
        except Exception:
            ua_pin = ""
        if ua_pin != a.get("_ua_snapshot"):
            return ("snapshot UA tidak terikat pin akun/profile/key, "
                    "session dibatalkan")
    if live_account is not None:
        for kunci in ("_proxy_snapshot", "_proxy_salt_snapshot",
                      "_ua_snapshot", "_egress_proof", "steel_profiles",
                      "steel_profile_id", "steel_profile_key_id",
                      "ua_profiles", "user_agent", "_steel_key_id",
                      "fingerprint_profiles", "fingerprint_pin",
                      "device_pin"):
            if copy.deepcopy(live_account.get(kunci)) != \
                    copy.deepcopy(a.get(kunci)):
                return (f"snapshot akun berubah di tengah tugas "
                        f"({kunci}), stop fail-closed")
    if live_settings is not None:
        for kunci in ("proxy_on", "proxy_host", "proxy_port",
                      "proxy_user", "proxy_pass", "user_agent"):
            if kunci in live_settings or kunci in s:
                if copy.deepcopy(live_settings.get(kunci)) != \
                        copy.deepcopy(s.get(kunci)):
                    return ("settings live berubah dari snapshot tugas "
                            f"({kunci}), stop fail-closed")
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
    if not re.fullmatch(r"[A-Z]{2}", negara):
        return False, "", "", ("expected egress negara kosong/tidak "
                               "valid, stop sebelum IG")
    try:
        salt_proof = int(proof.get("salt"))
        salt_snap = int(a.get("_proxy_salt_snapshot"))
    except (TypeError, ValueError):
        return False, "", "", ("salt bukti egress hilang, stop sebelum IG")
    if salt_proof != salt_snap:
        return False, "", "", ("salt bukti egress beda snapshot tugas, "
                               "stop sebelum IG")
    # Catatan proxy_ip akun wajib sama proof + salt sama.
    try:
        ip_akun = str(ipaddress.ip_address(
            str(a.get("proxy_ip") or "").strip()))
        salt_akun = int(a.get("proxy_ip_salt"))
    except (TypeError, ValueError):
        return False, "", "", ("expected egress akun kosong/salt hilang, "
                               "stop sebelum IG")
    if ip_akun != ip or salt_akun != salt_snap or \
            str(a.get("proxy_country") or "").strip().upper() != negara:
        return False, "", "", ("expected egress akun beda bukti/salt "
                               "snapshot, stop sebelum IG")
    host, port = _proxy_host_port_local(snap)
    try:
        port_proof = int(proof.get("port"))
    except (TypeError, ValueError):
        port_proof = 0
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
        if ip and len(negara) == 2:
            break
    if not ip or len(negara) != 2:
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
    if not ip or not re.fullmatch(r"[A-Z]{2}", negara or ""):
        return False, ip, negara, ("egress Steel tidak terbukti "
                                   "(IP/negara dari dalam session kosong)")
    if ip != mau_ip:
        return False, ip, negara, (f"egress Steel {ip} beda IP expected "
                                   f"{mau_ip} snapshot, stop sebelum IG")
    if negara != mau_negara:
        return False, ip, negara, (f"egress Steel negara {negara} beda "
                                   f"expected {mau_negara}, stop sebelum IG")
    return True, ip, negara, "egress Steel terbukti dari dalam session"


def _finalize_contract(d, holder, aksi=None):
    """Kontrak hasil eksplisit + gate ok, murni/testable.
    Holder otoritatif untuk profile/session/UA/egress supaya
    cabang mana pun tidak membocorkan returned profile sebagai
    profile_id bindable. Ok hanya login+UA+egress terverifikasi."""
    d = dict(d or {})
    h = holder or {}
    if d.get("status") == "evaluate_error":
        d["status"] = "macet"
        d["evaluate_error"] = True
        d["info"] = (str(d.get("info") or "") +
                     " (evaluate klasifikasi gagal, bukan ok)")[:240]
    d["status"] = str(d.get("status") or "macet")
    d["clicked"] = bool(d.get("clicked"))
    d["uncertain"] = bool(d.get("uncertain") or
                          d["status"] == "uncertain")
    if d["status"] == "uncertain":
        d["uncertain"] = True
    d["profile_id"] = h.get("profile_id") or ""
    d["returned_profile_id"] = h.get("returned_profile_id") or \
        d.get("returned_profile_id") or ""
    d["expected_profile_id"] = h.get("expected_profile_id") or ""
    d["profile_bind_allowed"] = bool(h.get("profile_bind_allowed"))
    d["profile_requires_engine_cas"] = bool(
        h.get("profile_requires_engine_cas"))
    d["profile_first_bind"] = bool(h.get("profile_first_bind"))
    if h.get("profile_mismatch"):
        d["profile_mismatch"] = True
    if h.get("profile_missing"):
        d["profile_missing"] = True
    sid = h.get("session_id") or d.get("session_id") or ""
    d["session_id"] = sid if _valid_steel_id(str(sid)) else ""
    d["orphan_possible"] = bool(h.get("orphan_possible") or
                                d.get("orphan_possible"))
    d["release_unknown"] = bool(h.get("release_unknown") or
                                d.get("release_unknown") or
                                d["orphan_possible"])
    d["steel_create_failed"] = bool(
        d.get("steel_create_failed") or h.get("steel_create_failed")) \
        and not d["orphan_possible"]
    d["ua_pin"] = h.get("ua_pin") or d.get("ua_pin") or ""
    d["user_agent"] = d["ua_pin"]
    d["ua_effective"] = h.get("ua_effective") or \
        d.get("ua_effective") or ""
    d["ua_match"] = (h.get("ua_match") is True) or \
        (d.get("ua_match") is True and h.get("ua_match") is not False
         and bool(d["ua_effective"]))
    if h.get("ua_platform"):
        d.setdefault("ua_platform", h["ua_platform"])
    if h.get("ua_mobile") is not None:
        d.setdefault("ua_mobile", h["ua_mobile"])
    d["login_verified"] = bool(h.get("login_verified") is True or
                               d.get("login_verified") is True)
    d["egress_ip"] = h.get("egress_ip") or d.get("egress_ip") or ""
    d["egress_country"] = h.get("egress_country") or \
        d.get("egress_country") or ""
    d["egress_verified"] = bool(
        (h.get("egress_verified") is True or
         d.get("egress_verified") is True) and
        d["egress_ip"] and d["egress_country"])
    d["device_pin"] = h.get("device_pin") or d.get("device_pin")
    d["fingerprint"] = h.get("fingerprint") or d.get("fingerprint") or {}
    d["fingerprint_pin"] = h.get("fingerprint_pin") or \
        d.get("fingerprint_pin")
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
    if d["status"] == "ok" and not (
            d["login_verified"] and d["ua_match"] and
            d["egress_verified"]):
        # Health/action ok tidak pernah keluar tanpa tiga bukti.
        d["status"] = "uncertain" if d["clicked"] else "macet"
        d["uncertain"] = bool(d["clicked"])
        d["info"] = (str(d.get("info") or "") +
                     " (gate ok gagal: login/UA/egress belum "
                     "semuanya terverifikasi)")[:240]
    return d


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
    # Snapshot immutable: settings + field akun dibekukan sekarang
    # (deepcopy, callable stop-check tetap live dari account asli).
    # Payload/UA/profile/egress memakai beku ini, bukan live;
    # live yang berubah dari beku = stop fail-closed.
    settings_beku = copy.deepcopy(settings or {})
    account_beku = {k: copy.deepcopy(v) for k, v in (account or {}).items()
                    if not callable(v)}
    expected_awal = _expected_profile(account_beku)
    pin = _fingerprint_pin(account_beku, settings_beku, expected_awal)
    device = ({"width": pin["width"], "height": pin["height"],
               "dpr": pin["dpr"], "sumber": pin["sumber"]}
              if pin else None)
    try:
        ua_pin = account_user_agent(account_beku, settings_beku)
    except Exception:
        ua_pin = ""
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
              "fingerprint": {}, "fingerprint_pin": pin}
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
        if not ws_ok or (ws_sid and ws_sid != sid_raw):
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
                # Cookie inject HANYA sesudah readback+egress lolos.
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
                if (len(teks_page.strip()) < 500 and
                        _is_proxy_teks(teks_page) and
                        _is_blank(page, deadline=deadline)):
                    return selesai({"status": "macet",
                                    "proxy_failed": True,
                                    "info": "proxy failed di session Steel (teks error proxy eksplisit)",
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
                if _is_blank(page, deadline=deadline):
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
                    if _is_blank(page, deadline=deadline):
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
                holder["profile_first_bind"] = True
                holder["profile_requires_engine_cas"] = True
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
                api_key, session.get("id"), timeout=20)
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
            # + gate ok + cost orphan maksimum finite.
            kotak[0] = _finalize_contract(d, holder, aksi=aksi)
            kotak[0]["credits_used"] = credits
            kotak[0]["cost_estimasi"] = credits is None
            if session and not rel_ok and rel_status:
                kotak[0]["release_http_status"] = rel_status


def do_action(api_key, account, settings, action, target):
    url = target if action == "like" else \
        f"https://www.instagram.com/{target}/"
    return _jalankan(api_key, account, settings, url, aksi=action)


def health_check(api_key, account, settings):
    return _jalankan(api_key, account, settings,
                     f"https://www.instagram.com/{account['nama']}/",
                     aksi=None)

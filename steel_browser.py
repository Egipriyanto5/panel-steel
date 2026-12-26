"""Aksi IG lewat Steel cloud browser — fokus: timeout koneksi.

Masalah versi sebelum audit: koneksi browser kadang timeout dan
tidak jelas timeout di tahap apa, lalu aksi dianggap macet.

Perbaikan di sini (sederhana, tidak lebih):
- timeout eksplisit per tahap: create session, connect CDP, goto,
  tunggu tombol, klik
- retry maks 2x (total 3 percobaan) dengan backoff HANYA kalau
  timeout/error koneksi terjadi SEBELUM klik (create/connect/goto/
  tunggu tombol). Klik yang sudah dicoba dan hasilnya tidak pasti
  (uncertain) TIDAK PERNAH di-retry / diklik ulang.
- session dipakai ulang IDLE antar tugas per akun maks 12 menit
  (keputusan Egi: jeda follow 2 menit, cap 10/jam selesai ~20
  menit; tidak bikin session baru tiap tugas = lebih sedikit
  create-session/Too many requests). Session dilepas kalau umur
  >12 menit, idle >4 menit (cap/istirahat panjang tidak bakar
  kredit), status buruk (login/suspend/feedback/429/proxy gagal/
  blank/timeout/klik uncertain), STOP akun, atau proxy/sessionid/
  API key berubah. Idle tetap dihitung Steel $0,10/jam.
- goto TIDAK menunggu full load/domcontentloaded (wait_until=commit,
  timeout pendek): IG sering nyangkut di splash >1 menit lewat proxy
  lambat. Sesudah commit langsung poll tombol/status; splash/blank
  >15 detik = timeout sebelum klik, retry session baru (IP rotate berganti)
  (proxy_salt naik), bukan IP lambat yang sama.
- log/info jelas: "timeout di tahap goto (percobaan 2/3)" dsb
- klasifikasi sederhana: blank/login/challenge(suspend)/feedback/
  proxy_failed/rate_limit
- profile Steel per akun dipakai ulang (tetap): full cookie IG
  di-inject SEKALI per profile, sesi berikutnya cookie profile
  dipakai apa adanya — sessionid tidak di-reinject tiap sesi
  (inject lagi hanya profile baru/kosong/cookie berubah), proxy rotate
  kalau diisi, UA per akun konsisten (CDP override, best-effort)
- creditsUsed dari respons release (kalau Steel mengirimnya)
  dikembalikan untuk tab Biaya Steel; kalau tidak ada, 0.
"""
import concurrent.futures
import hashlib
import random
import re
import threading
import time

import requests

from engine import DATA_DIR, STEEL_BASE, classify_page, \
    classify_proxy_error, ds_user_id_from_sessionid, ig_cookies, \
    ig_cookie_fingerprint, proxy_missing, redact_secret, steel_key_id, steel_payload

# timeout per tahap (detik, kecuali klik/tunggu dalam ms untuk Playwright)
T_CREATE = (10, 30)      # requests (connect, read)
T_RELEASE = (5, 15)
T_CDP_MS = 30_000        # connect_over_cdp
T_GOTO_MS = 20_000       # page.goto wait_until=commit (BUKAN full load)
T_SPLASH_MS = 15_000     # splash/blank IG sesudah commit -> retry IP baru
T_TUNGGU_MS = 15_000     # tunggu tombol Follow/Like muncul
T_KLIK_MS = 15_000       # klik tombol (setting klik_timeout_ms)
RETRY_MAKS = 2           # retry sesudah percobaan pertama
BACKOFF = (2, 5)         # detik antar retry (IP rotate berganti)
REUSE_MAKS_DETIK = 12 * 60   # umur maks session idle dipakai ulang
REUSE_IDLE_DETIK = 4 * 60    # idle tanpa tugas > ini = lepas session
# Status yang session-nya TIDAK boleh dipakai ulang.
_STATUS_LEPAS = {"login", "suspend", "feedback", "rate_limit", "macet",
                 "please_wait", "proxy_failed", "blank", "timeout"}


class SteelError(Exception):
    """Error Steel yang bukan timeout koneksi (mis. API key salah)."""


class StageTimeout(Exception):
    """Timeout/error koneksi SEBELUM klik — aman di-retry."""
    def __init__(self, stage, detail=""):
        super().__init__(f"timeout di tahap {stage}"
                         + (f": {detail}" if detail else ""))
        self.stage = stage


class ClickUncertain(Exception):
    """Klik sudah dicoba, hasil tidak pasti — JANGAN retry."""


class TargetUnavailable(Exception):
    """Target private/tidak ditemukan; klik belum terjadi."""
    def __init__(self, status, info):
        super().__init__(info)
        self.status = status


def _is_timeout_error(e):
    nama = type(e).__name__.lower()
    teks = str(e).lower()
    return ("timeout" in nama or "timed out" in teks
            or "timeout" in teks or "connection" in nama
            or "econnreset" in teks or "socket" in teks)


def _profile_expired(pesan):
    t = str(pesan or "").lower()
    return ("profile" in t and ("not found" in t or "expired" in t
            or "different organization" in t or "does not exist" in t))


def _key_habis_pesan(pesan, status_code=0):
    """kredit|penuh|'' — key ini tidak bisa bikin session lagi."""
    t = str(pesan or "").lower()
    if status_code == 402 or any(x in t for x in (
            "insufficient", "out of credit", "no credit", "credit",
            "balance", "billing", "payment required", "quota")):
        return "kredit"
    if status_code == 429 or any(x in t for x in (
            "concurren", "too many session", "session limit",
            "maximum session", "browser limit", "too many request")):
        return "penuh"
    return ""


def create_session(api_key, account, settings):
    if not api_key:
        raise SteelError("API key Steel belum diisi di Setting")
    kurang = proxy_missing(settings)
    if kurang:
        raise SteelError("proxy nyala tapi belum lengkap: "
                         + ", ".join(kurang)
                         + " — lengkapi atau matikan proxy di Setting")
    if not ig_cookies(account):
        raise SteelError("sessionid/full cookie IG kosong — cookie "
                         "IG tidak bisa di-inject, session tidak dibuat")
    akun = account
    for percobaan in range(2):
        body = steel_payload(akun, settings, api_key)
        if settings.get("proxy_on") and not body.get("proxyUrl"):
            # Proxy nyala tapi rusak: jangan fallback diam-diam.
            # Proxy MATI memang tanpa proxyUrl (keputusan Egi).
            raise SteelError(
                "proxy nyala tapi proxyUrl kosong/format salah — "
                "lengkapi atau matikan proxy di Setting")
        try:
            r = requests.post(
                STEEL_BASE + "/v1/sessions",
                headers={"Steel-Api-Key": api_key,
                         "Content-Type": "application/json"},
                json=body, timeout=T_CREATE)
        except requests.RequestException as e:
            raise StageTimeout("create session", type(e).__name__)
        try:
            data = r.json()
        except Exception:
            raise SteelError(f"Steel HTTP {r.status_code} bukan JSON")
        if r.status_code < 400 and data.get("websocketUrl"):
            if percobaan:
                data["_profile_recreated"] = True
            # Cara lama: profileId hanya dari respons create ini.
            # Tidak ada GET session/profiles sesudahnya (endpoint itu
            # beda org API key = Session Not Found).
            return data
        pesan = str(data.get("message") or data.get("error")
                    or r.status_code)[:220]
        # Profile lama expired / milik org API key lain: buang profile
        # itu saja lalu buat profile baru sekali, jangan macet terus.
        if percobaan == 0 and body.get("profileId") and _profile_expired(pesan):
            akun = dict(account)
            akun["steel_profile_id"] = ""
            akun["steel_profiles"] = {steel_key_id(api_key): ""}
            continue
        kind = _key_habis_pesan(pesan, r.status_code)
        if kind:
            err = SteelError(
                f"Steel key {'kredit habis' if kind == 'kredit' else 'penuh (10 browser)'}: {pesan}")
            err.key_habis = kind
            raise err
        if r.status_code in (408, 502, 503, 504):
            raise StageTimeout("create session", f"HTTP {r.status_code}")
        err = SteelError(f"Steel buat session gagal: {pesan}")
        err.profile_expired = _profile_expired(pesan)
        raise err


def release_session(api_key, session_id):
    """Selalu dipanggil di finally. Return creditsUsed kalau ada."""
    if not session_id:
        return 0.0
    try:
        r = requests.post(f"{STEEL_BASE}/v1/sessions/{session_id}/release",
                          headers={"Steel-Api-Key": api_key},
                          timeout=T_RELEASE)
        try:
            data = r.json()
        except Exception:
            return 0.0
        for k in ("creditsUsed", "credits_used", "cost"):
            try:
                if data.get(k) is not None:
                    return float(data[k])
            except (TypeError, ValueError):
                pass
    except Exception:
        pass  # timeout session Steel 15 menit jadi pengaman terakhir
    return 0.0


# ---------- pool session idle per akun (maks 12 menit) ----------
_POOL = {}
_POOL_LOCK = threading.Lock()
_REAPER_JALAN = False


def reuse_detik(settings):
    """Umur maks session dipakai ulang; 0 = reuse mati."""
    try:
        v = int((settings or {}).get("reuse_session_detik", 720))
    except (TypeError, ValueError):
        v = 720
    return max(0, min(REUSE_MAKS_DETIK, v))


def _sid_fingerprint(account):
    # Set cookie IG utuh: full cookie berubah = session idle lama
    # tidak valid, buat session baru + inject sekali ke profile.
    return ig_cookie_fingerprint(account)


def _entry_valid(entry, api_key, account, settings, now=None):
    now = time.time() if now is None else now
    batas = reuse_detik(settings)
    return bool(
        batas and entry and not entry.get("mau_lepas")
        and entry.get("api_key") == api_key
        and entry.get("sid_fp") == _sid_fingerprint(account)
        and bool(entry.get("proxy_on")) == bool(settings.get("proxy_on"))
        and now - entry["dibuat"] < batas
        and now - entry["terakhir"] < REUSE_IDLE_DETIK)


def _di_thread_entry(entry, fn, tunggu_detik=None):
    """Jalankan fn di thread khusus entry ini.

    Playwright Sync API terikat thread pembuatnya: memakai/menutup
    browser dari thread lain = "Sync API inside the asyncio loop"
    (bug live 26 Des sesudah force release suspend/logout + session
    idle dipakai worker lain). Semua aksi Playwright satu session
    (connect, goto, klik, close, pw.stop) wajib satu thread ini."""
    ex = entry.get("executor")
    if ex is None or threading.get_ident() == entry.get("thread_id"):
        return fn()

    def jalan():
        entry["thread_id"] = threading.get_ident()
        return fn()

    fut = ex.submit(jalan)
    if tunggu_detik is None:
        return fut.result()
    try:
        return fut.result(timeout=tunggu_detik)
    except concurrent.futures.TimeoutError:
        return None  # antre di belakang aksi jalan; tetap dieksekusi


def _tutup_browser(entry):
    browser = entry.get("browser")
    entry["browser"] = None
    if browser is not None:
        try:
            browser.close()
        except Exception:
            pass
        pw = getattr(browser, "_pw", None)
        if pw is not None:
            try:
                pw.stop()
            except Exception:
                pass


def _lepas_entry(entry, release_fn=None):
    """Tutup browser + release session + callback reservasi key.
    Idempoten; return creditsUsed. Tutup browser SELALU di thread
    khusus entry (force release suspend/logout dari thread lain
    tidak lagi menyentuh Playwright langsung); release HTTP +
    callback slot jalan sekarang juga, slot bebas saat itu juga."""
    if not entry or entry.get("sudah_lepas"):
        return 0.0
    entry["sudah_lepas"] = True
    with _POOL_LOCK:
        if _POOL.get(entry["nama"]) is entry:
            del _POOL[entry["nama"]]
    _di_thread_entry(entry, lambda: _tutup_browser(entry),
                     tunggu_detik=10)
    ex = entry.get("executor")
    if ex is not None:
        ex.shutdown(wait=False)
    credits = 0.0
    try:
        credits = (release_fn or release_session)(
            entry["api_key"], entry["session"].get("id")) or 0.0
    except Exception:
        credits = 0.0
    entry["credits"] = float(credits or 0)
    cb = entry.get("on_release")
    if cb:
        try:
            cb()
        except Exception:
            pass
    return entry["credits"]


def release_pooled(nama, paksa=False):
    """STOP akun: hapus session browser sekarang, slot bebas.
    paksa=True (suspend/logout): tutup walau lock lagi dipegang.
    Tanpa paksa, kalau lagi aksi tandai mau_lepas saja."""
    with _POOL_LOCK:
        entry = _POOL.get(nama)
    if not entry:
        return False
    if paksa:
        _lepas_entry(entry, entry.get("release_fn"))
        return True
    if entry["lock"].acquire(blocking=False):
        try:
            _lepas_entry(entry, entry.get("release_fn"))
        finally:
            entry["lock"].release()
    else:
        entry["mau_lepas"] = True
    return True


def release_all_pooled():
    with _POOL_LOCK:
        nama_list = list(_POOL)
    for nama in nama_list:
        release_pooled(nama)


def pooled_info(nama):
    """Info session idle tanpa secret untuk status/log."""
    with _POOL_LOCK:
        entry = _POOL.get(nama)
    if not entry or entry.get("sudah_lepas"):
        return None
    now = time.time()
    return {"session_id": entry["session"].get("id") or "",
            "umur_detik": int(now - entry["dibuat"]),
            "idle_detik": int(now - entry["terakhir"]),
            "sisa_detik": max(0, int(entry["batas"] - (now - entry["dibuat"])))}


def _reaper_loop():
    while True:
        time.sleep(30)
        now = time.time()
        with _POOL_LOCK:
            entries = list(_POOL.values())
        for entry in entries:
            if (now - entry["dibuat"] >= entry["batas"]
                    or now - entry["terakhir"] >= REUSE_IDLE_DETIK):
                if entry["lock"].acquire(blocking=False):
                    try:
                        _lepas_entry(entry, entry.get("release_fn"))
                    finally:
                        entry["lock"].release()


def _pastikan_reaper():
    global _REAPER_JALAN
    with _POOL_LOCK:
        if _REAPER_JALAN:
            return
        _REAPER_JALAN = True
    threading.Thread(target=_reaper_loop, daemon=True).start()


def _inject_cookies(context, account, profile_id="", api_key="",
                    profile_recreated=False):
    """Inject cookie IG ke profile Steel TETAP — sekali saja.

    Full cookie JSON = SEMUA cookie di-inject (sessionid,
    ds_user_id, csrftoken, mid, ig_did, datr, dst), bukan
    sessionid doang. Sesi berikutnya dengan profile yang sama:
    cookie yang sudah ada di profile dipakai apa adanya, TIDAK
    add_cookies/reinject lagi (itu yang bikin IG menghitung sesi
    baru terus). Inject lagi hanya kalau profile baru/dibuat
    ulang, cookie di profile kosong/hilang, atau set cookie
    berubah (fingerprint beda dari marker profile ini).
    TANPA clear_cookies (menghapus cookie profile = IG login).
    Return bukti tanpa secret: nama cookie + injected/tidak."""
    cookies = ig_cookies(account)
    fp = ig_cookie_fingerprint(account)
    marker_key = str(profile_id or "").strip() or (
        "key:" + steel_key_id(api_key) if api_key else "")
    markers = account.get("ig_cookie_profiles")
    if not isinstance(markers, dict):
        markers = {}
        account["ig_cookie_profiles"] = markers
    terbaca, baca_gagal = [], False
    try:
        terbaca = context.cookies("https://www.instagram.com/") or []
    except Exception:
        baca_gagal = True
    ada = {c.get("name"): str(c.get("value"))
           for c in terbaca if c.get("name")}
    # Semua cookie yang mau dipakai sudah persis ada di profile?
    lengkap = bool(cookies) and all(
        ada.get(c["name"]) == str(c["value"]) for c in cookies)
    marker_cocok = bool(marker_key and fp
                        and markers.get(marker_key) == fp)
    perlu_inject = bool(cookies) and (
        profile_recreated or not lengkap)
    if baca_gagal and marker_cocok and not profile_recreated:
        # Cookie profile tidak bisa dibaca tapi marker bilang set
        # ini sudah pernah di-inject ke profile tetap ini: percaya
        # profile, jangan reinject.
        perlu_inject = False
        lengkap = True
    injected = False
    if perlu_inject:
        context.add_cookies(cookies)
        injected = True
        try:
            terbaca = context.cookies(
                "https://www.instagram.com/") or terbaca
            ada = {c.get("name"): str(c.get("value"))
                   for c in terbaca if c.get("name")}
        except Exception:
            ada = {c["name"]: str(c["value"]) for c in cookies}
    if marker_key and fp and (injected or lengkap):
        markers[marker_key] = fp
    nama = sorted(ada) or [c["name"] for c in cookies]
    ds = ds_user_id_from_sessionid(
        next((c["value"] for c in cookies
              if c["name"] == "sessionid"), ""))
    return {"cookie_names": nama,
            "ds_match": bool(ds) and ada.get("ds_user_id") == ds,
            "sessionid_ada": "sessionid" in ada or lengkap,
            "injected": injected,
            "cookie_count": len(cookies),
            "full_cookie": len(account.get("ig_cookies") or []) > 2,
            "marker": ({"profile": marker_key, "fingerprint": fp}
                       if marker_key and fp and (injected or lengkap)
                       else None)}


def _bukti_login(bukti, settings, profile_id, page=None):
    """String bukti login tanpa secret untuk log/status."""
    bagian = ["cookie IG: " + (",".join(bukti.get("cookie_names") or [])
                               or "tidak terbaca"),
              "ds_user_id cocok" if bukti.get("ds_match")
              else "ds_user_id TIDAK cocok",
              "proxy rotate NYALA" if settings.get("proxy_on")
              else "proxy MATI",
              "profile Steel tersimpan" if profile_id
              else "profile Steel baru",
              (f"full cookie {bukti.get('cookie_count')} di-inject sekali"
               if bukti.get("injected")
               else "cookie profile dipakai, tanpa reinject")]
    if page is not None:
        try:
            from urllib.parse import urlparse
            u = urlparse(page.url or "")
            bagian.append(f"halaman {u.netloc}{u.path}"[:90])
        except Exception:
            pass
    return "bukti: " + "; ".join(bagian)


def _page_text(page):
    try:
        return page.evaluate(
            "() => document.body ? document.body.innerText : ''") or ""
    except Exception:
        return ""


def _dismiss_dialogs(page):
    for teks in ("Not Now", "Nanti Saja", "Allow all cookies",
                 "Allow essential and optional cookies",
                 "Decline optional cookies"):
        try:
            btn = page.get_by_role("button", name=teks, exact=True)
            if btn.count() and btn.first.is_visible():
                btn.first.click(timeout=2000)
                page.wait_for_timeout(800)
        except Exception:
            pass


def _norm(teks):
    return " ".join(str(teks or "").strip().lower().split())


def _visible(loc):
    try:
        return bool(loc.count() and loc.first.is_visible())
    except Exception:
        return False


def _first_visible(loc):
    try:
        for i in range(min(loc.count(), 12)):
            item = loc.nth(i)
            if item.is_visible():
                return item
    except Exception:
        pass
    return None


def _tombol_ada(page, teks_list):
    """Cari tombol Follow/Like robust: role exact -> role contains ->
    button/a/[role=button] teks -> aria-label/title. Label IG sering
    berubah bahasa/format, exact saja gampang meleset."""
    wanted = [_norm(t) for t in teks_list]
    for teks in teks_list:
        try:
            btn = _first_visible(page.get_by_role(
                "button", name=teks, exact=True))
            if btn:
                return btn
        except Exception:
            pass
    pola = re.compile(r"^\s*(?:" + "|".join(
        re.escape(t) for t in teks_list) + r")\s*$", re.I)
    for selector in ("button", "a[role='button']", "[role='button']"):
        try:
            btn = _first_visible(page.locator(selector).filter(
                has_text=pola))
            if btn:
                return btn
        except Exception:
            pass
    for attr in ("aria-label", "title"):
        for teks in teks_list:
            try:
                btn = _first_visible(page.locator(
                    f'button[{attr}="{teks}"], '
                    f'a[{attr}="{teks}"], '
                    f'[role="button"][{attr}="{teks}"]'))
                if btn:
                    return btn
            except Exception:
                pass
    # terakhir: scan teks tombol yang terlihat (nested span dll)
    try:
        loc = page.locator("button, a[role='button'], [role='button']")
        for i in range(min(loc.count(), 80)):
            item = loc.nth(i)
            try:
                if item.is_visible() and _norm(item.inner_text()) in wanted:
                    return item
            except Exception:
                continue
    except Exception:
        pass
    return None


def _ikon_ada(page, label_list):
    for label in label_list:
        for selector in (
                f'svg[aria-label="{label}"]',
                f'button[aria-label="{label}"]',
                f'[role="button"][aria-label="{label}"]',
                f'[aria-label="{label}"]'):
            try:
                item = _first_visible(page.locator(selector))
                if item:
                    return item
            except Exception:
                pass
    return None


def _tunggu_tombol(page, cari, tunggu_ms, aksi):
    """Poll sampai tombol muncul; bedakan blank/private/not_found."""
    batas = time.time() + max(1, int(tunggu_ms or T_TUNGGU_MS)) / 1000
    while True:
        btn = cari()
        if btn:
            return btn
        status = classify_page(_page_text(page), getattr(page, "url", ""))
        if status == "not_found":
            raise TargetUnavailable(
                "not_found",
                f"target {aksi} tidak ditemukan / halaman tidak tersedia; "
                "tombol tidak ada, klik belum terjadi")
        if status == "private" and aksi == "like":
            raise TargetUnavailable(
                "private",
                "target Like private; postingan tidak bisa dibuka, "
                "klik belum terjadi")
        if time.time() >= batas:
            return None
        _dismiss_dialogs(page)
        try:
            page.wait_for_timeout(700)
        except Exception:
            time.sleep(0.7)



def _tunggu_siap(page, aksi):
    """Sesudah goto commit: poll tombol/status, jangan tunggu full load.

    Return status classify_page begitu halaman bermakna (ok/private/
    login/feedback/dst) atau tombol aksi sudah terlihat. Splash IG
    (logo saja, teks kosong) > T_SPLASH_MS -> StageTimeout supaya
    retry session baru IP rotate, bukan nunggu >1 menit."""
    batas = time.time() + T_SPLASH_MS / 1000
    dismiss_terakhir = 0.0
    while True:
        status = classify_page(_page_text(page), getattr(page, "url", ""))
        if status != "blank":
            return status
        # Tombol bisa muncul walau teks body belum terbaca.
        if aksi == "follow" and _tombol_ada(
                page, ("Follow", "Follow Back", "Ikuti", "Ikuti Balik",
                       "Following", "Requested", "Mengikuti", "Diminta")):
            return "ok"
        if aksi == "like" and _ikon_ada(
                page, ("Like", "Suka", "Unlike", "Batal Suka")):
            return "ok"
        if time.time() >= batas:
            raise StageTimeout(
                "IG splash/blank",
                f"halaman tidak kebuka {T_SPLASH_MS // 1000} detik "
                "sesudah goto (proxy lambat), klik belum terjadi")
        if time.time() - dismiss_terakhir > 3:
            dismiss_terakhir = time.time()
            _dismiss_dialogs(page)
        try:
            page.wait_for_timeout(500)
        except Exception:
            time.sleep(0.5)

def _label_tombol(page):
    label = []
    try:
        loc = page.locator("button, a[role='button'], [role='button']")
        for i in range(min(loc.count(), 40)):
            item = loc.nth(i)
            try:
                if not item.is_visible():
                    continue
                teks = _norm(item.inner_text())[:40]
                if teks and teks not in label:
                    label.append(teks)
                if len(label) >= 8:
                    break
            except Exception:
                continue
    except Exception:
        pass
    return ",".join(label) or "tidak ada tombol terlihat"


def _klik_ms(settings):
    try:
        return max(3000, min(30000, int(
            (settings or {}).get("klik_timeout_ms") or T_KLIK_MS)))
    except (TypeError, ValueError):
        return T_KLIK_MS


def _klasifikasi_tombol_hilang(page, aksi):
    """Tombol tidak ketemu: bedakan masalah akun vs tugas.

    Return (status, info) atau None kalau halaman ok tapi tombol
    memang tidak ada (skip+blacklist tugas, bukan parkir akun)."""
    status = classify_page(_page_text(page), getattr(page, "url", ""))
    if status == "ok":
        # Teks body terbaca tapi tombol aksi tidak ada: cek label
        # tombol yang terlihat — "open instagram,log in,sign up"
        # adalah halaman login (LOGOUT), bukan MACET.
        if classify_page(_label_tombol(page),
                         getattr(page, "url", "")) == "login":
            status = "login"
    if status in ("login", "suspend", "feedback", "rate_limit",
                  "please_wait", "proxy_failed"):
        return status, (f"tombol {aksi} tidak ketemu, halaman "
                        f"{status}; klik belum terjadi")
    if status == "private":
        return "private", (f"target {aksi} private dan tombol "
                           "tidak ketemu; klik belum terjadi")
    if status == "blank":
        return "blank", (f"halaman IG blank, tombol {aksi} tidak "
                         "muncul; klik belum terjadi")
    if status == "not_found":
        return "not_found", (f"target {aksi} tidak ditemukan; "
                             "klik belum terjadi")
    return None


def _klik_follow(page, tunggu_ms=T_TUNGGU_MS, klik_ms=T_KLIK_MS):
    """Return info jelas. Private tetap dicoba kalau tombol Follow ada."""
    sudah = ("Following", "Requested", "Mengikuti", "Diminta")
    if _tombol_ada(page, sudah):
        return "sudah follow (tombol Following/Requested terlihat)"
    btn = _tunggu_tombol(
        page,
        lambda: _tombol_ada(page, ("Follow", "Follow Back",
                                   "Ikuti", "Ikuti Balik")),
        tunggu_ms, "follow")
    if btn is None:
        if _tombol_ada(page, sudah):
            return "sudah follow (tombol Following/Requested terlihat)"
        kelas = _klasifikasi_tombol_hilang(page, "follow")
        if kelas:
            raise TargetUnavailable(kelas[0], kelas[1])
        return None
    try:
        btn.click(timeout=klik_ms)
    except Exception as e:
        # Klik timeout: verifikasi status dulu sebelum uncertain.
        try:
            page.wait_for_timeout(1500)
        except Exception:
            pass
        if _tombol_ada(page, sudah):
            return ("klik follow berhasil (terverifikasi sesudah "
                    "klik timeout)")
        raise ClickUncertain(f"klik follow uncertain: "
                             f"{type(e).__name__}")
    for _ in range(3):
        page.wait_for_timeout(1200)
        if _tombol_ada(page, sudah):
            return "klik follow berhasil (status Following/Requested)"
    return "klik follow terkirim (status sesudah klik belum terbaca)"


def _klik_like(page, tunggu_ms=T_TUNGGU_MS, klik_ms=T_KLIK_MS):
    if _ikon_ada(page, ("Unlike", "Batal Suka")):
        return "sudah like (ikon Unlike terlihat)"
    ikon = _tunggu_tombol(
        page, lambda: _ikon_ada(page, ("Like", "Suka")),
        tunggu_ms, "like")
    if ikon is None:
        if _ikon_ada(page, ("Unlike", "Batal Suka")):
            return "sudah like (ikon Unlike terlihat)"
        kelas = _klasifikasi_tombol_hilang(page, "like")
        if kelas:
            raise TargetUnavailable(kelas[0], kelas[1])
        return None
    try:
        ikon.click(timeout=klik_ms)
    except Exception as e:
        try:
            page.wait_for_timeout(1500)
        except Exception:
            pass
        if _ikon_ada(page, ("Unlike", "Batal Suka")):
            return ("klik like berhasil (terverifikasi sesudah "
                    "klik timeout)")
        raise ClickUncertain(f"klik like uncertain: {type(e).__name__}")
    for _ in range(3):
        page.wait_for_timeout(1000)
        if _ikon_ada(page, ("Unlike", "Batal Suka")):
            return "klik like berhasil (ikon Unlike terlihat)"
    return "klik like terkirim (status sesudah klik belum terbaca)"


def _klik_unfollow(page, tunggu_ms=T_TUNGGU_MS, klik_ms=T_KLIK_MS):
    """Klik Following -> Unfollow. Klik uncertain tidak di-retry."""
    btn = _tunggu_tombol(
        page, lambda: _tombol_ada(page, ("Following", "Mengikuti")),
        tunggu_ms, "unfollow")
    if btn is None:
        if _tombol_ada(page, ("Follow", "Follow Back",
                              "Ikuti", "Ikuti Balik")):
            return "sudah tidak follow"
        return None
    try:
        btn.click(timeout=klik_ms)
    except Exception as e:
        raise ClickUncertain(f"klik following uncertain: "
                             f"{type(e).__name__}")
    page.wait_for_timeout(1200)
    konfirmasi = _tombol_ada(page, ("Unfollow", "Berhenti Mengikuti"))
    if konfirmasi is None:
        raise ClickUncertain("klik following terjadi, tombol unfollow "
                             "tidak ketemu")
    try:
        konfirmasi.click(timeout=klik_ms)
    except Exception as e:
        raise ClickUncertain(f"klik unfollow uncertain: "
                             f"{type(e).__name__}")
    return "klik unfollow"


def _screenshot(page, account):
    try:
        import os
        folder = os.path.join(DATA_DIR, "screenshots")
        os.makedirs(folder, exist_ok=True)
        nama = "".join(c for c in str(account.get("nama") or "akun")
                       if c.isalnum() or c in "._-")
        page.screenshot(path=os.path.join(
            folder, f"{nama}-{int(time.time())}.png"))
    except Exception:
        pass


def _buat_entry(api_key, account, settings, deps):
    """Buat session Steel baru + connect CDP + inject cookie.
    Return entry pool (belum tentu disimpan kalau reuse mati)."""
    create = deps.get("create_session", create_session)
    session = create(api_key, account, settings)
    profile_recreated = bool(session.pop("_profile_recreated", False))
    profile_id = session.get("profileId") or (
        "" if profile_recreated
        else account.get("steel_profile_id") or "")
    entry = {
        "nama": account.get("nama") or "",
        "api_key": api_key, "session": session,
        "profile_id": profile_id,
        "profile_recreated": profile_recreated,
        "dibuat": time.time(), "terakhir": time.time(),
        "batas": reuse_detik(settings) or REUSE_MAKS_DETIK,
        "sid_fp": _sid_fingerprint(account),
        "proxy_on": bool(settings.get("proxy_on")),
        "lock": threading.Lock(), "mau_lepas": False,
        "sudah_lepas": False, "credits": 0.0,
        "release_fn": deps.get("release_session", release_session),
        "on_release": deps.get("on_session_release"),
        "browser": None, "context": None, "page": None, "bukti": None,
        # Thread khusus session ini: Playwright Sync API tidak
        # boleh dipakai/ditutup dari thread lain.
        "executor": concurrent.futures.ThreadPoolExecutor(
            max_workers=1, thread_name_prefix="steel-session"),
        "thread_id": None,
    }
    try:
        _di_thread_entry(entry, lambda: _connect_entry(
            entry, session, account, deps))
    except BaseException:
        _lepas_entry(entry, entry["release_fn"])
        raise
    return entry


def _connect_entry(entry, session, account, deps):
    """Connect CDP + inject cookie — jalan di thread entry."""
    try:
        if deps.get("connect"):
            browser = deps["connect"](session)
        else:
            from playwright.sync_api import sync_playwright
            pw = sync_playwright().start()
            try:
                browser = pw.chromium.connect_over_cdp(
                    session["websocketUrl"], timeout=T_CDP_MS)
            except Exception as e:
                try:
                    pw.stop()
                except Exception:
                    pass
                if _is_timeout_error(e):
                    raise StageTimeout("connect CDP", type(e).__name__)
                raise
            browser._pw = pw  # ditutup saat session dilepas
        entry["browser"] = browser
        context = (browser.contexts[0] if browser.contexts
                   else browser.new_context())
        entry["context"] = context
        entry["bukti"] = _inject_cookies(
            context, account, profile_id=entry.get("profile_id") or "",
            api_key=entry.get("api_key") or "",
            profile_recreated=bool(entry.get("profile_recreated")))
        entry["page"] = (context.pages[0] if context.pages
                         else context.new_page())
    except BaseException:
        _tutup_browser(entry)
        raise


def _attempt_once(api_key, account, settings, url, aksi, deps):
    """Satu percobaan. Session idle per akun dipakai ulang maks
    12 menit antar tugas; dilepas kalau status buruk/timeout/
    uncertain/umur habis. Raise StageTimeout (sebelum klik, boleh
    retry session baru) / ClickUncertain (jangan retry)."""
    nama = account.get("nama") or ""
    batas = reuse_detik(settings)
    simpan = bool(batas and deps.get("simpan_session", True))
    entry = None
    dipakai_ulang = False
    with _POOL_LOCK:
        lama = _POOL.get(nama)
    if lama is not None:
        lama["lock"].acquire()
        if _entry_valid(lama, api_key, account, settings) and simpan:
            entry = lama
            dipakai_ulang = True
            # Callback reservasi key terbaru (engine) menggantikan lama.
            if deps.get("on_session_release"):
                entry["on_release"] = deps["on_session_release"]
            entry["release_fn"] = deps.get(
                "release_session", release_session)
        else:
            # Expired/berubah/STOP: lepas dulu, buat baru di bawah.
            _lepas_entry(lama, lama.get("release_fn"))
            lama["lock"].release()
    if entry is None:
        entry = _buat_entry(api_key, account, settings, deps)
        entry["lock"].acquire()
        if simpan:
            with _POOL_LOCK:
                _POOL[nama] = entry
            _pastikan_reaper()
    credits = 0.0
    try:
        hasil = _di_thread_entry(
            entry, lambda: _attempt_pakai(
                entry, account, settings, url, aksi))
        hasil["session_reused"] = dipakai_ulang
        hasil["sessions_created"] = 0 if dipakai_ulang else 1
        hasil["session_age_detik"] = int(time.time() - entry["dibuat"])
        status = hasil.get("status")
        boleh_simpan = bool(
            simpan and not entry.get("mau_lepas")
            and status not in _STATUS_LEPAS
            and not hasil.get("uncertain")
            and time.time() - entry["dibuat"] < batas)
        hasil["session_alive"] = boleh_simpan
        if boleh_simpan:
            entry["terakhir"] = time.time()
            if dipakai_ulang:
                hasil["info"] = (hasil.get("info") or "") + (
                    f"; session Steel dipakai ulang idle "
                    f"(umur {hasil['session_age_detik'] // 60} menit"
                    f"/{batas // 60})")
        else:
            credits = _lepas_entry(entry, entry["release_fn"])
        return hasil
    except BaseException:
        # Timeout sebelum klik / klik uncertain / error: session
        # tidak dipakai ulang, retry (kalau ada) session baru.
        credits = _lepas_entry(entry, entry["release_fn"])
        raise
    finally:
        entry["lock"].release()
        box = deps.get("_credits_box")
        if box is not None:
            box["value"] = credits


def _attempt_pakai(entry, account, settings, url, aksi):
    """Aksi di session yang sudah connect. Return dict hasil."""
    page = entry["page"]
    bukti = entry["bukti"]
    profile_id = entry["profile_id"]
    session_id = entry["session"].get("id") or ""
    profile_recreated = entry["profile_recreated"]

    def hasil(status, info, clicked=False):
        return {"status": status, "info": info, "clicked": clicked,
                "profile_id": profile_id, "session_id": session_id,
                "profile_recreated": profile_recreated,
                "ig_cookie_injected": bool(bukti.get("injected")),
                "ig_cookie_marker": bukti.get("marker")}

    if not bukti.get("sessionid_ada"):
        return hasil("login",
                     "cookie sessionid tidak terbaca di profile; "
                     + _bukti_login(bukti, settings, profile_id))
    try:
        # commit = respons pertama diterima. JANGAN
        # domcontentloaded/load: lewat proxy lambat IG nyangkut
        # splash >1 menit. Tombol/status di-poll di _tunggu_siap.
        page.goto(url, wait_until="commit", timeout=T_GOTO_MS)
    except Exception as e:
        teks = str(e)
        if classify_page(teks, url) == "proxy_failed":
            return hasil("proxy_failed",
                         "proxy gagal di tahap goto: "
                         + classify_proxy_error(teks))
        if _is_timeout_error(e):
            raise StageTimeout("goto", type(e).__name__)
        raise
    # Poll tombol/status maks T_SPLASH_MS; splash/blank lebih lama
    # -> StageTimeout -> retry session baru.
    status = _tunggu_siap(page, aksi)
    _dismiss_dialogs(page)
    status = classify_page(_page_text(page), page.url)
    if status == "blank":
        status = "ok"  # tombol terlihat walau teks kosong
    if status == "not_found":
        return hasil("not_found",
                     "target tidak ditemukan / halaman tidak tersedia; "
                     "klik belum terjadi; " + _bukti_login(
                         bukti, settings, profile_id, page))
    if status == "private" and aksi != "follow":
        return hasil("private",
                     "target private; konten tidak bisa dibuka, klik "
                     "belum terjadi; " + _bukti_login(
                         bukti, settings, profile_id, page))
    if status not in ("ok", "private"):
        return hasil(status, f"halaman IG: {status}; " + _bukti_login(
            bukti, settings, profile_id, page))
    if aksi is None:
        return hasil("ok", "login IG terbukti, halaman bersih; "
                     + _bukti_login(bukti, settings, profile_id, page))
    if aksi == "follow" and settings.get("screenshot_sebelum_follow"):
        _screenshot(page, account)
    try:
        if aksi == "follow":
            teks = _klik_follow(
                page, int(settings.get("tunggu_follow_ms") or T_TUNGGU_MS),
                _klik_ms(settings))
        elif aksi == "unfollow":
            teks = _klik_unfollow(
                page, int(settings.get("tunggu_follow_ms") or T_TUNGGU_MS),
                _klik_ms(settings))
        else:
            teks = _klik_like(
                page, int(settings.get("tunggu_like_ms") or T_TUNGGU_MS),
                _klik_ms(settings))
    except TargetUnavailable as e:
        return hasil(e.status,
                     str(e) + "; tombol terlihat: " + _label_tombol(page)
                     + "; " + _bukti_login(bukti, settings, profile_id,
                                           page))
    if not teks:
        status = classify_page(_page_text(page), page.url)
        if status == "ok" and classify_page(
                _label_tombol(page), page.url) == "login":
            status = "login"
        if status != "ok":
            return hasil(status,
                         f"sesudah buka target: {status}; tombol "
                         "terlihat: " + _label_tombol(page) + "; "
                         + _bukti_login(bukti, settings, profile_id, page))
        if not account.get("_debug_screenshot"):
            account["_debug_screenshot"] = True
            _screenshot(page, account)
        return hasil("macet",
                     f"tombol {aksi} tidak ketemu sesudah tunggu penuh; "
                     "halaman terbaca tapi tombol tidak ada, klik belum "
                     "terjadi; tombol terlihat: " + _label_tombol(page)
                     + "; " + _bukti_login(bukti, settings, profile_id,
                                           page))
    page.wait_for_timeout(random.randint(2500, 4000))
    _dismiss_dialogs(page)
    status = classify_page(_page_text(page), page.url)
    if status != "ok":
        return hasil(status, f"sesudah {teks}: {status}", clicked=True)
    return hasil("ok", teks + ("; profile Steel expired/org lain, "
                               "profile baru dibuat" if profile_recreated
                               else "") + "; " + _bukti_login(
                                   bukti, settings, profile_id, page),
                 clicked=True)


def _jalankan(api_key, account, settings, url, aksi=None, _deps=None):
    deps = _deps or {}
    sleep = deps.get("sleep", time.sleep)
    attempt_fn = deps.get("attempt_once", _attempt_once)
    total_credits = 0.0
    total_sessions = 0
    profile_id = account.get("steel_profile_id") or ""
    try:
        retry_maks = max(0, min(5, int(settings.get("retry_tugas",
                                                     RETRY_MAKS))))
    except (TypeError, ValueError):
        retry_maks = RETRY_MAKS
    def ganti_ip():
        # Session baru untuk percobaan berikutnya: proxy rotate
        # memberi IP lain, IP lambat/mati ditinggal. Salt ikut
        # dikembalikan di hasil supaya engine menyimpannya.
        try:
            account["proxy_salt"] = int(account.get("proxy_salt") or 0) + 1
        except (TypeError, ValueError):
            account["proxy_salt"] = 1

    for percobaan in range(1, retry_maks + 2):
        try:
            # release credits: _attempt_once mengembalikan lewat
            # kunci _credits kalau deps menyediakannya; jalur asli
            # memakai wrapper _attempt_dengan_credits di bawah.
            hasil = attempt_fn(api_key, account, settings, url, aksi,
                               deps)
            total_credits += float(hasil.pop("_credits", 0) or 0)
            total_sessions += int(hasil.get("sessions_created", 1) or 0)
            if (hasil.get("status") in ("proxy_failed", "blank")
                    and not hasil.get("clicked")
                    and percobaan <= retry_maks):
                # Proxy gagal / IG blank sebelum klik: jangan jeda
                # 20 menit dulu — session baru IP rotate lalu coba lagi.
                ganti_ip()
                sleep(BACKOFF[min(percobaan - 1, len(BACKOFF) - 1)])
                continue
            hasil.setdefault("clicked", False)
            hasil.setdefault("uncertain", False)
            hasil["attempts"] = percobaan
            hasil["sessions_created"] = total_sessions
            hasil.setdefault("session_alive", False)
            hasil.setdefault("session_reused", False)
            hasil["credits_used"] = total_credits
            hasil["info"] = redact_secret(hasil.get("info") or "")
            hasil.setdefault("profile_id", profile_id)
            hasil.setdefault("session_id", "")
            hasil.setdefault("profile_recreated", False)
            hasil["proxy_salt"] = account.get("proxy_salt") or 0
            if percobaan > 1:
                hasil["info"] = (f"{hasil.get('info', '')} "
                                 f"(berhasil percobaan {percobaan})").strip()
            return hasil
        except ClickUncertain as e:
            return {"status": "macet", "info": str(e),
                    "profile_id": profile_id, "clicked": True,
                    "uncertain": True, "attempts": percobaan, "sessions_created": percobaan, "session_alive": False,
                    "credits_used": total_credits}
        except StageTimeout as e:
            # Timeout sebelum klik (goto/splash/CDP): retry session
            # baru, proxy rotate memberi IP lain, tidak lewat IP
            # lambat yang sama. Salt terakhir tetap disimpan
            # walau retry habis, aksi berikutnya IP baru.
            ganti_ip()
            if percobaan <= retry_maks:
                sleep(BACKOFF[min(percobaan - 1, len(BACKOFF) - 1)])
                continue
            return {"status": "timeout",
                    "info": f"{e} — gagal sesudah {percobaan} percobaan "
                            "(IP rotate berganti tiap retry), "
                            "klik belum terjadi",
                    "profile_id": profile_id, "clicked": False,
                    "uncertain": False, "attempts": percobaan, "sessions_created": percobaan, "session_alive": False,
                    "proxy_salt": account.get("proxy_salt") or 0,
                    "credits_used": total_credits}
        except SteelError as e:
            if getattr(e, "key_habis", ""):
                return {"status": "key_habis", "key_habis": e.key_habis,
                        "info": str(e), "profile_id": profile_id,
                        "session_id": "", "profile_recreated": False,
                        "clicked": False, "uncertain": False,
                        "attempts": percobaan,
                        "sessions_created": percobaan,
                        "session_alive": False,
                        "credits_used": total_credits}
            return {"status": "macet", "info": str(e),
                    "profile_id": "" if getattr(e, "profile_expired", False)
                    else profile_id, "session_id": "",
                    "profile_recreated": False, "clicked": False,
                    "uncertain": False, "attempts": percobaan, "sessions_created": percobaan, "session_alive": False,
                    "credits_used": total_credits}
        except Exception as e:
            teks = f"{type(e).__name__}: {e}"
            status = classify_page(teks)
            if status == "ok":
                status = "macet"
            return {"status": status, "info": teks[:200],
                    "profile_id": profile_id, "clicked": False,
                    "uncertain": False, "attempts": percobaan,
                    "credits_used": total_credits}


# Jalur asli: tempel credits release ke hasil percobaan.
_orig_attempt_once = _attempt_once


def _attempt_dengan_credits(api_key, account, settings, url, aksi, deps):
    box = {"value": 0.0}
    deps = dict(deps, _credits_box=box)
    hasil = _orig_attempt_once(api_key, account, settings, url, aksi, deps)
    hasil["_credits"] = box["value"]
    return hasil


def do_action(api_key, account, settings, action, target, _deps=None):
    url = target if action == "like" else \
        f"https://www.instagram.com/{target}/"  # follow & unfollow
    deps = dict(_deps or {})
    deps.setdefault("attempt_once", _attempt_dengan_credits)
    return _jalankan(api_key, account, settings, url, aksi=action,
                     _deps=deps)


def health_check(api_key, account, settings, _deps=None):
    deps = dict(_deps or {})
    deps.setdefault("attempt_once", _attempt_dengan_credits)
    # Recheck manual: jangan tahan browser idle sesudahnya.
    deps.setdefault("simpan_session", False)
    return _jalankan(api_key, account, settings,
                     f"https://www.instagram.com/{account['nama']}/",
                     aksi=None, _deps=deps)

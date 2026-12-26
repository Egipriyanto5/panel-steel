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
- release session SELALU di finally, tiap percobaan
- goto TIDAK menunggu full load/domcontentloaded (wait_until=commit,
  timeout pendek): IG sering nyangkut di splash >1 menit lewat proxy
  lambat. Sesudah commit langsung poll tombol/status; splash/blank
  >15 detik = timeout sebelum klik, retry session baru (IP rotate berganti)
  (proxy_salt naik), bukan IP lambat yang sama.
- log/info jelas: "timeout di tahap goto (percobaan 2/3)" dsb
- klasifikasi sederhana: blank/login/challenge(suspend)/feedback/
  proxy_failed/rate_limit
- profile Steel per akun dipakai ulang, proxy rotate
  kalau diisi, UA per akun konsisten (CDP override, best-effort)
- creditsUsed dari respons release (kalau Steel mengirimnya)
  dikembalikan untuk tab Biaya Steel; kalau tidak ada, 0.
"""
import random
import re
import time

import requests

from engine import DATA_DIR, STEEL_BASE, classify_page, \
    classify_proxy_error, ds_user_id_from_sessionid, ig_cookies, \
    proxy_missing, redact_secret, steel_key_id, steel_payload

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


def create_session(api_key, account, settings):
    if not api_key:
        raise SteelError("API key Steel belum diisi di Setting")
    kurang = proxy_missing(settings)
    if kurang:
        raise SteelError("proxy nyala tapi belum lengkap: "
                         + ", ".join(kurang)
                         + " — lengkapi atau matikan proxy di Setting")
    if not ig_cookies(account):
        raise SteelError("sessionid kosong — cookie IG tidak bisa "
                         "di-inject, session tidak dibuat")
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
        if r.status_code in (408, 429, 502, 503, 504):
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


def _inject_cookies(context, account):
    """Cara lama yang berhasil: langsung add_cookies sessionid +
    ds_user_id ke context profile, TANPA clear_cookies dulu
    (clear di v2 menghapus cookie profile dan IG tampil login).
    Return bukti tanpa secret: nama cookie terbaca + ds cocok."""
    cookies = ig_cookies(account)
    context.add_cookies(cookies)
    nama, ds_cocok = [], False
    try:
        terbaca = context.cookies("https://www.instagram.com/")
        nama = sorted({c.get("name") for c in terbaca if c.get("name")})
        ds = ds_user_id_from_sessionid(account.get("sessionid"))
        ds_cocok = bool(ds) and any(
            c.get("name") == "ds_user_id" and str(c.get("value")) == ds
            for c in terbaca)
    except Exception:
        nama = [c["name"] for c in cookies]
    return {"cookie_names": nama, "ds_match": ds_cocok,
            "sessionid_ada": "sessionid" in nama}

def _bukti_login(bukti, settings, profile_id, page=None):
    """String bukti login tanpa secret untuk log/status."""
    bagian = ["cookie IG: " + (",".join(bukti.get("cookie_names") or [])
                               or "tidak terbaca"),
              "ds_user_id cocok" if bukti.get("ds_match")
              else "ds_user_id TIDAK cocok",
              "proxy rotate NYALA" if settings.get("proxy_on")
              else "proxy MATI",
              "profile Steel tersimpan" if profile_id
              else "profile Steel baru"]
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


def _attempt_once(api_key, account, settings, url, aksi, deps):
    """Satu percobaan. Return dict hasil, atau raise StageTimeout
    (sebelum klik, boleh retry) / ClickUncertain (jangan retry)."""
    create = deps.get("create_session", create_session)
    release = deps.get("release_session", release_session)
    session = None
    credits = 0.0
    profile_id = account.get("steel_profile_id") or ""
    session_id = ""
    profile_recreated = False
    try:
        session = create(api_key, account, settings)
        session_id = session.get("id") or ""
        profile_recreated = bool(session.pop("_profile_recreated", False))
        profile_id = session.get("profileId") or (
            "" if profile_recreated else profile_id)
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
            browser._pw = pw  # ditutup di finally bawah
        try:
            context = (browser.contexts[0] if browser.contexts
                       else browser.new_context())
            bukti = _inject_cookies(context, account)
            if not bukti.get("sessionid_ada"):
                return {"status": "login",
                        "info": "cookie sessionid tidak terbaca sesudah "
                                "inject; " + _bukti_login(
                                    bukti, settings, profile_id),
                        "profile_id": profile_id,
                        "session_id": session_id,
                        "profile_recreated": profile_recreated}
            page = context.pages[0] if context.pages else context.new_page()
            try:
                # commit = respons pertama diterima. JANGAN
                # domcontentloaded/load: lewat proxy lambat IG
                # nyangkut splash >1 menit dan tombol tidak pernah
                # dicek. Tombol/status di-poll di _tunggu_siap.
                page.goto(url, wait_until="commit", timeout=T_GOTO_MS)
            except Exception as e:
                teks = str(e)
                status = classify_page(teks, url)
                if status == "proxy_failed":
                    return {"status": "proxy_failed",
                            "info": "proxy gagal di tahap goto: "
                                    + classify_proxy_error(teks),
                            "profile_id": profile_id,
                        "session_id": session_id,
                        "profile_recreated": profile_recreated}
                if _is_timeout_error(e):
                    raise StageTimeout("goto", type(e).__name__)
                raise
            # Poll tombol/status maks T_SPLASH_MS; splash/blank
            # lebih lama -> StageTimeout -> retry IP rotate baru.
            status = _tunggu_siap(page, aksi)
            _dismiss_dialogs(page)
            status = classify_page(_page_text(page), page.url)
            if status == "blank":
                # Teks kosong tapi tombol aksi terlihat (dari
                # _tunggu_siap): lanjut ke klik, jangan vonis blank.
                status = "ok"
            if status == "not_found":
                return {"status": "not_found",
                        "info": "target tidak ditemukan / halaman tidak "
                                "tersedia; klik belum terjadi; "
                                + _bukti_login(bukti, settings,
                                               profile_id, page),
                        "profile_id": profile_id,
                        "session_id": session_id,
                        "profile_recreated": profile_recreated}
            if status == "private" and aksi != "follow":
                return {"status": "private",
                        "info": "target private; konten tidak bisa dibuka, "
                                "klik belum terjadi; "
                                + _bukti_login(bukti, settings,
                                               profile_id, page),
                        "profile_id": profile_id,
                        "session_id": session_id,
                        "profile_recreated": profile_recreated}
            if status not in ("ok", "private"):
                return {"status": status,
                        "info": f"halaman IG: {status}; "
                                + _bukti_login(bukti, settings,
                                               profile_id, page),
                        "profile_id": profile_id,
                        "session_id": session_id,
                        "profile_recreated": profile_recreated}
            if aksi is None:
                return {"status": "ok",
                        "info": "login IG terbukti, halaman bersih; "
                                + _bukti_login(bukti, settings,
                                               profile_id, page),
                        "profile_id": profile_id,
                        "session_id": session_id,
                        "profile_recreated": profile_recreated}
            if aksi == "follow" and settings.get(
                    "screenshot_sebelum_follow"):
                _screenshot(page, account)
            try:
                if aksi == "follow":
                    hasil = _klik_follow(
                        page, int(settings.get("tunggu_follow_ms")
                                  or T_TUNGGU_MS),
                        _klik_ms(settings))
                elif aksi == "unfollow":
                    hasil = _klik_unfollow(
                        page, int(settings.get("tunggu_follow_ms")
                                  or T_TUNGGU_MS),
                        _klik_ms(settings))
                else:
                    hasil = _klik_like(
                        page, int(settings.get("tunggu_like_ms")
                                  or T_TUNGGU_MS),
                        _klik_ms(settings))
            except TargetUnavailable as e:
                return {"status": e.status,
                        "info": str(e) + "; tombol terlihat: "
                                + _label_tombol(page) + "; "
                                + _bukti_login(bukti, settings,
                                               profile_id, page),
                        "profile_id": profile_id,
                        "session_id": session_id,
                        "profile_recreated": profile_recreated}
            if not hasil:
                status = classify_page(_page_text(page), page.url)
                if status != "ok":
                    return {"status": status,
                            "info": f"sesudah buka target: {status}; "
                                    "tombol terlihat: "
                                    + _label_tombol(page) + "; "
                                    + _bukti_login(bukti, settings,
                                                   profile_id, page),
                            "profile_id": profile_id,
                        "session_id": session_id,
                        "profile_recreated": profile_recreated}
                if not account.get("_debug_screenshot"):
                    account["_debug_screenshot"] = True
                    _screenshot(page, account)
                return {"status": "macet",
                        "info": f"tombol {aksi} tidak ketemu sesudah "
                                "tunggu penuh; halaman terbaca tapi tombol "
                                "tidak ada, klik belum terjadi; "
                                "tombol terlihat: " + _label_tombol(page)
                                + "; " + _bukti_login(
                                    bukti, settings, profile_id, page),
                        "profile_id": profile_id,
                        "session_id": session_id,
                        "profile_recreated": profile_recreated}
            page.wait_for_timeout(random.randint(2500, 4000))
            _dismiss_dialogs(page)
            status = classify_page(_page_text(page), page.url)
            if status != "ok":
                return {"status": status, "clicked": True,
                        "info": f"sesudah {hasil}: {status}",
                        "profile_id": profile_id,
                        "session_id": session_id,
                        "profile_recreated": profile_recreated}
            return {"status": "ok", "clicked": True,
                    "info": hasil + ("; profile Steel expired/org lain, "
                                     "profile baru dibuat" if profile_recreated
                                     else "") + "; " + _bukti_login(
                        bukti, settings, profile_id, page),
                    "profile_id": profile_id,
                        "session_id": session_id,
                        "profile_recreated": profile_recreated}
        finally:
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
    finally:
        if session:
            credits = release(api_key, session.get("id")) or 0.0
        box = deps.get("_credits_box")
        if box is not None:
            box["value"] = credits


def _jalankan(api_key, account, settings, url, aksi=None, _deps=None):
    deps = _deps or {}
    sleep = deps.get("sleep", time.sleep)
    attempt_fn = deps.get("attempt_once", _attempt_once)
    total_credits = 0.0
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
                    "uncertain": True, "attempts": percobaan,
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
                    "uncertain": False, "attempts": percobaan,
                    "proxy_salt": account.get("proxy_salt") or 0,
                    "credits_used": total_credits}
        except SteelError as e:
            return {"status": "macet", "info": str(e),
                    "profile_id": "" if getattr(e, "profile_expired", False)
                    else profile_id, "session_id": "",
                    "profile_recreated": False, "clicked": False,
                    "uncertain": False, "attempts": percobaan,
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
    return _jalankan(api_key, account, settings,
                     f"https://www.instagram.com/{account['nama']}/",
                     aksi=None, _deps=deps)

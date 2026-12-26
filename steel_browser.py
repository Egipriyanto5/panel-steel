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
- log/info jelas: "timeout di tahap goto (percobaan 2/3)" dsb
- klasifikasi sederhana: blank/login/challenge(suspend)/feedback/
  proxy_failed/rate_limit
- profile Steel per akun dipakai ulang, proxy sticky per akun
  kalau diisi, UA per akun konsisten (CDP override, best-effort)
- creditsUsed dari respons release (kalau Steel mengirimnya)
  dikembalikan untuk tab Biaya Steel; kalau tidak ada, 0.
"""
import random
import time

import requests

from engine import DATA_DIR, STEEL_BASE, UA_DEFAULT, classify_page, \
    ds_user_id_from_sessionid, steel_payload

# timeout per tahap (detik, kecuali klik/tunggu dalam ms untuk Playwright)
T_CREATE = (10, 30)      # requests (connect, read)
T_RELEASE = (5, 15)
T_CDP_MS = 30_000        # connect_over_cdp
T_GOTO_MS = 45_000       # page.goto domcontentloaded
T_TUNGGU_MS = 15_000     # tunggu tombol Follow/Like muncul
T_KLIK_MS = 5_000        # klik tombol itu sendiri
RETRY_MAKS = 2           # retry sesudah percobaan pertama
BACKOFF = (3, 8)         # detik antar retry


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


def _is_timeout_error(e):
    nama = type(e).__name__.lower()
    teks = str(e).lower()
    return ("timeout" in nama or "timed out" in teks
            or "timeout" in teks or "connection" in nama
            or "econnreset" in teks or "socket" in teks)


def create_session(api_key, account, settings):
    if not api_key:
        raise SteelError("API key Steel belum diisi di Setting")
    try:
        r = requests.post(
            STEEL_BASE + "/v1/sessions",
            headers={"Steel-Api-Key": api_key,
                     "Content-Type": "application/json"},
            json=steel_payload(account, settings, api_key), timeout=T_CREATE)
    except requests.RequestException as e:
        raise StageTimeout("create session", type(e).__name__)
    try:
        data = r.json()
    except Exception:
        raise SteelError(f"Steel HTTP {r.status_code} bukan JSON")
    if r.status_code >= 400 or not data.get("websocketUrl"):
        pesan = str(data.get("message") or data.get("error")
                    or r.status_code)[:160]
        if r.status_code in (408, 429, 502, 503, 504):
            raise StageTimeout("create session", f"HTTP {r.status_code}")
        raise SteelError(f"Steel buat session gagal: {pesan}")
    return data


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
    cookies = [{"name": "sessionid", "value": account["sessionid"],
                "domain": ".instagram.com", "path": "/",
                "httpOnly": True, "secure": True}]
    ds = ds_user_id_from_sessionid(account["sessionid"])
    if ds:
        cookies.append({"name": "ds_user_id", "value": ds,
                        "domain": ".instagram.com", "path": "/",
                        "secure": True})
    context.add_cookies(cookies)


def _set_ua(page, account, settings):
    ua = (account.get("ua") or settings.get("ua") or UA_DEFAULT).strip()
    if not ua:
        return
    try:
        cdp = page.context.new_cdp_session(page)
        cdp.send("Emulation.setUserAgentOverride", {"userAgent": ua})
    except Exception:
        pass  # best-effort; gagal UA tidak menggagalkan aksi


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


def _tombol_ada(page, teks_list):
    for teks in teks_list:
        try:
            btn = page.get_by_role("button", name=teks, exact=True)
            if btn.count() and btn.first.is_visible():
                return btn.first
        except Exception:
            continue
    return None


def _klik_follow(page, tunggu_ms=T_TUNGGU_MS):
    """Return 'sudah follow'/'klik follow'/None.
    Raise StageTimeout kalau tombol tidak muncul (sebelum klik),
    ClickUncertain kalau klik dicoba tapi hasilnya tidak pasti."""
    if _tombol_ada(page, ("Following", "Requested",
                          "Mengikuti", "Diminta")):
        return "sudah follow"
    btn = _tombol_ada(page, ("Follow", "Follow Back",
                             "Ikuti", "Ikuti Balik"))
    if btn is None:
        # beri waktu halaman selesai render sekali
        try:
            page.wait_for_selector(
                "button", timeout=tunggu_ms, state="visible")
        except Exception as e:
            raise StageTimeout("tunggu tombol follow",
                               type(e).__name__)
        btn = _tombol_ada(page, ("Follow", "Follow Back",
                                 "Ikuti", "Ikuti Balik"))
        if btn is None:
            if _tombol_ada(page, ("Following", "Requested",
                                  "Mengikuti", "Diminta")):
                return "sudah follow"
            return None
    try:
        btn.click(timeout=T_KLIK_MS)
    except Exception as e:
        raise ClickUncertain(f"klik follow uncertain: "
                             f"{type(e).__name__}")
    return "klik follow"


def _klik_like(page, tunggu_ms=T_TUNGGU_MS):
    for label in ("Unlike", "Batal Suka"):
        try:
            if page.locator(f'svg[aria-label="{label}"]').count():
                return "sudah like"
        except Exception:
            pass
    ikon = None
    for label in ("Like", "Suka"):
        try:
            loc = page.locator(f'svg[aria-label="{label}"]').first
            if loc.count():
                ikon = loc
                break
        except Exception:
            continue
    if ikon is None:
        try:
            page.wait_for_selector("article, main",
                                   timeout=tunggu_ms, state="visible")
        except Exception as e:
            raise StageTimeout("tunggu tombol like", type(e).__name__)
        for label in ("Like", "Suka"):
            try:
                loc = page.locator(f'svg[aria-label="{label}"]').first
                if loc.count():
                    ikon = loc
                    break
            except Exception:
                continue
        if ikon is None:
            return None
    try:
        ikon.click(timeout=T_KLIK_MS)
    except Exception as e:
        raise ClickUncertain(f"klik like uncertain: {type(e).__name__}")
    return "klik like"


def _klik_unfollow(page, tunggu_ms=T_TUNGGU_MS):
    """Klik Following -> Unfollow. Klik uncertain tidak di-retry."""
    btn = _tombol_ada(page, ("Following", "Mengikuti"))
    if btn is None:
        try:
            page.wait_for_selector("button", timeout=tunggu_ms,
                                   state="visible")
        except Exception as e:
            raise StageTimeout("tunggu tombol following",
                               type(e).__name__)
        btn = _tombol_ada(page, ("Following", "Mengikuti"))
        if btn is None:
            if _tombol_ada(page, ("Follow", "Follow Back",
                                  "Ikuti", "Ikuti Balik")):
                return "sudah tidak follow"
            return None
    try:
        btn.click(timeout=T_KLIK_MS)
    except Exception as e:
        raise ClickUncertain(f"klik following uncertain: "
                             f"{type(e).__name__}")
    page.wait_for_timeout(1200)
    konfirmasi = _tombol_ada(page, ("Unfollow", "Berhenti Mengikuti"))
    if konfirmasi is None:
        raise ClickUncertain("klik following terjadi, tombol unfollow "
                             "tidak ketemu")
    try:
        konfirmasi.click(timeout=T_KLIK_MS)
    except Exception as e:
        raise ClickUncertain(f"klik unfollow uncertain: "
                             f"{type(e).__name__}")
    return "klik unfollow"


def _hemat_media(context):
    """Blokir gambar/video/font (hemat kuota proxy/Steel).
    Teks + tombol tetap dimuat. Best-effort."""
    try:
        def handler(route):
            try:
                if route.request.resource_type in (
                        "image", "media", "font"):
                    route.abort()
                else:
                    route.continue_()
            except Exception:
                pass
        context.route("**/*", handler)
    except Exception:
        pass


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
    try:
        session = create(api_key, account, settings)
        profile_id = session.get("profileId") or profile_id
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
            if settings.get("hemat_media", True):
                _hemat_media(context)
            _inject_cookies(context, account)
            page = context.pages[0] if context.pages else context.new_page()
            _set_ua(page, account, settings)
            try:
                page.goto(url, wait_until="domcontentloaded",
                          timeout=T_GOTO_MS)
            except Exception as e:
                teks = str(e)
                status = classify_page(teks, url)
                if status == "proxy_failed":
                    return {"status": "proxy_failed",
                            "info": f"proxy gagal di tahap goto: "
                                    f"{teks[:120]}",
                            "profile_id": profile_id}
                if _is_timeout_error(e):
                    raise StageTimeout("goto", type(e).__name__)
                raise
            page.wait_for_timeout(random.randint(2500, 4500))
            _dismiss_dialogs(page)
            status = classify_page(_page_text(page), page.url)
            if status != "ok":
                return {"status": status,
                        "info": f"halaman IG: {status} di {page.url[:80]}",
                        "profile_id": profile_id}
            if aksi is None:
                return {"status": "ok", "info": "halaman IG bersih",
                        "profile_id": profile_id}
            if aksi == "follow" and settings.get(
                    "screenshot_sebelum_follow"):
                _screenshot(page, account)
            if aksi == "follow":
                hasil = _klik_follow(
                    page, int(settings.get("tunggu_follow_ms")
                              or T_TUNGGU_MS))
            elif aksi == "unfollow":
                hasil = _klik_unfollow(
                    page, int(settings.get("tunggu_follow_ms")
                              or T_TUNGGU_MS))
            else:
                hasil = _klik_like(
                    page, int(settings.get("tunggu_like_ms")
                              or T_TUNGGU_MS))
            if not hasil:
                status = classify_page(_page_text(page), page.url)
                if status != "ok":
                    return {"status": status,
                            "info": f"sesudah buka target: {status}",
                            "profile_id": profile_id}
                return {"status": "macet",
                        "info": f"tombol {aksi} tidak ketemu di halaman "
                                "(target hilang/private?)",
                        "profile_id": profile_id}
            page.wait_for_timeout(random.randint(2500, 4000))
            _dismiss_dialogs(page)
            status = classify_page(_page_text(page), page.url)
            if status != "ok":
                return {"status": status, "clicked": True,
                        "info": f"sesudah {hasil}: {status}",
                        "profile_id": profile_id}
            return {"status": "ok", "info": hasil, "clicked": True,
                    "profile_id": profile_id}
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
    for percobaan in range(1, retry_maks + 2):
        try:
            # release credits: _attempt_once mengembalikan lewat
            # kunci _credits kalau deps menyediakannya; jalur asli
            # memakai wrapper _attempt_dengan_credits di bawah.
            hasil = attempt_fn(api_key, account, settings, url, aksi,
                               deps)
            total_credits += float(hasil.pop("_credits", 0) or 0)
            hasil.setdefault("clicked", False)
            hasil.setdefault("uncertain", False)
            hasil["attempts"] = percobaan
            hasil["credits_used"] = total_credits
            hasil.setdefault("profile_id", profile_id)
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
            if percobaan <= retry_maks:
                sleep(BACKOFF[min(percobaan - 1, len(BACKOFF) - 1)])
                continue
            return {"status": "timeout",
                    "info": f"{e} — gagal sesudah {percobaan} percobaan, "
                            "klik belum terjadi",
                    "profile_id": profile_id, "clicked": False,
                    "uncertain": False, "attempts": percobaan,
                    "credits_used": total_credits}
        except SteelError as e:
            return {"status": "macet", "info": str(e),
                    "profile_id": profile_id, "clicked": False,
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

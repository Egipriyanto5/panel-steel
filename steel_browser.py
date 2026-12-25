"""Aksi IG lewat Steel cloud browser (model Kernel).

Alur per aksi:
1. POST https://api.steel.dev/v1/sessions
   header Steel-Api-Key: <diisi Egi di Setting, tidak dilog>
   body persistProfile=true, userAgent custom dari Setting
   (default Android Chrome), profileId per akun (kalau sudah ada),
   proxyUrl sticky per akun WAJIB (proxy mati/belum lengkap =
   session tidak dibuat), timeout 900000 (15 mnt)
2. Playwright connect_over_cdp(websocketUrl dari respons)
3. Inject cookie sessionid IG ke context (profile Steel menyimpan
   cookie sesudah release; inject ulang tiap session supaya
   sessionid terbaru dari dashboard selalu yang dipakai)
4. Buka halaman target, klasifikasi teks halaman, klik Follow/Like
5. SELALU release: POST /v1/sessions/{id}/release
   (profile tersimpan saat release; profileId respons disimpan akun)
"""
import random
import time

import requests

from engine import STEEL_BASE, ProxyError, classify_key_error, \
    classify_page, ds_user_id_from_sessionid, is_proxy_error, \
    steel_payload


class SteelError(Exception):
    def __init__(self, pesan, status_code=0):
        super().__init__(pesan)
        self.status_code = status_code
        self.key_error = classify_key_error(f"{status_code} {pesan}")


def _credits(data):
    """creditsUsed dari respons Steel (session/release), kalau ada.
    Diperlakukan sebagai biaya USD tercatat; tidak ada = estimasi
    durasi $0.10/jam di _jalankan, ditandai credits_used None."""
    if not isinstance(data, dict):
        return None
    for k in ("creditsUsed", "credits_used", "costUsd", "cost_usd", "cost"):
        try:
            if data.get(k) is not None:
                return float(data[k])
        except (TypeError, ValueError):
            pass
    for v in data.values():
        if isinstance(v, dict):
            c = _credits(v)
            if c is not None:
                return c
    return None


def create_session(api_key, account, settings):
    if not api_key:
        raise SteelError("API key Steel belum diisi di Setting")
    r = requests.post(
        STEEL_BASE + "/v1/sessions",
        headers={"Steel-Api-Key": api_key,
                 "Content-Type": "application/json"},
        json=steel_payload(account, settings), timeout=60)
    try:
        data = r.json()
    except Exception:
        raise SteelError(f"Steel HTTP {r.status_code} bukan JSON", r.status_code)
    if r.status_code >= 400 or not data.get("websocketUrl"):
        # Pesan error Steel tidak memuat API key; potong pendek saja.
        pesan = str(data.get("message") or data.get("error")
                    or data.get("code") or r.status_code)[:160]
        raise SteelError(f"Steel buat session gagal: {pesan}", r.status_code)
    return data


def release_session(api_key, session_id):
    """Release + ambil creditsUsed dari respons kalau Steel memberi."""
    if not session_id:
        return None
    try:
        r = requests.post(f"{STEEL_BASE}/v1/sessions/{session_id}/release",
                          headers={"Steel-Api-Key": api_key}, timeout=30)
        try:
            return _credits(r.json())
        except Exception:
            return None
    except Exception:
        return None  # timeout 15 menit Steel jadi pengaman terakhir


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


def _page_text(page):
    try:
        return page.evaluate(
            "() => document.body ? document.body.innerText : ''") or ""
    except Exception:
        return ""


def _dismiss_dialogs(page):
    for teks in ("Not Now", "Nanti Saja", "Allow all cookies",
                 "Allow essential and optional cookies", "Decline optional cookies"):
        try:
            btn = page.get_by_role("button", name=teks, exact=True)
            if btn.count() and btn.first.is_visible():
                btn.first.click(timeout=2000)
                page.wait_for_timeout(800)
        except Exception:
            pass


def _klik_follow(page):
    # Sudah follow / requested = sukses (jangan klik lagi = unfollow).
    for teks in ("Following", "Requested", "Mengikuti", "Diminta"):
        try:
            if page.get_by_role("button", name=teks, exact=True).count():
                return "sudah follow"
        except Exception:
            pass
    for teks in ("Follow", "Follow Back", "Ikuti", "Ikuti Balik"):
        try:
            btn = page.get_by_role("button", name=teks, exact=True)
            if btn.count() and btn.first.is_visible():
                btn.first.click(timeout=5000)
                return "klik follow"
        except Exception:
            continue
    return None


def _klik_like(page):
    for label in ("Unlike", "Batal Suka"):
        try:
            if page.locator(f'svg[aria-label="{label}"]').count():
                return "sudah like"
        except Exception:
            pass
    for label in ("Like", "Suka"):
        try:
            ikon = page.locator(f'svg[aria-label="{label}"]').first
            if ikon.count():
                ikon.click(timeout=5000)
                return "klik like"
        except Exception:
            continue
    return None


def _jalankan(api_key, account, settings, url, aksi=None):
    """Buka url di Steel; aksi None = health check saja.
    Return {status, info, profile_id}."""
    session = None
    mulai = time.time()
    kotak = []
    def selesai(d):
        kotak.append(d); return d
    try:
        session = create_session(api_key, account, settings)
        profile_id = session.get("profileId") or account.get(
            "steel_profile_id") or ""
        from playwright.sync_api import sync_playwright
        with sync_playwright() as pw:
            browser = pw.chromium.connect_over_cdp(session["websocketUrl"])
            try:
                context = (browser.contexts[0] if browser.contexts
                           else browser.new_context())
                _inject_cookies(context, account)
                page = context.pages[0] if context.pages else context.new_page()
                try:
                    page.goto(url, wait_until="domcontentloaded",
                              timeout=60000)
                except Exception as e:
                    teks = f"{type(e).__name__}: {e}"
                    if is_proxy_error(teks):
                        # Aksi IG belum terjadi: aman ganti IP + ulangi.
                        return selesai({"status": "macet",
                                "proxy_failed": True,
                                "info": f"proxy failed saat buka IG: "
                                        f"{teks[:140]}",
                                "profile_id": profile_id})
                    raise
                page.wait_for_timeout(random.randint(2500, 4500))
                if "chrome-error" in (page.url or "") or \
                        is_proxy_error(_page_text(page)):
                    return selesai({"status": "macet",
                            "proxy_failed": True,
                            "info": "proxy failed di session Steel "
                                    f"(halaman error browser {page.url[:60]})",
                            "profile_id": profile_id})
                _dismiss_dialogs(page)
                teks_awal=_page_text(page)
                if not teks_awal.strip():
                    return selesai({"status":"blank_render","info":"halaman IG blank (render kosong) sebelum klik","profile_id":profile_id,"clicked":False})
                status = classify_page(teks_awal, page.url)
                if status != "ok":
                    return selesai({"status": status,
                            "info": f"halaman IG: {status} di {page.url[:80]}",
                            "profile_id": profile_id})
                if aksi is None:
                    return selesai({"status": "ok", "info": "halaman IG bersih",
                            "profile_id": profile_id})
                try:
                    hasil = _klik_follow(page) if aksi == "follow" else _klik_like(page)
                except Exception as e:
                    return selesai({"status":"uncertain","uncertain":True,"clicked":True,"info":f"exception saat/sesudah klik, tidak retry: {type(e).__name__}","profile_id":profile_id})
                if not hasil:
                    status = classify_page(_page_text(page), page.url)
                    if status != "ok":
                        return selesai({"status": status,
                                "info": f"sesudah buka target: {status}",
                                "profile_id": profile_id})
                    return selesai({"status": "macet",
                            "info": f"tombol {aksi} tidak ketemu di halaman "
                                    "(target hilang/private?)",
                            "profile_id": profile_id})
                page.wait_for_timeout(random.randint(2500, 4000))
                _dismiss_dialogs(page)
                status = classify_page(_page_text(page), page.url)
                if status != "ok":
                    return selesai({"status": status,
                            "info": f"sesudah {hasil}: {status}",
                            "profile_id": profile_id})
                return selesai({"status": "ok", "info": hasil,"clicked":True,
                        "profile_id": profile_id})
            finally:
                try:
                    browser.close()
                except Exception:
                    pass
    except ProxyError as e:
        # Proxy wajib tapi mati/belum lengkap: session tidak dibuat.
        return selesai({"status": "macet", "info": str(e), "profile_id": "",
                        "proxy_failed": True})
    except SteelError as e:
        return selesai({"status": "macet", "info": str(e), "profile_id": "",
                        "steel_create_failed": True,
                        "proxy_failed": is_proxy_error(str(e)),
                        "key_error": e.key_error})
    except Exception as e:
        teks = f"{type(e).__name__}: {e}"
        if is_proxy_error(teks):
            return selesai({"status": "macet", "proxy_failed": True,
                    "info": teks[:200], "profile_id": ""})
        status = classify_page(teks)
        return selesai({"status": status if status != "ok" else "macet",
                "info": teks[:200], "profile_id": "", "clicked": False})
    finally:
        credits = release_session(api_key, session.get("id")) if session else None
        if kotak:
            d = kotak[0]
            d["session_id"] = (session or {}).get("id") or ""
            d["credits_used"] = credits
            durasi = max(0.0, time.time() - mulai)
            d["cost_usd"] = round(credits, 4) if credits is not None else (
                round(durasi / 3600 * 0.10, 4) if session else 0.0)
            d["cost_estimasi"] = credits is None


def do_action(api_key, account, settings, action, target):
    url = target if action == "like" else \
        f"https://www.instagram.com/{target}/"
    return _jalankan(api_key, account, settings, url, aksi=action)


def health_check(api_key, account, settings):
    return _jalankan(api_key, account, settings,
                     f"https://www.instagram.com/{account['nama']}/",
                     aksi=None)

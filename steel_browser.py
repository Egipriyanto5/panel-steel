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
import re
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
    # Hanya field biaya eksplisit level atas / billing; jangan rekursi
    # ke angka acak. NaN/Infinity/negatif ditolak.
    import math
    for src in (data, data.get("billing") if isinstance(data.get("billing"),dict) else {}):
        for k in ("creditsUsed", "credits_used", "costUsd", "cost_usd"):
            try:
                if src.get(k) is not None:
                    v=float(src[k])
                    if math.isfinite(v) and 0<=v<10000: return v
            except (TypeError, ValueError):
                pass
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
    """Release (retry 1x, anti orphan) + creditsUsed kalau ada."""
    if not session_id:
        return None
    for _ in range(2):
        try:
            r = requests.post(f"{STEEL_BASE}/v1/sessions/{session_id}/release",
                              headers={"Steel-Api-Key": api_key}, timeout=30)
            if r.status_code < 400:
                try: return _credits(r.json())
                except Exception: return None
        except Exception:
            pass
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


def _scoped_text(page):
    """Teks dialog/heading/tombol saja: caption/bio/komentar tidak
    boleh memicu klasifikasi suspend/feedback."""
    try:
        return page.evaluate("""() => {
          const sel='[role=dialog],[role=alertdialog],[role=alert],[role=status],[role=banner],header h1,header h2,h1,h2';
          return [...document.querySelectorAll(sel)]
            .filter(e=>e.offsetParent!==null)
            .map(e=>e.innerText||e.getAttribute('aria-label')||'').join('\\n');
        }""") or ""
    except Exception:
        return ""
def _ua_readback(page, account, settings):
    try:
        d=page.evaluate("""() => ({ua:navigator.userAgent,
          platform:(navigator.userAgentData||{}).platform||'',
          mobile:(navigator.userAgentData||{}).mobile,
          w:innerWidth,h:innerHeight,touch:navigator.maxTouchPoints||0})""") or {}
    except Exception:
        return {}
    from engine import account_user_agent
    mau=account_user_agent(account,settings)
    d["ua_match"]=(d.get("ua")==mau)
    if "Android" in mau:
        d["ua_match"]=bool(d["ua_match"] and (not d.get("platform") or "Android" in str(d.get("platform"))) and d.get("mobile") is not False and int(d.get("touch") or 0)>0 and int(d.get("w") or 9999)<=600)
    return d
def _dismiss_dialogs(page, account=None):
    if account is not None and account.get("_stop_check") and not account["_stop_check"](): return
    for teks in ("Not Now", "Nanti Saja", "Allow all cookies",
                 "Allow essential and optional cookies", "Decline optional cookies"):
        try:
            btn = page.get_by_role("button", name=teks, exact=True)
            if btn.count() and btn.first.is_visible():
                btn.first.click(timeout=2000)
                page.wait_for_timeout(800)
        except Exception:
            pass


def _visible(loc):
    try: return bool(loc.count() and loc.first.is_visible())
    except Exception: return False
def _klik_follow(page, account=None, target=""):
    if target:
        try:
            ht=page.evaluate("() => {const h=document.querySelector('header'); return h?h.innerText:''}") or ""
            if isinstance(ht,str) and ht and target.lower() not in ht.lower(): return None
        except Exception: pass
    # Scope header profil target saja: tombol rekomendasi/komentar
    # di luar header tidak boleh diklik/dianggap sukses.
    scope=page.locator("header").first
    for teks in ("Following", "Requested", "Mengikuti", "Diminta"):
        if _visible(scope.get_by_role("button", name=teks, exact=True)):
            return "sudah follow"
    for teks in ("Follow", "Follow Back", "Ikuti", "Ikuti Balik"):
        btn = scope.get_by_role("button", name=teks, exact=True)
        if _visible(btn):
            if account is not None: account["_click_attempted"]=True
            btn.first.click(timeout=5000)  # exception = uncertain, JANGAN klik tombol lain
            return "klik follow"
    return None


def _klik_like(page, account=None, target=""):
    if target:
        code=target.rstrip("/").split("/")[-1]
        try:
            hrefs=page.evaluate("() => {const a=document.querySelector('article'); return a?[...a.querySelectorAll('a')].map(x=>x.getAttribute('href')||''):[]}") or []
            if isinstance(hrefs,list) and hrefs and not any(code in str(h) for h in hrefs): return None
        except Exception: pass
    scope=page.locator("article").first
    for label in ("Unlike", "Batal Suka"):
        if _visible(scope.locator(f'svg[aria-label="{label}"]')):
            return "sudah like"
    for label in ("Like", "Suka"):
        ikon = scope.locator(f'svg[aria-label="{label}"]')
        if _visible(ikon):
            if account is not None: account["_click_attempted"]=True
            ikon.first.click(timeout=5000)
            return "klik like"
    return None


def _hrefs(page):
    try:
        out=page.evaluate("() => [...document.querySelectorAll('a')].filter(a=>a.offsetParent!==null).map(a=>a.getAttribute('href')||'')") or []
        return out
    except Exception: return []
def _verify_login_target(page,account,url,aksi):
    """(ok,info): login = link profil sendiri; target follow di URL, like shortcode di URL."""
    hrefs=[str(h).lower() for h in _hrefs(page)]; nama=str(account.get("nama") or "").lower()
    if nama and not any(h.rstrip("/")=="/"+nama for h in hrefs):
        return False,"login IG tidak terverifikasi (link profil sendiri tidak ada)"
    try:
        home=page.evaluate('() => !!document.querySelector("svg[aria-label=Home],svg[aria-label=Beranda]")')
        if home is False:
            return False,"login IG tidak terverifikasi (indikator home tidak ada)"
    except Exception: pass
    from urllib.parse import urlparse
    seg_raw=[x for x in urlparse(page.url or "").path.split("/") if x]
    seg=[x.lower() for x in seg_raw]
    if aksi=="follow" or aksi is None:
        target=url.rstrip("/").split("/")[-1].lower()
        if seg!=[target]: return False,"target follow tidak cocok URL"
    if aksi=="like":
        code=url.rstrip("/").split("/")[-1]  # shortcode case-sensitive
        if len(seg_raw)<2 or seg[0] not in ("p","reel","reels","tv") or seg_raw[1]!=code:
            return False,"target like tidak cocok URL"
    return True,""
def _state_sesudah(page,aksi):
    labels=("Following","Requested","Mengikuti","Diminta") if aksi=="follow" else ("Unlike","Batal Suka")
    scope=page.locator("header").first if aksi=="follow" else page.locator("article").first
    for teks in labels:
        loc=(scope.get_by_role("button",name=teks,exact=True) if aksi=="follow"
             else scope.locator(f'svg[aria-label="{teks}"]'))
        try:
            first=getattr(loc,"first",loc)
            if loc.count() and (not hasattr(first,"is_visible") or first.is_visible()): return True
        except Exception: pass
    return False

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
        profile_id = session.get("profileId") or ""  # jangan fallback profile key lain
        from playwright.sync_api import sync_playwright
        with sync_playwright() as pw:
            browser = pw.chromium.connect_over_cdp(session["websocketUrl"], timeout=30000)
            try:
                context = (browser.contexts[0] if browser.contexts
                           else browser.new_context())
                _inject_cookies(context, account)
                page = context.pages[0] if context.pages else context.new_page()
                try: page.set_viewport_size({"width":412,"height":915})
                except Exception:
                    return selesai({"status":"macet","info":"viewport mobile gagal diset, stop sebelum IG","profile_id":profile_id,"clicked":False})
                try: page.set_default_timeout(15000)
                except Exception: pass
                account["_click_attempted"]=False
                # UA readback SEBELUM IG: mismatch = stop, jangan sentuh IG.
                try: page.goto("about:blank", timeout=15000)
                except Exception: pass
                ua_info=_ua_readback(page,account,settings)
                if not ua_info.get("ua") or ua_info.get("ua_match") is not True:
                    return selesai({"status":"macet","info":"UA efektif tidak cocok pin profile, stop sebelum IG","profile_id":profile_id,"clicked":False,"ua_effective":ua_info.get("ua",""),"ua_match":False})
                if account.get("_stop_check") and not account["_stop_check"]():
                    return selesai({"status":"macet","info":"dihentikan sebelum buka IG","profile_id":profile_id,"clicked":False})
                try:
                    page.goto(url, wait_until="domcontentloaded",
                              timeout=60000)
                except Exception as e:
                    teks = f"{type(e).__name__}: {e}"
                    if "429" in teks or "too many requests" in teks.lower():
                        return selesai({"status":"rate_limit","info":"HTTP 429 saat buka IG (bukan proxy)","profile_id":profile_id,"clicked":False})
                    if is_proxy_error(teks):
                        # Aksi IG belum terjadi: aman ganti IP + ulangi.
                        return selesai({"status": "macet",
                                "proxy_failed": True,
                                "info": f"proxy failed saat buka IG: "
                                        f"{teks[:140]}",
                                "profile_id": profile_id})
                    raise
                page.wait_for_timeout(random.randint(2500, 4500))
                _teks_page=_page_text(page)
                if "429" in _teks_page[:2000] and classify_page(_scoped_text(page),page.url)=="rate_limit":
                    return selesai({"status":"rate_limit","info":"429 di halaman IG (bukan proxy)","profile_id":profile_id,"clicked":False})
                if "chrome-error" in (page.url or "") or \
                        is_proxy_error(_teks_page):
                    return selesai({"status": "macet",
                            "proxy_failed": True,
                            "info": "proxy failed di session Steel "
                                    f"(halaman error browser {page.url[:60]})",
                            "profile_id": profile_id})
                teks_awal=_page_text(page)
                # Klasifikasi scope dialog/banner/heading saja, BUKAN
                # teks penuh (caption/bio/komentar tidak memicu).
                status = classify_page(_scoped_text(page), page.url)
                if status=="ok" and len(teks_awal.strip())<20:
                    return selesai({"status":"blank_render","info":"halaman IG blank/konten utama kosong sebelum klik","profile_id":profile_id,"clicked":False})
                if status != "ok":
                    return selesai({"status": status,
                            "info": f"halaman IG: {status} di {page.url[:80]}",
                            "profile_id": profile_id,
                            "ua_effective":ua_info.get("ua",""),"ua_match":ua_info.get("ua_match")})
                _dismiss_dialogs(page,account)
                okv,infov=_verify_login_target(page,account,url,aksi)
                if not okv:
                    return selesai({"status":"login" if "login" in infov else "macet","info":infov,"profile_id":profile_id,"clicked":False})
                if aksi is None:
                    return selesai({"status": "ok", "login_verified": True, "info": "halaman IG bersih, login terverifikasi",
                            "profile_id": profile_id,
                            "ua_effective":ua_info.get("ua",""),"ua_match":ua_info.get("ua_match")})
                if account.get("_stop_check") and not account["_stop_check"]():
                    return selesai({"status":"macet","info":"dihentikan sebelum klik","profile_id":profile_id,"clicked":False})
                if time.time()-mulai>180:
                    return selesai({"status":"macet","info":"deadline session 180 detik sebelum klik","profile_id":profile_id,"clicked":False})
                account["_click_attempted"]=False
                try:
                    _tgt=url.rstrip("/").split("/")[-1]
                    hasil = _klik_follow(page,account,_tgt) if aksi == "follow" else _klik_like(page,account,_tgt)
                except Exception as e:
                    return selesai({"status":"uncertain","uncertain":True,"clicked":True,"info":f"exception saat/sesudah klik, tidak retry: {type(e).__name__}","profile_id":profile_id})
                if not hasil:
                    status = classify_page(_scoped_text(page), page.url)
                    if status != "ok":
                        return selesai({"status": status,
                                "info": f"sesudah buka target: {status}",
                                "profile_id": profile_id})
                    return selesai({"status": "macet",
                            "info": f"tombol {aksi} tidak ketemu di halaman "
                                    "(target hilang/private?)",
                            "profile_id": profile_id})
                page.wait_for_timeout(random.randint(2500, 4000))
                status = classify_page(_scoped_text(page), page.url)
                _dismiss_dialogs(page,account)
                if status != "ok":
                    return selesai({"status": status,
                            "info": f"sesudah {hasil}: {status}","clicked":True,"uncertain":hasil.startswith("klik"),
                            "profile_id": profile_id})
                if hasil.startswith("klik") and not _state_sesudah(page,aksi):
                    return selesai({"status":"uncertain","uncertain":True,"clicked":True,"info":"state sesudah klik tidak terverifikasi, tidak klik ulang","profile_id":profile_id})
                return selesai({"status": "ok", "info": hasil,"clicked":hasil.startswith("klik"),
                        "profile_id": profile_id,
                        "ua_effective":ua_info.get("ua",""),"ua_match":ua_info.get("ua_match")})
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
        if account.get("_click_attempted"):
            # Proxy exception SESUDAH klik = uncertain, bukan retry IP.
            return selesai({"status":"uncertain","uncertain":True,"clicked":True,"info":f"exception sesudah klik, tidak retry: {teks[:140]}","profile_id":""})
        if is_proxy_error(teks):
            return selesai({"status": "macet", "proxy_failed": True,
                    "info": teks[:200], "profile_id": ""})
        status = classify_page(teks)
        if aksi and session and status=="ok":
            return selesai({"status":"uncertain","uncertain":True,"clicked":True,"info":f"exception fase tidak pasti, tidak retry: {teks[:140]}","profile_id":""})
        return selesai({"status": status if status != "ok" else "macet",
                "info": teks[:200], "profile_id": "", "clicked": False})
    finally:
        credits = release_session(api_key, session.get("id")) if session else None
        _rel_gagal = bool(session and credits is None)
        if credits is None and session: credits=_credits(session)
        if kotak:
            d = kotak[0]
            if _rel_gagal:
                d["release_unknown"]=True  # orphan mungkin, timeout Steel pengaman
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

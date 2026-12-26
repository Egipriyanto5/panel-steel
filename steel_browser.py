"""Aksi IG lewat Steel cloud browser (model Kernel).

Alur per aksi:
1. POST https://api.steel.dev/v1/sessions
   header Steel-Api-Key: <diisi Egi di Setting, tidak dilog>
   body persistProfile=true, userAgent custom dari Setting
   (default Android Chrome), profileId per akun (kalau sudah ada),
   proxyUrl sticky per akun WAJIB (proxy mati/belum lengkap =
   session tidak dibuat), timeout 900000 (15 mnt)
2. Playwright connect_over_cdp(websocketUrl dari respons)
3. Readback fingerprint di about:blank (UA persis pin +
   userAgentData platform/mobile/client-hints + viewport/touch):
   mismatch = STOP, cookie belum di-inject, IG belum disentuh.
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
punya budget cleanup sendiri yang terbatas). Semua hasil membawa
ua_effective/ua_match supaya usage mencatat UA efektif, bukan
hanya pin yang diminta.
"""
import random
import re
import time
from urllib.parse import urlparse

import requests

from engine import STEEL_BASE, ProxyError, classify_key_error, \
    classify_page, ds_user_id_from_sessionid, is_proxy_error, \
    steel_payload

_DEADLINE_TOTAL_S = 180
_VIEWPORT = {"width": 412, "height": 915}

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
const seg = href => {
  try {
    return new URL(href, location.href).pathname.split('/').filter(Boolean);
  } catch (_) { return []; }
};
"""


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


def create_session(api_key, account, settings, timeout=60):
    if not api_key:
        raise SteelError("API key Steel belum diisi di Setting")
    r = requests.post(
        STEEL_BASE + "/v1/sessions",
        headers={"Steel-Api-Key": api_key,
                 "Content-Type": "application/json"},
        json=steel_payload(account, settings),
        timeout=max(1.0, min(60.0, float(timeout or 60))))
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


def release_session(api_key, session_id, timeout=35):
    """Release (retry 1x, anti orphan) + creditsUsed kalau ada.
    timeout = budget total cleanup, bukan per percobaan."""
    if not session_id:
        return None
    batas = time.time() + max(1.0, float(timeout or 35))
    for _ in range(2):
        sisa = batas - time.time()
        if sisa <= 0:
            break
        try:
            r = requests.post(f"{STEEL_BASE}/v1/sessions/{session_id}/release",
                              headers={"Steel-Api-Key": api_key},
                              timeout=max(1.0, min(30.0, sisa)))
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
    # Verifikasi inject benar-benar masuk (nilai tidak dilog/dilaporkan).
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


def _page_text(page):
    try:
        return page.evaluate(
            "() => document.body ? document.body.innerText : ''") or ""
    except Exception:
        return ""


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
    return classify_page(teks, _url_path(url))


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


def _scoped_text(page):
    """Teks dialog/alert/status/banner + heading di luar
    header/article saja: caption/bio/komentar tidak boleh memicu
    klasifikasi suspend/feedback. Dialog fixed tetap terdeteksi
    (visible via rect/checkVisibility, bukan offsetParent)."""
    try:
        return page.evaluate("""() => {
          %s
          const sel = '[role=dialog],[role=alertdialog],[aria-modal="true"],'
                    + '[role=alert],[role=status],[role=banner]';
          const els = [...document.querySelectorAll(sel)]
            .filter(e => vis(e) && inv(e));
          els.push(...[...document.querySelectorAll('h1,h2')]
            .filter(e => vis(e) && inv(e) &&
                    !e.closest('header,article,[role=dialog],[role=alertdialog]')));
          return els.map(e => (e.innerText ||
                               e.getAttribute('aria-label') || '').trim())
                    .filter(Boolean).join('\\n');
        }""" % _JS_VIS) or ""
    except Exception:
        return ""


def _ua_readback(page, account, settings):
    """Fingerprint efektif, fail-closed. Semua sinyal wajib cocok
    dengan pin Android Chrome mobile: UA persis, userAgentData
    platform/mobile, client-hints high-entropy (platform/mobile/
    arsitektur/model/versi Chrome), navigator.platform/vendor,
    viewport persis yang diset, screen portrait mobile, touch +
    pointer coarse. Sinyal hilang = mismatch, bukan lolos."""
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
            dpr: window.devicePixelRatio || 0,
            touch: navigator.maxTouchPoints || 0,
            coarse: !!(window.matchMedia &&
                       matchMedia('(pointer: coarse)').matches),
          };
        }""") or {}
    except Exception:
        d = {}
    if not isinstance(d, dict):
        d = {}
    from engine import account_user_agent
    mau = account_user_agent(account, settings)
    alasan = []
    if not d.get("ua") or d.get("ua") != mau:
        alasan.append("userAgent tidak sama pin")
    if d.get("platform") != "Android":
        alasan.append("userAgentData.platform bukan Android")
    if d.get("mobile") is not True:
        alasan.append("userAgentData.mobile bukan true")
    m = re.search(r"Chrome/(\d+)", mau)
    major = m.group(1) if m else ""
    brands = d.get("brands")
    if not isinstance(brands, list) or not brands:
        alasan.append("client hints brands kosong")
    else:
        chrome_brands = [b for b in brands if isinstance(b, dict) and
                         str(b.get("brand") or "") in
                         ("Chromium", "Google Chrome")]
        if not chrome_brands or any(
                str(b.get("version") or "").split(".")[0] != major
                for b in chrome_brands):
            alasan.append("client hints brand/versi Chrome tidak cocok pin")
    hi = d.get("hi")
    if not isinstance(hi, dict) or d.get("hi_err"):
        alasan.append("client hints high-entropy tidak terbaca")
    else:
        if hi.get("platform") != "Android":
            alasan.append("client hints platform bukan Android")
        if hi.get("mobile") is not True:
            alasan.append("client hints mobile bukan true")
        if not str(hi.get("architecture") or "").lower().startswith("arm"):
            alasan.append("client hints architecture bukan arm")
        if str(hi.get("bitness") or "") not in ("32", "64"):
            alasan.append("client hints bitness tidak valid")
        if not str(hi.get("model") or "").strip():
            alasan.append("client hints model kosong")
        pv = str(hi.get("platformVersion") or "").strip()
        if not pv or not pv[0].isdigit():
            alasan.append("client hints platformVersion kosong")
        full = str(hi.get("uaFullVersion") or "")
        if not full or full.split(".")[0] != major:
            alasan.append("client hints uaFullVersion tidak cocok pin")
        fvl = hi.get("fullVersionList")
        if isinstance(fvl, list) and fvl:
            cb = [b for b in fvl if isinstance(b, dict) and
                  str(b.get("brand") or "") in ("Chromium", "Google Chrome")]
            if not cb or any(str(b.get("version") or "").split(".")[0] != major
                             for b in cb):
                alasan.append("client hints fullVersionList tidak cocok pin")
    navp = str(d.get("nav_platform") or "")
    if not (navp.startswith("Linux") and
            ("arm" in navp.lower() or "aarch64" in navp.lower())):
        alasan.append("navigator.platform bukan Linux arm")
    if d.get("vendor") != "Google Inc.":
        alasan.append("navigator.vendor bukan Google Inc.")
    try:
        w, h = int(d.get("w") or 0), int(d.get("h") or 0)
        sw, sh = int(d.get("screen_w") or 0), int(d.get("screen_h") or 0)
        touch = int(d.get("touch") or 0)
        dpr = float(d.get("dpr") or 0)
    except (TypeError, ValueError):
        w = h = sw = sh = touch = 0
        dpr = 0.0
    if (w, h) != (_VIEWPORT["width"], _VIEWPORT["height"]):
        alasan.append(f"viewport {w}x{h} bukan "
                      f"{_VIEWPORT['width']}x{_VIEWPORT['height']}")
    if not (320 <= sw <= 600 and sh > sw and abs(sw - w) <= 2):
        alasan.append(f"screen {sw}x{sh} bukan portrait mobile")
    if touch <= 0:
        alasan.append("maxTouchPoints 0")
    if d.get("coarse") is not True:
        alasan.append("pointer bukan coarse")
    if not (1.0 <= dpr <= 4.0):
        alasan.append("devicePixelRatio tidak valid")
    d["ua_match"] = not alasan
    d["ua_mismatch"] = alasan
    return d


def _first_visible(loc, cap=20):
    """Locator pertama yang BENAR visible (is_visible + bounding
    box > 0), memeriksa semua kandidat — bukan .first buta yang
    bisa elemen hidden sementara kandidat lain tampil."""
    try:
        n = min(int(loc.count()), cap)
    except Exception:
        return None
    for i in range(n):
        try:
            cand = loc.nth(i)
            if not cand.is_visible():
                continue
            box = cand.bounding_box()
            if box and box.get("width", 0) > 0 and box.get("height", 0) > 0:
                return cand
        except Exception:
            continue
    return None


def _visible(loc):
    return _first_visible(loc) is not None


def _dismiss_dialogs(page, account=None, deadline=None):
    """Tutup dialog jinak saja (Not Now / cookie). Tombol harus
    visible dan, untuk Not Now, berada di dalam dialog/banner —
    bukan tombol sejenis di konten utama. Klasifikasi ulang
    sesudah dismiss dilakukan pemanggil."""
    if account is not None and account.get("_stop_check") and not account["_stop_check"]():
        return False
    ada = False
    for teks in ("Not Now", "Nanti Saja", "Allow all cookies",
                 "Allow essential and optional cookies",
                 "Decline optional cookies"):
        try:
            btns = page.get_by_role("button", name=teks, exact=True)
            n = min(int(btns.count()), 10)
        except Exception:
            continue
        for i in range(n):
            if deadline and time.time() >= deadline:
                return ada
            try:
                btn = btns.nth(i)
                if not btn.is_visible():
                    continue
                box = btn.bounding_box()
                if not box or box.get("width", 0) <= 0:
                    continue
                if teks in ("Not Now", "Nanti Saja") and not btn.evaluate(
                        "e => !!e.closest('[role=dialog],[role=alertdialog],"
                        "[role=banner]')"):
                    continue
                sisa_ms = 2000
                if deadline:
                    sisa_ms = max(1, min(2000,
                                         int((deadline - time.time()) * 1000)))
                btn.click(timeout=sisa_ms)
                ada = True
                page.wait_for_timeout(800)
                break
            except Exception:
                continue
    return ada


def _scope(page, kind, target):
    """Header/article yang TERIKAT target, bukan elemen pertama.
    header: link /<username>/ visible atau teks persis username
    visible di dalam header itu. article: link /p|reel|tv/<code>/
    visible (shortcode case-sensitive) di dalam article itu.
    Kandidat di dialog menang atas main (post modal), lalu main.
    Tidak ketemu/ambigu tanpa ikatan = None (fail-closed)."""
    target = str(target or "").strip()
    if kind not in ("header", "article") or not target:
        return None
    try:
        n = page.evaluate("""([kind, target]) => {
          %s
          document.querySelectorAll('[data-panel-scope]')
            .forEach(e => e.removeAttribute('data-panel-scope'));
          const t = target.toLowerCase();
          const matched = [...document.querySelectorAll(kind)]
            .filter(vis).filter(el => {
              if (kind === 'header') {
                const link = [...el.querySelectorAll('a[href]')].some(a => {
                  const s = seg(a.getAttribute('href'));
                  return s.length === 1 && s[0].toLowerCase() === t &&
                         vis(a);
                });
                const heading = [...el.querySelectorAll('h1,h2')].some(e =>
                  vis(e) && (e.textContent || '').trim().toLowerCase() === t);
                const leaf = [...el.querySelectorAll('span,div,a')].some(e =>
                  vis(e) && e.children.length === 0 &&
                  (e.textContent || '').trim().toLowerCase() === t);
                return link || heading || leaf;
              }
              return [...el.querySelectorAll('a[href]')].some(a => {
                const s = seg(a.getAttribute('href'));
                if (!(s.length >= 2 &&
                      ['p','reel','reels','tv'].includes(s[0].toLowerCase()) &&
                      s[1] === target)) return false;
                return vis(a) ||
                       [...a.querySelectorAll('img,video')].some(vis);
              });
            });
          if (!matched.length) return 0;
          const rank = el =>
            el.closest('[role=dialog],[role=alertdialog]') ? 0 :
            el.closest('main') ? 1 : 2;
          matched.sort((a, b) => rank(a) - rank(b) ||
                       a.getBoundingClientRect().top -
                       b.getBoundingClientRect().top);
          matched[0].setAttribute('data-panel-scope', '1');
          return matched.length;
        }""" % _JS_VIS, [kind, target])
    except Exception:
        return None
    if not n:
        return None
    loc = page.locator(f'{kind}[data-panel-scope="1"]')
    return loc if _visible(loc) else None


def _klik_follow(page, account=None, target="", timeout_ms=5000):
    scope = _scope(page, "header", target)
    if scope is None:
        return None
    for teks in ("Following", "Requested", "Mengikuti", "Diminta",
                 f"Following {target}", f"Requested {target}"):
        if _visible(scope.get_by_role("button", name=teks, exact=True)):
            return "sudah follow"
    for teks in ("Follow", "Follow Back", "Ikuti", "Ikuti Balik",
                 f"Follow {target}", f"Follow Back {target}"):
        btn = _first_visible(
            scope.get_by_role("button", name=teks, exact=True))
        if btn is not None:
            if account is not None:
                account["_click_attempted"] = True
            btn.click(timeout=max(1, int(timeout_ms)))  # exception = uncertain, JANGAN klik tombol lain
            return "klik follow"
    return None


def _klik_like(page, account=None, target="", timeout_ms=5000):
    scope = _scope(page, "article", target)
    if scope is None:
        return None
    for label in ("Unlike", "Batal Suka"):
        if _visible(scope.locator(f'svg[aria-label="{label}"]')):
            return "sudah like"
    for label in ("Like", "Suka"):
        ikon = _first_visible(scope.locator(f'svg[aria-label="{label}"]'))
        if ikon is not None:
            if account is not None:
                account["_click_attempted"] = True
            ikon.click(timeout=max(1, int(timeout_ms)))
            return "klik like"
    return None


def _login_indicators(page, nama):
    """Indikator login kuat dari chrome aplikasi, bukan konten
    halaman target: link profil sendiri di nav (di luar
    main/article — link di header profil target/komentar tidak
    dihitung), ikon nav terautentikasi, CTA Log in/Sign up,
    tombol Edit profile (bukti kepemilikan halaman sendiri)."""
    try:
        d = page.evaluate("""(nama) => {
          %s
          const t = String(nama || '').toLowerCase();
          const own = a => {
            const s = seg(a.getAttribute('href'));
            return s.length === 1 && s[0].toLowerCase() === t;
          };
          const navProfile = [...document.querySelectorAll('a[href]')]
            .some(a => vis(a) && inv(a) && own(a) && !a.closest('main,article'));
          const labelMap = {
            'home': 'home', 'beranda': 'home',
            'search': 'search', 'cari': 'search',
            'explore': 'explore', 'jelajahi': 'explore',
            'reels': 'reels',
            'messages': 'messages', 'pesan': 'messages',
            'direct': 'messages', 'kirim pesan': 'messages',
            'notifications': 'notifications',
            'notifikasi': 'notifications',
            'new post': 'new_post', 'create': 'new_post',
            'buat postingan baru': 'new_post',
            'profile': 'profile', 'profil': 'profile',
          };
          const icons = new Set();
          document.querySelectorAll('svg[aria-label]').forEach(s => {
            if (!vis(s) || !inv(s) || s.closest('main,article')) return;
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
          const editProfile = [...document.querySelectorAll('a[href],button')]
            .some(e => vis(e) && inv(e) && !e.closest('article') &&
                  ['edit profile', 'edit profil'].includes(
                    (e.innerText || e.textContent || '')
                      .trim().toLowerCase()));
          return {nav_profile: navProfile, icons: [...icons],
                  login_cta: loginCta, edit_profile: editProfile};
        }""" % _JS_VIS, nama)
    except Exception:
        return None
    return d if isinstance(d, dict) else None


def _target_from_url(url, aksi):
    seg = [x for x in urlparse(str(url or "")).path.split("/") if x]
    if aksi == "like":
        return seg[1] if len(seg) >= 2 else ""
    return seg[0] if seg else ""


def _verify_login_target(page, account, url, aksi):
    """(ok,info): login wajib indikator kuat (nav profil sendiri +
    ikon Home + ikon nav lain; health: Edit profile + nav),
    target cocok path URL (query diabaikan), dan scope
    header/article terikat target benar-benar ada. Indikator
    tidak terbaca = gagal, bukan lolos."""
    nama = str(account.get("nama") or "").strip()
    if not nama:
        return False, "login IG tidak terverifikasi (nama akun kosong)"
    ind = _login_indicators(page, nama)
    if ind is None:
        return False, "login IG tidak terverifikasi (indikator tidak terbaca)"
    if ind.get("login_cta"):
        return False, "login IG tidak terverifikasi (CTA log in/sign up tampil)"
    icons = set(ind.get("icons") or [])
    nav_kuat = "home" in icons and len(icons) >= 2
    if aksi is None:
        # Health di profil sendiri: Edit profile membuktikan sesi
        # adalah pemilik halaman ini; link profil sendiri di nav
        # atau nav terautentikasi menguatkan. Header halaman saja
        # (tautologi URL sendiri) tidak cukup.
        if not (ind.get("edit_profile") and nav_kuat and
                (ind.get("nav_profile") or len(icons) >= 3)):
            return False, ("login IG tidak terverifikasi (indikator "
                           "pemilik profil/nav tidak lengkap)")
    elif not (ind.get("nav_profile") and nav_kuat):
        return False, ("login IG tidak terverifikasi (link profil "
                       "sendiri di nav/ikon nav tidak lengkap)")
    seg_raw = [x for x in urlparse(page.url or "").path.split("/") if x]
    seg = [x.lower() for x in seg_raw]
    target = _target_from_url(url, aksi)
    if aksi == "like":
        if (len(seg_raw) < 2 or seg[0] not in ("p", "reel", "reels", "tv")
                or seg_raw[1] != target):
            return False, "target like tidak cocok URL"
        if _scope(page, "article", target) is None:
            return False, "article terikat shortcode target tidak ketemu"
    else:
        if seg != [target.lower()]:
            return False, "target follow tidak cocok URL"
        if _scope(page, "header", target) is None:
            return False, "header terikat username target tidak ketemu"
    return True, ""


def _main_state(page):
    """Keadaan konten utama: teks/media/tombol visible di main.
    None = tidak terbaca (fail-closed sebagai blank)."""
    try:
        d = page.evaluate("""() => {
          %s
          const main = document.querySelector('main,[role=main]');
          const mainVis = !!(main && vis(main));
          const root = mainVis ? main : document.body;
          if (!root) return {main_vis: false, teks: 0, media: 0,
                             tombol: 0, spinner: false};
          return {
            main_vis: mainVis,
            teks: (root.innerText || '').trim().length,
            media: [...root.querySelectorAll('img,video')].filter(vis).length,
            tombol: [...root.querySelectorAll('button,a[href]')]
                      .filter(vis).length,
            spinner: [...root.querySelectorAll(
                        '[role=progressbar],[aria-busy="true"]')]
                       .some(vis),
          };
        }""" % _JS_VIS)
    except Exception:
        return None
    return d if isinstance(d, dict) else None


def _is_blank(page):
    """Blank = konten utama kosong, bukan sekadar teks body pendek:
    nav/footer saja tidak menyelamatkan main yang kosong/spinner."""
    st = _main_state(page)
    if st is None:
        return True
    if not st.get("main_vis"):
        return int(st.get("teks") or 0) < 20
    return (int(st.get("teks") or 0) < 20 and
            not int(st.get("media") or 0) and
            not int(st.get("tombol") or 0))


def _state_sesudah(page, aksi, target=""):
    labels = ("Following", "Requested", "Mengikuti", "Diminta") \
        if aksi == "follow" else ("Unlike", "Batal Suka")
    # Scope diikat ulang ke target: node bisa diganti IG sesudah klik,
    # dan state di header/article lain tidak membuktikan apa-apa.
    scope = _scope(page, "header" if aksi == "follow" else "article",
                   target)
    if scope is None:
        return False
    for teks in labels:
        loc = (scope.get_by_role("button", name=teks, exact=True)
               if aksi == "follow"
               else scope.locator(f'svg[aria-label="{teks}"]'))
        if _visible(loc):
            return True
    return False


def _jalankan(api_key, account, settings, url, aksi=None):
    """Buka url di Steel; aksi None = health check saja.
    Return {status, info, profile_id, ua_effective, ua_match, ...}."""
    session = None
    mulai = time.time()
    deadline = mulai + _DEADLINE_TOTAL_S
    kotak = []
    # Holder supaya SEMUA jalur hasil (termasuk exception/proxy/
    # blank/uncertain) mencatat UA efektif + profile ke usage.
    holder = {"ua_effective": "", "ua_match": None,
              "ua_platform": "", "ua_mobile": None, "profile_id": ""}
    account["_click_attempted"] = False

    def sisa_ms(cap_ms):
        return max(0, min(int(cap_ms), int((deadline - time.time()) * 1000)))

    def sisa_total_ms():
        return max(0, int((deadline - time.time()) * 1000))

    def selesai(d):
        d.setdefault("clicked", bool(account.get("_click_attempted")))
        if holder["ua_effective"] and not d.get("ua_effective"):
            d["ua_effective"] = holder["ua_effective"]
        if d.get("ua_match") is None and holder["ua_match"] is not None:
            d["ua_match"] = holder["ua_match"]
        d.setdefault("ua_effective", holder["ua_effective"])
        d.setdefault("ua_match", holder["ua_match"])
        if holder["ua_platform"]:
            d.setdefault("ua_platform", holder["ua_platform"])
        if holder["ua_mobile"] is not None:
            d.setdefault("ua_mobile", holder["ua_mobile"])
        if holder["profile_id"] and not d.get("profile_id"):
            d["profile_id"] = holder["profile_id"]
        kotak.append(d)
        return d

    try:
        if sisa_ms(60000) < 5000:
            return selesai({"status": "macet",
                            "info": "deadline total sebelum buat session Steel",
                            "profile_id": "", "clicked": False})
        session = create_session(api_key, account, settings,
                                 timeout=sisa_ms(60000) / 1000.0)
        profile_id = session.get("profileId") or ""  # jangan fallback profile key lain
        holder["profile_id"] = profile_id
        from playwright.sync_api import sync_playwright
        with sync_playwright() as pw:
            if sisa_ms(30000) < 1000:
                return selesai({"status": "macet",
                                "info": "deadline total sebelum connect CDP",
                                "profile_id": profile_id, "clicked": False})
            browser = pw.chromium.connect_over_cdp(
                session["websocketUrl"], timeout=sisa_ms(30000))
            try:
                # Context/page bawaan profile bisa sudah membuka IG:
                # tutup semuanya, mulai dari page bersih about:blank
                # supaya fingerprint dibaca sebelum IG disentuh dan
                # sebelum cookie di-inject.
                context = (browser.contexts[0] if browser.contexts
                           else browser.new_context())
                for ctx in list(browser.contexts[1:]):
                    try: ctx.close()
                    except Exception: pass
                for pg in list(context.pages):
                    try: pg.close()
                    except Exception: pass
                page = context.new_page()
                try:
                    page.set_viewport_size(dict(_VIEWPORT))
                except Exception:
                    return selesai({"status": "macet",
                                    "info": "viewport mobile gagal diset, stop sebelum inject cookie/IG",
                                    "profile_id": profile_id, "clicked": False})
                try:
                    page.set_default_timeout(max(1, sisa_ms(15000)))
                except Exception:
                    pass
                try:
                    page.goto("about:blank",
                              timeout=max(1, sisa_ms(15000)))
                except Exception:
                    return selesai({"status": "macet",
                                    "info": "about:blank gagal, fingerprint tidak terbaca, stop sebelum inject cookie/IG",
                                    "profile_id": profile_id, "clicked": False})
                if not str(page.url or "").startswith("about:blank"):
                    return selesai({"status": "macet",
                                    "info": "page tidak di about:blank, stop sebelum inject cookie/IG",
                                    "profile_id": profile_id, "clicked": False})
                # UA readback SEBELUM inject cookie + sebelum IG:
                # mismatch apa pun = stop fail-closed.
                ua_info = _ua_readback(page, account, settings)
                holder["ua_effective"] = str(ua_info.get("ua") or "")[:512]
                holder["ua_match"] = ua_info.get("ua_match") is True
                holder["ua_platform"] = str(ua_info.get("platform") or "")
                holder["ua_mobile"] = ua_info.get("mobile")
                if ua_info.get("ua_match") is not True:
                    alasan = "; ".join(ua_info.get("ua_mismatch") or
                                       ["fingerprint tidak cocok"])
                    return selesai({"status": "macet",
                                    "info": f"fingerprint UA/viewport/touch tidak cocok, stop sebelum inject cookie/IG: {alasan}"[:240],
                                    "profile_id": profile_id, "clicked": False})
                if account.get("_stop_check") and not account["_stop_check"]():
                    return selesai({"status": "macet",
                                    "info": "dihentikan sebelum inject cookie/IG",
                                    "profile_id": profile_id, "clicked": False})
                # Cookie inject HANYA sesudah readback lolos.
                try:
                    inject_ok = _inject_cookies(context, account)
                except Exception:
                    inject_ok = False
                if not inject_ok:
                    return selesai({"status": "macet",
                                    "info": "inject cookie gagal/tidak terverifikasi, stop sebelum IG",
                                    "profile_id": profile_id, "clicked": False})
                if sisa_ms(60000) < 20000:
                    return selesai({"status": "macet",
                                    "info": "deadline total sebelum buka IG",
                                    "profile_id": profile_id, "clicked": False})
                try:
                    page.set_default_timeout(max(1, sisa_ms(15000)))
                except Exception:
                    pass
                try:
                    # Sisakan cadangan sesudah load untuk klasifikasi/
                    # verifikasi/klik di dalam deadline total.
                    resp = page.goto(
                        url, wait_until="domcontentloaded",
                        timeout=max(1000, sisa_ms(60000) - 15000))
                except Exception as e:
                    teks = _sanitize_teks(f"{type(e).__name__}: {e}")
                    if _is_rate_teks(teks):
                        return selesai({"status": "rate_limit",
                                        "info": "HTTP 429 saat buka IG (bukan proxy/blank)",
                                        "profile_id": profile_id,
                                        "clicked": False})
                    if is_proxy_error(teks):
                        # Aksi IG belum terjadi: aman ganti IP + ulangi.
                        return selesai({"status": "macet",
                                        "proxy_failed": True,
                                        "info": f"proxy failed saat buka IG: {teks[:140]}",
                                        "profile_id": profile_id,
                                        "clicked": False})
                    raise
                # Status HTTP respons utama menang atas teks halaman:
                # 429 bukan blank_render (retry ganti IP) bukan proxy.
                try:
                    http_status = int(resp.status) if resp is not None else 0
                except Exception:
                    http_status = 0
                if http_status == 429:
                    return selesai({"status": "rate_limit",
                                    "info": "HTTP 429 dari IG (bukan proxy/blank)",
                                    "profile_id": profile_id,
                                    "clicked": False})
                tunggu = min(random.randint(2500, 4500),
                             max(0, sisa_total_ms() - 10000))
                if tunggu > 0:
                    page.wait_for_timeout(tunggu)
                # Klasifikasi scope dialog/alert/status/banner +
                # heading luar header/article, BUKAN teks penuh
                # (caption/bio/komentar tidak memicu), URL tanpa query.
                status = _classify(_scoped_text(page), page.url)
                if status == "rate_limit":
                    return selesai({"status": "rate_limit",
                                    "info": "429 di halaman IG (bukan proxy/blank)",
                                    "profile_id": profile_id,
                                    "clicked": False})
                if status != "ok":
                    return selesai({"status": status,
                                    "info": f"halaman IG: {status} di {_url_path(page.url)[:80]}",
                                    "profile_id": profile_id,
                                    "clicked": False})
                teks_page = _page_text(page)
                if ("chrome-error" in (page.url or "") or
                        (len(teks_page.strip()) < 500 and
                         is_proxy_error(teks_page) and _is_blank(page))):
                    return selesai({"status": "macet",
                                    "proxy_failed": True,
                                    "info": "proxy failed di session Steel "
                                            f"(halaman error browser {_url_path(page.url)[:60]})",
                                    "profile_id": profile_id,
                                    "clicked": False})
                # Dialog jinak ditutup, lalu klasifikasi ULANG:
                # dialog yang baru muncul/terungkap sesudah dismiss
                # tetap tertangkap sebelum verifikasi/klik.
                _dismiss_dialogs(page, account, deadline=deadline)
                status = _classify(_scoped_text(page), page.url)
                if status != "ok":
                    return selesai({"status": status,
                                    "info": f"sesudah dismiss dialog: {status} di {_url_path(page.url)[:80]}",
                                    "profile_id": profile_id,
                                    "clicked": False})
                if _is_blank(page):
                    # Beri satu kesempatan render, lalu klasifikasi
                    # ulang + cek blank ulang sebelum vonis blank.
                    tunggu = min(1500, max(0, sisa_total_ms() - 8000))
                    if tunggu > 0:
                        page.wait_for_timeout(tunggu)
                    status = _classify(_scoped_text(page), page.url)
                    if status != "ok":
                        return selesai({"status": status,
                                        "info": f"sesudah tunggu render: {status}",
                                        "profile_id": profile_id,
                                        "clicked": False})
                    if _is_blank(page):
                        return selesai({"status": "blank_render",
                                        "info": "konten utama IG blank/kosong sebelum klik",
                                        "profile_id": profile_id,
                                        "clicked": False})
                okv, infov = _verify_login_target(page, account, url, aksi)
                if not okv:
                    return selesai({"status": "login" if "login" in infov else "macet",
                                    "info": infov,
                                    "profile_id": profile_id,
                                    "clicked": False})
                if aksi is None:
                    return selesai({"status": "ok", "login_verified": True,
                                    "info": "halaman IG bersih, login terverifikasi indikator kuat",
                                    "profile_id": profile_id,
                                    "clicked": False})
                if account.get("_stop_check") and not account["_stop_check"]():
                    return selesai({"status": "macet",
                                    "info": "dihentikan sebelum klik",
                                    "profile_id": profile_id,
                                    "clicked": False})
                if sisa_total_ms() < 8000:
                    return selesai({"status": "macet",
                                    "info": "deadline total session sebelum klik",
                                    "profile_id": profile_id,
                                    "clicked": False})
                account["_click_attempted"] = False
                target = _target_from_url(url, aksi)
                try:
                    hasil = (_klik_follow(page, account, target,
                                          timeout_ms=sisa_ms(5000))
                             if aksi == "follow" else
                             _klik_like(page, account, target,
                                        timeout_ms=sisa_ms(5000)))
                except Exception as e:
                    return selesai({"status": "uncertain", "uncertain": True,
                                    "clicked": True,
                                    "info": f"exception saat/sesudah klik, tidak retry: {type(e).__name__}",
                                    "profile_id": profile_id})
                if not hasil:
                    status = _classify(_scoped_text(page), page.url)
                    if status != "ok":
                        return selesai({"status": status,
                                        "info": f"sesudah buka target: {status}",
                                        "profile_id": profile_id,
                                        "clicked": False})
                    return selesai({"status": "macet",
                                    "info": f"tombol {aksi} tidak ketemu di scope target "
                                            "(target hilang/private?)",
                                    "profile_id": profile_id,
                                    "clicked": False})
                tunggu = min(random.randint(2500, 4000),
                             max(0, sisa_total_ms() - 3000))
                if tunggu > 0:
                    page.wait_for_timeout(tunggu)
                # Dismiss dialog jinak dulu, baru klasifikasi ulang:
                # dialog feedback/suspend tidak ikut tertutup oleh
                # daftar dismiss, jadi tetap terklasifikasi.
                _dismiss_dialogs(page, account, deadline=deadline)
                status = _classify(_scoped_text(page), page.url)
                if status != "ok":
                    return selesai({"status": status,
                                    "info": f"sesudah {hasil}: {status}",
                                    "clicked": True,
                                    "uncertain": hasil.startswith("klik"),
                                    "profile_id": profile_id})
                if hasil.startswith("klik") and not _state_sesudah(
                        page, aksi, target):
                    return selesai({"status": "uncertain", "uncertain": True,
                                    "clicked": True,
                                    "info": "state sesudah klik tidak terverifikasi di scope target, tidak klik ulang",
                                    "profile_id": profile_id})
                return selesai({"status": "ok", "info": hasil,
                                "clicked": hasil.startswith("klik"),
                                "profile_id": profile_id})
            finally:
                try:
                    browser.close()
                except Exception:
                    pass
    except ProxyError as e:
        # Proxy wajib tapi mati/belum lengkap: session tidak dibuat.
        return selesai({"status": "macet", "info": str(e), "profile_id": "",
                        "proxy_failed": True, "clicked": False})
    except SteelError as e:
        # 429 dari Steel = rate-limit Steel (cooldown key), BUKAN
        # rate_limit IG dan bukan proxy/blank.
        return selesai({"status": "macet", "info": str(e), "profile_id": "",
                        "steel_create_failed": True,
                        "steel_http_status": e.status_code,
                        "proxy_failed": bool(is_proxy_error(str(e)) and
                                             e.status_code != 429),
                        "key_error": e.key_error, "clicked": False})
    except Exception as e:
        teks = _sanitize_teks(f"{type(e).__name__}: {e}")
        if account.get("_click_attempted"):
            # Exception SESUDAH klik = uncertain, bukan retry IP.
            return selesai({"status": "uncertain", "uncertain": True,
                            "clicked": True,
                            "info": f"exception sesudah klik, tidak retry: {teks[:140]}",
                            "profile_id": holder["profile_id"]})
        if _is_rate_teks(teks):
            return selesai({"status": "rate_limit", "clicked": False,
                            "info": "HTTP 429 saat buka IG (bukan proxy/blank)",
                            "profile_id": holder["profile_id"]})
        if is_proxy_error(teks):
            return selesai({"status": "macet", "proxy_failed": True,
                            "info": teks[:200],
                            "profile_id": holder["profile_id"],
                            "clicked": False})
        if time.time() >= deadline:
            # Session mungkin terbuat di server walau client timeout:
            # release_unknown ditandai di finally bila session dikenal.
            return selesai({"status": "macet", "clicked": False,
                            "info": f"deadline total session/CDP {_DEADLINE_TOTAL_S} detik: {teks[:120]}",
                            "profile_id": holder["profile_id"]})
        if "timeout" in type(e).__name__.lower():
            # Timeout load/CDP sebelum klik: belum ada aksi IG,
            # bukan uncertain. Session server-side bisa saja terbuat
            # walau client timeout -> tandai release_unknown.
            d = {"status": "macet", "clicked": False,
                 "info": f"timeout sebelum klik (deadline total {_DEADLINE_TOTAL_S} detik): {teks[:120]}",
                 "profile_id": holder["profile_id"]}
            if not session:
                d["release_unknown"] = True
            return selesai(d)
        status = _classify(teks)
        return selesai({"status": status if status != "ok" else "macet",
                        "info": teks[:200],
                        "profile_id": holder["profile_id"],
                        "clicked": False})
    finally:
        credits = release_session(api_key, session.get("id")) if session else None
        _rel_gagal = bool(session and credits is None)
        if credits is None and session:
            credits = _credits(session)
        if kotak:
            d = kotak[0]
            if _rel_gagal:
                d["release_unknown"] = True  # orphan mungkin, timeout Steel pengaman
            d["session_id"] = (session or {}).get("id") or ""
            d["credits_used"] = credits
            durasi = max(0.0, time.time() - mulai)
            d["cost_usd"] = round(credits, 4) if credits is not None else (
                round(durasi / 3600 * 0.10, 4) if session else 0.0)
            d["cost_estimasi"] = credits is None
            # Usage mencatat UA efektif di semua jalur hasil.
            d.setdefault("ua_effective", holder["ua_effective"])
            if d.get("ua_match") is None:
                d["ua_match"] = holder["ua_match"]


def do_action(api_key, account, settings, action, target):
    url = target if action == "like" else \
        f"https://www.instagram.com/{target}/"
    return _jalankan(api_key, account, settings, url, aksi=action)


def health_check(api_key, account, settings):
    return _jalankan(api_key, account, settings,
                     f"https://www.instagram.com/{account['nama']}/",
                     aksi=None)

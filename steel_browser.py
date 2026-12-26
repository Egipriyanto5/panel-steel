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
"""
import copy
import hashlib
import ipaddress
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
# Device pin per akun: viewport/DPR deterministik dari nama akun
# (stabil antar session/profile/key, beda antar akun supaya tidak
# semua akun fingerprint-nya identik). Catatan jujur: akun lama
# yang sebelumnya selalu 412x915 bisa berubah SEKALI ke device
# pin-nya pada session pertama sesudah fix ini, lalu stabil.
# Model/platformVersion client-hints tetap dari Steel (tidak
# bisa dipin dari sini) dan dicatat di hasil; kalau engine nanti
# menyimpan fingerprint_profiles per profile, pin itu yang menang
# dan mismatch = stop (lihat _device_pin).
_DEVICES = (
    {"width": 412, "height": 915, "dpr": 2.625},
    {"width": 393, "height": 873, "dpr": 2.75},
    {"width": 412, "height": 892, "dpr": 2.625},
    {"width": 360, "height": 800, "dpr": 3.0},
    {"width": 393, "height": 851, "dpr": 2.75},
)


def _device_pin(account):
    """Device (viewport/DPR) yang dipin buat akun ini.
    fingerprint_profiles[<key_id>] / device_pin akun (kalau engine
    menyimpannya) menang; selain itu deterministik dari nama."""
    a = account or {}
    kandidat = None
    fp = a.get("fingerprint_profiles")
    if isinstance(fp, dict):
        kandidat = fp.get(a.get("_steel_key_id") or "")
    if not isinstance(kandidat, dict):
        kandidat = a.get("device_pin") if isinstance(
            a.get("device_pin"), dict) else None
    if isinstance(kandidat, dict):
        try:
            w = int(kandidat.get("width")); h = int(kandidat.get("height"))
            dpr = float(kandidat.get("dpr"))
        except (TypeError, ValueError):
            w = h = 0; dpr = 0.0
        if 320 <= w <= 480 and 640 <= h <= 1000 and h > w and \
                1.75 <= dpr <= 4.0:
            return {"width": w, "height": h, "dpr": dpr, "sumber": "pin"}
        # Pin tersimpan rusak: jangan diam-diam ganti device.
        return None
    nama = str(a.get("nama") or "").strip().lower()
    if not nama:
        return dict(_DEVICES[0], sumber="default")
    idx = int(hashlib.sha256(("device:" + nama).encode()).hexdigest(), 16) \
        % len(_DEVICES)
    return dict(_DEVICES[idx], sumber="nama")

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


def _timeout_total(budget_s, maks_s):
    """(connect, read) requests yang JUMLAHNYA <= budget.
    timeout float tunggal di requests berlaku per fase
    (connect lalu read), jadi total bisa 2x budget/deadline."""
    total = max(1.0, min(float(maks_s), float(budget_s or maks_s)))
    connect = max(0.5, min(5.0, total / 3.0))
    return (connect, max(0.5, total - connect))


def create_session(api_key, account, settings, timeout=60):
    if not api_key:
        raise SteelError("API key Steel belum diisi di Setting")
    payload = steel_payload(account, settings)
    # Cap timeout session di sisi browser (orphan maksimum 5 mnt),
    # apa pun yang payload engine minta.
    try:
        payload["timeout"] = min(int(payload.get("timeout") or
                                     _STEEL_TIMEOUT_MS_MAKS),
                                 _STEEL_TIMEOUT_MS_MAKS)
    except (TypeError, ValueError):
        payload["timeout"] = _STEEL_TIMEOUT_MS_MAKS
    r = requests.post(
        STEEL_BASE + "/v1/sessions",
        headers={"Steel-Api-Key": api_key,
                 "Content-Type": "application/json"},
        json=payload,
        timeout=_timeout_total(timeout, 60))
    try:
        data = r.json()
    except Exception:
        raise SteelError(f"Steel HTTP {r.status_code} bukan JSON", r.status_code)
    if not isinstance(data, dict):
        raise SteelError(f"Steel HTTP {r.status_code} JSON bukan objek",
                         r.status_code)
    ws = str(data.get("websocketUrl") or "")
    if r.status_code >= 400 or not ws.startswith(("ws://", "wss://")):
        # Pesan error Steel tidak memuat API key; potong pendek saja.
        pesan = str(data.get("message") or data.get("error")
                    or data.get("code") or r.status_code)[:160]
        raise SteelError(f"Steel buat session gagal: {pesan}", r.status_code)
    return data


def _release_session_status(api_key, session_id, timeout=20):
    """(ok, credits, http_status): release sukses TANPA field
    credits tetap ok (bukan release_unknown palsu yang menahan
    penyimpanan profile). Retry 1x hanya untuk network/5xx/429;
    401/403/404 tidak di-retry dan ok=False (profile persistence
    tidak terbukti). timeout = budget total cleanup."""
    sid = str(session_id or "")
    if not re.fullmatch(r"[A-Za-z0-9_-]{4,80}", sid):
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
                try: return True, _credits(r.json()), status
                except Exception: return True, None, status
            if status not in (408, 429) and status < 500:
                break
        except Exception:
            status = 0
    return False, None, status  # timeout session Steel (<=5 mnt) pengaman terakhir


def release_session(api_key, session_id, timeout=20):
    """Kompatibilitas: creditsUsed kalau ada, selain itu None."""
    return _release_session_status(api_key, session_id, timeout)[1]


def _expected_profile(account):
    """Profile yang benar-benar diminta steel_payload untuk key
    aktif (replikasi ikatan key-nya): profile returned Steel wajib
    sama dengan ini kalau tidak kosong."""
    kid = account.get("_steel_key_id") or ""
    profiles = account.get("steel_profiles") or {}
    pid = profiles.get(kid) if kid else ""
    if not pid and kid and account.get("steel_profile_key_id") == kid:
        pid = account.get("steel_profile_id")
    return str(pid or "")


def _inject_cookies(context, account):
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
    """Teks body, atau None kalau evaluate gagal (BUKAN string
    kosong yang bisa dibaca sebagai halaman bersih)."""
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


def _scoped_text(page):
    """Teks yang boleh memicu klasifikasi suspend/feedback/429:
    dialog/alertdialog/aria-modal, alert/status/banner di luar
    article/header, overlay fixed besar TANPA role, dan heading
    di main/overlay di luar header/article. Semua wajib seen
    (di viewport + tidak ter-occlusion); caption/bio/komentar,
    saran di aside, dan teks post modal di dalam article tidak
    ikut. Dialog yang ter-occlusion overlay lain tidak dihitung
    (overlay di atasnya yang dihitung)."""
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


def _classify_scoped(page):
    """Klasifikasi halaman sekarang. Return status classify_page,
    atau "evaluate_error" kalau teks scope tidak terbaca —
    tidak pernah "ok" dari kegagalan evaluate."""
    teks = _scoped_text(page)
    if teks is None:
        return "evaluate_error"
    return _classify(teks, page.url)


def _ua_readback(page, account, settings, device=None):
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
    if not isinstance(d, dict):
        d = {}
    mau = account_user_agent(account, settings)
    d["ua_pin"] = mau
    alasan = []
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
        # Chrome Android modern (pin Chrome sekarang) 64-bit;
        # bitness 32/hilang tidak konsisten dengan pin ini.
        if str(hi.get("bitness") or "") != "64":
            alasan.append("client hints bitness bukan 64")
        model = str(hi.get("model") or "").strip()
        if len(model) < 2 or model.upper() == "K":
            alasan.append("client hints model kosong/placeholder K")
        elif model_pin and model_pin.upper() != "K":
            norm = lambda s: re.sub(r"[^a-z0-9]", "", s.lower())
            if norm(model) != norm(model_pin):
                alasan.append("client hints model beda model pin UA")
        pv = str(hi.get("platformVersion") or "").strip()
        m_pv = re.fullmatch(r"(\d+)\.(\d+)\.(\d+)", pv)
        if not m_pv or not (10 <= int(m_pv.group(1)) <= 20):
            alasan.append("client hints platformVersion tidak valid")
        elif android_pin > 10 and int(m_pv.group(1)) != android_pin:
            alasan.append("client hints platformVersion beda Android pin")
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
    mau_device = device or _device_pin(account) or _DEVICES[0]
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
    # Fingerprint efektif dicatat apa adanya buat usage/pin
    # berikutnya (model/platformVersion dari client-hints Steel,
    # bukan yang kita karang).
    hi = d.get("hi") if isinstance(d.get("hi"), dict) else {}
    d["device_pin"] = {k: mau_device[k] for k in ("width", "height", "dpr")}
    d["fingerprint"] = {
        "model": str(hi.get("model") or "")[:60],
        "platform_version": str(hi.get("platformVersion") or "")[:20],
        "architecture": str(hi.get("architecture") or "")[:20],
        "viewport": f"{w}x{h}", "dpr": dpr, "touch": touch,
    }
    d["ua_match"] = not alasan
    d["ua_mismatch"] = list(dict.fromkeys(alasan))
    return d


def _viewport_bukti_independen(page, cdp, device):
    """Bukti viewport di luar JS halaman (innerWidth yang baru
    saja kita set lewat emulasi = tautologis kalau sendirian):
    CDP Page.getLayoutMetrics (layout viewport renderer) +
    ukuran PNG screenshot about:blank (hasil render nyata,
    viewport x DPR). Keduanya wajib cocok pin device.
    Return (ok, info)."""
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
    try:
        png = page.screenshot(type="png")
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


def _loc_seen(loc, full=True, scroll=False):
    """Satu locator benar-benar terlihat: Playwright visible +
    rect (penuh untuk kontrol kecil) di viewport + elementFromPoint
    tidak ter-occlusion overlay lain. scroll=True hanya untuk
    kandidat yang akan diklik (scroll dulu, baru nilai occlusion
    di posisi klik); cek state tidak menggeser halaman."""
    try:
        if not loc.is_visible():
            return False
        if scroll:
            try:
                loc.scroll_into_view_if_needed(timeout=1500)
            except Exception:
                return False
        box = loc.bounding_box()
        if not box or box.get("width", 0) <= 0 or box.get("height", 0) <= 0:
            return False
        fn = "seenFull" if full else "seen"
        return bool(loc.evaluate(
            "e => { %s return %s(e); }" % (_JS_VIS, fn)))
    except Exception:
        return False


def _first_visible(loc, cap=20, scroll=False):
    """Kandidat pertama yang seenFull (di viewport penuh, tidak
    ter-occlusion) — bukan .first buta, bukan elemen di bawah
    fold/di balik dialog yang is_visible-nya tetap true."""
    try:
        n = min(int(loc.count()), cap)
    except Exception:
        return None
    for i in range(n):
        cand = loc.nth(i)
        if _loc_seen(cand, full=True, scroll=scroll):
            return cand
    return None


def _visible(loc):
    return _first_visible(loc) is not None


def _dismiss_dialogs(page, account=None, deadline=None):
    """Tutup dialog jinak saja (Not Now / cookie). Tombol wajib
    seenFull (di viewport, tidak ter-occlusion) di dalam dialog/
    banner/overlay fixed — bukan tombol sejenis di konten utama.
    Dialog yang teksnya terklasifikasi feedback/suspend/429/login
    TIDAK pernah di-dismiss (tidak menyembunyikan sinyal sebelum
    klasifikasi ulang pemanggil)."""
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
                if not _loc_seen(btn, full=True):
                    continue
                wadah = btn.evaluate("""e => {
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
                      return txt(n).slice(0, 2000);
                    }
                    n = n.parentElement;
                  }
                  return null;
                }""" % _JS_VIS)
                if wadah is None:
                    continue
                if _classify(wadah, "") != "ok":
                    continue
                sisa_ms = 2000
                if deadline:
                    sisa_ms = max(1, min(2000,
                                         int((deadline - time.time()) * 1000)))
                btn.click(timeout=sisa_ms)
                ada = True
                tunggu = 800
                if deadline:
                    tunggu = max(0, min(800, int(
                        (deadline - time.time()) * 1000) - 500))
                if tunggu > 0:
                    page.wait_for_timeout(tunggu)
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
                const leaf = [...el.querySelectorAll('span,div,a')].some(e =>
                  seenFull(e) && e.children.length === 0 &&
                  (e.textContent || '').trim().toLowerCase() === t);
                return link || heading || leaf;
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
          if (!matched.length) return 0;
          const rank = el =>
            inOverlay(el) ? 0 : el.closest('main') ? 1 : 2;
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
    # Scope besar tidak wajib penuh di viewport, tapi wajib seen.
    return loc if _loc_seen(loc, full=False) else None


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
            scope.get_by_role("button", name=teks, exact=True),
            scroll=True)
        if btn is not None:
            # Scroll bisa memicu dialog feedback: klasifikasi ulang
            # + occlusion ulang tepat sebelum klik.
            if _classify_scoped(page) != "ok":
                return None
            if not _loc_seen(btn, full=True):
                return None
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
        ikon = _first_visible(scope.locator(f'svg[aria-label="{label}"]'),
                              scroll=True)
        if ikon is not None:
            if _classify_scoped(page) != "ok":
                return None
            if not _loc_seen(ikon, full=True):
                return None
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
        if _scope(page, "article", target) is None:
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


def _is_blank(page):
    """Blank = konten utama kosong, bukan sekadar teks body pendek:
    nav/footer saja tidak menyelamatkan main yang kosong/spinner."""
    st = _main_state(page)
    if st is None or not st.get("main_vis"):
        # Tanpa main yang seen (halaman login/suspend sudah
        # terklasifikasi sebelum cek ini) = blank, teks nav/footer
        # tidak menyelamatkan.
        return True
    konten = bool(int(st.get("media") or 0) or int(st.get("tombol") or 0))
    if st.get("spinner") and not konten:
        return True
    return int(st.get("teks") or 0) < 20 and not konten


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


def _egress_dalam_session(page, account, deadline):
    """Buktikan egress DARI DALAM session Steel sebelum cookie
    di-inject/IG disentuh. Browser (lewat proxyUrl session) membuka
    endpoint IP/negara; hasil wajib IP valid + negara 2 huruf, dan
    cocok dengan tes proxy engine buat akun+salt yang sama
    (account proxy_ip/proxy_country) kalau engine sudah mencatatnya.
    Return (ok, ip, negara, info). Gagal/beda = pra-IG, aman
    rotasi IP oleh engine. Catatan jujur: kunjungan ini masuk
    history profile Steel (tanpa cookie IG, belum di-inject)."""
    def sisa_ms(cap):
        return max(0, min(int(cap), int((deadline - time.time()) * 1000)))
    ip = negara = ""
    # Satu endpoint JSON dulu; fallback ipify + country terpisah.
    percobaan = ("https://ipapi.co/json/",)
    for endpoint in percobaan:
        if sisa_ms(20000) < 3000:
            return False, "", "", "deadline sebelum bukti egress Steel"
        try:
            resp = page.goto(endpoint, wait_until="domcontentloaded",
                             timeout=max(1000, sisa_ms(20000) - 2000))
            if resp is not None and int(resp.status) >= 400:
                continue
            teks = _page_text(page)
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
            if sisa_ms(20000) >= 3000:
                page.goto("https://api.ipify.org",
                          wait_until="domcontentloaded",
                          timeout=max(1000, sisa_ms(15000) - 2000))
                ip = (_page_text(page) or "").strip()
            if ip and sisa_ms(15000) >= 3000:
                page.goto(f"https://ipapi.co/{ip}/country/",
                          wait_until="domcontentloaded",
                          timeout=max(1000, sisa_ms(10000) - 1000))
                negara = (_page_text(page) or "").strip().upper()
        except Exception:
            pass
    try:
        ip = str(ipaddress.ip_address(ip)) if ip else ""
    except ValueError:
        ip = ""
    if not ip or not re.fullmatch(r"[A-Z]{2}", negara or ""):
        return False, ip, negara, ("egress Steel tidak terbukti "
                                   "(IP/negara dari dalam session kosong)")
    mau_ip = str(account.get("proxy_ip") or "").strip()
    # proxy_ip engine hanya berlaku buat salt yang sama; snapshot
    # salt tugas harus sama dengan salt tes (proxy_ip_salt).
    salt_tugas = account.get("_proxy_salt_snapshot",
                             account.get("proxy_salt") or 0)
    try:
        salt_sama = int(account.get("proxy_ip_salt") or 0) == int(salt_tugas or 0)
    except (TypeError, ValueError):
        salt_sama = False
    if mau_ip and salt_sama and ip != mau_ip:
        return False, ip, negara, (f"egress Steel {ip} beda IP tes proxy "
                                   f"{mau_ip} (salt sama), stop sebelum IG")
    mau_negara = str(account.get("proxy_country") or "").strip().upper()
    if mau_negara and salt_sama and negara != mau_negara:
        return False, ip, negara, (f"egress Steel negara {negara} beda "
                                   f"tes proxy {mau_negara}, stop sebelum IG")
    return True, ip, negara, "egress Steel terbukti dari dalam session"


def _jalankan(api_key, account, settings, url, aksi=None):
    """Buka url di Steel; aksi None = health check saja.
    Return {status, info, profile_id, ua_effective, ua_match, ...}."""
    session = None
    mulai = time.time()
    deadline = mulai + _DEADLINE_TOTAL_S
    kotak = []
    fase = ["create"]
    # Holder supaya SEMUA jalur hasil (termasuk exception/proxy/
    # blank/uncertain) mencatat UA pin + UA efektif + profile ke
    # usage. ua_match mulai False (belum terbukti): profile baru
    # tidak disimpan pemanggil sebelum readback benar-benar lolos.
    # Snapshot immutable: settings + field akun (termasuk
    # _proxy_snapshot/_proxy_salt_snapshot/_ua_snapshot) dibekukan
    # sekarang. Setting live yang berubah di tengah tugas TIDAK
    # mengubah proxy/UA/profile session yang sedang dibuat, dan
    # yang dites engine = yang dipakai di sini.
    settings_beku = copy.deepcopy(settings or {})
    account_beku = {k: copy.deepcopy(v) for k, v in (account or {}).items()
                    if not callable(v)}
    device = _device_pin(account_beku)
    try:
        ua_pin = account_user_agent(account_beku, settings_beku)
    except Exception:
        ua_pin = ""
    holder = {"ua_pin": ua_pin, "ua_effective": "", "ua_match": False,
              "ua_platform": "", "ua_mobile": None, "profile_id": "",
              "egress_ip": "", "egress_country": "",
              "device_pin": ({k: device[k] for k in ("width", "height", "dpr")}
                             if device else None),
              "fingerprint": {}}
    account["_click_attempted"] = False
    account.pop("_inject_info", None)

    def sisa_ms(cap_ms):
        return max(0, min(int(cap_ms), int((deadline - time.time()) * 1000)))

    def sisa_total_ms():
        return max(0, int((deadline - time.time()) * 1000))

    def set_timeout(page, cap_ms=10000):
        # Default timeout evaluate/locator mengikuti sisa deadline,
        # bukan nilai lama yang bisa menembus deadline total.
        try:
            page.set_default_timeout(max(1, sisa_ms(cap_ms)))
        except Exception:
            pass

    def selesai(d):
        # Evaluate klasifikasi gagal tidak pernah keluar sebagai
        # status asing/ok: macet + flag, clicked/uncertain dari
        # cabang pemanggil dipertahankan (sesudah klik = uncertain).
        if d.get("status") == "evaluate_error":
            d["status"] = "macet"
            d["evaluate_error"] = True
            d["info"] = (str(d.get("info") or "") +
                         " (evaluate klasifikasi gagal, bukan ok)")[:240]
        d.setdefault("clicked", bool(account.get("_click_attempted")))
        # Usage: pin selalu tercatat terpisah dari efektif; efektif
        # kosong berarti belum terbaca, bukan disamakan dengan pin.
        d.setdefault("ua_pin", holder["ua_pin"])
        d.setdefault("user_agent", holder["ua_pin"])
        if holder["ua_effective"] and not d.get("ua_effective"):
            d["ua_effective"] = holder["ua_effective"]
        d.setdefault("ua_effective", holder["ua_effective"])
        if d.get("ua_match") is None:
            d["ua_match"] = holder["ua_match"]
        d.setdefault("ua_match", holder["ua_match"])
        if holder["ua_platform"]:
            d.setdefault("ua_platform", holder["ua_platform"])
        if holder["ua_mobile"] is not None:
            d.setdefault("ua_mobile", holder["ua_mobile"])
        if holder["profile_id"] and not d.get("profile_id"):
            d["profile_id"] = holder["profile_id"]
        if holder["egress_ip"]:
            d.setdefault("egress_ip", holder["egress_ip"])
            d.setdefault("egress_country", holder["egress_country"])
            d.setdefault("egress_verified", True)
        if holder["device_pin"]:
            d.setdefault("device_pin", holder["device_pin"])
        if holder["fingerprint"]:
            d.setdefault("fingerprint", holder["fingerprint"])
        kotak.append(d)
        return d

    try:
        if sisa_ms(60000) < 5000:
            return selesai({"status": "macet",
                            "info": "deadline total sebelum buat session Steel",
                            "profile_id": "", "clicked": False})
        if device is None:
            return selesai({"status": "macet",
                            "info": "pin device tersimpan rusak, stop sebelum buat session Steel/IG",
                            "profile_id": "", "clicked": False})
        session = create_session(api_key, account_beku, settings_beku,
                                 timeout=sisa_ms(60000) / 1000.0)
        fase[0] = "session"
        # Profile returned wajib ada, format valid, dan sama dengan
        # profile yang diminta untuk key aktif. Beda/hilang =
        # stop sebelum CDP/IG; profile_id hasil dikosongkan supaya
        # pemanggil tidak menyimpan profile fork/milik lain.
        profile_id = str(session.get("profileId") or "")
        expected = _expected_profile(account_beku)
        if not re.fullmatch(r"[A-Za-z0-9_-]{4,80}", profile_id):
            return selesai({"status": "macet", "profile_missing": True,
                            "info": "profileId Steel tidak dikembalikan/tidak valid, stop sebelum IG",
                            "profile_id": "", "clicked": False})
        if expected and profile_id != expected:
            return selesai({"status": "macet", "profile_mismatch": True,
                            "info": "profileId Steel beda profile yang diminta, stop sebelum IG",
                            "profile_id": "", "clicked": False})
        if not re.fullmatch(r"[A-Za-z0-9_-]{4,80}",
                            str(session.get("id") or "")):
            # Orphan maksimum: kalau websocketUrl memuat id session,
            # pakai itu supaya finally tetap bisa release; kalau
            # tidak, release_unknown + timeout Steel <=5 menit.
            m_ws = re.search(r"/sessions/([A-Za-z0-9_-]{4,80})(?:[/?#]|$)",
                             str(session.get("websocketUrl") or ""))
            if m_ws:
                session = dict(session, id=m_ws.group(1))
            else:
                return selesai({"status": "macet", "release_unknown": True,
                                "orphan_possible": True,
                                "info": "session id Steel tidak valid, stop sebelum IG",
                                "profile_id": "", "clicked": False})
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
                # Context profile wajib ada: new_context membuang
                # profile (cookie/storage) dan menyembunyikan restore
                # gagal. Page restore non-blank berarti profile sudah
                # menyentuh situs (mungkin IG) sebelum readback:
                # tutup semua, stop fail-closed, jangan inject/klik.
                if not browser.contexts:
                    return selesai({"status": "macet",
                                    "info": "context profile Steel hilang, stop sebelum inject cookie/IG",
                                    "profile_id": profile_id, "clicked": False})
                context = browser.contexts[0]
                restore_urls = []
                for ctx in list(browser.contexts):
                    for pg in list(ctx.pages):
                        u = str(pg.url or "")
                        if u and not u.startswith(("about:blank", "data:")):
                            restore_urls.append(_url_path(u)[:80])
                for ctx in list(browser.contexts[1:]):
                    try: ctx.close()
                    except Exception: pass
                for pg in list(context.pages):
                    try: pg.close()
                    except Exception: pass
                if restore_urls:
                    return selesai({"status": "macet",
                                    "profile_restore_touched": True,
                                    "info": "profile restore membuka page non-blank sebelum readback, stop sebelum inject/klik: "
                                            + restore_urls[0],
                                    "profile_id": profile_id, "clicked": False})
                page = context.new_page()
                set_timeout(page, 15000)
                # Emulasi mobile/touch di context profile yang sama:
                # device metrics (viewport/screen/DPR/orientation)
                # + touch. Client-hints TIDAK difabrikasi di sini;
                # readback sesudah ini yang memutuskan fail-closed.
                try:
                    cdp = context.new_cdp_session(page)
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
                    cdp.send("Emulation.setTouchEmulationEnabled", {
                        "enabled": True, "maxTouchPoints": 5})
                except Exception:
                    return selesai({"status": "macet",
                                    "info": "emulasi mobile/touch CDP gagal, stop sebelum inject cookie/IG",
                                    "profile_id": profile_id, "clicked": False})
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
                ua_info = _ua_readback(page, account_beku, settings_beku,
                                       device=device)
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
                                    "profile_id": profile_id, "clicked": False})
                # Viewport tidak tautologis: bukti CDP layout +
                # screenshot render, di luar innerWidth JS.
                vp_ok, vp_info = _viewport_bukti_independen(page, cdp, device)
                if not vp_ok:
                    holder["ua_match"] = False
                    return selesai({"status": "macet",
                                    "info": f"bukti viewport independen gagal, stop sebelum inject cookie/IG: {vp_info}"[:240],
                                    "profile_id": profile_id, "clicked": False})
                if account.get("_stop_check") and not account["_stop_check"]():
                    return selesai({"status": "macet",
                                    "info": "dihentikan sebelum bukti egress/IG",
                                    "profile_id": profile_id, "clicked": False})
                # Egress dari dalam session, sebelum cookie/IG.
                eg_ok, eg_ip, eg_negara, eg_info = _egress_dalam_session(
                    page, account_beku, deadline)
                holder["egress_ip"] = eg_ip
                holder["egress_country"] = eg_negara
                if not eg_ok:
                    return selesai({"status": "macet", "proxy_failed": True,
                                    "egress_verified": False,
                                    "info": eg_info[:240],
                                    "profile_id": profile_id, "clicked": False})
                try:
                    page.goto("about:blank", timeout=max(1, sisa_ms(10000)))
                except Exception:
                    return selesai({"status": "macet",
                                    "info": "about:blank sesudah bukti egress gagal, stop sebelum inject cookie/IG",
                                    "profile_id": profile_id, "clicked": False})
                if not str(page.url or "").startswith("about:blank"):
                    return selesai({"status": "macet",
                                    "info": "page tidak kembali ke about:blank sesudah bukti egress, stop sebelum IG",
                                    "profile_id": profile_id, "clicked": False})
                if account.get("_stop_check") and not account["_stop_check"]():
                    return selesai({"status": "macet",
                                    "info": "dihentikan sebelum inject cookie/IG",
                                    "profile_id": profile_id, "clicked": False})
                # Cookie inject HANYA sesudah readback lolos.
                try:
                    inject_ok = _inject_cookies(context, account_beku)
                except Exception:
                    inject_ok = False
                if not inject_ok:
                    return selesai({"status": "macet",
                                    "info": account_beku.get("_inject_info") or
                                            "inject cookie gagal/tidak terverifikasi, stop sebelum IG",
                                    "profile_id": profile_id, "clicked": False})
                if sisa_ms(60000) < 20000:
                    return selesai({"status": "macet",
                                    "info": "deadline total sebelum buka IG",
                                    "profile_id": profile_id, "clicked": False})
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
                                        "profile_id": profile_id,
                                        "clicked": False})
                    if _is_proxy_teks(teks):
                        # Aksi IG belum terjadi: aman ganti IP + ulangi.
                        return selesai({"status": "macet",
                                        "proxy_failed": True,
                                        "info": f"proxy failed saat buka IG: {teks[:140]}",
                                        "profile_id": profile_id,
                                        "clicked": False})
                    return selesai({"status": "macet",
                                    "network_error": True,
                                    "info": f"gagal buka IG sebelum klik (bukan proxy/feedback): {teks[:140]}",
                                    "profile_id": profile_id,
                                    "clicked": False})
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
                             max(0, sisa_total_ms() - 12000))
                if tunggu > 0:
                    page.wait_for_timeout(tunggu)
                set_timeout(page)
                # Popup page lain ditutup: tidak ada page kedua yang
                # menyentuh IG di luar emulasi/klasifikasi page ini.
                for pg in list(context.pages):
                    if pg is not page:
                        try: pg.close()
                        except Exception: pass
                # Halaman error browser: proxy_failed HANYA kalau
                # kode error proxy eksplisit di teks errornya.
                if str(page.url or "").startswith(
                        ("chrome-error:", "about:", "data:")):
                    teks_page = (_page_text(page) or "")[:500]
                    if _is_proxy_teks(teks_page):
                        return selesai({"status": "macet",
                                        "proxy_failed": True,
                                        "info": "proxy failed di session Steel (halaman error browser)",
                                        "profile_id": profile_id,
                                        "clicked": False})
                    return selesai({"status": "macet",
                                    "network_error": True,
                                    "info": "halaman error browser sebelum klik (bukan proxy/feedback/blank)",
                                    "profile_id": profile_id,
                                    "clicked": False})
                # Klasifikasi scope dialog/overlay/alert/heading,
                # BUKAN teks penuh (caption/bio/komentar tidak
                # memicu), URL sistem saja tanpa query/target.
                status = _classify_scoped(page)
                if status != "ok":
                    return selesai({"status": status,
                                    "info": f"halaman IG: {status} di {_url_path(page.url)[:80]}",
                                    "profile_id": profile_id,
                                    "clicked": False})
                if http_status >= 400:
                    # 403/404/5xx bukan feedback, bukan blank_render
                    # (tidak retry ganti IP), bukan proxy.
                    return selesai({"status": "macet",
                                    "http_status": http_status,
                                    "info": f"HTTP {http_status} dari IG sebelum klik (bukan proxy/blank/feedback)",
                                    "profile_id": profile_id,
                                    "clicked": False})
                teks_page = _page_text(page)
                if teks_page is None:
                    return selesai({"status": "macet", "evaluate_error": True,
                                    "info": "evaluate teks halaman gagal sebelum klik (bukan ok/blank/proxy)",
                                    "profile_id": profile_id,
                                    "clicked": False})
                if (len(teks_page.strip()) < 500 and
                        _is_proxy_teks(teks_page) and _is_blank(page)):
                    return selesai({"status": "macet",
                                    "proxy_failed": True,
                                    "info": "proxy failed di session Steel (teks error proxy eksplisit)",
                                    "profile_id": profile_id,
                                    "clicked": False})
                # Dialog jinak ditutup, lalu klasifikasi ULANG:
                # dialog yang baru muncul/terungkap sesudah dismiss
                # tetap tertangkap sebelum verifikasi/klik.
                _dismiss_dialogs(page, account, deadline=deadline)
                status = _classify_scoped(page)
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
                    status = _classify_scoped(page)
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
                set_timeout(page)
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
                set_timeout(page, 5000)
                try:
                    hasil = (_klik_follow(page, account, target,
                                          timeout_ms=sisa_ms(5000))
                             if aksi == "follow" else
                             _klik_like(page, account, target,
                                        timeout_ms=sisa_ms(5000)))
                except Exception as e:
                    if not account.get("_click_attempted"):
                        # Exception scope/scroll/klasifikasi SEBELUM
                        # klik: belum ada aksi IG, bukan uncertain.
                        return selesai({"status": "macet",
                                        "clicked": False,
                                        "info": f"exception sebelum klik: {type(e).__name__}",
                                        "profile_id": profile_id})
                    return selesai({"status": "uncertain", "uncertain": True,
                                    "clicked": True,
                                    "info": f"exception saat/sesudah klik, tidak retry: {type(e).__name__}",
                                    "profile_id": profile_id})
                if not hasil:
                    status = _classify_scoped(page)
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
                             max(0, sisa_total_ms() - 5000))
                if tunggu > 0:
                    page.wait_for_timeout(tunggu)
                set_timeout(page, 5000)
                # Klasifikasi DULU sesudah klik, baru dismiss dialog
                # jinak, lalu klasifikasi ulang: dialog feedback/
                # suspend tidak pernah ditutup sebelum terbaca.
                status = _classify_scoped(page)
                if status == "ok":
                    _dismiss_dialogs(page, account, deadline=deadline)
                    status = _classify_scoped(page)
                if status != "ok":
                    return selesai({"status": status,
                                    "info": f"sesudah {hasil}: {status}",
                                    "clicked": hasil.startswith("klik"),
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
                # Lewat deadline: jangan tambah hang di close lokal,
                # release Steel di finally luar yang mematikan
                # session server-side dalam budget cleanup terbatas.
                if sisa_total_ms() > 5000:
                    try:
                        browser.close()
                    except Exception:
                        pass
    except ProxyError as e:
        # Proxy wajib mati/belum lengkap = config, session tidak
        # dibuat; rotasi IP tidak memperbaiki config.
        return selesai({"status": "macet", "info": str(e), "profile_id": "",
                        "proxy_failed": False, "proxy_config_error": True,
                        "clicked": False})
    except SteelError as e:
        # 401/403/429 dari Steel = urusan key Steel (cooldown/
        # invalid), BUKAN rate_limit IG, bukan proxy, bukan blank.
        # Proxy_failed hanya error proxy eksplisit di luar status
        # key itu. 5xx/non-JSON: session bisa saja terbuat di
        # server tanpa ID terbaca -> release_unknown.
        d = {"status": "macet", "info": str(e), "profile_id": "",
             "steel_create_failed": True,
             "steel_http_status": e.status_code,
             "proxy_failed": bool(_is_proxy_teks(str(e)) and
                                  e.status_code not in (401, 402, 403, 429)),
             "key_error": e.key_error, "clicked": False}
        if e.status_code >= 500 or e.status_code == 0:
            d["release_unknown"] = True
            d["orphan_possible"] = True
        return selesai(d)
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
        if _is_proxy_teks(teks):
            return selesai({"status": "macet", "proxy_failed": True,
                            "info": teks[:200],
                            "profile_id": holder["profile_id"],
                            "clicked": False})
        # Exception pra-klik generik = macet. Teks exception tidak
        # pernah diklasifikasi feedback/suspend/login (URL target/
        # caption di dalamnya bisa memicu regex palsu).
        d = {"status": "macet", "clicked": False,
             "info": (f"deadline total session/CDP {_DEADLINE_TOTAL_S} detik: "
                      if time.time() >= deadline else
                      "exception sebelum klik: ") + teks[:140],
             "profile_id": holder["profile_id"]}
        if fase[0] == "create" and not session:
            # POST create gagal di network/timeout: session bisa
            # terbuat di server tanpa ID terbaca.
            d["release_unknown"] = True
            d["orphan_possible"] = True
        return selesai(d)
    finally:
        # Release budget cleanup sendiri maks 20 detik total.
        # Sukses tanpa credits tetap sukses; gagal (termasuk
        # 401/403/404) = release_unknown, profile tidak disimpan
        # pemanggil, timeout session Steel <=5 menit pengaman terakhir.
        rel_ok, credits, rel_status = (False, None, 0)
        if session:
            rel_ok, credits, rel_status = _release_session_status(
                api_key, session.get("id"), timeout=20)
            if credits is None:
                credits = _credits(session)
        if kotak:
            d = kotak[0]
            if session and not rel_ok:
                d["release_unknown"] = True
                if rel_status:
                    d["release_http_status"] = rel_status
            sid = str((session or {}).get("id") or "")
            d["session_id"] = sid if re.fullmatch(
                r"[A-Za-z0-9_-]{4,80}", sid) else ""
            d["credits_used"] = credits
            durasi = max(0.0, time.time() - mulai)
            if credits is not None:
                d["cost_usd"] = round(credits, 4)
            elif session or d.get("orphan_possible") or \
                    d.get("release_unknown"):
                # Budget maksimum sisi browser: orphan/release tidak
                # terkonfirmasi ditagih session penuh (<=5 menit),
                # bukan durasi lokal yang meremehkan biaya server.
                d["cost_usd"] = max(round(durasi / 3600 * 0.10, 4),
                                    _ORPHAN_COST_USD
                                    if d.get("release_unknown") else 0.0)
            else:
                d["cost_usd"] = 0.0
            d["cost_estimasi"] = credits is None
            if holder["egress_ip"]:
                d.setdefault("egress_ip", holder["egress_ip"])
                d.setdefault("egress_country", holder["egress_country"])
            if holder["device_pin"]:
                d.setdefault("device_pin", holder["device_pin"])
            if holder["fingerprint"]:
                d.setdefault("fingerprint", holder["fingerprint"])
            # Usage mencatat UA pin + efektif di semua jalur hasil.
            d.setdefault("ua_pin", holder["ua_pin"])
            d.setdefault("user_agent", holder["ua_pin"])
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

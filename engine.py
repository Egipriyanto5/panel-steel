"""Panel Steel engine: pr.social claim + Steel cloud browser IG action.

Pola pr.social dipakai ulang ringkas dari Panel Tugas (engine.py lama):
- GET  /api/cabinet/tasks/list?sort=reward&p=N&net=instagram&action=follow|like
- GET  /api/cabinet/profile            -> accounts[0].id = social_account_id
- POST /api/tasks/{id}/start           {social_account_id}
- POST /api/tasks/{id}/api-check
- GET  /api/cabinet/wallet             -> balance + wallet usdt_bep20 terdaftar
- POST /api/wallet/withdraw            {amount, method, wallet_address, key}
Cookie pr.social: door/token/kd. Tugas hanya left>500, follow+like
digabung reward tertinggi, jeda submit >=5 detik/akun.

Aksi IG TIDAK lewat instagrapi: lewat Steel cloud browser
(steel_browser.py). Cap Egi: 10/jam + 240/24 jam rolling, jeda 6 menit.
Feedback berhenti total sampai cooldown habis lalu 1x recheck.
Suspend berhenti total 48 jam, manual-only. 429 BUKAN suspend.
API key Steel + password proxy: hanya di data/state.json (chmod 600),
tidak pernah di status/log/export.
"""
import copy
import fcntl
import hashlib
import json
import math
import os
import pathlib
import re
import threading
import time
import uuid
from urllib.parse import quote, unquote

import requests

BASE = "https://pr.social"
STEEL_BASE = "https://api.steel.dev"
STEEL_APP_BASE = "https://app.steel.dev"
STEEL_TIMEOUT_MS = 15 * 60 * 1000  # timeout session Steel: 15 menit
DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Linux; Android 10; K) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/137.0.0.0 Mobile Safari/537.36")
UA = DEFAULT_USER_AGENT
DATA_DIR = os.environ.get("PANEL_DATA_DIR") or os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "data")

DEFAULT_SETTINGS = {
    "max_jam": 10, "max_hari": 240, "jeda_menit": 6, "paralel": 10,
    "steel_api_key": "",          # legacy 1 key, dimigrasi ke pool
    # Pool rotasi: [{id,label,key,enabled,status,cooldown_until,
    #                usage_usd,sessions,errors,last_used,last_error}]
    # Key diisi Egi sendiri di Setting (hidden), tidak pernah
    # ditampilkan utuh / dilog / ikut export.
    "steel_api_keys": [], "key_deleted": {},
    "wallet_balance_usd": 0, "wallet_sync_at": 0, "cost_alert_usd": 10,
    "fleet_attempt_jam": 500, "fleet_attempt_hari": 5000, "circuit_until": 0,
    "user_agent": DEFAULT_USER_AGENT, "steel_budget_usd": 0,
    "canary_nama": "", "canary_until": 0, "canary_attempts": 0,
    "canary_failed": False, "canary_reserved": False, "fleet_stopped": False,
    "canary_reserved_at":0,"canary_released_at":0,"canary_reserved_token":"","canary_updated_at":0,"fleet_stopped_at":0,"fleet_started_at":0,
    "fleet_external_history":[],"stagger_detik":2,
    "steel_budget_reserved": {}, "steel_budget_released": {},
    "proxy_on": False, "proxy_host": "", "proxy_port": 823,
    "proxy_user": "", "proxy_pass": "",   # hidden, tidak dilog
    "wd_auto": True,
}
KEY_COOLDOWN = 15 * 60
MIN_LEFT = 500
MAX_TASK_PAGE = 9
SUBMIT_GAP = 5.0
WD_MIN = 0.10
SUSPEND_RECHECK = 48*3600
PARALEL_HARD_CAP=50          # total browser bareng (50 akun)
STEEL_PER_KEY_CAP=10         # batas Steel: 10 browser/API key
STAGGER_DETIK=2
CIRCUIT_REST=6*3600
CANARY_OBS=24*3600
ATTEMPT_PER_AKUN_JAM=10      # ikut cap Egi 10/jam
ATTEMPT_PER_AKUN_HARI=240    # ikut cap Egi 240/24 jam
FLEET_ATTEMPT_JAM_HARD=500   # 50 akun x 10/jam
FLEET_ATTEMPT_HARI_HARD=12000
PENDING_TTL=2*3600
RATE_LIMIT_REST = 6 * 3600
PLEASE_WAIT_REST = 3600
PENDING_TERMINAL=7*86400       # pending >7 hari: jalan keluar terminal otomatis
MANUAL_OVERRIDE_TTL=2*3600     # override STOP manual kedaluwarsa
CANARY_RESERVE_TTL=1800        # reservasi canary worker hidup tidak diambil alih
KEY_LEASE_TTL=900
STEEL_ROTASI_MAX=3             # maks key/session dicoba per panggilan
STEEL_ROTASI_DEADLINE=600      # detik total rotasi+retry satu panggilan
STEEL_CALL_BUDGET_USD=0.45     # plafon biaya kumulatif per panggilan
DEBIT_PER_ATTEMPT_MAX=24       # maks request eksternal per attempt
QUARANTINE_REST=24*3600


class DebitError(Exception):
    """Attempt budget fleet habis: request TIDAK dikirim."""


def parse_multipart_form(raw, content_type):
    """Parse multipart/form-data sederhana (stdlib saja, tanpa cgi).

    Return {nama_field: (filename_atau_None, bytes)}. Raise ValueError
    dengan pesan jelas kalau boundary/formatnya rusak, supaya dashboard
    bisa menampilkan error import yang bisa dimengerti, bukan diam."""
    m = re.search(r'boundary=(?:"([^"]+)"|([^;]+))', content_type or "")
    if not m:
        raise ValueError("upload bukan multipart (boundary tidak ketemu)")
    boundary = (m.group(1) or m.group(2)).strip().encode()
    if not boundary:
        raise ValueError("upload bukan multipart (boundary kosong)")
    fields = {}
    for part in raw.split(b"--" + boundary):
        if part in (b"", b"--", b"--\r\n", b"\r\n"):
            continue
        if part.startswith(b"\r\n"):
            part = part[2:]
        if part.endswith(b"\r\n"):
            part = part[:-2]
        head, sep, body = part.partition(b"\r\n\r\n")
        if not sep:
            continue
        disp = ""
        for line in head.decode("utf-8", "ignore").split("\r\n"):
            if line.lower().startswith("content-disposition:"):
                disp = line
        nm = re.search(r'name="([^"]*)"', disp)
        if not nm:
            continue
        fn = re.search(r'filename="([^"]*)"', disp)
        fields[nm.group(1)] = (fn.group(1) if fn else None, body)
    if not fields:
        raise ValueError("file upload tidak terbaca (form kosong)")
    return fields


# ---------- proxy sticky per akun (DataImpulse) ----------
# DataImpulse HTTP(S) = gw.dataimpulse.com:823. Sticky per akun lewat
# parameter username ;sessid.<id>;sessttl.3600 di port 823 itu.
# sessttl DataImpulse = DETIK (600=10 menit): sessttl.60 bikin
# sticky IP kedaluwarsa 60 detik di tengah session Steel ->
# blank lalu ERR_TUNNEL_CONNECTION_FAILED pas buka IG.
# Port 10000-20000 adalah mode sticky-per-port yang TIDAK dicampur
# sessid panel ini (kombinasi lama itu yang bikin "Proxy failed" di
# Steel), jadi host DataImpulse selalu dinormalkan ke port 823.
DATAIMPULSE_HOST = "gw.dataimpulse.com"
DATAIMPULSE_PORT = 823


class ProxyError(ValueError):
    """Proxy wajib tapi mati/belum lengkap/gagal — session Steel
    tidak boleh dibuat tanpa proxy."""


def _flock_timeout(fd,detik=10):
    batas=time.time()+detik
    while True:
        try:
            fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB); return True
        except BlockingIOError:
            if time.time()>=batas: return False
            time.sleep(0.05)

def canon_name(nama):
    return str(nama or "").strip().lstrip("@").lower()

def session_hash(sessionid):
    v=str(sessionid or "").strip()
    return hashlib.sha256(v.encode()).hexdigest()[:16] if v else ""

def ds_hash(sessionid):
    ds=ds_user_id_from_sessionid(sessionid) if "ds_user_id_from_sessionid" in globals() else ""
    return hashlib.sha256(("ds:"+ds).encode()).hexdigest()[:16] if ds else ""
def cookie_hash(a):
    t=str((a or {}).get("cookie_token") or "").strip(); k=str((a or {}).get("cookie_kd") or "").strip()
    return hashlib.sha256((t+"|"+k).encode()).hexdigest()[:16] if t and k else ""
def identity_keys(a):
    out=[]
    for pre,h in (("sess:",session_hash((a or {}).get("sessionid"))),("ds:",ds_hash((a or {}).get("sessionid"))),("cookie:",cookie_hash(a))):
        if h: out.append(pre+h)
    return out
def tombstone_key(k):
    k=str(k or "").strip()
    for pre in ("sess:","ds:","cookie:"):
        if k.lower().startswith(pre): return pre+k[len(pre):].strip().lower()[:70]
    return canon_name(k)
def sanitize_tombstone(v):
    """Tombstone hanya field restriktif dikenal; field arbitrer
    (profile/pending/wd/credential) tidak persisten/terbawa re-add."""
    if not isinstance(v,dict): return {}
    out={"deleted_at":_finite(v.get("deleted_at"))}
    for k in ("feedback_until","suspend_recheck_at","rest_until","last_action","last_submit","wd_error_time","stopped_at","restored_at","pending_cleared_at"):
        if _finite(v.get(k))>0: out[k]=_finite(v.get(k))
    for k in ("feedback_count","please_wait_count","pending_cleared_id","proxy_salt"):
        if _finite(v.get(k))>0: out[k]=int(_finite(v.get(k)))
    for k in ("feedback_info","suspend_info","rest_info"):
        if isinstance(v.get(k),str) and v.get(k): out[k]=v[k][:200]
    for k in ("enabled","stopped","sesi_mati","feedback_probe"):
        if isinstance(v.get(k),bool): out[k]=v[k]
    for k in ("attempt_history","history","proxy_rotations","attempt_released"):
        if isinstance(v.get(k),list): out[k]=_hist_bersih(v.get(k)) if "_hist_bersih" in globals() else []
    for k in ("blocked_tasks","claimed_at","queue_at","pending_cleared_map"):
        if isinstance(v.get(k),dict):
            out[k]={str(kk)[:40]:_finite(vv) for kk,vv in list(v[k].items())[:200]
                    if _ts_ok(vv)}
    for k in ("queue","claimed"):
        if isinstance(v.get(k),list):
            out[k]=[x for x in v[k][:200] if isinstance(x,(int,str))]
    # WD/pending belum selesai WAJIB ikut tombstone (re-add tidak
    # boleh mengulang WD/klik), tapi bentuknya disanitasi ketat.
    _wi=v.get("wd_intent")
    if isinstance(_wi,dict) and 0<_finite(_wi.get("amount"))<=1e9 and _ts_ok(_wi.get("created_at")):
        out["wd_intent"]={"amount":round(_finite(_wi.get("amount")),2),
            "created_at":_finite(_wi.get("created_at")),
            "status":str(_wi.get("status") or "unknown")[:20],
            "account":canon_name(_wi.get("account"))}
        out["wd_armed"]=False
    for k in ("wd_intent_at","wd_intent_cleared_at","enabled_at"):
        if _finite(v.get(k))>0: out[k]=_finite(v.get(k))
    if "valid_pending" in globals():
        _vp=valid_pending(v.get("pending_task"))
        if _vp: out["pending_task"]=_vp
    return out
def credential_fp(a):
    """Fingerprint akun+credential: pending terikat ke pemiliknya,
    transplant ke akun/credential lain tidak dipercaya."""
    a=a or {}
    raw="|".join([canon_name(a.get("nama")),session_hash(a.get("sessionid")),
                  ds_hash(a.get("sessionid")),cookie_hash(a)])
    return hashlib.sha256(raw.encode()).hexdigest()[:24]
def pending_confirmed(p,a):
    """claim_confirmed hanya dipercaya kalau fingerprint pending
    cocok akun+credential saat ini (state/import polos tidak cukup)."""
    return bool(isinstance(p,dict) and p.get("claim_confirmed")
                and p.get("fp") and a is not None
                and session_hash(a.get("sessionid"))
                and cookie_hash(a)
                and p.get("fp")==credential_fp(a))
def _ts_ok(v, now=None):
    """Timestamp kejadian lampau yang sah (masa depan ditolak)."""
    now=time.time() if now is None else now
    x=_finite(v) if "_finite" in globals() else 0.0
    return x if 0<x<=now+300 else 0.0

def _hist_bersih(vals, now=None):
    now=time.time() if now is None else now
    return sorted({x for x in (_finite(v) for v in vals or []
                   if isinstance(v,(int,float)) and not isinstance(v,bool))
                   if 0<x<=now+300})[-1000:]

def _sanitize_probe(a, now=None):
    """Feedback probe hanya sah sesudah cooldown habis; merge/import/
    tombstone tidak boleh menghidupkan probe di tengah cooldown."""
    now=time.time() if now is None else now
    if a.get("feedback_probe") and not (
            int(_finite(a.get("feedback_count")))>0
            and _finite(a.get("feedback_until"))<=now
            and _finite(a.get("rest_until"))<=now
            and not a.get("sesi_mati")
            and not _finite(a.get("suspend_recheck_at"))):
        a["feedback_probe"]=False
    return a

def _profile_ids(a):
    """Semua profileId yang diklaim akun (per-key + legacy terikat)."""
    _sp=(a or {}).get("steel_profiles") if isinstance((a or {}).get("steel_profiles"),dict) else {}
    out={str(v) for v in _sp.values()
         if isinstance(v,str) and v}
    if (a or {}).get("steel_profile_id"):
        out.add(str(a["steel_profile_id"]))
    return out

def _finite(v, default=0.0):
    try:
        x=float(v)
    except Exception:
        return default
    return x if math.isfinite(x) else default

def _baca_teks(path):
    with open(path,encoding="utf-8",errors="replace") as f: return f.read()
def _clean(s):
    return re.sub(r"\s+", "", str(s or ""))


def clean_user_agent(value):
    """UA valid: printable ASCII, 20-512, awalan Mozilla/. Rusak -> default."""
    if not isinstance(value,str): return DEFAULT_USER_AGENT
    ua=re.sub(r"\s+"," ",value).strip()
    if not (20<=len(ua)<=512 and ua.startswith("Mozilla/") and "Android" in ua and "Mobile" in ua and "Chrome/" in ua and all(32<=ord(c)<=126 for c in ua)):
        return DEFAULT_USER_AGENT
    return ua

def account_user_agent(account,settings):
    a=account or {}
    # Pin per profile/key menang atas pin akun; snapshot tugas paling atas.
    _up=a.get("ua_profiles") if isinstance(a.get("ua_profiles"),dict) else {}
    pin=_up.get(a.get("_steel_key_id") or "")
    # Pin profile/key menang: snapshot tugas tidak boleh mengalahkan pin.
    return clean_user_agent(pin or a.get("_ua_snapshot") or a.get("user_agent") or user_agent_setting(settings))


def user_agent_setting(settings):
    return clean_user_agent((settings or {}).get("user_agent"))

def fingerprint_bersih(pin):
    """Pin fingerprint ternormalisasi atau None. Format sama dengan
    steel_browser._fingerprint_pin / enrollment candidate: model +
    platform_version + device lengkap wajib, nilai di luar rentang
    ditolak (bukan diam-diam diganti katalog)."""
    if not isinstance(pin,dict): return None
    dev=pin.get("device") if isinstance(pin.get("device"),dict) else pin
    try:
        w=int(dev.get("width")); h=int(dev.get("height")); dpr=float(dev.get("dpr"))
    except Exception: return None
    model=str(pin.get("model") or "").strip()[:80]
    pv=str(pin.get("platform_version") or pin.get("platformVersion") or "").strip()
    arch=str(pin.get("architecture") or "arm").strip().lower()
    bit=str(pin.get("bitness") or "64").strip()
    if len(model)<2 or model.upper()=="K": return None
    m=re.fullmatch(r"(\d+)\.(\d+)\.(\d+)",pv)
    if not m or not (10<=int(m.group(1))<=20): return None
    if not (320<=w<=480 and 640<=h<=1000 and h>w and 1.75<=dpr<=4.0): return None
    if arch not in ("arm","arm64","aarch64") or bit!="64": return None
    out={"model":model,"platform_version":pv,"platform":"Android","mobile":True,
         "architecture":arch,"bitness":bit,"width":w,"height":h,"dpr":dpr,
         "device":{"width":w,"height":h,"dpr":dpr}}
    ua=pin.get("ua_pin")
    if isinstance(ua,str) and ua: out["ua_pin"]=clean_user_agent(ua)
    cm=str(pin.get("chrome_major") or "")
    if cm.isdigit(): out["chrome_major"]=cm[:4]
    sumber=str(pin.get("sumber") or pin.get("pin_sumber") or "")
    if sumber in ("katalog","ua","pin","enrollment"): out["sumber"]=sumber
    seed=str(pin.get("seed_sha256") or "")
    if re.fullmatch(r"[0-9a-f]{64}",seed): out["seed_sha256"]=seed
    diff=pin.get("diff")
    if isinstance(diff,list):
        out["diff"]=[str(x)[:40] for x in diff if str(x) in ("model_pin","platform_version_pin","device_pin")]
    if pin.get("auto_trust") is False: out["auto_trust"]=False
    if pin.get("requires_engine_cas") is True: out["requires_engine_cas"]=True
    for _k in ("enrollment_key_id","enrollment_profile_id","enrollment_session_id",
               "profile_id","steel_key_id","_steel_key_id","pin_key"):
        _v=str(pin.get(_k) or "")
        if re.fullmatch(r"[A-Za-z0-9_-]{1,80}",_v): out[_k]=_v
    _uh=str(pin.get("ua_sha256") or "")
    if re.fullmatch(r"[0-9a-f]{64}",_uh): out["ua_sha256"]=_uh
    return out

def device_pin_bersih(v):
    """device_pin hanya width/height/dpr (tanpa model): sanitize
    khusus, fingerprint_bersih menolaknya -> pin device hilang
    tiap reload (Yus 09:15 session kedua)."""
    if not isinstance(v,dict): return None
    dev=v.get("device") if isinstance(v.get("device"),dict) else v
    if any(isinstance(dev.get(k),bool) for k in ("width","height","dpr")): return None
    try: w=int(dev.get("width")); h=int(dev.get("height")); dpr=float(dev.get("dpr"))
    except Exception: return None
    if not (320<=w<=480 and 640<=h<=1000 and h>w and 1.75<=dpr<=4.0): return None
    return {"width":w,"height":h,"dpr":dpr}

def fingerprint_profiles_bersih(v):
    """Kunci pin = profile_id (lookup steel_browser) dan/atau key_id;
    kunci lama '<profile>|<key>' dimigrasi ke profile_id supaya pin
    yang sudah tersimpan tidak hilang/beda kunci."""
    out={}
    if not isinstance(v,dict): return out
    for k,pin in list(v.items())[:100]:
        bersih=fingerprint_bersih(pin)
        if not bersih: continue
        kunci=str(k)[:90]
        if "|" in kunci:
            pid,kid=kunci.split("|",1)
            # Hanya profile_id: slot key membawa profile lama dan
            # memacetkan first-bind key yang sama (Yus 09:28).
            if re.fullmatch(r"[A-Za-z0-9_-]{4,80}",pid): out[pid]=bersih
        elif re.fullmatch(r"[A-Za-z0-9_-]{1,80}",kunci):
            out[kunci]=bersih
    return out

def _buang_pin_global(a):
    """Pin global/device legacy terikat satu key/profile: sesudah
    pin per-profile ada, global itu memacetkan rotasi key lain
    (steel menolak seed/key beda, Yus 09:28). Pin per-profile
    satu-satunya otoritas; global hanya hidup sebelum bind apa pun."""
    if not isinstance(a,dict): return a
    fp=a.get("fingerprint_profiles") if isinstance(a.get("fingerprint_profiles"),dict) else {}
    pin=fingerprint_bersih(a.get("fingerprint_pin"))
    if pin and pin.get("profile_id") and pin["profile_id"] not in fp:
        fp=dict(fp); fp[pin["profile_id"]]=pin; a["fingerprint_profiles"]=fp
    # Global/device legacy (terikat atau tidak) tidak pernah jadi
    # otoritas: memacetkan rotasi + menekan enrollment candidate.
    a["fingerprint_pin"]=None; a["device_pin"]=None
    return a

def egress_proof_ok(a,snap):
    """Gate engine bukti egress LENGKAP (cermin steel_browser):
    IP+negara+salt+host/port/user+password_sha256 snapshot+umur+
    catatan proxy_ip akun wajib cocok semua. Separuh = gagal."""
    a=a or {}; snap=snap if isinstance(snap,dict) else {}
    proof=a.get("_egress_proof") if isinstance(a.get("_egress_proof"),dict) else {}
    ip=valid_ip(proof.get("ip")) if "valid_ip" in globals() else ""
    negara=str(proof.get("country") or "").strip().upper()
    if not ip or not re.fullmatch(r"[A-Z]{2}",negara): return False
    try:
        if int(proof.get("salt"))!=int(a.get("_proxy_salt_snapshot",a.get("proxy_salt") or 0)): return False
    except Exception: return False
    host,port=_proxy_host_port(snap)
    try: port_proof=int(proof.get("port"))
    except Exception: return False
    if str(proof.get("host") or "")!=host or port_proof!=port: return False
    if _clean(proof.get("user"))!=_clean(snap.get("proxy_user")): return False
    pw=str(snap.get("proxy_pass") or "").strip()
    if not pw: return False
    if str(proof.get("password_sha256") or "").strip().lower()!=hashlib.sha256(pw.encode()).hexdigest(): return False
    umur=time.time()-_finite(proof.get("time"))
    if not (0<=umur<900): return False
    if valid_ip(a.get("proxy_ip"))!=ip: return False
    if str(a.get("proxy_country") or "").strip().upper()!=negara: return False
    try:
        if int(a.get("proxy_ip_salt"))!=int(proof.get("salt")): return False
    except Exception: return False
    return True


def normalize_user_agent(settings):
    if not isinstance(settings, dict):
        return False
    ua = user_agent_setting(settings)
    berubah = settings.get("user_agent") != ua
    settings["user_agent"] = ua
    return berubah


def normalize_settings(settings):
    """Clamp SEMUA jalur (load/import/dashboard): setting tidak boleh
    melemahkan rem. Return True kalau berubah."""
    if not isinstance(settings,dict): return False
    lama=dict(settings)
    for k,lo,hi in (("max_jam",1,10),("max_hari",1,240),("jeda_menit",2,120),
                    ("fleet_attempt_jam",1,FLEET_ATTEMPT_JAM_HARD),("fleet_attempt_hari",1,FLEET_ATTEMPT_HARI_HARD),
                    ("proxy_port",1,65535)):
        try: settings[k]=max(lo,min(hi,int(settings.get(k))))
        except Exception: settings[k]=DEFAULT_SETTINGS[k]
    settings["paralel"]=paralel_setting(settings) if "paralel_setting" in globals() else max(1,min(PARALEL_HARD_CAP,int(settings.get("paralel") or 10))) if str(settings.get("paralel") or "").isdigit() else 10
    for k in ("wallet_balance_usd","cost_alert_usd","steel_budget_usd"):
        settings[k]=max(0.0,_finite(settings.get(k),0.0))
    for k in ("circuit_until","canary_until","wallet_sync_at"):
        settings[k]=max(0.0,_finite(settings.get(k),0.0))
    # Timestamp rem masa depan jauh tidak boleh deadlock selamanya.
    settings["circuit_until"]=min(settings["circuit_until"],time.time()+48*3600)
    settings["canary_until"]=min(settings["canary_until"],time.time()+48*3600)
    if settings["wallet_sync_at"]>time.time()+300: settings["wallet_sync_at"]=0  # sync masa depan tidak dipercaya
    if not isinstance(settings.get("steel_budget_reserved"),dict): settings["steel_budget_reserved"]={}
    settings["steel_budget_reserved"]={str(k)[:40]:{"amount":max(0.0,_finite((v or {}).get("amount") if isinstance(v,dict) else v)),"time":_finite((v or {}).get("time") if isinstance(v,dict) else 0)} for k,v in settings["steel_budget_reserved"].items()}
    settings["fleet_stopped"]=bool(settings.get("fleet_stopped"))
    try: settings["canary_attempts"]=max(0,int(settings.get("canary_attempts") or 0))
    except Exception: settings["canary_attempts"]=0
    settings["canary_failed"]=bool(settings.get("canary_failed")); settings["canary_reserved"]=bool(settings.get("canary_reserved"))
    settings["canary_nama"]=canon_name(settings.get("canary_nama"))[:30]
    settings["canary_reserved_token"]=str(settings.get("canary_reserved_token") or "")[:64] if isinstance(settings.get("canary_reserved_token"),str) else ""
    for k in ("canary_reserved_at","canary_released_at","canary_updated_at","fleet_stopped_at","fleet_started_at"):
        settings[k]=_ts_ok(settings.get(k))
    settings["fleet_external_history"]=_hist_bersih(settings.get("fleet_external_history"))
    if not isinstance(settings.get("steel_budget_released"),dict): settings["steel_budget_released"]={}
    settings["steel_budget_released"]={str(k)[:40]:_ts_ok(v) for k,v in settings["steel_budget_released"].items() if _ts_ok(v)}
    try: settings["stagger_detik"]=max(0,min(300,int(settings.get("stagger_detik") if settings.get("stagger_detik") is not None else STAGGER_DETIK)))
    except Exception: settings["stagger_detik"]=STAGGER_DETIK
    normalize_proxy_settings(settings); normalize_user_agent(settings)
    return settings!=lama

def valid_pending(p):
    if not isinstance(p,dict): return None
    if p.get("state") not in ("claiming","claimed","action_started","api_check","uncertain"): return None
    if p.get("action") not in ("follow","like"): return None
    try: pid=int(p.get("id"))
    except Exception: return None
    if not isinstance(p.get("target"),str) or not p["target"]: return None
    try: ca=float(p.get("claimed_at") or 0)
    except Exception: return None
    if pid<=0 or not math.isfinite(ca) or ca<=0 or ca>time.time()+300: return None
    tgt=p["target"].strip()
    if p["action"]=="follow" and not re.fullmatch(r"[A-Za-z0-9._]{1,30}",tgt): return None
    if p["action"]=="like" and not re.fullmatch(r"https://www\.instagram\.com/(?:p|reel|reels|tv)/[A-Za-z0-9_-]+/?",tgt): return None
    # claim_confirmed = bukti POST start dibalas ok server. State
    # claimed lama tanpa bukti ini TIDAK boleh langsung klik.
    return {"id":pid,"action":p["action"],"target":tgt[:200],"claimed_at":ca,"state":p["state"],"click_attempted":bool(p.get("click_attempted")),"claim_confirmed":bool(p.get("claim_confirmed")),"fp":str(p.get("fp") or "")[:24] if isinstance(p.get("fp"),str) else ""}

def _proxy_host_port(settings):
    """(host, port) efektif sesudah normalisasi, tanpa mengubah dict.
    Host boleh ditempel sebagai URL / host:port; skema+path dibuang."""
    host = _clean(settings.get("proxy_host")).lower()
    host = re.sub(r"^[a-z][a-z0-9+.-]*://", "", host).split("/")[0]
    host = host.rsplit("@", 1)[-1]
    try:
        port = int(settings.get("proxy_port") or 0)
    except (TypeError, ValueError):
        port = 0
    m = re.match(r"^(.+):(\d{1,5})$", host)
    if m and not host.startswith("["):
        host = m.group(1)
        if not port:
            port = int(m.group(2))
    if "dataimpulse" in host:
        # Host/port DataImpulse yang benar untuk sticky sessid panel.
        return DATAIMPULSE_HOST, DATAIMPULSE_PORT
    return host, port


def normalize_proxy_settings(settings):
    """Tulis balik host/port ternormalkan (DataImpulse -> gw:823).
    Return True kalau ada yang berubah. Dipanggil saat load store,
    simpan Setting, dan import — setting lama port 10000 sembuh
    sendiri tanpa Egi mengubah apa pun."""
    if not isinstance(settings, dict):
        return False
    host, port = _proxy_host_port(settings)
    berubah = (settings.get("proxy_host") != host
               or settings.get("proxy_port") != port)
    if host:
        settings["proxy_host"] = host
    if port:
        settings["proxy_port"] = port
    return berubah


def sessid_for(nama, salt=0):
    kunci = (nama or "").lower()
    if int(salt or 0):
        kunci = f"{kunci}#{int(salt)}"
    return hashlib.sha256(kunci.encode()).digest()[:5].hex()


def sticky_user(base_user, nama, salt=0):
    """Username sticky DataImpulse yang benar:
    - login polos        -> login__sessid.<id>;sessttl.3600
    - login__cr.it,tw    -> login__cr.it,tw;sessid.<id>;sessttl.3600
    sessttl dalam DETIK: 3600 = sticky IP tahan 1 jam, cukup
    untuk 1 session Steel (maks 15 menit) + jeda antar tugas.
    - sessid/sessttl lama di username dibuang dan diganti punya panel
      (targeting __cr./;city. dll dipertahankan)."""
    u = _clean(base_user).strip(";")
    # Buang parameter sessid/sessttl lama di mana pun posisinya.
    u = re.sub(r"(?:__|[;])(?:sessid|sid|sessttl)\.[^;]*", "", u)
    u = u.strip(";")
    sid = sessid_for(nama, salt) if nama else "tes"
    if "__" in u:
        # Sudah ada blok parameter: sessid nempel pakai ';'.
        return f"{u};sessid.{sid};sessttl.3600"
    if ";" in u:
        # Parameter tanpa '__' di depan tidak dibaca DataImpulse:
        # ';' pertama jadi pembuka blok parameter '__'.
        u = u.replace(";", "__", 1)
        return f"{u};sessid.{sid};sessttl.3600"
    return f"{u}__sessid.{sid};sessttl.3600"


def proxy_url(settings, nama=None, salt=0):
    """URL proxy sticky 1 akun, atau None kalau mati/belum lengkap.
    Mengandung password: jangan pernah dilog/ditampilkan.
    Koma (targeting __cr.it,tw) dan ';' parameter TIDAK di-encode:
    DataImpulse membaca username apa adanya."""
    if not settings.get("proxy_on"):
        return None
    host, port = _proxy_host_port(settings)
    user = _clean(settings.get("proxy_user"))
    pw = str(settings.get("proxy_pass") or "").strip()
    if not host or not user or not pw or not (0 < port < 65536):
        return None
    return (f"http://{quote(sticky_user(user, nama, salt), safe=';._-,')}"
            f":{quote(pw, safe='')}@{host}:{port}")


def proxy_missing(settings):
    """Proxy WAJIB: mati pun dianggap kurang (akun tidak boleh jalan
    tanpa proxy)."""
    kurang = []
    if not settings.get("proxy_on"):
        kurang.append("proxy belum dinyalakan (Proxy NYALA wajib)")
    host, port = _proxy_host_port(settings)
    if not host:
        kurang.append("host proxy kosong")
    if not (0 < port < 65536):
        kurang.append("port proxy tidak valid")
    if not _clean(settings.get("proxy_user")):
        kurang.append("username proxy kosong")
    if not str(settings.get("proxy_pass") or "").strip():
        kurang.append("password proxy belum tersimpan")
    return kurang


_PROXY_ERROR = re.compile(
    r"proxy.{0,30}(fail|error|connection|refused|timeout)"
    r"|err_(proxy|tunnel)|chrome-error|tunnel.{0,20}fail"
    r"|407 proxy|proxy authentication", re.I)


def is_proxy_error(text):
    """Teks error browser/Steel -> kegagalan proxy (bukan IG)."""
    return bool(_PROXY_ERROR.search(str(text or "")))


def test_proxy_url(url, timeout=15, debit_hook=None):
    """Tes 1 URL proxy: (ok, ip_keluar, info_aman_tanpa_secret).
    407 = username/password salah (ganti IP tidak menolong)."""
    if not url:
        return False, "", "proxy mati/belum lengkap"
    try:
        r = requests.get("https://api.ipify.org", allow_redirects=False,
                         proxies={"http": url, "https": url},
                         timeout=timeout)
    except Exception as e:
        # Teks exception requests bisa memuat URL proxy+password:
        # yang dilaporkan hanya nama jenis errornya.
        return False, "", f"proxy tidak nyambung ({type(e).__name__})"
    if r.status_code == 407:
        return False, "", "proxy ditolak 407 (username/password proxy salah)"
    if r.status_code != 200:
        return False, "", f"proxy balas HTTP {r.status_code}"
    ip = valid_ip(r.text)
    if not ip:
        return False, "", "proxy balas bukan IP"
    negara=""
    try:
        if debit_hook is not None and not debit_hook():
            return False, ip, f"IP keluar terbukti {ip}, negara belum terbukti (attempt budget penuh sebelum cek negara)"
        rc=requests.get("https://ipapi.co/country/", allow_redirects=False,proxies={"http":url,"https":url},timeout=5)
        if rc.status_code==200 and len(rc.text.strip())==2: negara=rc.text.strip().upper()
    except Exception: pass
    # Preflight tunnel ke IG: ipify/ipapi lolos BUKAN bukti proxy
    # bisa CONNECT instagram.com:443 (kasus blank ->
    # ERR_TUNNEL_CONNECTION_FAILED di session Steel). Tes di sini,
    # sebelum session dibuat: gagal = ganti IP (salt baru) di
    # test_proxy, bukan bakar session Steel + tugas.
    try:
        if debit_hook is not None and not debit_hook():
            return False, ip, "attempt budget penuh sebelum tes tunnel instagram.com"
        rig = requests.get("https://www.instagram.com/robots.txt",
                           allow_redirects=False,
                           proxies={"http": url, "https": url}, timeout=10)
        if rig.status_code == 407:
            return False, "", "proxy ditolak 407 (username/password proxy salah)"
        if rig.status_code not in (200, 301, 302, 403, 429):
            return False, "", f"proxy gagal tunnel ke instagram.com (HTTP {rig.status_code}), ganti IP"
    except Exception as e:
        return False, "", f"proxy gagal tunnel ke instagram.com ({type(e).__name__}), ganti IP"
    return True, ip, negara  # info=negara egress (best-effort) saat ok


# ---------- pool + rotasi API key Steel ----------
def mask_key(key):
    k = str(key or "").strip()
    return ("••••••••" + k[-4:]) if len(k) >= 4 else "••••"


def key_id_for(key):
    return hashlib.sha256(str(key).encode()).hexdigest()[:10]


def _key_row(key, label=""):
    return {"id": key_id_for(key), "label": str(label or "")[:40],
            "key": str(key).strip(), "enabled": True, "status": "sehat",
            "cooldown_until": 0, "usage_usd": 0.0, "sessions": 0,
            "errors": 0, "last_used": 0, "last_error": "", "in_use": 0,
            "status_at": 0, "enabled_at": 0, "added_at": time.time(), "in_use_leases": {},
            "in_use_released": {}}


def ensure_key_pool(settings):
    """Migrasi steel_api_key lama -> pool; rapikan pool; sinkron legacy
    ke key aktif pertama. Return pool (list dict, berisi secret —
    jangan kirim ke browser/log/export)."""
    pool, seen = [], set()
    _kd = settings.get("key_deleted") if isinstance(settings.get("key_deleted"),dict) else {}
    for row in settings.get("steel_api_keys") or []:
        if not isinstance(row, dict):
            continue
        k = str(row.get("key") or "").strip()
        if not k or k in seen:
            continue
        _added_row=_finite(row.get("added_at"))
        if _added_row>time.time()+300: _added_row=0  # masa depan tidak mengalahkan tombstone
        if key_id_for(k) in _kd and _finite(_kd.get(key_id_for(k)))>=_added_row:
            continue  # tombstone menang kecuali re-add lebih baru (added_at)
        seen.add(k)
        # Pertahankan identitas dict: referensi row yang sedang dipakai
        # rotasi tidak boleh jadi yatim sesudah ensure/public_keys.
        r = row
        _added_ok=isinstance(r.get("added_at"),(int,float)) and not isinstance(r.get("added_at"),bool) and 0<_finite(r.get("added_at"))<=time.time()+300
        for f,v in _key_row(k, row.get("label")).items():
            r.setdefault(f,v)
        if not _added_ok: r["added_at"]=0
        r["key"]=k; r["id"] = key_id_for(k)
        if not isinstance(r.get("added_at"),(int,float)) or isinstance(r.get("added_at"),bool) or _finite(r.get("added_at"))<=0:
            r["added_at"]=0  # row lama tanpa added_at tidak mengalahkan tombstone/pick
        if not isinstance(r.get("in_use_leases"),dict): r["in_use_leases"]={}
        if not isinstance(r.get("in_use_released"),dict): r["in_use_released"]={}
        pool.append(r)
    legacy = str(settings.get("steel_api_key") or "").strip()
    if legacy and legacy not in seen and key_id_for(legacy) not in _kd:  # legacy tanpa added_at: tombstone menang
        pool.insert(0, _key_row(legacy, "Key utama"))
    settings["steel_api_keys"] = pool
    aktif = pick_key(settings, _pool=pool)
    settings["steel_api_key"] = aktif["key"] if aktif else (
        pool[0]["key"] if pool else "")
    return pool


def pick_key(settings, now=None, exclude=(), _pool=None):
    """Key sehat paling longgar: enabled, tidak habis, cooldown
    lewat, lease aktif <10 (batas Steel per key). Least-loaded
    supaya 50 akun menyebar ke minimal 5 key, bukan numpuk key 1."""
    now = time.time() if now is None else now
    pool = _pool if _pool is not None else ensure_key_pool(settings)
    kandidat = []
    for r in pool:
        if r["id"] in exclude or not r.get("enabled", True):
            continue
        if _finite(r.get("added_at"))<=0:
            continue
        if r.get("status") in ("habis","invalid"):
            continue
        if _finite(r.get("cooldown_until")) > now:
            continue
        _leases={k:v for k,v in (r.get("in_use_leases") or {}).items()
                 if _finite(v)>now} if isinstance(r.get("in_use_leases"),dict) else {}
        if len(_leases)>=STEEL_PER_KEY_CAP:
            continue  # Steel: maks 10 browser bersamaan per API key
        kandidat.append((len(_leases), r))
    if not kandidat:
        return None
    kandidat.sort(key=lambda x: x[0])  # least-loaded: 50 akun/5 key
    return kandidat[0][1]


_KEY_HABIS = re.compile(
    r"insufficient|budget_exceeded|out of credits?|no credits?|credit"
    r".{0,20}(exhaust|deplet|empty)|quota.{0,20}(exceed|exhaust)|payment required"
    r"|\b402\b", re.I)
_KEY_COOLDOWN = re.compile(
    r"rate.?limit|too many requests|\b429\b|concurrency|too many sessions"
    r"|session limit", re.I)
_KEY_INVALID = re.compile(
    r"invalid api key|unauthorized|authentication failed|\b401\b"
    r"|403.{0,40}(api key|auth|credential)", re.I)


def clean_steel_session_id(v):
    """ID session Steel (UUID) saja; tolak karakter path/URL supaya
    link bukti video tidak bisa disisipi alamat lain."""
    s = str(v or "").strip()
    return s if re.fullmatch(r"[A-Za-z0-9_-]{4,64}", s) else ""


def steel_session_url(v):
    """Link bukti video/replay session di dashboard Steel."""
    sid = clean_steel_session_id(v)
    return f"{STEEL_APP_BASE}/sessions/{sid}" if sid else ""


def classify_key_error(text):
    """'habis'|'cooldown'|'invalid'|'' — hanya untuk error buat session
    Steel (belum ada aksi IG, aman rotasi ke key berikutnya)."""
    t = str(text or "")
    if _KEY_HABIS.search(t):
        return "habis"
    if _KEY_INVALID.search(t):
        return "invalid"
    if re.search(r"\b403\b|forbidden",t,re.I):
        return "cooldown"  # 403 polos bukan bukti key invalid permanen
    if _KEY_COOLDOWN.search(t):
        return "cooldown"
    return ""


def mark_key_error(settings, key_id, kind, info="", now=None):
    # invalid (401/403) BUKAN habis permanen: status invalid, manual reset.
    now = time.time() if now is None else now
    for r in ensure_key_pool(settings):
        if r["id"] != key_id:
            continue
        r["errors"] = int(r.get("errors") or 0) + 1
        r["status_at"] = now
        r["last_error"] = str(info or "")[:160]
        if kind == "habis":
            r["status"] = "habis"; r["cooldown_until"] = 0
        elif kind == "invalid":
            r["status"] = "invalid"; r["cooldown_until"] = 0
        elif kind == "cooldown":
            r["status"] = "cooldown"
            r["cooldown_until"] = now + KEY_COOLDOWN
        break
    ensure_key_pool(settings)


def add_keys(settings, teks, label=""):
    """Tambah 1..N key (satu per baris / koma). Return (baru,total).
    Duplikat dilewati. Stok 10+ key didukung."""
    pool = ensure_key_pool(settings)
    ada = {r["key"] for r in pool}
    baru = 0
    for k in re.split(r"[\s,;]+", str(teks or "")):
        k = k.strip()
        if len(k) < 8 or k in ada:
            continue
        ada.add(k)
        pool.append(_key_row(k, label or f"Key {len(pool) + 1}"))
        if isinstance(settings.get("key_deleted"),dict):
            settings["key_deleted"].pop(key_id_for(k),None)  # tambah ulang sadar mencabut tombstone
        baru += 1
    ensure_key_pool(settings)
    return baru, len(settings["steel_api_keys"])


def public_keys(settings, now=None):
    now = time.time() if now is None else now
    out = []
    for i, r in enumerate(ensure_key_pool(settings)):
        status = r.get("status") or "sehat"
        if status == "cooldown" and _finite(r.get("cooldown_until")) <= now:
            status = "sehat"
        out.append({"id": r["id"], "label": r.get("label") or f"Key {i + 1}",
                    "masked": mask_key(r["key"]), "enabled": bool(r.get("enabled", True)),
                    "status": status,
                    "cooldown_until": r.get("cooldown_until") or 0,
                    "usage_usd": round(_finite(r.get("usage_usd")), 4),
                    "sessions": int(_finite(r.get("sessions"))),
                    "errors": int(_finite(r.get("errors"))),
                    "last_used": r.get("last_used") or 0,
                    "last_error": r.get("last_error") or "",
                    "aktif": bool(pick_key(settings, now)
                                  and pick_key(settings, now)["id"] == r["id"])})
    return out


# ---------- cap rolling ----------
def cap_wait(history, now, max_jam=10, max_hari=240):
    """('ok',0) boleh kerja; ('jam',detik) cap jam penuh;
    ('hari',detik) cap 24 jam penuh."""
    hari = [t for t in history or [] if now - t < 86400]
    if len(hari) >= max_hari:
        return "hari", max(1, int(min(hari) + 86400 - now))
    jam = [t for t in hari if now - t < 3600]
    if len(jam) < max_jam:
        return "ok", 0
    return "jam", max(1, int(min(jam) + 3600 - now))


def jeda_wait(last_action, now, jeda_menit=6):
    if not last_action:
        return 0
    return max(0, int(last_action + jeda_menit * 60 - now))


# ---------- klasifikasi halaman IG ----------
_SUSPEND = re.compile(
    r"AccountSuspended|ChallengeRequired|challenge_required|checkpoint"
    r"|account_disabled|disabled_account|suspended_account|user_suspended"
    r"|account.{0,30}(?:suspend|disabled)|(?:suspend|disabled).{0,30}account"
    r"|akun.{0,30}(?:ditangguhkan|dinonaktifkan|suspend)"
    r"|(?:ditangguhkan|dinonaktifkan).{0,30}akun"
    r"|we suspended your account|your account has been suspended"
    r"|confirm it'?s you|verify your identity|unusual activity"
    r"|aktivitas tidak biasa|konfirmasi bahwa ini kamu|help us confirm|suspicious login|verify it'?s you|confirm your identity|security check", re.I)
_FEEDBACK = re.compile(
    r"FeedbackRequired|feedback_required|growth_friction_dialog"
    r"|action blocked|temporarily blocked|try again later"
    r"|we restrict certain activity|activity.{0,30}restricted"
    r"|tindakan diblokir|diblokir sementara|coba lagi nanti"
    r"|kami membatasi aktivitas", re.I)
_RATE = re.compile(r"Too Many Requests|\b429\b|rate.?limit", re.I)
_PLEASE_WAIT = re.compile(r"PleaseWaitFewMinutes|please wait"
                          r"|wait a few minutes|tunggu beberapa menit", re.I)
_LOGIN = re.compile(r"login_required|LoginRequired|log in to instagram"
                    r"|masuk ke instagram", re.I)


def classify_page(text, url=""):
    """Teks+URL halaman IG -> suspend|feedback|rate_limit|
    please_wait|login|ok. Urutan penting: suspend eksplisit menang;
    'temporarily blocked' = feedback BUKAN suspend; 429 bukan suspend."""
    teks = str(text or "")
    _path=str(url or "").split("?")[0].split("#")[0]
    _seg=[x.lower() for x in re.split(r"/",_path) if x]
    if "challenge" in _seg or "checkpoint" in _seg or _seg[-2:]==["accounts","suspended"]:
        return "suspend"
    if _SUSPEND.search(teks):
        return "suspend"
    if _FEEDBACK.search(teks):
        return "feedback"
    if _RATE.search(teks):
        return "rate_limit"
    if _PLEASE_WAIT.search(teks):
        return "please_wait"
    if _seg[-2:]==["accounts","login"] or _LOGIN.search(teks):
        return "login"
    return "ok"


_FEEDBACK_WAIT = re.compile(
    r"(\d+(?:[.,]\d+)?)\s*(detik|menit|jam|hari|seconds?|minutes?|mins?"
    r"|hours?|hrs?|days?)\b", re.I)
_UNIT = {"detik": 1, "second": 1, "seconds": 1, "menit": 60,
         "minute": 60, "minutes": 60, "min": 60, "mins": 60,
         "jam": 3600, "hour": 3600, "hours": 3600, "hr": 3600,
         "hrs": 3600, "hari": 86400, "day": 86400, "days": 86400}


def feedback_cooldown(count, message=""):
    """Detik freeze feedback: waktu di pesan menang, else 24j x count
    (cap 7 hari). Perkiraan, bukan dari doc IG."""
    m = _FEEDBACK_WAIT.search(str(message or ""))
    if m:
        detik = float(m.group(1).replace(",", ".")) * _UNIT[m.group(2).lower()]
        return int(min(7 * 86400, max(3600, detik)))
    return min(7 * 86400, 24 * 3600 * max(1, int(count or 1)))


# ---------- cookie / tugas pr.social ----------
def parse_cookie(teks):
    """Cookie-editor JSON, Netscape, atau header 'a=b; c=d'."""
    cookies, teks = {}, str(teks or "").strip()
    if not teks:
        return cookies
    try:
        data = json.loads(teks)
        if isinstance(data, list):
            for item in data:
                if isinstance(item, dict) and item.get("name"):
                    cookies[str(item["name"])] = str(item.get("value", ""))
            if cookies:
                return cookies
        if isinstance(data, dict):
            return {str(k): str(v) for k, v in data.items()}
    except Exception:
        pass
    for baris in teks.splitlines():
        kolom = baris.strip().split("\t")
        if len(kolom) >= 7 and not baris.startswith("#"):
            cookies[kolom[5]] = kolom[6]
    if cookies:
        return cookies
    for pasangan in teks.replace("\n", ";").split(";"):
        if "=" in pasangan:
            k, v = pasangan.split("=", 1)
            cookies[k.strip()] = v.strip()
    return cookies


def parse_pr_cookie(teks):
    c = parse_cookie(teks)
    return {"cookie_door": c.get("door") or "new",
            "cookie_token": c.get("token") or "",
            "cookie_kd": c.get("kd") or ""}


def left_ok(row):
    try:
        return float(row.get("left")) > MIN_LEFT
    except (TypeError, ValueError, AttributeError):
        return False


def merge_tasks(follow_rows, like_rows):
    out, seen = [], set()
    for rows, bawaan in ((follow_rows, "follow"), (like_rows, "like")):
        for row in rows or []:
            if not isinstance(row, dict):
                continue
            rid = row.get("id") or 0
            if rid and rid in seen:
                continue
            if rid:
                seen.add(rid)
            act = row.get("action") or ""
            if act and act not in ("follow", "like"):
                continue
            out.append({"row": row, "action": act or bawaan})
    out.sort(key=lambda t: -(t["row"].get("reward") or 0))
    return out


_LIKE_URL = re.compile(r"instagram\.com/(?:p|reel|reels|tv)/([A-Za-z0-9_-]+)")
_LIKE_FIELDS = ("target", "url", "link", "media_url", "post_url", "href")
_LIKE_CODE_FIELDS = ("shortcode", "media_code", "code")


def parse_like_target(row):
    """URL postingan IG dari row like, atau None. Target username
    polos TIDAK dianggap shortcode (pelajaran panel lama)."""
    if not isinstance(row, dict):
        return None
    cands = []
    for f in _LIKE_FIELDS + _LIKE_CODE_FIELDS:
        v = row.get(f)
        if isinstance(v, str) and v.strip():
            cands.append((f, v.strip()))
    for v in row.values():
        if isinstance(v, dict):
            for f in _LIKE_FIELDS + _LIKE_CODE_FIELDS:
                if isinstance(v.get(f), str) and v[f].strip():
                    cands.append((f, v[f].strip()))
    for _f, c in cands:
        m = _LIKE_URL.search(c)
        if m:
            return f"https://www.instagram.com/p/{m.group(1)}/"
    for f, c in cands:
        if f in _LIKE_CODE_FIELDS and re.match(r"^[A-Za-z0-9_-]{5,30}$", c):
            return f"https://www.instagram.com/p/{c}/"
    return None


def follow_target(row):
    t = str((row or {}).get("target") or "").strip().lstrip("@")
    t = re.sub(r"^https?://(www\.)?instagram\.com/", "", t).strip("/")
    return t if re.match(r"^[A-Za-z0-9._]{1,30}$", t) else ""


def parse_cooldown_wait(r, default=360):
    for k in ("wait_sec", "cooldown_sec", "retry_after_sec", "seconds",
              "wait", "cooldown", "retry_after"):
        try:
            v = float((r or {}).get(k) or 0)
        except (TypeError, ValueError):
            continue
        if v > 10000:
            v = v / 1000
        if v > 0:
            return max(35, int(v) + 5)
    return max(35, int(default) + 5)


# ---------- auto WD ----------
_WALLET_RE = re.compile(r"^0x[0-9a-fA-F]{40}$")


def wallet_valid(s):
    return bool(_WALLET_RE.match(_clean(s)))


def mask_wallet(s):
    w = _clean(s)
    return ("..." + w[-6:]) if len(w) >= 6 else ""


def wd_amount(balance):
    try:
        bal = float(balance)
    except (TypeError, ValueError):
        return None
    if bal <= WD_MIN:
        return None
    amount = math.floor((bal + 1e-9) * 100) / 100
    return amount if amount >= WD_MIN else None


def _parse_waktu(v):
    if not v:
        return 0
    try:
        import datetime
        dt = datetime.datetime.fromisoformat(str(v).replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=datetime.timezone.utc)
        return dt.timestamp()
    except ValueError:
        return 0


def cabinet_wallet_info(r, now=None):
    now = time.time() if now is None else now
    r = r if isinstance(r, dict) else {}
    wd = r.get("withdraw") or {}
    addr = ((wd.get("addresses") or {}).get("usdt_bep20") or {})
    wallet = _clean(addr.get("address")
                    or (wd.get("last") or {}).get("usdt_bep20"))
    try:
        bal = float(r.get("balance"))
    except (TypeError, ValueError):
        bal = None
    blocked = ""
    if r.get("restricted"):
        blocked = "akun dibatasi (restricted)"
    elif wd.get("paused"):
        blocked = "withdraw lagi di-pause pr.social"
    elif wd.get("problem"):
        blocked = f"withdraw bermasalah: {str(wd['problem'])[:80]}"
    elif _parse_waktu(wd.get("cooldown_until")) > now:
        blocked = f"cooldown sampai {wd['cooldown_until']}"
    else:
        email = wd.get("email") or {}
        if email.get("required") and not email.get("verified"):
            blocked = "email belum terverifikasi"
    return {"balance": bal, "wallet": wallet, "blocked": blocked}


# ---------- Steel payload (murni, unit-tested) ----------
def steel_payload(account, settings):
    """Body POST /v1/sessions. profileId hanya kalau sudah ada:
    session pertama persistProfile=true tanpa profileId -> Steel
    membuat profile baru dan mengembalikan profileId-nya, kita simpan
    per akun. proxyUrl sticky per akun WAJIB ada: proxy mati/belum
    lengkap -> ProxyError, session tidak dibuat."""
    body = {"persistProfile": True, "timeout": STEEL_TIMEOUT_MS,
            "userAgent": account_user_agent(account,settings)}
    kid = account.get("_steel_key_id") or ""
    profiles = account.get("steel_profiles") or {}
    pid = profiles.get(kid) if kid else ""
    # Legacy tanpa ikatan key TIDAK dipakai (bisa profile project lain).
    if not pid and kid and account.get("steel_profile_key_id") == kid:
        pid = account.get("steel_profile_id")
    if pid:
        body["profileId"] = pid
    snap=account.get("_proxy_snapshot") if isinstance(account.get("_proxy_snapshot"),dict) else settings
    if isinstance(account.get("_proxy_snapshot"),dict) and not all(k in snap for k in ("proxy_on","proxy_host","proxy_port","proxy_user","proxy_pass")):
        raise ProxyError("snapshot proxy tidak lengkap, session tidak dibuat")
    url = proxy_url(snap, account.get("nama"),
                    account.get("_proxy_salt_snapshot", account.get("proxy_salt") or 0))
    if not url:
        # Fail-closed total: jangan pernah buat session Steel tanpa
        # proxy (IP Steel polos = akun gampang kena checkpoint).
        raise ProxyError(
            "proxy wajib tapi mati/belum lengkap: "
            + ", ".join(proxy_missing(snap)))
    body["proxyUrl"] = url
    return body


def ds_user_id_from_sessionid(sessionid):
    """sessionid IG format '<ds_user_id>%3A...' -> ds_user_id."""
    awal = unquote(str(sessionid or "")).split(":")[0].strip()
    return awal if awal.isdigit() else ""


def account_tab(a, now=None):
    now = time.time() if now is None else now
    if (a.get("suspend_recheck_at") or 0) > 0:
        return "suspend"
    if (a.get("feedback_until") or 0) > 0 or a.get("feedback_count"):
        return "feedback"
    return "akun"


def account_state(a):
    if a.get("sesi_mati"):
        return "SESI MATI"
    if not a.get("sessionid"):
        return "BELUM SESSIONID"
    if not (a.get("cookie_kd") and a.get("cookie_token")):
        return "BELUM COOKIE PR"
    return "LENGKAP"


def paralel_setting(settings):
    """Total browser bareng: default 10 (1 key), maks 50 akun.
    Per API key tetap maks 10 (STEEL_PER_KEY_CAP di pick_key),
    jadi 50 akun butuh minimal 5 API key sehat."""
    try:
        return max(1, min(PARALEL_HARD_CAP, int(settings.get("paralel"))))
    except (TypeError, ValueError):
        return 10


def public_settings(settings):
    _phost, _pport = _proxy_host_port(settings)
    return {
        "max_jam": settings.get("max_jam"), "max_hari": settings.get("max_hari"),
        "jeda_menit": settings.get("jeda_menit"),
        "paralel": paralel_setting(settings),
        "steel_api_key_set": bool(ensure_key_pool(settings)),
        "steel_keys_total": len(settings.get("steel_api_keys") or []),
        "wallet_balance_usd": settings.get("wallet_balance_usd") or 0,
        "wallet_sync_at": settings.get("wallet_sync_at") or 0,
        "cost_alert_usd": settings.get("cost_alert_usd") or 10,
        "fleet_attempt_jam": min(FLEET_ATTEMPT_JAM_HARD,int(settings.get("fleet_attempt_jam") or 500)), "fleet_attempt_hari": min(FLEET_ATTEMPT_HARI_HARD,int(settings.get("fleet_attempt_hari") or 5000)),
        "steel_per_key_cap": STEEL_PER_KEY_CAP,
        "steel_budget_usd": settings.get("steel_budget_usd") or 0,
        "canary_attempts": settings.get("canary_attempts") or 0, "canary_failed": bool(settings.get("canary_failed")),
        "circuit_until": settings.get("circuit_until") or 0, "paralel_hard_cap": PARALEL_HARD_CAP,
        "proxy_on": bool(settings.get("proxy_on")),
        "proxy_host": _phost,
        "proxy_port": _pport or DATAIMPULSE_PORT,
        "proxy_user": settings.get("proxy_user") or "",
        "proxy_pass_set": bool(settings.get("proxy_pass")),
        "wd_auto": bool(settings.get("wd_auto")),
        "user_agent": user_agent_setting(settings),
        "stagger_detik": settings.get("stagger_detik") or 0,
        "steel_key_ids": sorted(r.get("id") for r in ensure_key_pool(settings)),
        "fleet_stopped": bool(settings.get("fleet_stopped")),
        "fleet_stopped_at": settings.get("fleet_stopped_at") or 0,
    }


def valid_ip(v):
    import ipaddress
    try: return str(ipaddress.ip_address(str(v or "").strip()))
    except Exception: return ""

def proxy_ip_cache(a, now=None):
    now=time.time() if now is None else now
    ip=valid_ip(a.get("proxy_ip"))
    if not ip or int(a.get("proxy_ip_salt") or 0)!=int(a.get("proxy_salt") or 0): return ""
    if now-float(a.get("proxy_ip_time") or 0)>50*60: return ""
    return ip

def biaya_summary(store, now=None):
    """Ringkasan Biaya Steel dari creditsUsed tercatat. Sisa kredit =
    saldo Wallet terakhir (sync manual Egi) - usage sesudah sync.
    Tanpa sync, sisa = None (jujur: API tidak memberi saldo total)."""
    now = time.time() if now is None else now
    usage = store.steel_usage or []
    def total(sejak):
        return round(sum(float(u.get("cost_usd") or 0) for u in usage
                         if float(u.get("time") or 0) >= sejak), 4)
    hari_ini, bulan_ini = total(now - 86400), total(now - 30 * 86400)
    total_all = total(0)
    sync_at = float(store.settings.get("wallet_sync_at") or 0)
    wallet = float(store.settings.get("wallet_balance_usd") or 0)
    sisa = round(wallet - total(sync_at), 4) if sync_at else None
    burn = round(total(now - 7 * 86400) / 7, 4) or hari_ini
    sukses = sum(1 for u in usage if u.get("ok"))
    estimasi=sum(1 for u in usage if u.get("cost_estimasi"))
    budget=float(store.settings.get("steel_budget_usd") or 0)
    reserved=sum(_finite((v or {}).get("amount")) for v in (store.settings.get("steel_budget_reserved") or {}).values() if isinstance(v,dict) and now-_finite(v.get("time"))<3600)
    credits_total=round(sum(_finite(u.get("cost_usd")) for u in usage if not u.get("cost_estimasi")),4)
    estimasi_total=round(sum(_finite(u.get("cost_usd")) for u in usage if u.get("cost_estimasi")),4)
    if sisa is not None: sisa=round(sisa-reserved,4)
    budget_stop=bool(not sync_at or (sisa is not None and sisa<=0) or (budget>0 and hari_ini+reserved>=budget))
    release_unknown=sum(1 for u in usage if (u.get("release_unknown") or u.get("orphan_possible")) and not u.get("orphan_resolved"))
    return {"hari_ini": hari_ini, "bulan_ini": bulan_ini, "total": total_all,
            "sessions_estimasi": estimasi, "sessions_credits": len(usage)-estimasi, "credits_total":credits_total,"estimasi_total":estimasi_total,"reserved_usd":round(reserved,4),
            "budget_usd": budget, "budget_stop": budget_stop, "release_unknown":release_unknown,
            "wallet_belum_sync": not bool(sync_at),
            "sessions": len(usage), "sukses": sukses,
            "biaya_per_sukses": round(total_all / sukses, 4) if sukses else None,
            "wallet_balance_usd": wallet, "wallet_sync_at": sync_at,
            "sisa_estimasi": sisa, "burn_per_hari": burn,
            "habis_hari": (round(sisa / burn, 1) if sisa is not None and burn > 0 else None),
            "alert": bool(sisa is not None and sisa < float(
                store.settings.get("cost_alert_usd") or 10)),
            "keys": public_keys(store.settings, now),
            "keys_sehat": sum(1 for k in public_keys(store.settings, now)
                              if k["enabled"] and k["status"] == "sehat")}



def merge_restrictive(dst, src):
    """Gabung identitas sama: yang paling ketat menang (parkir/budget/
    enabled/WD/pending tidak bisa direset lewat kapitalisasi/dobel)."""
    if not isinstance(dst,dict) or not isinstance(src,dict): return dst
    def _lst(v): return v if isinstance(v,list) else []
    _rel=set(_hist_bersih(_lst(dst.get("attempt_released"))+_lst(src.get("attempt_released"))))
    dst["attempt_released"]=sorted(_rel)[-1000:]
    for k in ("attempt_history","history","proxy_rotations"):
        dst[k]=[x for x in _hist_bersih(_lst(dst.get(k))+_lst(src.get(k)))
                if k=="proxy_rotations" or x not in _rel]
    for k in ("feedback_until","suspend_recheck_at","rest_until","last_action","last_submit","wd_error_time"):
        dst[k]=max(_finite(dst.get(k)),_finite(src.get(k)))
    dst["feedback_count"]=max(int(_finite(dst.get("feedback_count"))),int(_finite(src.get("feedback_count"))))
    dst["please_wait_count"]=max(int(_finite(dst.get("please_wait_count"))),int(_finite(src.get("please_wait_count"))))
    if src.get("feedback_info") and _finite(src.get("feedback_until"))>=_finite(dst.get("feedback_until")): dst["feedback_info"]=str(src["feedback_info"])[:200]
    if src.get("suspend_info") and src.get("suspend_recheck_at"): dst["suspend_info"]=str(src["suspend_info"])[:200]
    dst["enabled"]=dst.get("enabled") is not False and src.get("enabled") is not False
    dst["stopped"]=bool(dst.get("stopped") or src.get("stopped"))
    dst["sesi_mati"]=bool(dst.get("sesi_mati") or src.get("sesi_mati"))
    dst["feedback_probe"]=bool(dst.get("feedback_probe") or src.get("feedback_probe"))
    _sanitize_probe(dst)  # probe tidak bypass cooldown hasil merge
    if src.get("wd_intent") and not dst.get("wd_intent") and _finite(src.get("wd_intent_at"))>=_finite(dst.get("wd_intent_cleared_at")):
        dst["wd_intent"]=copy.deepcopy(src["wd_intent"]); dst["wd_armed"]=False
    _sev={"claiming":1,"claimed":2,"api_check":3,"action_started":4,"uncertain":5}
    # Tombstone pending selesai: resolve/terminal/sukses lintas proses
    # tidak dihidupkan lagi merge dari state basi proses lain.
    _clr=max(_finite(dst.get("pending_cleared_at")),_finite(src.get("pending_cleared_at")))
    _clr_id=int(_finite(dst.get("pending_cleared_id"))) if _finite(dst.get("pending_cleared_at"))>=_finite(src.get("pending_cleared_at")) else int(_finite(src.get("pending_cleared_id")))
    dst["pending_cleared_at"],dst["pending_cleared_id"]=_clr,_clr_id
    _cmap={}
    for _src in (dst,src):
        for _k,_v in (_src.get("pending_cleared_map") or {}).items() if isinstance(_src.get("pending_cleared_map"),dict) else []:
            if _ts_ok(_v): _cmap[str(_k)]=max(_finite(_cmap.get(str(_k))),_finite(_v))
    if _clr and _clr_id: _cmap[str(_clr_id)]=max(_finite(_cmap.get(str(_clr_id))),_clr)
    dst["pending_cleared_map"]={k:v for k,v in sorted(_cmap.items(),key=lambda x:x[1])[-50:]}
    def _sudah_selesai(_p):
        return bool(_p and _finite(dst["pending_cleared_map"].get(str(_p["id"])))>=_p["claimed_at"] and _finite(dst["pending_cleared_map"].get(str(_p["id"])))>0)
    _pd,_ps=valid_pending(dst.get("pending_task")),valid_pending(src.get("pending_task"))
    if _sudah_selesai(_pd): _pd=None; dst["pending_task"]=None
    if _sudah_selesai(_ps): _ps=None
    if _ps and _pd and _ps["id"]==_pd["id"]:
        _keep=_ps if _sev.get(_ps["state"],0)>=_sev.get(_pd["state"],0) else _pd
        _keep=dict(_keep); _keep["claimed_at"]=min(_ps["claimed_at"],_pd["claimed_at"])
        _keep["click_attempted"]=bool(_ps.get("click_attempted") or _pd.get("click_attempted"))
        _keep["claim_confirmed"]=bool(_ps.get("claim_confirmed") and _pd.get("claim_confirmed")
                                      and _ps.get("fp") and _ps.get("fp")==_pd.get("fp"))
        _keep["fp"]=_ps.get("fp") if _keep["claim_confirmed"] else (_keep.get("fp") or "")
        dst["pending_task"]=_keep
    elif _ps and (not _pd or _sev.get(_ps["state"],0)>_sev.get(_pd["state"],0)):
        dst["pending_task"]=_ps
    for k in ("blocked_tasks","claimed_at","queue_at"):
        m=dict(src.get(k) or {}) if isinstance(src.get(k),dict) else {}
        m.update(dst.get(k) or {} if isinstance(dst.get(k),dict) else {}); dst[k]=m
    for k in ("queue","claimed"):
        dst[k]=list(dict.fromkeys(_lst(dst.get(k))+_lst(src.get(k))))[-200:]
    _ds_dst=ds_user_id_from_sessionid(dst.get("sessionid")) if "ds_user_id_from_sessionid" in globals() else ""
    _ds_src=ds_user_id_from_sessionid(src.get("sessionid")) if "ds_user_id_from_sessionid" in globals() else ""
    _transplant=bool(_ds_dst and _ds_src and _ds_dst!=_ds_src)
    if _transplant:
        # Credential IG beda: profile/UA/pin pemilik lama tidak union.
        dst["steel_profiles"]=dst.get("steel_profiles") if isinstance(dst.get("steel_profiles"),dict) else {}
        dst["ua_profiles"]=dst.get("ua_profiles") if isinstance(dst.get("ua_profiles"),dict) else {}
        _fp=fingerprint_profiles_bersih(dst.get("fingerprint_profiles"))
    else:
        for k in ("steel_profiles","ua_profiles"):
            m=dict(src.get(k) or {}) if isinstance(src.get(k),dict) else {}
            m.update(dst.get(k) or {} if isinstance(dst.get(k),dict) else {}); dst[k]=m
        _fp=fingerprint_profiles_bersih(src.get("fingerprint_profiles"))
        _fp.update(fingerprint_profiles_bersih(dst.get("fingerprint_profiles")))
    for _k in list(_fp):
        _pid=(_fp.get(_k) or {}).get("profile_id")
        if _pid and _pid in _fp and _k!=_pid: del _fp[_k]  # slot key basi
    dst["fingerprint_profiles"]=_fp
    if _fp:
        dst["fingerprint_pin"]=None; dst["device_pin"]=None
    elif not fingerprint_bersih(dst.get("fingerprint_pin")):
        dst["fingerprint_pin"]=fingerprint_bersih(src.get("fingerprint_pin"))
        _dd,_ds=device_pin_bersih(dst.get("device_pin")),device_pin_bersih(src.get("device_pin"))
        dst["device_pin"]=None if (_dd and _ds and _dd!=_ds) else (_dd or _ds)
    else:
        dst["fingerprint_pin"]=fingerprint_bersih(dst.get("fingerprint_pin"))
        _dd,_ds=device_pin_bersih(dst.get("device_pin")),device_pin_bersih(src.get("device_pin"))
        dst["device_pin"]=None if (_dd and _ds and _dd!=_ds) else (_dd or _ds)
    if _transplant:
        dst["fingerprint_enrollment_candidate"]=fingerprint_bersih(dst.get("fingerprint_enrollment_candidate"))
    elif not fingerprint_bersih(dst.get("fingerprint_enrollment_candidate")) and \
            _finite(dst.get("fingerprint_enrollment_at"))<_finite(src.get("fingerprint_enrollment_at")):
        # Candidate yang sudah dibersihkan (at=marker clear) tidak
        # hidup lagi dari merge state basi.
        dst["fingerprint_enrollment_candidate"]=fingerprint_bersih(src.get("fingerprint_enrollment_candidate"))
        dst["fingerprint_enrollment_at"]=_ts_ok(src.get("fingerprint_enrollment_at"))
    else:
        dst["fingerprint_enrollment_candidate"]=fingerprint_bersih(dst.get("fingerprint_enrollment_candidate"))
        dst["fingerprint_enrollment_at"]=_ts_ok(dst.get("fingerprint_enrollment_at"))
    if not dst.get("user_agent") and src.get("user_agent"): dst["user_agent"]=src["user_agent"]
    dst["proxy_salt"]=max(int(_finite(dst.get("proxy_salt"))),int(_finite(src.get("proxy_salt"))))
    dst["restored_at"]=max(_finite(dst.get("restored_at")),_finite(src.get("restored_at")))
    for k in ("steel_profile_id","steel_profile_key_id"):
        if not dst.get(k) and src.get(k): dst[k]=src[k]
    return dst

def sanitize_wd_log(rows):
    out=[]
    for w in rows or []:
        if not isinstance(w,dict): continue
        if not isinstance(w.get("amount"),(int,float)): continue
        amt=_finite(w.get("amount"))
        if amt<0 or amt>1e9: continue
        out.append({"time":int(_finite(w.get("time"))),"account":canon_name(w.get("account"))[:30],
          "amount":round(amt,2),"status":str(w.get("status") or "")[:20] if str(w.get("status") or "") in ("submitted","repeated","unknown","error","skip") else "error",
          "withdrawal_id":str(w.get("withdrawal_id") or "")[:80],"wallet_masked":str(w.get("wallet_masked") or "")[:20],
          "message":str(w.get("message") or "")[:300],"code":str(w.get("code") or "")[:80]})
    return out[-2000:]

# ---------- store ----------
class Store:
    def __init__(self, data_dir=None):
        self.dir = data_dir or DATA_DIR
        os.makedirs(self.dir, exist_ok=True)
        self.path = os.path.join(self.dir, "state.json")
        self.lock = threading.RLock()
        self.settings = copy.deepcopy(DEFAULT_SETTINGS)
        self.accounts = []
        self.wd_log = []
        self.events = []
        self.steel_usage = []   # creditsUsed per session Steel
        self.incidents = []     # suspend/feedback/429, info saja (circuit mati)
        self.corrupt_restored=False; self.state_corrupt_no_backup=False; self.deleted={}; self._disk_mtime=0; self._disk_hash=""; self._state_pernah_ada=False
        self.load()
        self.evaluasi_circuit()
        # Setting proxy lama (DataImpulse port 10000) dinormalkan ke
        # gw.dataimpulse.com:823 dan langsung disimpan.
        berubah = normalize_proxy_settings(self.settings)
        berubah = normalize_user_agent(self.settings) or berubah
        if berubah:
            self.save()
        ensure_key_pool(self.settings)

    def evaluasi_circuit(self, now=None):
        now=time.time() if now is None else now
        inc=sorted((float(i.get("time") or 0),canon_name(i.get("account"))) for i in self.incidents if isinstance(i,dict))
        for t,_a in inc:
            cluster=[x for x in inc if t <= x[0] < t+3600]
            if len({x[1] for x in cluster})>=3:  # akun unik, bukan kejadian
                self.settings["circuit_until"]=max(float(self.settings.get("circuit_until") or 0), cluster[-1][0]+CIRCUIT_REST)
        return float(self.settings.get("circuit_until") or 0) > now
    def _valid_state(self,data):
        if not isinstance(data,dict): return False
        if not isinstance(data.get("accounts"),list) or not isinstance(data.get("settings"),dict): return False
        if len(data["accounts"])>5000: return False
        if any(not isinstance(a,dict) or not re.fullmatch(r"[a-z0-9._]{1,30}",canon_name(a.get("nama"))) for a in data["accounts"]): return False
        if len({canon_name(a.get("nama")) for a in data["accounts"]})!=len(data["accounts"]): return False
        if "version" in data and data["version"] not in (1,2,3): return False
        for k in ("wd_log","events","steel_usage","incidents"):
            if k in data and (not isinstance(data[k],list) or len(data[k])>10000
                    or any(not isinstance(x,dict) for x in data[k])): return False
        for u in data.get("steel_usage") or []:
            for k in ("time","cost_usd","credits_used","orphan_resolved_at"):
                if k in u and u[k] is not None and (isinstance(u[k],bool)
                        or not isinstance(u[k],(int,float)) or not math.isfinite(float(u[k]))): return False
            for k in ("session_id","account","action","status"):
                if k in u and u[k] is not None and not isinstance(u[k],str): return False
        if "deleted" in data and not isinstance(data["deleted"],dict): return False
        # Schema ketat: tipe field dikenal + timestamp kejadian tidak
        # boleh masa depan (cooldown/recheck memang masa depan, sah).
        _now=time.time()
        _str_f=("sessionid","cookie_door","cookie_token","cookie_kd","user_agent","feedback_info","suspend_info","rest_info","steel_profile_id","steel_profile_key_id","proxy_ip","proxy_country")
        _num_f=("balance","feedback_until","feedback_count","suspend_recheck_at","rest_until","last_action","last_submit","proxy_salt","please_wait_count","wd_error_time","balance_time","account_id","proxy_ip_time","proxy_ip_salt","stopped_at","enabled_at","wd_intent_at","wd_intent_cleared_at","restored_at","pending_cleared_at","pending_cleared_id")
        _past_f=("last_action","last_submit","balance_time","proxy_ip_time","wd_error_time","stopped_at","enabled_at","wd_intent_at","wd_intent_cleared_at","restored_at","pending_cleared_at")
        for a in data["accounts"]:
            for k in _str_f:
                if k in a and (not isinstance(a[k],str) or len(a[k])>4000): return False
            for k in _num_f:
                if k in a and (isinstance(a[k],bool) or not isinstance(a[k],(int,float)) or not math.isfinite(float(a[k]))): return False
            for k in _past_f:
                if _finite(a.get(k))>_now+300: return False
            for k in ("history","attempt_history","proxy_rotations","attempt_released"):
                if k in a and (not isinstance(a[k],list) or len(a[k])>2000 or any(isinstance(x,bool) or not isinstance(x,(int,float)) or not math.isfinite(float(x)) or x>_now+300 for x in a[k])): return False
            for k in ("steel_profiles","ua_profiles","fingerprint_profiles","blocked_tasks","claimed_at","queue_at","pending_cleared_map"):
                if k in a and not isinstance(a[k],dict): return False
            for k in ("fingerprint_pin","fingerprint_enrollment_candidate"):
                if k in a and a[k] is not None and fingerprint_bersih(a[k]) is None: return False
            if "device_pin" in a and a["device_pin"] is not None and device_pin_bersih(a["device_pin"]) is None: return False
            if "fingerprint_enrollment_at" in a and (isinstance(a["fingerprint_enrollment_at"],bool) or not isinstance(a["fingerprint_enrollment_at"],(int,float)) or _finite(a["fingerprint_enrollment_at"])>_now+300): return False
            for k in ("last_steel_session_id","last_error_steel_session_id","last_steel_status","last_steel_action","last_error_info"):
                if k in a and (not isinstance(a[k],str) or len(a[k])>512): return False
            for k in ("last_steel_session_at","last_error_steel_session_at","pending_cleared_id"):
                if k in a and (isinstance(a[k],bool) or not isinstance(a[k],(int,float)) or _finite(a[k])>_now+300): return False
            if a.get("pending_task") is not None and not isinstance(a.get("pending_task"),dict): return False
            if a.get("wd_intent") is not None and not isinstance(a.get("wd_intent"),dict): return False
            for k in ("enabled","stopped","sesi_mati","feedback_probe","wd_armed"):
                if k in a and not isinstance(a[k],bool): return False
            for k in ("queue","claimed"):
                if k in a and (not isinstance(a[k],list) or len(a[k])>1000): return False
            if isinstance(a.get("wd_intent"),dict):
                _wi=a["wd_intent"]
                if not (0<_finite(_wi.get("amount"))<=1e9 and 0<_finite(_wi.get("created_at"))<=_now+300): return False
        st=data["settings"]
        for k in ("steel_api_key","proxy_host","proxy_user","proxy_pass","user_agent","canary_nama"):
            if k in st and not isinstance(st[k],str): return False
        for k in ("max_jam","max_hari","jeda_menit","paralel","proxy_port","fleet_attempt_jam","fleet_attempt_hari","stagger_detik","canary_attempts"):
            if k in st and (isinstance(st[k],bool) or not isinstance(st[k],(int,float))): return False
        for k in ("canary_reserved_at","canary_released_at","canary_updated_at","fleet_stopped_at","fleet_started_at","wallet_sync_at"):
            if _finite(st.get(k))>_now+300: return False
        for k in ("proxy_on","wd_auto","canary_failed","canary_reserved","fleet_stopped"):
            if k in st and not isinstance(st[k],bool): return False
        for k in ("wallet_balance_usd","cost_alert_usd","steel_budget_usd","circuit_until","canary_until"):
            if k in st and (isinstance(st[k],bool) or not isinstance(st[k],(int,float)) or not math.isfinite(float(st[k]))): return False
        if "steel_api_keys" in st and (not isinstance(st["steel_api_keys"],list) or len(st["steel_api_keys"])>100
                or any(not isinstance(r,dict) or not isinstance(r.get("key"),str)
                       or ("added_at" in r and (isinstance(r["added_at"],bool) or not isinstance(r["added_at"],(int,float)) or _finite(r["added_at"])>_now+300))
                       for r in st["steel_api_keys"])): return False
        if "fleet_external_history" in st and (not isinstance(st["fleet_external_history"],list)
                or any(isinstance(x,bool) or not isinstance(x,(int,float)) or x>_now+300 for x in st["fleet_external_history"])): return False
        for k in ("steel_budget_reserved","steel_budget_released"):
            if k in st and not isinstance(st[k],dict): return False
        if "canary_reserved_token" in st and not isinstance(st["canary_reserved_token"],str): return False
        if "key_deleted" in st and (not isinstance(st["key_deleted"],dict) or len(st["key_deleted"])>1000
                or any(not isinstance(k,str) or len(k)>40 or isinstance(v,bool) or not isinstance(v,(int,float)) or not (0<_finite(v)<=_now+300) for k,v in st["key_deleted"].items())): return False
        if "saved_at" in data and not (0<_finite(data.get("saved_at"))<=_now+300): return False
        # Tombstone: deleted_at masa depan/rusak = state tidak valid
        # (fail-closed ke backup), bukan deadlock hapus selamanya.
        for _k,_v in (data.get("deleted") or {}).items():
            if not isinstance(_k,str) or len(_k)>80 or not isinstance(_v,dict): return False
            if not (0<_finite(_v.get("deleted_at"))<=_now+300): return False
        # State kosong SAH (version+saved_at, mis. semua akun dihapus
        # sah) tidak boleh menghidupkan backup / deadlock. Kosong
        # tanpa penanda itu tetap dicurigai korup.
        if not data["accounts"]:
            _sah=(data.get("version") in (2,3)
                  and 0<_finite(data.get("saved_at"))<=_now+300)
            if not _sah:
                bak=None
                try:
                    with open(self.path+".bak",encoding="utf-8") as f: bak=json.load(f)
                except Exception: bak=None
                if isinstance(bak,dict) and bak.get("accounts"): return False
        return True
    def _baca_backup(self):
        try:
            with open(self.path+".bak",encoding="utf-8") as f: data=json.load(f)
            return data if self._valid_state(data) else None
        except Exception: return None
    def load(self):
        data=None
        try:
            with open(self.path, encoding="utf-8") as f: data=json.load(f)
            if not self._valid_state(data): raise ValueError("state schema tidak valid")
            self._disk_mtime=os.path.getmtime(self.path)
            self._disk_hash=hashlib.sha256(pathlib.Path(self.path).read_bytes()).hexdigest()
            self._state_pernah_ada=True
        except FileNotFoundError:
            data=self._baca_backup()
            if data is None:
                # State hilang tapi ada bukti panel pernah jalan
                # (backup/lock/folder lock/file data lain) = BUKAN
                # instalasi baru: fail-closed, jangan mulai kosong
                # dengan fleet terbuka + akun/tombstone hilang.
                try: _isi=[x for x in os.listdir(self.dir) if x not in (".gitkeep",)]
                except Exception: _isi=["?"]
                if _isi:
                    self.state_corrupt_no_backup=True
                    self.settings["fleet_stopped"]=True
                    self.settings["fleet_stopped_at"]=time.time()
                return
            self.corrupt_restored=True; self._state_pernah_ada=True; self._restored_allow_recreate=True
        except Exception:
            try: os.replace(self.path, self.path+f".corrupt-{int(time.time())}")
            except Exception: pass
            data=self._baca_backup()
            if data is None:
                self.state_corrupt_no_backup=True
                self.settings["fleet_stopped"]=True; self.settings["fleet_stopped_at"]=time.time()
                return
            self.corrupt_restored=True; self._state_pernah_ada=True; self._restored_allow_recreate=True
        if isinstance(data.get("settings"),dict):
            self.settings.update({k:v for k,v in data["settings"].items() if k in DEFAULT_SETTINGS})
        self.deleted=data.get("deleted") if isinstance(data.get("deleted"),dict) else {}
        self.wd_log=sanitize_wd_log(data.get("wd_log"))
        self.events=[e for e in data.get("events") or [] if isinstance(e,dict)][-500:]
        self.steel_usage=[]
        for u in data.get("steel_usage") or []:
            if not isinstance(u,dict): continue
            u=dict(u); u["cost_usd"]=max(0.0,_finite(u.get("cost_usd"))); u["time"]=_finite(u.get("time"))
            u["credits_used"]=(_finite(u.get("credits_used")) if isinstance(u.get("credits_used"),(int,float)) and _finite(u.get("credits_used"))>=0 else None)
            self.steel_usage.append(u)
        self.steel_usage=self.steel_usage[-5000:]
        self.incidents=[i for i in data.get("incidents") or [] if isinstance(i,dict)][-500:]
        normalize_settings(self.settings)
        for _r in ensure_key_pool(self.settings):
            _r["in_use"]=0  # proses baru: counter lama basi, lease kedaluwarsa dibuang
            _r["in_use_leases"]={k:v for k,v in (_r.get("in_use_leases") or {}).items() if _finite(v)>time.time()} if isinstance(_r.get("in_use_leases"),dict) else {}
            _r["in_use"]=len(_r["in_use_leases"])
        _del={}
        for _k,_v in self.deleted.items():
            if not isinstance(_v,dict) or not tombstone_key(_k): continue
            _ck=tombstone_key(_k); _sv=sanitize_tombstone(_v)
            if _ck in _del:
                _da=max(_finite(_del[_ck].get("deleted_at")),_finite(_sv.get("deleted_at")))
                merge_restrictive(_del[_ck],_sv); _del[_ck]["deleted_at"]=_da
                _del[_ck]=sanitize_tombstone(_del[_ck]); _del[_ck]["deleted_at"]=_da
            else: _del[_ck]=_sv
        self.deleted=_del
        akun=[]
        for raw in data.get("accounts") or []:
            if not isinstance(raw,dict): continue
            nama=canon_name(raw.get("nama"))
            if not re.fullmatch(r"[a-z0-9._]{1,30}",nama): continue
            a=new_account(nama); a.update({k:v for k,v in raw.items() if k in a}); a["nama"]=nama
            raw_pending=raw.get("pending_task"); a["pending_task"]=valid_pending(raw_pending)
            if a["pending_task"] and not pending_confirmed(a["pending_task"],a):
                a["pending_task"]["claim_confirmed"]=False  # fp tidak cocok: bukti claim tidak dipercaya
            if raw_pending and not a["pending_task"]:
                a["rest_until"]=max(_finite(a.get("rest_until")),time.time()+3600); a["rest_info"]="pending rusak dikarantina, tidak klik ulang"
            a["enabled"]=a.get("enabled") is not False; a["stopped"]=bool(a.get("stopped"))
            a["pending_cleared_at"]=_ts_ok(a.get("pending_cleared_at")); a["pending_cleared_id"]=int(_finite(a.get("pending_cleared_id")))
            for _bk in ("sesi_mati","feedback_probe"): a[_bk]=bool(a.get(_bk))
            a["wd_armed"]=a.get("wd_armed") is not False
            for k in ("steel_profiles","ua_profiles","fingerprint_profiles","blocked_tasks","claimed_at","queue_at"):
                if not isinstance(a.get(k),dict): a[k]={}
            a["ua_profiles"]={str(k)[:20]:clean_user_agent(v) for k,v in a["ua_profiles"].items()}
            a["steel_profiles"]={str(k)[:40]:str(v)[:80] for k,v in a["steel_profiles"].items() if isinstance(v,str) and re.fullmatch(r"[A-Za-z0-9_-]{4,80}",str(v))}
            a["fingerprint_profiles"]=fingerprint_profiles_bersih(a.get("fingerprint_profiles"))
            a["fingerprint_pin"]=fingerprint_bersih(a.get("fingerprint_pin"))
            a["device_pin"]=device_pin_bersih(a.get("device_pin"))
            _buang_pin_global(a)
            a["fingerprint_enrollment_candidate"]=fingerprint_bersih(a.get("fingerprint_enrollment_candidate"))
            a["fingerprint_enrollment_at"]=_ts_ok(a.get("fingerprint_enrollment_at"))
            for k in ("history","attempt_history","proxy_rotations","attempt_released"):
                a[k]=_hist_bersih(a.get(k))
            _rel=set(a.get("attempt_released") or [])
            a["attempt_history"]=[x for x in a["attempt_history"] if x not in _rel]
            a["history"]=[x for x in a["history"] if x not in _rel]
            _sanitize_probe(a)
            for k in ("queue","claimed"):
                a[k]=[x for x in a.get(k) or [] if isinstance(x,(int,str))][-200:]
            for k in ("balance","feedback_until","feedback_count","suspend_recheck_at","rest_until","last_action","last_submit","proxy_salt","please_wait_count"):
                a[k]=_finite(a.get(k),-1 if k=="balance" else 0)
            for k in ("last_action","last_submit","balance_time","proxy_ip_time","wd_error_time","stopped_at","enabled_at","wd_intent_at","wd_intent_cleared_at","restored_at","pending_cleared_at"):
                a[k]=_ts_ok(a.get(k))
            a["pending_cleared_id"]=int(_finite(a.get("pending_cleared_id")))
            for k in ("sesi_mati","feedback_probe","wd_armed"):
                a[k]=bool(a.get(k)) if k!="wd_armed" else a.get(k) is not False
            for k in ("feedback_until","suspend_recheck_at","rest_until"):
                a[k]=min(_finite(a.get(k)),time.time()+7*86400)
            a["account_id"]=int(_finite(a.get("account_id")))
            lama=next((x for x in akun if x["nama"]==nama),None)
            if lama: merge_restrictive(lama,a)
            else: akun.append(a)
        # Session sama beda nama = identitas sama, gabung ketat ke pertama.
        # Dedupe transitif: A-B dan B-C harus jadi satu (union berulang).
        berubah=True
        while berubah:
            berubah=False; seen={}
            for a in list(akun):
                keys=identity_keys(a); dup=next((seen[k] for k in keys if k in seen and seen[k] is not a),None)
                if dup is not None:
                    merge_restrictive(dup,a); akun.remove(a); berubah=True
                else:
                    for k in keys: seen[k]=a
        # Profile sama diklaim 2 akun: cabut dari keduanya +
        # karantina, jangan sampai session memakai profile akun lain.
        _pemilik={}
        for a in akun:
            for _pid in _profile_ids(a): _pemilik.setdefault(_pid,[]).append(a)
        for _pid,_owners in _pemilik.items():
            if len(_owners)>1:
                for a in _owners:
                    a["steel_profiles"]={k:v for k,v in (a.get("steel_profiles") or {}).items() if v!=_pid}
                    if a.get("steel_profile_id")==_pid: a["steel_profile_id"]=""; a["steel_profile_key_id"]=""
                    a["rest_until"]=max(_finite(a.get("rest_until")),time.time()+QUARANTINE_REST)
                    a["rest_info"]="karantina: profile Steel sama dengan akun lain"
        self.accounts=akun
        if self.corrupt_restored:
            # Backup lama bisa kehilangan tombstone/pending/parkir
            # terbaru: jangan auto-jalan, operator buka STOP sadar
            # lewat Jalankan Semua + reauth sesudah cek dashboard.
            self.settings["fleet_stopped"]=True
            self.settings["fleet_stopped_at"]=time.time()
            for _a in akun: _a["stopped"]=True; _a["stopped_at"]=time.time()
        self._snapshot_settings=copy.deepcopy(self.settings)
        self._snapshot_accounts={a["nama"]:copy.deepcopy({k:v for k,v in a.items() if not k.startswith("_")}) for a in akun}

    def save(self,_lockfd=None):
        try:
            ok=self._save_impl(_lockfd=_lockfd)
        except Exception:
            ok=False  # exception tulis = gagal, rollback sama seperti False
        if not ok:
            # Save gagal: settings memory kembali ke snapshot persisten
            # terakhir, supaya save berikutnya tidak mempersistensikan
            # mutasi setting/start/canary yang gagal (dashboard mutasi
            # settings sebelum memanggil save). Akun permisif
            # (reset/resolve/start) rollback di pemanggilnya; mutasi
            # restriktif akun (parkir) sengaja dipertahankan.
            _snap=getattr(self,"_snapshot_settings",None)
            if isinstance(_snap,dict) and _snap:
                # Rollback settings, tapi rem restriktif tidak mundur:
                # STOP/circuit/canary-failed yang gagal persist tetap
                # menahan di memori (tidak membuka fleet diam-diam).
                _rem={k:self.settings.get(k) for k in
                      ("fleet_stopped","fleet_stopped_at","circuit_until",
                       "canary_failed","canary_attempts")}
                self.settings.clear(); self.settings.update(copy.deepcopy(_snap))
                if _rem.get("fleet_stopped"):
                    self.settings["fleet_stopped"]=True
                    self.settings["fleet_stopped_at"]=max(_finite(self.settings.get("fleet_stopped_at")),_finite(_rem.get("fleet_stopped_at")))
                self.settings["circuit_until"]=max(_finite(self.settings.get("circuit_until")),_finite(_rem.get("circuit_until")))
                if _rem.get("canary_failed"): self.settings["canary_failed"]=True
                self.settings["canary_attempts"]=max(int(_finite(self.settings.get("canary_attempts"))),int(_finite(_rem.get("canary_attempts"))))
        return ok
    def _save_impl(self,_lockfd=None):
        with self.lock:
            if getattr(self,"state_corrupt_no_backup",False):
                return False  # fail-closed, jangan timpa state korup
            if getattr(self,"_state_pernah_ada",False) and not os.path.exists(self.path) and not getattr(self,"_restored_allow_recreate",False):
                return False  # state hilang sesudah load: jangan hidupkan dari memori basi
            # Lock file lintas proses untuk seluruh baca-merge-tulis.
            lockfd=_lockfd; _lock_milik=_lockfd is None
            if _lock_milik:
                try:
                    lockfd=os.open(os.path.join(self.dir,"state.lock"),os.O_CREAT|os.O_RDWR,0o600)
                    (_flock_timeout(lockfd,10) or (_ for _ in ()).throw(TimeoutError("state lock timeout")))
                except Exception:
                    if lockfd is not None:
                        try: os.close(lockfd)
                        except Exception: pass
                    return False  # flock gagal = fail-closed, jangan tulis
            try:
                if getattr(self,"_state_pernah_ada",False) and not os.path.exists(self.path) and not getattr(self,"_restored_allow_recreate",False):
                    return False  # cek ulang di dalam flock (TOCTOU)
                # Merge hanya kalau proses lain menulis sejak load/save kita.
                try:
                    mt=os.path.getmtime(self.path) if os.path.exists(self.path) else 0
                    _hash_kini=hashlib.sha256(pathlib.Path(self.path).read_bytes()).hexdigest() if mt else ""
                    if mt and (_hash_kini!=getattr(self,"_disk_hash","") or abs(mt-getattr(self,"_disk_mtime",0))>0.001):
                        disk=json.loads(pathlib.Path(self.path).read_text(encoding="utf-8"))
                        if not self._valid_state(disk): return False
                        ds=disk.get("settings") or {}
                        # CAS: key setting yang TIDAK diubah proses ini sejak
                        # snapshot terakhir mengambil nilai disk (proses lain
                        # menang), yang diubah lokal tetap lokal.
                        _snap=getattr(self,"_snapshot_settings",{}) or {}
                        for k,v in ds.items():
                            if k in DEFAULT_SETTINGS and self.settings.get(k)==_snap.get(k):
                                self.settings[k]=copy.deepcopy(v)
                        self.settings["circuit_until"]=max(_finite(self.settings.get("circuit_until")),_finite(ds.get("circuit_until")))
                        _cu_l,_cu_d=_finite(self.settings.get("canary_updated_at")),_finite(ds.get("canary_updated_at"))
                        _canary_keys=("canary_nama","canary_until","canary_attempts","canary_failed","canary_reserved","canary_reserved_at","canary_released_at","canary_updated_at","canary_reserved_token")
                        if _cu_d>_cu_l:
                            for k in _canary_keys: self.settings[k]=copy.deepcopy(ds.get(k))
                        elif _cu_d==_cu_l:
                            # Seri: yang restriktif menang, reservasi
                            # berbasis timestamp (release tidak hidup lagi).
                            if _finite(ds.get("canary_until"))>_finite(self.settings.get("canary_until")):
                                self.settings["canary_nama"]=canon_name(ds.get("canary_nama")); self.settings["canary_until"]=_finite(ds.get("canary_until"))
                            if canon_name(ds.get("canary_nama"))==canon_name(self.settings.get("canary_nama")):
                                self.settings["canary_attempts"]=max(int(self.settings.get("canary_attempts") or 0),int(ds.get("canary_attempts") or 0))
                                self.settings["canary_failed"]=bool(self.settings.get("canary_failed") or ds.get("canary_failed"))
                            _res_l=_finite(self.settings.get("canary_reserved_at")); _res_d=_finite(ds.get("canary_reserved_at"))
                            _res=max(_res_l,_res_d)
                            _rel=max(_finite(self.settings.get("canary_released_at")),_finite(ds.get("canary_released_at")))
                            self.settings["canary_reserved_at"],self.settings["canary_released_at"]=_res,_rel
                            self.settings["canary_reserved"]=bool(_res>_rel and (self.settings.get("canary_reserved") or ds.get("canary_reserved")))
                            self.settings["canary_reserved_token"]=(str(ds.get("canary_reserved_token") or "") if _res_d>_res_l else str(self.settings.get("canary_reserved_token") or "")) if self.settings["canary_reserved"] else ""
                        _fs=max(_finite(self.settings.get("fleet_stopped_at")),_finite(ds.get("fleet_stopped_at")))
                        _ft=max(_finite(self.settings.get("fleet_started_at")),_finite(ds.get("fleet_started_at")))
                        self.settings["fleet_stopped_at"]=_fs; self.settings["fleet_started_at"]=_ft
                        if _fs or _ft: self.settings["fleet_stopped"]=_fs>=_ft
                        else: self.settings["fleet_stopped"]=bool(self.settings.get("fleet_stopped") or ds.get("fleet_stopped"))
                        self.settings["fleet_external_history"]=sorted(set((self.settings.get("fleet_external_history") or [])+(ds.get("fleet_external_history") or [])))[-1000:]
                        _brel=dict(ds.get("steel_budget_released") or {})
                        for _k,_v in (self.settings.get("steel_budget_released") or {}).items():
                            _brel[_k]=max(_finite(_brel.get(_k)),_finite(_v))
                        self.settings["steel_budget_released"]={k:v for k,v in _brel.items() if time.time()-_finite(v)<86400}
                        _res=dict(ds.get("steel_budget_reserved") or {}); _res.update(self.settings.get("steel_budget_reserved") or {})
                        self.settings["steel_budget_reserved"]={k:v for k,v in _res.items()
                            if _finite(self.settings["steel_budget_released"].get(k))<_finite((v or {}).get("time") if isinstance(v,dict) else 0)}
                        _snap_a=getattr(self,"_snapshot_accounts",{}) or {}
                        for row in disk.get("accounts") or []:
                            if not isinstance(row,dict): continue
                            a=self.find(row.get("nama"))
                            if a:
                                _sa=_snap_a.get(a["nama"]) or {}
                                for k,v in row.items():
                                    if k in a and not k.startswith("_") and a.get(k)==_sa.get(k):
                                        a[k]=copy.deepcopy(v)
                                merge_restrictive(a,row)
                            elif canon_name(row.get("nama")) not in _snap_a and canon_name(row.get("nama")) not in self.deleted and not (set(identity_keys(row)) & set(self.deleted)):
                                _keys=identity_keys(row)
                                _dup=next((x for x in self.accounts if _keys and set(identity_keys(x)) & set(_keys)),None)
                                if _dup is not None: merge_restrictive(_dup,row)
                                else:
                                    _na=new_account(canon_name(row.get("nama")))
                                    _na.update({k:copy.deepcopy(v) for k,v in row.items() if k in _na})
                                    _na["nama"]=canon_name(row.get("nama")); _na["stopped"]=True
                                    self.accounts.append(_na)
                        for k,v in (disk.get("deleted") or {}).items():
                            if not isinstance(v,dict) or not (0<_finite(v.get("deleted_at"))<=time.time()+300): continue
                            k=tombstone_key(k)
                            if not k: continue
                            v=sanitize_tombstone(v)
                            if k in self.deleted:
                                _da=max(_finite(self.deleted[k].get("deleted_at")),_finite(v.get("deleted_at")))
                                merge_restrictive(self.deleted[k],v); self.deleted[k]["deleted_at"]=_da
                                self.deleted[k]=sanitize_tombstone(self.deleted[k]); self.deleted[k]["deleted_at"]=_da
                            else:
                                self.deleted[k]=v
                        # Tombstone proses lain menghapus akun lokal,
                        # kecuali akun di-restore eksplisit sesudahnya.
                        _tetap=[]
                        for _a in self.accounts:
                            _tomb=(self.deleted or {}).get(_a["nama"]) or next(((self.deleted or {}).get(k) for k in identity_keys(_a) if (self.deleted or {}).get(k)),None)
                            if isinstance(_tomb,dict) and _finite(_tomb.get("deleted_at"))>_finite(_a.get("restored_at")) and _finite(_tomb.get("deleted_at"))>0:
                                continue  # terhapus: tidak hidup lagi
                            _tetap.append(_a)
                        self.accounts=_tetap
                        # Key pool CAS: status ketat proses lain tidak ditimpa sehat lokal.
                        _kd={}
                        for _src in (ds.get("key_deleted") or {}, self.settings.get("key_deleted") or {}):
                            if isinstance(_src,dict):
                                for _k,_v in _src.items():
                                    if _ts_ok(_v): _kd[str(_k)]=max(_finite(_kd.get(str(_k))),_finite(_v))
                        self.settings["key_deleted"]={k:v for k,v in _kd.items() if time.time()-v<30*86400}
                        self.settings["steel_api_keys"]=[r for r in ensure_key_pool(self.settings)
                            if _finite(self.settings["key_deleted"].get(r.get("id")))<_finite(r.get("added_at")) or r.get("id") not in self.settings["key_deleted"]]
                        _dk={r.get("id"):r for r in ds.get("steel_api_keys") or [] if isinstance(r,dict)
                             and not (_finite(self.settings["key_deleted"].get(r.get("id")))>=_finite(r.get("added_at")) and r.get("id") in self.settings["key_deleted"])}
                        _snap_key_ids={r.get("id") for r in (_snap.get("steel_api_keys") or []) if isinstance(r,dict)}
                        _lokal_key_ids={r.get("id") for r in ensure_key_pool(self.settings)}
                        for _kid,_row in _dk.items():
                            if _kid not in _lokal_key_ids and _kid not in _snap_key_ids and isinstance(_row.get("key"),str) and _row["key"]:
                                self.settings["steel_api_keys"].append(copy.deepcopy(_row))
                        for _r in ensure_key_pool(self.settings):
                            _o=_dk.get(_r.get("id"))
                            if _o:
                                # Reset/decrement efektif: timestamp
                                # lebih baru menang; seri = restriktif.
                                if _finite(_o.get("status_at"))>_finite(_r.get("status_at")):
                                    _r["status"]=_o.get("status") or "sehat"; _r["cooldown_until"]=_finite(_o.get("cooldown_until")); _r["status_at"]=_finite(_o.get("status_at")); _r["last_error"]=_o.get("last_error") or ""
                                elif _finite(_o.get("status_at"))==_finite(_r.get("status_at")):
                                    if _o.get("status") in ("habis","invalid"): _r["status"]=_o["status"]
                                    _r["cooldown_until"]=max(_finite(_r.get("cooldown_until")),_finite(_o.get("cooldown_until")))
                                _leases=dict(_o.get("in_use_leases") or {}) if isinstance(_o.get("in_use_leases"),dict) else {}
                                _leases.update(_r.get("in_use_leases") or {} if isinstance(_r.get("in_use_leases"),dict) else {})
                                _lrel=dict(_o.get("in_use_released") or {}) if isinstance(_o.get("in_use_released"),dict) else {}
                                for _k,_v in (_r.get("in_use_released") or {}).items() if isinstance(_r.get("in_use_released"),dict) else []:
                                    _lrel[_k]=max(_finite(_lrel.get(_k)),_finite(_v))
                                _r["in_use_released"]={k:v for k,v in _lrel.items() if time.time()-_finite(v)<86400}
                                _r["in_use_leases"]={k:v for k,v in _leases.items() if _finite(v)>time.time() and k not in _r["in_use_released"]}
                                _r["in_use"]=len(_r["in_use_leases"])
                                _r["usage_usd"]=max(_finite(_r.get("usage_usd")),_finite(_o.get("usage_usd")))
                                _r["sessions"]=max(int(_finite(_r.get("sessions"))),int(_finite(_o.get("sessions"))))
                                _r["errors"]=max(int(_finite(_r.get("errors"))),int(_finite(_o.get("errors"))))
                                if _finite(_o.get("enabled_at"))>_finite(_r.get("enabled_at")):
                                    _r["enabled"]=bool(_o.get("enabled",True)); _r["enabled_at"]=_finite(_o.get("enabled_at"))
                                elif _finite(_o.get("enabled_at"))==_finite(_r.get("enabled_at")):
                                    _r["enabled"]=bool(_r.get("enabled",True) and _o.get("enabled",True))
                        seen={(i.get("time"),canon_name(i.get("account")),i.get("kind")) for i in self.incidents if isinstance(i,dict)}
                        for i in disk.get("incidents") or []:
                            if isinstance(i,dict) and (i.get("time"),canon_name(i.get("account")),i.get("kind")) not in seen: self.incidents.append(i)
                        wseen={(w.get("time"),w.get("account"),w.get("amount"),w.get("status")) for w in self.wd_log}
                        for w in sanitize_wd_log(disk.get("wd_log")):
                            if (w.get("time"),w.get("account"),w.get("amount"),w.get("status")) not in wseen: self.wd_log.append(w)
                        useen={(u.get("time"),u.get("session_id"),u.get("account")):u for u in self.steel_usage if isinstance(u,dict)}
                        for u in disk.get("steel_usage") or []:
                            if not isinstance(u,dict): continue
                            _kk=(u.get("time"),u.get("session_id"),u.get("account"))
                            if _kk not in useen: self.steel_usage.append(u); useen[_kk]=u
                            elif u.get("orphan_resolved") and not useen[_kk].get("orphan_resolved"):
                                useen[_kk]["orphan_resolved"]=True
                                useen[_kk]["orphan_resolved_at"]=_finite(u.get("orphan_resolved_at"))
                except Exception:
                    return False  # merge disk gagal: jangan timpa state proses lain
                normalize_settings(self.settings); self.wd_log=sanitize_wd_log(self.wd_log)
                # Backup hanya dari state valid (korup tidak menimpa .bak).
                try:
                    if os.path.exists(self.path):
                        _cur=json.loads(pathlib.Path(self.path).read_text(encoding="utf-8"))
                        if self._valid_state(_cur):
                            import tempfile as _tf
                            _fd,_bt=_tf.mkstemp(dir=self.dir,prefix=".bak-",suffix=".tmp")
                            with os.fdopen(_fd,"wb") as _bf: _bf.write(pathlib.Path(self.path).read_bytes()); _bf.flush(); os.fsync(_bf.fileno())
                            os.chmod(_bt,0o600); os.replace(_bt,self.path+".bak")
                except Exception:
                    return False  # backup valid gagal ditulis: jangan timpa state utama
                _payload={"settings":self.settings,
                      "accounts":[{k:copy.deepcopy(v) for k,v in a.items() if not k.startswith("_")} for a in self.accounts],
                      "version":3,"saved_at":time.time(),"deleted":self.deleted,"wd_log":self.wd_log[-2000:],"events":self.events[-500:],
                      "steel_usage":self.steel_usage[-5000:],"incidents":self.incidents[-500:]}
                if not self._valid_state(_payload):
                    return False  # jangan tulis state yang ditolak restart sendiri
                import tempfile as _tf2
                _tfd,tmp=_tf2.mkstemp(dir=self.dir,prefix=".state-",suffix=".tmp"); os.close(_tfd)
                try:
                 with open(tmp,"w",encoding="utf-8") as f:
                    json.dump(_payload,f)
                    f.flush(); os.fsync(f.fileno())
                 os.chmod(tmp,0o600); os.replace(tmp,self.path); tmp=None
                finally:
                    if tmp:
                        try: os.remove(tmp)  # tmp berisi secret tidak tertinggal
                        except Exception: pass
                self._disk_mtime=os.path.getmtime(self.path)
                self._disk_hash=hashlib.sha256(pathlib.Path(self.path).read_bytes()).hexdigest()
                self._state_pernah_ada=True; self._restored_allow_recreate=False
                self._snapshot_settings=copy.deepcopy(self.settings)
                self._snapshot_accounts={a["nama"]:copy.deepcopy({k:v for k,v in a.items() if not k.startswith("_")}) for a in self.accounts}
                try:
                    dfd=os.open(self.dir,os.O_DIRECTORY); os.fsync(dfd); os.close(dfd)
                except Exception: pass
                return True
            finally:
                if lockfd is not None and _lock_milik:
                    try: fcntl.flock(lockfd,fcntl.LOCK_UN); os.close(lockfd)
                    except Exception: pass

    def log(self, teks, cat="", steel_session_id="", account=""):
        # Pemanggil wajib tidak memasukkan secret ke teks log.
        # steel_session_id = bukti video Steel, aman ditampilkan.
        if not cat:
            t = str(teks).lower()
            cat = ("wd" if " wd " in t or t.startswith("wd") else
                   "suspend" if "suspend" in t else
                   "feedback" if "feedback" in t else
                   "biaya" if "steel" in t and ("key" in t or "kredit" in t) else
                   "sukses" if " ok," in t or "bersih" in t else
                   "error" if any(w in t for w in ("gagal", "macet", "429", "error")) else
                   "sistem")
        sid = clean_steel_session_id(steel_session_id)
        with self.lock:
            self.events.append({
                "time": int(time.time()), "cat": cat,
                "text": str(teks)[:300], "account": str(account or "")[:40],
                "steel_session_id": sid,
                "steel_session_url": steel_session_url(sid)})
            self.events = self.events[-500:]
        print(teks, flush=True)

    def find(self, nama):
        n=canon_name(nama)
        for a in self.accounts:
            if canon_name(a.get("nama")) == n:
                return a
        return None


def new_account(nama):
    return {"nama": canon_name(nama), "sessionid": "", "cookie_door": "new",
            "cookie_token": "", "cookie_kd": "", "account_id": 0,
            "user_agent": "", "ua_profiles": {}, "fingerprint_profiles": {},
            "fingerprint_pin": None, "device_pin": None,
            "fingerprint_enrollment_candidate": None, "fingerprint_enrollment_at": 0, "stopped": False, "stopped_at":0, "enabled_at":0,
            "wd_intent_at":0, "wd_intent_cleared_at":0, "restored_at":0,
            "pending_cleared_at":0, "pending_cleared_id":0, "pending_cleared_map":{},
            "attempt_released": [],
            "feedback_probe": False, "please_wait_count": 0,
            "proxy_rotations": [], "queue_at": {},
            "blocked_tasks": {}, "claimed_at": {}, "steel_profile_id": "", "steel_profiles": {}, "steel_profile_key_id": "", "enabled": True, "attempt_history": [], "pending_task": None, "proxy_salt": 0, "proxy_ip": "", "proxy_ip_time": 0, "proxy_ip_salt": 0, "proxy_country": "",
            # Bukti video Steel: session terakhir + error terakhir
            # (error tidak ketimpa sukses berikutnya).
            "last_steel_session_id": "", "last_steel_session_at": 0,
            "last_steel_status": "", "last_steel_action": "",
            "last_error_steel_session_id": "",
            "last_error_steel_session_at": 0, "last_error_info": "",
            "history": [], "queue": [], "claimed": [],
            "balance": -1, "balance_time": 0, "approved": -1, "review": -1,
            "sesi_mati": False, "feedback_until": 0, "feedback_count": 0,
            "feedback_info": "", "suspend_recheck_at": 0,
            "suspend_info": "", "rest_until": 0, "rest_info": "",
            "last_action": 0, "last_submit": 0, "wd_armed": True,
            "wd_intent": None, "wd_error_time": 0}


# ---------- klien pr.social ----------
class PrClient:
    def __init__(self, store):
        self.store = store
        self.debit_hook=None  # engine: debit fleet per request nyata
        self.guard_hook=None  # engine: cek STOP/terhapus tepat sebelum kirim
    def _debit(self,a,path):
        if self.debit_hook is not None and not self.debit_hook(a,"pr:"+path.split("?")[0]):
            raise DebitError("attempt budget fleet habis, request tidak dikirim")

    def _headers(self, a, referer="/tasks"):
        return {"accept": "*/*", "content-type": "application/json",
                "origin": BASE, "referer": BASE + referer,
                "user-agent": UA,
                "cookie": f"door={a.get('cookie_door') or 'new'}; "
                          f"token={a.get('cookie_token', '')}; "
                          f"kd={a.get('cookie_kd', '')}"}

    def _guard(self,a,path):
        if self.guard_hook is not None and not self.guard_hook(a,path):
            raise DebitError("STOP/terhapus/quiesce sebelum request, tidak dikirim")
    def _get(self, a, path, referer="/tasks"):
        self._guard(a,path); self._debit(a,path); self._guard(a,path)
        r = requests.get(BASE + path, headers=self._headers(a, referer),
                         timeout=30, allow_redirects=False)
        try:
            return r.json()
        except Exception:
            raise Exception(f"pr.social HTTP {r.status_code} bukan JSON")

    def _post(self, a, path, body=None, referer="/tasks"):
        self._guard(a,path); self._debit(a,path); self._guard(a,path)
        r = requests.post(BASE + path, headers=self._headers(a, referer),
                          json=body or {}, timeout=30, allow_redirects=False)
        try:
            return r.json()
        except Exception:
            raise Exception(f"pr.social HTTP {r.status_code} bukan JSON")

    def fetch_profile(self, a):
        r = self._get(a, "/api/cabinet/profile")
        accounts = r.get("accounts") or []
        if not accounts:
            raise Exception("profile pr.social kosong (cookie mati?)")
        a["account_id"] = accounts[0].get("id") or 0
        stats = r.get("stats") or {}
        if "approved" in stats:
            a["approved"] = stats["approved"]
        return a["account_id"]

    def fetch_tasks(self, a, terlarang):
        follow, like, gagal = [], [], None
        for page in range(1, MAX_TASK_PAGE + 1):
            baru = 0
            for action, acc in (("follow", follow), ("like", like)):
                try:
                    r = self._get(
                        a, f"/api/cabinet/tasks/list?sort=reward&p={page}"
                           f"&net=instagram&action={action}")
                    rows = ((r.get("list") or {}).get("rows")) or []
                    baru += len(rows)
                    acc.extend(rows)
                except DebitError as e:
                    gagal = gagal or e
                    follow.append({"_debit_habis":True}); break
                except Exception as e:
                    gagal = gagal or e
            bersih = []
            _debit_habis=any(isinstance(x,dict) and x.get("_debit_habis") for x in follow)
            follow=[x for x in follow if not (isinstance(x,dict) and x.get("_debit_habis"))]
            for t in merge_tasks(follow, like):
                row = t["row"]
                if row.get("id") in terlarang or not left_ok(row):
                    continue
                if t["action"] == "like" and not parse_like_target(row):
                    continue
                if t["action"] == "follow" and not follow_target(row):
                    continue
                bersih.append(t)
            if len(bersih) >= 5 or baru == 0 or _debit_habis:
                if not bersih and gagal and not (follow or like):
                    raise gagal
                return bersih
        return bersih

    def fetch_wallet(self, a):
        r = self._get(a, "/api/cabinet/wallet", referer="/wallet")
        if not r.get("ok"):
            raise Exception("cabinet/wallet ditolak: "
                            + str(r.get("code") or r.get("error")
                                  or "tidak ok")[:80])
        info = cabinet_wallet_info(r)
        if info["balance"] is not None:
            a["balance"], a["balance_time"] = info["balance"], time.time()
        return info


# ---------- engine / worker ----------
class Engine:
    def __init__(self, store=None):
        self.store = store or Store()
        self.pr = PrClient(self.store)
        self.lock = threading.Lock()
        self.running = {}       # nama -> threading.Event (stop)
        self.status = {}        # nama -> dict runtime
        self.inflight = {}      # task id -> nama
        self.active_actions=0
        self.generation={}; self.threads={}; self.last_steel_start=0
        self.attempt_lock=threading.Lock()
        self.wd_lock = threading.Lock()  # anti dobel submit WD
        self._mutation_lock=threading.RLock()
        self._quiesce_depth=0
        self._manual_override={}  # nama -> expiry (bukan selamanya)
        self._wd_sweep_lock=threading.Lock()
        self.pr.debit_hook=lambda a,kind: self._debit_external(a,kind)
        self.pr.guard_hook=lambda a,path: self._pr_guard(a,path)
        self._wd_stop=threading.Event(); self._wd_thread=threading.Thread(target=self._wd_loop, daemon=True); self._wd_thread.start()

    # ----- kontrol -----
    def _circuit_aktif(self, now=None):
        now=time.time() if now is None else now
        self.store.evaluasi_circuit(now)
        return float(self.store.settings.get("circuit_until") or 0) > now
    def _ensure_runtime(self):
        if not hasattr(self,"_mutation_lock"): self._mutation_lock=threading.RLock()
        if not hasattr(self,"_quiesce_depth"): self._quiesce_depth=0
        if not hasattr(self,"_manual_override") or isinstance(getattr(self,"_manual_override",None),set):
            _old=getattr(self,"_manual_override",set()) or set()
            self._manual_override={n:(time.time()+MANUAL_OVERRIDE_TTL,
                _finite(self.store.settings.get("fleet_stopped_at"))) for n in _old}
        if not hasattr(self,"_wd_sweep_lock"): self._wd_sweep_lock=threading.Lock()
        if hasattr(self,"pr") and getattr(self.pr,"debit_hook",None) is None:
            self.pr.debit_hook=lambda a,kind: self._debit_external(a,kind)
        if hasattr(self,"pr") and getattr(self.pr,"guard_hook",None) is None:
            self.pr.guard_hook=lambda a,path: self._pr_guard(a,path)
        if not hasattr(self,"lock"): self.lock=threading.Lock()
        if not hasattr(self,"attempt_lock"): self.attempt_lock=threading.Lock()
        if not hasattr(self,"running"): self.running={}
        if not hasattr(self,"generation"): self.generation={}
        if not hasattr(self,"threads"): self.threads={}
        if not hasattr(self,"active_actions"): self.active_actions=0
        if not hasattr(self,"status"): self.status={}
        if not hasattr(self,"inflight"): self.inflight={}
    def _alive(self,nama,stop=None,gen=None):
        if stop is not None and stop.is_set(): return False
        if gen is not None and getattr(self,'generation',{}).get(nama)!=gen: return False
        return True
    def _override_aktif(self,nama,now=None):
        self._ensure_runtime(); now=time.time() if now is None else now
        v=self._manual_override.get(canon_name(nama))
        if isinstance(v,(tuple,list)) and len(v)==2:
            exp,bound=_finite(v[0]),_finite(v[1])
        else:
            exp,bound=_finite(v),0.0
        # STOP fleet yang lebih baru (panel/proses lain) membatalkan
        # override lama: override hanya membuka STOP yang ada saat
        # dibuat, bukan STOP sesudahnya.
        if exp<=now or _finite(self.store.settings.get("fleet_stopped_at"))>bound:
            self._manual_override.pop(canon_name(nama),None); return False
        return True
    def _is_canary(self,a,now=None):
        now=time.time() if now is None else now
        return (canon_name(self.store.settings.get("canary_nama"))==canon_name((a or {}).get("nama"))
                and _finite(self.store.settings.get("canary_until"))>now)
    def _quiesce_lintas_aktif(self):
        """Quiesce proses lain: flock EX quiesce.lock sedang dipegang.
        Marker tidak pernah dihapus (unlink+recreate membuka celah)."""
        if getattr(self,"_quiesce_depth",0)>0: return True
        fd=None
        try:
            fd=os.open(os.path.join(self.store.dir,"quiesce.lock"),os.O_CREAT|os.O_RDWR,0o600)
            try:
                fcntl.flock(fd,fcntl.LOCK_SH|fcntl.LOCK_NB)
            except BlockingIOError:
                return True
            fcntl.flock(fd,fcntl.LOCK_UN); return False
        except Exception:
            return True  # fail-closed
        finally:
            if fd is not None:
                try: os.close(fd)
                except Exception: pass
    def _pr_guard(self,a,path):
        """Cek terakhir tepat sebelum request pr.social dikirim
        (sesudah debit): akun masih ada & dict yang sama, tidak
        STOP/disabled/fleet/quiesce. False = request tidak dikirim."""
        self._ensure_runtime()
        if not self._reload_attempts(): return False  # STOP/hapus proses lain terlihat tepat sebelum POST
        nama=canon_name((a or {}).get("nama"))
        cur=self.store.find(nama)
        if cur is None or cur is not a: return False
        if getattr(self.store,"state_corrupt_no_backup",False): return False
        if a.get("enabled") is False or a.get("stopped"): return False
        if self._quiesce_lintas_aktif(): return False
        if self.store.settings.get("fleet_stopped") and not self._override_aktif(nama): return False
        _lost=a.get("_lock_lost")
        if _lost is not None and _lost.is_set(): return False
        return True
    def _gate(self,nama,manual=False,safe_resolve=False):
        """Fail-closed: resolve pending TIDAK bypass STOP/disabled/
        fleet/circuit/canary. Satu-satunya pengecualian penyelesaian
        aman terbukti: pending state api_check (klik sudah selesai,
        tinggal POST api-check pr.social) untuk akun canary itu
        sendiri sesudah 1 session-nya / saat circuit — tetap tidak
        bypass STOP/disabled/fleet/canary akun lain."""
        self._ensure_runtime()
        now=time.time(); nama=canon_name(nama)
        if self._quiesce_lintas_aktif(): return False
        if now-getattr(self,"_gate_reload_at",0)>1:
            self._gate_reload_at=now; self._reload_attempts()
        if getattr(self,"_reload_gagal",False): return False  # state disk rusak: jangan percaya memory basi
        a=self.store.find(nama)
        if a is None: return False  # terhapus/tidak ada: jangan jalan
        if getattr(self.store,"state_corrupt_no_backup",False): return False
        if a.get("enabled") is False: return False
        if a.get("stopped"): return False
        if self.store.settings.get("fleet_stopped") and not self._override_aktif(nama,now): return False
        _sanitize_probe(a,now)
        _pp=valid_pending(a.get("pending_task"))
        _aman=bool(safe_resolve and _pp and _pp["state"]=="api_check" and pending_confirmed(_pp,a))
        with self.store.lock:
            circuit=self._circuit_aktif(now); canary=canon_name(self.store.settings.get("canary_nama")); until=float(self.store.settings.get("canary_until") or 0)
            if canary and until>now:
                if canary!=nama: return False
                if self.store.settings.get("canary_failed") and not _aman: return False
                if not self._sehat_canary(a,now) and not a.get("feedback_probe") and not _aman: return False
                if int(self.store.settings.get("canary_attempts") or 0)>=1 and not (a.get("_canary_active") or _aman):
                    return False
                return True
            if circuit and not _aman: return False
            return True
    def _quiesce(self,nama=None):
        """Context manager mutasi atomik: cegah start baru, bump
        generation semua/target worker, stop-and-wait. Worker lama
        tidak bisa resurrect (generation berubah + gate quiesce)."""
        import contextlib
        self._ensure_runtime()
        @contextlib.contextmanager
        def cm():
            if not self._mutation_lock.acquire(timeout=180):
                raise ValueError("mutasi lain lagi jalan, coba lagi")
            _luar=self._quiesce_depth==0; _qfd=None
            if _luar:
                try:
                    _qfd=os.open(os.path.join(self.store.dir,"quiesce.lock"),os.O_CREAT|os.O_RDWR,0o600)
                    if not _flock_timeout(_qfd,180): raise TimeoutError("quiesce lock timeout")
                    os.lseek(_qfd,0,0); os.ftruncate(_qfd,0)
                    os.write(_qfd,f"{os.getpid()} {int(time.time())} {uuid.uuid4().hex}".encode())
                except Exception:
                    if _qfd is not None:
                        try: os.close(_qfd)
                        except Exception: pass
                    self._mutation_lock.release()
                    raise ValueError("quiesce lintas proses gagal (fail-closed), mutasi dibatalkan")
            self._quiesce_depth+=1
            try:
                targets=([canon_name(nama)] if nama else
                         list(getattr(self,"running",{}))+
                         [n for n,t in getattr(self,"threads",{}).items()
                          if t is not None and t.is_alive()])
                for _n in dict.fromkeys(targets):
                    if not self._stop_and_wait(_n):
                        raise ValueError(f"worker {_n} belum mati, mutasi dibatalkan")
                yield
            finally:
                self._quiesce_depth-=1
                if _luar and _qfd is not None:
                    try:
                        os.lseek(_qfd,0,0); os.ftruncate(_qfd,0)
                        fcntl.flock(_qfd,fcntl.LOCK_UN); os.close(_qfd)
                    except Exception: pass
                self._mutation_lock.release()
        return cm()
    def _sehat_canary(self,a,now=None):
        now=time.time() if now is None else now
        return (a.get("enabled") is not False and not a.get("stopped") and not a.get("sesi_mati")
                and not a.get("suspend_recheck_at") and not a.get("feedback_count")
                and (a.get("feedback_until") or 0)<=now and (a.get("rest_until") or 0)<=now)
    def _reserve_stagger(self):
        """Slot stagger global lintas proses (file lock + timestamp)."""
        self._ensure_runtime()
        try:
            path=os.path.join(self.store.dir,"stagger.lock"); fd=os.open(path,os.O_CREAT|os.O_RDWR,0o600)
            try:
                (_flock_timeout(fd,10) or (_ for _ in ()).throw(TimeoutError("stagger lock timeout"))); now=time.time()
                raw=os.read(fd,64).decode().strip(); last=_finite(raw)
                _stag=max(0,min(300,int(os.environ.get("PANEL_STAGGER_DETIK") or self.store.settings.get("stagger_detik") or STAGGER_DETIK)))
                mulai=max(now,last+_stag) if last else now
                os.lseek(fd,0,0); os.ftruncate(fd,0); os.write(fd,str(mulai).encode())
                self.last_steel_start=mulai; return max(0,mulai-now)
            finally: fcntl.flock(fd,fcntl.LOCK_UN); os.close(fd)
        except Exception:
            return None  # flock stagger gagal = fail-closed, bukan fallback lokal
    def _debit_external(self,a=None,kind="external",_fleet_only=False):
        """Semua aksi eksternal debit fleet budget, termasuk di dalam
        1 tugas (token attempt tidak menutup banyak request). Standalone
        (tanpa token) juga debit attempt_history per akun."""
        self._ensure_runtime()
        try:
            with self.attempt_lock, self._attempt_file_lock():
                if not self._reload_attempts(): return False
                now=time.time(); s=self.store.settings
                fleet=[t for t in (s.get("fleet_external_history") or []) if isinstance(t,(int,float))]
                _att_jam=sum(1 for x in self.store.accounts for t in (x.get("attempt_history") or []) if isinstance(t,(int,float)) and now-t<3600)
                _att_hari=sum(1 for x in self.store.accounts for t in (x.get("attempt_history") or []) if isinstance(t,(int,float)) and now-t<86400)
                if max(len([t for t in fleet if now-t<3600]),_att_jam)>=min(FLEET_ATTEMPT_JAM_HARD,int(s.get("fleet_attempt_jam") or 500)): return False
                if max(len([t for t in fleet if now-t<86400]),_att_hari)>=min(FLEET_ATTEMPT_HARI_HARD,int(s.get("fleet_attempt_hari") or 5000)): return False
                akun=self.store.find(a["nama"]) if a else None
                if a is not None and akun is not a: return False  # dict detached/terhapus: request tidak dikirim
                if akun is not None and akun.get("_attempt_token") is None and not _fleet_only:
                    if len([t for t in akun.get("attempt_history") or [] if now-t<3600])>=ATTEMPT_PER_AKUN_JAM: return False
                    if len([t for t in akun.get("attempt_history") or [] if now-t<86400])>=ATTEMPT_PER_AKUN_HARI: return False
                if akun is not None and akun.get("_attempt_token") is not None:
                    _cnt=int(_finite(akun.get("_debit_count")))
                    if _cnt>=DEBIT_PER_ATTEMPT_MAX: return False
                    akun["_debit_count"]=_cnt+1
                tok=now
                while tok in fleet: tok+=0.000001
                _fleet_lama=list(s.get("fleet_external_history") or [])
                _att_lama=list(akun.get("attempt_history") or []) if akun is not None else None
                fleet.append(tok); s["fleet_external_history"]=[t for t in fleet if now-t<86400]
                if akun is not None and akun.get("_attempt_token") is None and not _fleet_only:
                    akun.setdefault("attempt_history",[]).append(tok)
                if not self.store.save():
                    if akun is not None and _att_lama is not None: akun["attempt_history"]=_att_lama
                    if akun is not None and akun.get("_debit_count"): akun["_debit_count"]-=1
                    return False  # settings rollback snapshot di save()
                return True
        except Exception:
            return False  # flock gagal = fail-closed
    def _release_canary_reservation(self,a):
        """Gagal sebelum session Steel dibuat: reservasi canary dilepas
        (tidak deadlock 24 jam), attempt budget tetap terhitung."""
        if canon_name(self.store.settings.get("canary_nama"))!=canon_name(a["nama"]): return
        with self.store.lock:
            _tok=a.get("_canary_reserved_token"); _stok=str(self.store.settings.get("canary_reserved_token") or "")
            _aktif=a.get("_canary_active")
            _owner=bool(_tok and _stok and _tok==_stok) or bool(_aktif and not _stok and (not _tok or _aktif==_tok))
            if not _owner: return  # reservasi milik worker/proses lain: jangan dilepas
            if int(self.store.settings.get("canary_attempts") or 0)>=1 and a.get("_canary_active"):
                # Session tidak pernah dibuat: konsumsi dibatalkan.
                self.store.settings["canary_attempts"]=0; a.pop("_canary_active",None)
            self.store.settings["canary_reserved"]=False; self.store.settings["canary_reserved_token"]=""
            self.store.settings["canary_released_at"]=time.time()
            self.store.settings["canary_updated_at"]=time.time()
            a.pop("_canary_reserved_token",None); self.store.save()
    def _canary_consume(self,a):
        """Session canary pertama benar-benar mulai: attempts=1."""
        if canon_name(self.store.settings.get("canary_nama"))!=canon_name(a["nama"]): return True
        if float(self.store.settings.get("canary_until") or 0)<=time.time(): return True
        with self.store.lock:
            if int(self.store.settings.get("canary_attempts") or 0)>=1 and not a.get("_canary_active"): return False
            _stok=str(self.store.settings.get("canary_reserved_token") or "")
            if self.store.settings.get("canary_reserved") and _stok and a.get("_canary_reserved_token")!=_stok and a.get("_canary_active")!=_stok:
                return False  # reservasi canary milik owner lain
            self.store.settings["canary_attempts"]=1; self.store.settings["canary_reserved"]=False; self.store.settings["canary_reserved_token"]=""
            self.store.settings["canary_released_at"]=time.time()
            self.store.settings["canary_updated_at"]=time.time()
            a["_canary_active"]=a.get("_canary_reserved_token") or uuid.uuid4().hex
            if not self.store.save():
                a.pop("_canary_active",None); return False  # settings sudah rollback snapshot
            return True
    def _stop_generation(self,nama,wait=False):
        if not hasattr(self,"generation"): self.generation={}
        if not hasattr(self,"threads"): self.threads={}
        if not hasattr(self,"lock"): self.lock=threading.Lock()
        if not hasattr(self,"running"): self.running={}
        with self.lock:
            self.generation[nama]=self.generation.get(nama,0)+1
            ev=self.running.pop(nama,None); th=self.threads.get(nama)
        if ev: ev.set()
        if wait and th and th is not threading.current_thread():
            th.join(timeout=120)  # stop-and-wait nyata, bukan 5 detik
            if th.is_alive(): return False
        return ev
    def _stop_and_wait(self,nama):
        """True kalau worker benar-benar mati (aman mutasi)."""
        r=self._stop_generation(nama,wait=True)
        return r is not False
    def start(self, nama, manual=True, delay=0, reauth=False, _fleet_ok=False):
        """Atomik vs quiesce: mutation_lock dipegang dari validasi
        sampai spawn, quiesce (lokal/lintas proses) tidak bisa
        menyela di tengah lalu worker lahir dari dict basi."""
        self._ensure_runtime()
        if getattr(self,"_quiesce_depth",0)>0: return "Panel lagi mutasi/import, start ditahan sebentar."
        with self._mutation_lock:
            # Pegang LOCK_SH quiesce.lock selama validasi+spawn:
            # quiesce EX proses lain menunggu, worker tidak lahir
            # dari dict yang sedang dimutasi/dihapus proses lain.
            _fd=None
            try:
                _fd=os.open(os.path.join(self.store.dir,"quiesce.lock"),os.O_CREAT|os.O_RDWR,0o600)
                fcntl.flock(_fd,fcntl.LOCK_SH|fcntl.LOCK_NB)
            except Exception:
                if _fd is not None:
                    try: os.close(_fd)
                    except Exception: pass
                return "Panel lagi mutasi/import, start ditahan sebentar."
            try:
                return self._start_locked(nama,manual=manual,delay=delay,reauth=reauth,_fleet_ok=_fleet_ok)
            finally:
                try: fcntl.flock(_fd,fcntl.LOCK_UN); os.close(_fd)
                except Exception: pass
    def _start_locked(self, nama, manual=True, delay=0, reauth=False, _fleet_ok=False):
        self._ensure_runtime()
        nama=canon_name(nama)
        if getattr(self.store,"state_corrupt_no_backup",False): return "State korup tanpa backup valid: panel fail-closed, pulihkan state.json dulu."
        a = self.store.find(nama)
        if not a: return f"Akun {nama} tidak ketemu."
        _th0=getattr(self,"threads",{}).get(nama)
        if nama in getattr(self,"running",{}) or (_th0 is not None and _th0.is_alive()):
            return f"[{nama}] sudah jalan."  # thread lama hidup = tidak spawn dobel
        if a.get("enabled") is False: return f"[{nama}] dimatikan."
        if account_state(a) != "LENGKAP": return f"[{nama}] belum lengkap: {account_state(a)}."
        if not pick_key(self.store.settings): return "Tidak ada API key Steel sehat di stok. Tambah key baru di Setting > Stok API Key Steel."
        kurang = proxy_missing(self.store.settings)
        if kurang: return "Proxy WAJIB, akun tidak jalan tanpa proxy: "+", ".join(kurang)+". Isi di Setting > Proxy sticky per akun."
        now=time.time()
        _snap_set=copy.deepcopy(self.store.settings)
        _snap_a=(a.get("stopped"),a.get("stopped_at"))
        with self.store.lock:
            circuit=self._circuit_aktif(now)
            canary=self.store.settings.get("canary_nama") or ""
            canary_until=float(self.store.settings.get("canary_until") or 0)
            canary=canon_name(canary)
            if canary and canary_until<=now:
                # Kedaluwarsa tidak memblokir canary baru selamanya.
                self.store.settings.update(canary_nama="",canary_until=0,canary_attempts=0,canary_failed=False,canary_reserved=False,canary_reserved_token="",canary_updated_at=now); canary=""
            if canary and canary_until>now and canary!=nama:
                return f"Observasi canary {canary} masih jalan: akun lain ditolak."
            if circuit and not manual:
                return "Circuit breaker AKTIF: fleet ditahan, hanya 1 canary manual."
            if circuit and manual:
                if canary==nama and canary_until>now:
                    if int(self.store.settings.get("canary_attempts") or 0)>=1 or self.store.settings.get("canary_failed"):
                        return "Canary sudah 1 attempt/gagal: observasi, tidak jalan lagi."
                    if not self._sehat_canary(a,now):
                        return f"[{nama}] canary tidak sehat lagi, ditolak."
                else:
                    if not self._sehat_canary(a,now):
                        return f"[{nama}] bukan akun sehat, tidak boleh jadi canary."
                    # Canary BARU: attempts/failed/reservasi tidak warisi canary lama.
                    self.store.settings.update(canary_nama=nama,canary_until=now+CANARY_OBS,canary_attempts=0,canary_failed=False,canary_reserved=False,canary_reserved_at=0,canary_reserved_token="",canary_released_at=now,canary_updated_at=now)
                    if not self.store.save():
                        self.store.settings.clear(); self.store.settings.update(_snap_set)
                        return "State gagal disimpan (fail-closed), canary tidak dibuat."
            elif canary==nama and canary_until>now and (int(self.store.settings.get("canary_attempts") or 0)>=1 or self.store.settings.get("canary_failed")):
                return "Canary sudah 1 attempt/gagal: observasi 24 jam, tidak jalan lagi."
            if (self.store.settings.get("fleet_stopped") or a.get("stopped")) and manual and not reauth:
                return f"[{nama}] STOP persisten: buka STOP butuh password dashboard (reauth)."
            if self.store.settings.get("fleet_stopped") and not manual and not _fleet_ok:
                return "STOP SEMUA persisten: buka lewat Jalankan Semua + password dashboard."
            if a.get("stopped") and not manual and not reauth:
                return f"[{nama}] STOP per-akun: Jalankan Semua tanpa reauth tidak membukanya."
            if not delay:
                delay=self._reserve_stagger()
                if delay is None:
                    return "Stagger lock gagal (fail-closed), akun tidak dijalankan."  # fleet/stopped belum dibuka
            _fleet_lama=(self.store.settings.get("fleet_stopped"),self.store.settings.get("fleet_started_at"))
            # Start 1 akun TIDAK membuka STOP SEMUA/WD fleet: override
            # runtime hanya akun ini. Jalankan Semua yang membuka fleet.
            # Fleet dibuka SESUDAH spawn berhasil (di bawah); bridge
            # override runtime akun ini supaya worker tidak tertahan
            # gate fleet di jendela spawn->persist.
            if self.store.settings.get("fleet_stopped"):
                self._manual_override[nama]=(time.time()+MANUAL_OVERRIDE_TTL,
                    _finite(self.store.settings.get("fleet_stopped_at")))
            a["stopped"]=False; a["stopped_at"]=time.time()
            if not self.store.save():
                a["stopped"],a["stopped_at"]=_snap_a
                self._manual_override.pop(nama,None)
                return "State gagal disimpan (fail-closed), akun tidak dijalankan."
        def _rollback_start():
            a["stopped"],a["stopped_at"]=_snap_a
            self.store.settings["fleet_stopped"],self.store.settings["fleet_started_at"]=_fleet_lama
            self._manual_override.pop(nama,None); self.store.save()
        if self._quiesce_lintas_aktif() or self.store.find(nama) is not a:
            _rollback_start(); return "Panel lagi mutasi/import, start ditahan sebentar."
        with self.lock:
            if nama in self.running:
                _rollback_start(); return f"[{nama}] sudah jalan."
            stop = threading.Event(); self.running[nama] = stop
            gen=getattr(self,'generation',{}).get(nama,0)+1; self.generation=getattr(self,'generation',{}); self.generation[nama]=gen
        def run():
            if delay and stop.wait(delay):
                with self.lock:
                    if self.running.get(nama) is stop: self.running.pop(nama,None)
                return
            if self._alive(nama,stop,gen):
                self._worker(a, stop, manual=manual, gen=gen)
        th=threading.Thread(target=run, daemon=True); self.threads=getattr(self,'threads',{}); self.threads[nama]=th
        try: th.start()
        except Exception:
            with self.lock: self.running.pop(nama,None)
            _rollback_start(); return f"[{nama}] gagal spawn worker, fleet/stopped di-rollback."
        if not manual:
            self._manual_override.clear()
            self.store.settings["fleet_stopped"]=False; self.store.settings["fleet_started_at"]=time.time()
            if not self.store.save():
                self._stop_generation(nama); _rollback_start()
                return f"[{nama}] fleet gagal disimpan, worker baru dihentikan (fail-closed)."
        return f"[{nama}] JALAN." + (f" (stagger {int(delay)} detik)" if delay else "")
    def stop(self, nama):
        self._ensure_runtime()
        nama=canon_name(nama); a=self.store.find(nama)
        self._manual_override.pop(nama,None)
        if a:
            a["stopped"]=True; a["stopped_at"]=time.time()
            if not self.store.save(): self._stop_generation(nama); return f"[{nama}] STOP runtime, tapi state gagal disimpan (fail-closed)."
        ev=self._stop_generation(nama)
        if ev:
            ev.set()
            self._set_status(nama, "berhenti", "STOP dari dashboard")
            return f"[{nama}] STOP (session Steel aktif dilepas sesudah aksi ini)."
        return f"[{nama}] memang tidak jalan."

    def start_all(self, reauth=False):
        self._ensure_runtime()
        if self._quiesce_lintas_aktif(): return "Panel lagi mutasi/import, start ditahan sebentar."
        if getattr(self.store,"state_corrupt_no_backup",False): return "State korup tanpa backup valid: panel fail-closed."
        if self.store.settings.get("fleet_stopped") and not reauth:
            return "STOP SEMUA persisten: Jalankan Semua butuh password dashboard (reauth)."
        if self._circuit_aktif(): return "Circuit breaker AKTIF: fleet ditahan, coba 1 akun manual sebagai canary."
        # Fleet TIDAK dibuka di sini: start() pertama yang benar-benar
        # spawn yang membukanya (_fleet_ok), semua gagal = tetap STOP.
        with self._mutation_lock:
            akun = [a for a in list(self.store.accounts) if account_tab(a) == "akun" and a.get("enabled") is not False]
            hasil = [self.start(a["nama"], manual=False, reauth=reauth, _fleet_ok=True) for a in akun]
        if any("JALAN" in h for h in hasil): self.wd_sweep_async()
        return " | ".join(hasil) or "Tidak ada akun di tab Akun."

    def stop_all(self):
        self._ensure_runtime(); self._manual_override.clear()
        self.store.settings["fleet_stopped"]=True; self.store.settings["fleet_stopped_at"]=time.time()
        for a in self.store.accounts: a["stopped"]=True; a["stopped_at"]=time.time()
        _ok=self.store.save()
        for nama in list(getattr(self,"running",{})):
            self._stop_generation(nama); self._set_status(nama,"berhenti","STOP SEMUA")
        return "Semua STOP (termasuk WD loop)." if _ok else "STOP runtime, state gagal disimpan (fail-closed)."
    def toggle_enabled(self,nama,reauth=False):
        nama=canon_name(nama); a=self.store.find(nama)
        if not a: return "Akun tidak ketemu."
        if a.get("enabled") is False and not reauth:
            return "Aktifkan akun butuh password dashboard (reauth)."
        _lama=(a.get("enabled"),a.get("enabled_at"))
        _baru=a.get("enabled") is False
        if not _baru:
            try:
                with self._quiesce(nama), self.store.lock:
                    a=self.store.find(nama)
                    if a is None: return "Akun tidak ketemu (terhapus)."
                    _lama=(a.get("enabled"),a.get("enabled_at"))
                    a["enabled"]=False; a["enabled_at"]=time.time()
                    if not self.store.save():
                        a["enabled"],a["enabled_at"]=_lama; return "State gagal disimpan (fail-closed)."
                    return f"[{nama}] DINONAKTIFKAN."
            except ValueError as e: return str(e)
        a["enabled"]=_baru; a["enabled_at"]=time.time()
        if not self.store.save():
            a["enabled"],a["enabled_at"]=_lama; return "State gagal disimpan (fail-closed)."
        return f"[{nama}] {'DIAKTIFKAN' if a['enabled'] else 'DINONAKTIFKAN'}."

    def start_ulang(self, reauth=False):
        """JALANKAN ULANG: hanya akun tab Akun yang belum jalan."""
        self._ensure_runtime()
        if self._quiesce_lintas_aktif(): return "Panel lagi mutasi/import, start ditahan sebentar."
        if self._circuit_aktif(): return "Circuit breaker AKTIF: fleet ditahan, coba 1 akun manual sebagai canary."
        belum=[a for a in list(self.store.accounts)
               if account_tab(a)=="akun" and a["nama"] not in self.running and a.get("enabled") is not False]
        hasil=[self.start(a["nama"], manual=False, reauth=reauth) for a in belum]
        return " | ".join(hasil) or "Tidak ada akun belum jalan."

    def _bump_proxy_salt(self, a):
        a["proxy_salt"] = int(a.get("proxy_salt") or 0) + 1
        a["proxy_ip"] = ""; a["proxy_ip_time"] = 0

    def ganti_ip(self,nama,reauth=False):
        if not reauth: return "Ganti IP butuh password dashboard (reauth)."
        nama=canon_name(nama); a=self.store.find(nama)
        if not a: return "Akun tidak ketemu."
        if nama in self.running: return f"[{nama}] lagi jalan, STOP dulu sebelum GANTI IP."
        try:
            with self._quiesce(nama):
                return self._ganti_ip_locked(nama)
        except ValueError as e:
            return str(e)
    def _ganti_ip_locked(self,nama):
        a=self.store.find(nama)
        if not a: return "Akun tidak ketemu."
        now=time.time(); rot=[t for t in a.get("proxy_rotations") or [] if now-t<86400]
        if len(rot)>=3: return f"[{nama}] GANTI IP maks 3x/24 jam."
        _snap=(list(a.get("proxy_rotations") or []),a.get("proxy_salt"),a.get("proxy_ip"),a.get("proxy_ip_time"))
        rot.append(now); a["proxy_rotations"]=rot
        self._bump_proxy_salt(a); a.pop("_proxy_salt_snapshot",None); a.pop("_proxy_snapshot",None)
        if not self.store.save():
            a["proxy_rotations"],a["proxy_salt"],a["proxy_ip"],a["proxy_ip_time"]=_snap
            return "State gagal disimpan (fail-closed), IP tidak diganti."
        self.store.log(f"[{nama}] GANTI IP proxy (salt baru).")
        return f"[{nama}] IP proxy diganti, berlaku aksi berikutnya."

    def test_proxy(self, a, attempts=2):
        """Tes proxy akun ini SEBELUM session Steel dibuat.
        Return (ok, ip_keluar, info). Gagal -> ganti IP (salt baru,
        sessid baru) lalu tes lagi, maks `attempts` kali. 407
        (password salah) tidak di-retry. Proxy mati/belum lengkap
        langsung gagal: session tidak boleh dibuat tanpa proxy."""
        if isinstance(a.get("_proxy_snapshot"),dict): snap=copy.deepcopy(a["_proxy_snapshot"])
        else:
            with self.store.lock: snap=copy.deepcopy(self.store.settings)
        kurang = proxy_missing(snap)
        if kurang:
            return False, "", "proxy wajib tapi " + ", ".join(kurang)
        info = ""
        for percobaan in range(max(1, attempts)):
            # Salt yang dites = salt snapshot yang akan dipakai session.
            salt=a.get("_proxy_salt_snapshot", a.get("proxy_salt") or 0)
            url = proxy_url(snap, a.get("nama"), salt)
            if not self._debit_external(a,"proxy_test"):
                return False,"","attempt budget penuh sebelum tes proxy"
            ok, ip, info = test_proxy_url(url, debit_hook=lambda: self._debit_external(a,"proxy_country",_fleet_only=True))
            if ok and len(str(info or ""))!=2:
                ok=False; info="negara egress proxy tidak terbukti"
            if ok:
                _lain=next((x for x in self.store.accounts
                            if x["nama"]!=a["nama"] and proxy_ip_cache(x)==ip),None)
                if _lain is not None:
                    ok=False; info=f"IP egress sama dengan akun {_lain['nama']}, ditahan/ganti IP"
            if ok:
                _snap_ip={k:a.get(k) for k in ("proxy_ip","proxy_ip_time","proxy_ip_salt","proxy_country")}
                a["proxy_ip"] = ip; a["proxy_ip_time"] = time.time()
                a["proxy_ip_salt"] = int(salt or 0)
                a["proxy_country"] = info if len(info)==2 else ""
                # Bukti egress terikat snapshot+salt yang akan dipakai Steel.
                a["_egress_proof"]={"ip":ip,"country":info,"salt":int(salt or 0),
                    "host":_proxy_host_port(snap)[0],"port":_proxy_host_port(snap)[1],
                    "user":_clean(snap.get("proxy_user")),"time":time.time(),
                    "password_sha256":hashlib.sha256(str(snap.get("proxy_pass") or "").strip().encode()).hexdigest()}
                if not self.store.save():
                    a.update(_snap_ip); a.pop("_egress_proof",None)
                    return False, "", "state gagal disimpan sesudah tes proxy (fail-closed)"
                return True, ip, ""
            if "407" in info:
                break
            if percobaan < attempts - 1:
                now=time.time(); rot=[t for t in a.get("proxy_rotations") or [] if now-t<86400]
                if len(rot)>=3: break
                _snap_rot=(list(a.get("proxy_rotations") or []),a.get("proxy_salt"),a.get("proxy_ip"),a.get("proxy_ip_time"))
                rot.append(now); a["proxy_rotations"]=rot
                self._bump_proxy_salt(a); a["_proxy_salt_snapshot"]=int(a.get("proxy_salt") or 0)
                if not self.store.save():
                    a["proxy_rotations"],a["proxy_salt"],a["proxy_ip"],a["proxy_ip_time"]=_snap_rot
                    a["_proxy_salt_snapshot"]=int(a.get("proxy_salt") or 0)
                    return False, "", "state gagal disimpan saat ganti IP proxy (fail-closed)"
                self.store.log(
                    f"[{a['nama']}] tes proxy gagal ({info}), "
                    "ganti IP lalu tes lagi.", "error", account=a["nama"])
        return False, "", info or "proxy gagal"

    def refresh_proxy_ip(self,a):
        ok, ip, _info = self.test_proxy(a, attempts=1)
        return ip if ok else ""

    def export_data(self):
        # File = akses login akun. API key Steel & password proxy TIDAK ikut.
        _fd=None
        try:
            _fd=os.open(os.path.join(self.store.dir,"state.lock"),os.O_CREAT|os.O_RDWR,0o600)
            (_flock_timeout(_fd,10) or (_ for _ in ()).throw(TimeoutError("export lock timeout")))
        except Exception:
            if _fd is not None: os.close(_fd)
            raise ValueError("export ditahan: state lock gagal (fail-closed)")
        try:
         with self.store.lock:
             s={k:copy.deepcopy(v) for k,v in self.store.settings.items() if k not in ("steel_api_key","steel_api_keys","key_deleted","proxy_pass","circuit_until","canary_nama","canary_until","canary_attempts","canary_failed","canary_reserved","fleet_stopped","fleet_stopped_at","fleet_started_at","fleet_external_history","canary_reserved_at","canary_released_at","canary_updated_at","canary_reserved_token","steel_budget_reserved","steel_budget_released","wallet_balance_usd","wallet_sync_at")}
             normalize_proxy_settings(s)
             akun=[{k:copy.deepcopy(v) for k,v in a.items() if not k.startswith("_")} for a in self.store.accounts]
             return {"app":"panel-steel","version":3,"settings":s,
                     "accounts":akun,"wd_log":copy.deepcopy(self.store.wd_log),
                     "deleted":{tombstone_key(k):sanitize_tombstone(v) for k,v in (self.store.deleted or {}).items() if tombstone_key(k)},
                     "rem":{"circuit_until":self.store.settings.get("circuit_until") or 0,
                            "canary_nama":self.store.settings.get("canary_nama") or "",
                            "canary_until":self.store.settings.get("canary_until") or 0,
                            "canary_attempts":self.store.settings.get("canary_attempts") or 0,
                            "canary_failed":bool(self.store.settings.get("canary_failed")),
                            "fleet_stopped":bool(self.store.settings.get("fleet_stopped")),
                            "fleet_stopped_at":self.store.settings.get("fleet_stopped_at") or 0,
                            "fleet_started_at":self.store.settings.get("fleet_started_at") or 0}}
        finally:
            try: fcntl.flock(_fd,fcntl.LOCK_UN); os.close(_fd)
            except Exception: pass

    def _wait_wd_idle(self,timeout=120):
        lock=getattr(self,"wd_lock",None)
        if lock is None: return True
        if lock.acquire(timeout=timeout):
            lock.release(); return True
        return False
    def _wd_mutation_lock(self):
        """Context manager: pegang wd_lock + file lock selama mutasi."""
        import contextlib
        @contextlib.contextmanager
        def cm():
            lock=getattr(self,"wd_lock",None)
            if lock is None: lock=self.wd_lock=threading.Lock()
            if not lock.acquire(timeout=120): raise ValueError("WD lagi jalan, mutasi dibatalkan")
            fd=None
            try:
                fd=os.open(os.path.join(self.store.dir,"wd.lock"),os.O_CREAT|os.O_RDWR,0o600)
                (_flock_timeout(fd,30) or (_ for _ in ()).throw(TimeoutError("lock timeout")))
            except Exception:
                lock.release(); raise ValueError("WD lock gagal, mutasi dibatalkan (fail-closed)")
            try: yield
            finally:
                try: fcntl.flock(fd,fcntl.LOCK_UN); os.close(fd)
                except Exception: pass
                lock.release()
        return cm()
    def import_data(self,text):
        """Atomik: validasi+siapkan semua dulu, baru commit sekali.
        Settings sensitif (WD/wallet/canary/circuit/key/proxy pass)
        tidak pernah dari file. Identitas canonical/session dedupe,
        tombstone hapus-readd mempertahankan parkir/budget/WD."""
        try: data=json.loads(text)
        except Exception: raise ValueError("file import bukan JSON valid")
        if not isinstance(data,dict) or not isinstance(data.get("accounts"),list):
            raise ValueError("format import tidak dikenal (butuh accounts)")
        if len(data["accounts"])>5000: raise ValueError("import terlalu banyak akun")
        if data.get("settings") is not None and not isinstance(data.get("settings"),dict):
            raise ValueError("settings import bukan objek")
        # Siapkan baris tervalidasi (belum menyentuh store).
        siap=[]; seen_nama={}; seen_sess={}; invalid=0
        for row in data["accounts"]:
            if not isinstance(row,dict): invalid+=1; continue
            nama=canon_name(row.get("nama"))
            if not re.fullmatch(r"[a-z0-9._]{1,30}",nama): invalid+=1; continue
            if any(k in row and not isinstance(row[k],(str,int,float,bool,list,dict,type(None))) for k in row): invalid+=1; continue
            # Schema ketat: tipe field dikenal, timestamp masa depan ditolak.
            if any(k in row and not isinstance(row[k],(str,type(None))) for k in ("sessionid","cookie_door","cookie_token","cookie_kd","user_agent","steel_profile_id","steel_profile_key_id")): invalid+=1; continue
            if any(k in row and (isinstance(row[k],bool) or not isinstance(row[k],(int,float))) for k in ("balance","feedback_until","feedback_count","suspend_recheck_at","rest_until","last_action","last_submit","proxy_salt","please_wait_count","wd_error_time","restored_at")): invalid+=1; continue
            if any(_finite(row.get(k))>time.time()+300 for k in ("last_action","last_submit","wd_error_time","restored_at")): invalid+=1; continue
            if any(isinstance(row.get(k),list) and any(isinstance(x,bool) or not isinstance(x,(int,float)) or x>time.time()+300 for x in row[k]) for k in ("history","attempt_history","proxy_rotations")): invalid+=1; continue
            a=new_account(nama); a.update({k:copy.deepcopy(v) for k,v in row.items() if k in a}); a["nama"]=nama
            for k in ("history","attempt_history","proxy_rotations","attempt_released"):
                a[k]=_hist_bersih(a.get(k))
            a["claimed_at"]={str(k):_ts_ok(v) for k,v in (a.get("claimed_at") or {}).items() if _ts_ok(v)} if isinstance(a.get("claimed_at"),dict) else {}
            a["queue_at"]={str(k):_ts_ok(v) for k,v in (a.get("queue_at") or {}).items() if _ts_ok(v)} if isinstance(a.get("queue_at"),dict) else {}
            for k in ("queue","claimed"):
                a[k]=[x for x in a.get(k) or [] if isinstance(x,(int,str))][-200:]
            for k in ("steel_profiles","ua_profiles","fingerprint_profiles","blocked_tasks","claimed_at","queue_at"):
                if not isinstance(a.get(k),dict): a[k]={}
            # Profile/UA import hanya string pendek; pemilik tidak
            # terverifikasi -> profile import dibuang untuk akun baru,
            # akun lama mempertahankan profile lamanya (di bawah).
            a["steel_profiles"]={str(k)[:20]:str(v)[:80] for k,v in a["steel_profiles"].items() if isinstance(v,str)}
            a["ua_profiles"]={str(k)[:20]:clean_user_agent(v) for k,v in a["ua_profiles"].items()}
            a["fingerprint_profiles"]=fingerprint_profiles_bersih(a.get("fingerprint_profiles"))
            a["fingerprint_pin"]=fingerprint_bersih(a.get("fingerprint_pin"))
            a["device_pin"]=device_pin_bersih(a.get("device_pin"))
            _buang_pin_global(a)
            a["fingerprint_enrollment_candidate"]=fingerprint_bersih(a.get("fingerprint_enrollment_candidate"))
            a["fingerprint_enrollment_at"]=_ts_ok(a.get("fingerprint_enrollment_at"))
            for _nf in ("proxy_ip_salt","proxy_ip_time","pending_cleared_at","pending_cleared_id","fingerprint_enrollment_at","approved","review","balance_time","restored_at"):
                if _nf in a: a[_nf]=_finite(a.get(_nf))
            _rp=a.get("pending_task"); a["pending_task"]=valid_pending(_rp)
            if a["pending_task"]:
                # Import tidak pernah jadi bukti claim, walau fp cocok.
                a["pending_task"]["claim_confirmed"]=False; a["pending_task"]["fp"]=""
            if _rp and not a["pending_task"]:
                a["rest_until"]=max(_finite(a.get("rest_until")),time.time()+3600)
                a["rest_info"]="pending import rusak dikarantina, tidak klik ulang"
            for _k in ("balance","feedback_until","feedback_count","suspend_recheck_at","rest_until","last_action","last_submit","proxy_salt","please_wait_count","wd_error_time"):
                a[_k]=_finite(a.get(_k),-1 if _k=="balance" else 0)
            for _k in ("feedback_until","suspend_recheck_at","rest_until"):
                a[_k]=min(max(0.0,a[_k]),time.time()+7*86400)  # cooldown import tidak deadlock selamanya
            a["feedback_count"]=max(0,min(1000,int(a["feedback_count"])))
            a["please_wait_count"]=max(0,min(1000,int(a["please_wait_count"])))
            a["proxy_salt"]=max(0,min(1000000,int(a["proxy_salt"])))
            a["blocked_tasks"]={str(k)[:20]:min(_finite(v),time.time()+7*86400) for k,v in (a.get("blocked_tasks") or {}).items() if _finite(v)>time.time()} if isinstance(a.get("blocked_tasks"),dict) else {}
            a["enabled"]=a.get("enabled") is not False; a["stopped"]=bool(a.get("stopped"))
            a["user_agent"]=clean_user_agent(a.get("user_agent")) if a.get("user_agent") else ""
            for k in ("sessionid","cookie_door","cookie_token","cookie_kd"):
                a[k]=str(a.get(k) or "")[:2000]
            a["account_id"]=int(_finite(a.get("account_id")))
            # Schema credential/intent: tipe & ukuran ketat, account_id import tidak dipercaya.
            if any(not isinstance(row.get(k),(str,type(None))) or len(str(row.get(k) or ""))>2000 for k in ("sessionid","cookie_token","cookie_kd","cookie_door")): invalid+=1; continue
            a["account_id"]=0
            a["pending_cleared_at"]=_ts_ok(a.get("pending_cleared_at"))
            a["pending_cleared_id"]=max(0,int(_finite(a.get("pending_cleared_id"))))
            a["pending_cleared_map"]={str(k)[:20]:_ts_ok(v) for k,v in (a.get("pending_cleared_map") or {}).items() if _ts_ok(v)} if isinstance(a.get("pending_cleared_map"),dict) else {}
            for _k in ("approved","review"):
                a[_k]=max(-1,min(10**9,int(_finite(a.get(_k),-1))))
            if a.get("wd_intent") is not None and not (isinstance(a["wd_intent"],dict) and _finite(a["wd_intent"].get("amount"))>0 and 0<_finite(a["wd_intent"].get("created_at"))<=time.time()+300):
                a["wd_intent"]=None; a["rest_until"]=max(_finite(a.get("rest_until")),time.time()+3600); a["rest_info"]="wd_intent import rusak dikarantina"
            _sanitize_probe(a)  # probe tidak bypass cooldown import/tombstone
            keys=identity_keys(a)
            dup=seen_nama.get(nama) or next((seen_sess[k] for k in keys if k in seen_sess),None)
            if dup is not None:
                merge_restrictive(dup,a)
                for k in identity_keys(dup)+keys: seen_sess[k]=dup  # transitif A-B-C
                seen_nama[dup["nama"]]=dup; continue
            seen_nama[nama]=a
            for k in keys: seen_sess[k]=a
            siap.append(a)
        if invalid:
            raise ValueError(f"import ditolak: {invalid} baris akun invalid (tipe/schema), tidak ada yang diimpor")
        # Quiesce atomik SEMUA worker + cegah start baru selama import.
        baru=ganti=0
        with self._quiesce(), self._wd_mutation_lock(), self.store.lock:
            _snap=(copy.deepcopy(self.store.accounts),copy.deepcopy(self.store.settings),copy.deepcopy(self.store.wd_log),copy.deepcopy(self.store.deleted))
            akun_baru=copy.deepcopy(self.store.accounts)
            settings_baru=copy.deepcopy(self.store.settings)
            sensitif=("steel_api_key","steel_api_keys","key_deleted","proxy_pass","proxy_on","proxy_host","proxy_port","proxy_user","circuit_until","canary_nama","canary_until","canary_attempts","canary_failed","canary_reserved","canary_reserved_at","canary_released_at","canary_updated_at","canary_reserved_token","fleet_stopped","fleet_stopped_at","fleet_started_at","fleet_external_history","wd_auto","wallet_balance_usd","wallet_sync_at","steel_budget_usd","steel_budget_reserved","steel_budget_released","cost_alert_usd","stagger_detik","user_agent")
            for k,v in (data.get("settings") or {}).items():
                if k in DEFAULT_SETTINGS and k not in sensitif: settings_baru[k]=copy.deepcopy(v)
            normalize_settings(settings_baru)
            _lama=self.store.settings
            for k in ("max_jam","max_hari","fleet_attempt_jam","fleet_attempt_hari","paralel"):
                settings_baru[k]=min(int(settings_baru.get(k) or 0),int(_lama.get(k) or settings_baru.get(k) or 0)) or settings_baru[k]
            settings_baru["jeda_menit"]=max(int(settings_baru.get("jeda_menit") or 0),int(_lama.get("jeda_menit") or 0))
            settings_baru["stagger_detik"]=int(_lama.get("stagger_detik") or STAGGER_DETIK)  # stagger ikut panel ini, bukan file import
            settings_baru["user_agent"]=user_agent_setting(_lama)  # UA tidak dilemahkan import
            _rem=data.get("rem") if isinstance(data.get("rem"),dict) else {}
            settings_baru["circuit_until"]=min(time.time()+48*3600,max(_finite(settings_baru.get("circuit_until")),_finite(_rem.get("circuit_until"))))
            if _finite(_rem.get("canary_until"))>=_finite(settings_baru.get("canary_until")) and _rem.get("canary_nama"):
                settings_baru["canary_nama"]=canon_name(_rem.get("canary_nama")); settings_baru["canary_until"]=_finite(_rem.get("canary_until"))
                settings_baru["canary_attempts"]=max(int(settings_baru.get("canary_attempts") or 0),int(_finite(_rem.get("canary_attempts"))))
                settings_baru["canary_failed"]=bool(settings_baru.get("canary_failed") or _rem.get("canary_failed"))
            if _rem.get("fleet_stopped"):
                settings_baru["fleet_stopped"]=True
                settings_baru["fleet_stopped_at"]=max(_finite(settings_baru.get("fleet_stopped_at")),
                    _finite(_rem.get("fleet_stopped_at")) or time.time())
            normalize_settings(settings_baru)
            def find_in(lst,nama):
                return next((x for x in lst if canon_name(x.get("nama"))==nama),None)
            deleted_baru=copy.deepcopy(self.store.deleted or {})
            _del_imp={}
            if isinstance(data.get("deleted"),dict):
                for _k,_v in data["deleted"].items():
                    if not (isinstance(_v,dict) and 0<_finite(_v.get("deleted_at"))<=time.time()+300):
                        raise ValueError("tombstone import tidak valid (deleted_at wajib sah), import ditolak total")
                    _ck=tombstone_key(_k)
                    if not _ck: raise ValueError("kunci tombstone import tidak valid, import ditolak total")
                    _sv=sanitize_tombstone(_v)
                    if _ck in _del_imp:
                        _da=max(_finite(_del_imp[_ck].get("deleted_at")),_finite(_sv.get("deleted_at")))
                        merge_restrictive(_del_imp[_ck],_sv); _del_imp[_ck]["deleted_at"]=_da
                        _del_imp[_ck]=sanitize_tombstone(_del_imp[_ck]); _del_imp[_ck]["deleted_at"]=_da
                    else: _del_imp[_ck]=_sv
            for _k,_v in _del_imp.items():
                if _k in deleted_baru:
                    _da=max(_finite(deleted_baru[_k].get("deleted_at")),_finite(_v.get("deleted_at")))
                    merge_restrictive(deleted_baru[_k],copy.deepcopy(_v)); deleted_baru[_k]["deleted_at"]=_da
                    deleted_baru[_k]=sanitize_tombstone(deleted_baru[_k]); deleted_baru[_k]["deleted_at"]=_da
                else: deleted_baru[_k]=sanitize_tombstone(_v)
            # Deleted import MENGHAPUS akun existing (kecuali restore
            # eksplisit sesudah deleted_at).
            akun_baru=[x for x in akun_baru if not (
                isinstance(_del_imp.get(x["nama"]) or next((_del_imp.get(k) for k in identity_keys(x) if _del_imp.get(k)),None),dict)
                and _finite((_del_imp.get(x["nama"]) or next((_del_imp.get(k) for k in identity_keys(x) if _del_imp.get(k)),{})).get("deleted_at"))>_finite(x.get("restored_at")))]
            siap=[a for a in siap if not (
                isinstance(_del_imp.get(a["nama"]) or next((_del_imp.get(k) for k in identity_keys(a) if _del_imp.get(k)),None),dict)
                and _finite((_del_imp.get(a["nama"]) or next((_del_imp.get(k) for k in identity_keys(a) if _del_imp.get(k)),{})).get("deleted_at"))>_finite(a.get("restored_at")))]  # restore sesudah tombstone menang
            for a in siap:
                old=find_in(akun_baru,a["nama"])
                keys=identity_keys(a)
                if not old and keys:
                    old=next((x for x in akun_baru if set(identity_keys(x)) & set(keys)),None)
                    if old: a["nama"]=old["nama"]
                tomb=(self.store.deleted or {}).get(a["nama"]) or next(((self.store.deleted or {}).get(k) for k in keys if (self.store.deleted or {}).get(k)),None)
                if old:
                    _ds_old=ds_user_id_from_sessionid(old.get("sessionid")); _ds_new=ds_user_id_from_sessionid(a.get("sessionid"))
                    _ds_beda=bool(_ds_old and _ds_new and _ds_old!=_ds_new)
                    _cookie_beda=bool(a.get("cookie_token") and a.get("cookie_kd")
                                  and old.get("cookie_token") and old.get("cookie_kd")
                                  and (str(a.get("cookie_token"))!=str(old.get("cookie_token"))
                                       or str(a.get("cookie_kd"))!=str(old.get("cookie_kd"))))
                    if (_ds_beda or _cookie_beda) and (valid_pending(old.get("pending_task")) or old.get("wd_intent")):
                        raise ValueError(f"import {a['nama']}: credential berubah tapi pending/WD lama belum selesai, import ditolak total")
                    keep=("feedback_until","feedback_count","feedback_info","feedback_probe","suspend_recheck_at","suspend_info","rest_until","rest_info","sesi_mati","enabled","enabled_at","stopped","stopped_at","restored_at","steel_profile_id","steel_profiles","steel_profile_key_id","fingerprint_profiles","fingerprint_pin","device_pin","fingerprint_enrollment_candidate","fingerprint_enrollment_at","pending_task","pending_cleared_map","pending_cleared_at","pending_cleared_id","user_agent","ua_profiles","blocked_tasks","claimed_at","attempt_history","attempt_released","history","last_action","last_submit","queue","queue_at","claimed","wd_intent","wd_intent_at","wd_intent_cleared_at","wd_armed","wd_error_time","proxy_salt","proxy_rotations","please_wait_count")
                    for k in keep: a[k]=copy.deepcopy(old.get(k))
                    if a.get("sessionid")!=old.get("sessionid") or _cookie_beda:
                        a["account_id"]=0  # account_id lama stale
                    if _ds_beda:
                        # Transplant IG: profile/pin/UA pemilik lama tidak ikut.
                        a["steel_profiles"]={}; a["steel_profile_id"]=""; a["steel_profile_key_id"]=""
                        a["ua_profiles"]={}; a["user_agent"]=user_agent_setting(settings_baru)
                        a["fingerprint_profiles"]={}; a["fingerprint_pin"]=None; a["device_pin"]=None
                        a["fingerprint_enrollment_candidate"]=None; a["fingerprint_enrollment_at"]=0
                        a["pending_task"]=None; a["wd_intent"]=None; a["wd_armed"]=False
                        a["sesi_mati"]=False
                    elif _cookie_beda:
                        a["pending_task"]=None; a["wd_intent"]=None; a["wd_armed"]=False
                    akun_baru[akun_baru.index(old)]=a; ganti+=1
                else:
                    a["steel_profiles"]={}; a["steel_profile_id"]=""; a["steel_profile_key_id"]=""; a["ua_profiles"]={}
                    a["fingerprint_profiles"]={}; a["fingerprint_pin"]=None; a["device_pin"]=None
                    a["fingerprint_enrollment_candidate"]=None; a["fingerprint_enrollment_at"]=0
                    a["user_agent"]=""  # UA import akun baru tidak terverifikasi pemiliknya
                    a["account_id"]=0; a["stopped"]=True; a["stopped_at"]=time.time()  # restore: tidak langsung jalan
                    if isinstance(tomb,dict): merge_restrictive(a,copy.deepcopy(tomb))
                    # Re-strip sesudah merge tombstone: profile/UA/
                    # fingerprint pemilik tidak terverifikasi.
                    a["steel_profiles"]={}; a["steel_profile_id"]=""; a["steel_profile_key_id"]=""
                    a["ua_profiles"]={}; a["user_agent"]=""
                    a["fingerprint_profiles"]={}; a["fingerprint_pin"]=None; a["device_pin"]=None
                    a["fingerprint_enrollment_candidate"]=None; a["fingerprint_enrollment_at"]=0
                    a["restored_at"]=time.time(); _sanitize_probe(a)
                    if not a.get("user_agent"): a["user_agent"]=user_agent_setting(settings_baru)
                    akun_baru.append(a); baru+=1
            wd_baru=list(self.store.wd_log)
            if isinstance(data.get("wd_log"),list):
                _seen={(w.get("time"),w.get("account"),w.get("amount"),w.get("status")) for w in wd_baru}
                for w in sanitize_wd_log(data.get("wd_log")):
                    if (w.get("time"),w.get("account"),w.get("amount"),w.get("status")) not in _seen: wd_baru.append(w)
            # Commit sekali; save gagal = rollback memory.
            self.store.accounts=akun_baru; self.store.settings=settings_baru; self.store.wd_log=wd_baru[-2000:]; self.store.deleted=deleted_baru
            ensure_key_pool(self.store.settings)
            if not self.store.save():
                self.store.accounts,self.store.settings,self.store.wd_log,self.store.deleted=_snap
                raise ValueError("state fail-closed, import dibatalkan (memory di-rollback)")
        self.store.log(f"Import selesai: {baru} baru, {ganti} diganti, {invalid} baris invalid dilewati.")
        return baru,ganti

    def _set_status(self, nama, status, info="", target="-"):
        with self.lock:
            self.status[nama] = {"status": status, "info": str(info)[:200],
                                 "target": target, "time": time.time()}

    def _sleep(self, detik, stop):
        return not stop.wait(max(0, detik))

    # ----- tambah / perbaiki akun -----
    def add_account(self, nama, pr_cookie_text, sessionid, reauth=False):
        nama = canon_name(nama)
        if not re.fullmatch(r"[a-z0-9._]{1,30}", nama):
            raise ValueError("username IG tidak valid")
        if not isinstance(pr_cookie_text,(str,type(None))) or not isinstance(sessionid,(str,type(None))):
            raise ValueError("cookie/sessionid harus teks")
        _cookie=None
        if str(pr_cookie_text or "").strip():
            _cookie=parse_pr_cookie(pr_cookie_text)
            if not (_cookie["cookie_token"] and _cookie["cookie_kd"]):
                raise ValueError("cookie pr.social tidak lengkap: token/kd tidak ketemu (export cookie-editor JSON dari pr.social)")
        lama=self.store.find(nama)
        _probe={"sessionid":sessionid}
        if _cookie: _probe.update(_cookie)
        _keys=identity_keys(_probe)
        if _keys:
            lain=next((x for x in self.store.accounts if x["nama"]!=nama and set(identity_keys(x)) & set(_keys)),None)
            if lain: raise ValueError(f"identitas (sessionid/ds_user_id/cookie) sama dengan akun {lain['nama']}, dobel ditolak")
        if lama and str(sessionid or "").strip() and not reauth:
            raise ValueError("perbaiki sessionid butuh password dashboard (reauth)")
        with self._quiesce(nama), self._wd_mutation_lock(), self.store.lock:
            # Cek ulang di dalam lock (add konkuren tidak lolos).
            if _keys:
                lain=next((x for x in self.store.accounts if x["nama"]!=nama and set(identity_keys(x)) & set(_keys)),None)
                if lain: raise ValueError(f"identitas sama dengan akun {lain['nama']}, dobel ditolak")
            _snap=copy.deepcopy(self.store.accounts)
            a = self.store.find(nama)
            baru = a is None
            if baru:
                a = new_account(nama)
                tomb=(self.store.deleted or {}).get(nama) or next(((self.store.deleted or {}).get(k) for k in _keys if (self.store.deleted or {}).get(k)),None)
                if isinstance(tomb,dict): merge_restrictive(a,copy.deepcopy(tomb))
                a["steel_profiles"]={}; a["steel_profile_id"]=""; a["steel_profile_key_id"]=""
                a["ua_profiles"]={}; a["user_agent"]=""
                a["fingerprint_profiles"]={}; a["fingerprint_pin"]=None; a["device_pin"]=None
                a["fingerprint_enrollment_candidate"]=None; a["fingerprint_enrollment_at"]=0
                a["restored_at"]=time.time(); _sanitize_probe(a)
                self.store.accounts.append(a)
            _ds_old=ds_user_id_from_sessionid(a.get("sessionid")) if not baru else ""
            _ds_new=ds_user_id_from_sessionid(sessionid)
            _ds_beda=bool(_ds_old and _ds_new and _ds_old!=_ds_new)
            _cookie_beda=bool(_cookie and not baru and (
                str(_cookie.get("cookie_token") or "")!=str(a.get("cookie_token") or "")
                or str(_cookie.get("cookie_kd") or "")!=str(a.get("cookie_kd") or "")))
            if (_ds_beda or _cookie_beda) and (valid_pending(a.get("pending_task")) or a.get("wd_intent")):
                raise ValueError("credential berubah tapi pending tugas/WD lama belum selesai, selesaikan dulu sebelum ganti akun")
            if _cookie:
                a.update(_cookie)
                a["account_id"] = 0
            if _ds_beda:
                a["steel_profiles"]={}; a["steel_profile_id"]=""; a["steel_profile_key_id"]=""
                a["ua_profiles"]={}; a["user_agent"]=user_agent_setting(self.store.settings)
                a["fingerprint_profiles"]={}; a["fingerprint_pin"]=None; a["device_pin"]=None
                a["fingerprint_enrollment_candidate"]=None; a["fingerprint_enrollment_at"]=0
                a["pending_task"]=None; a["wd_intent"]=None; a["wd_armed"]=False
            elif _cookie_beda:
                a["pending_task"]=None; a["wd_intent"]=None; a["wd_armed"]=False
            if str(sessionid or "").strip():
                # Sessionid baru = sesi diperbaiki: parkir dibersihkan,
                # profile Steel lama dipertahankan (cookie di-inject
                # ulang tiap session, jadi sessionid baru yang menang).
                a["sessionid"] = str(sessionid).strip()
                a["sesi_mati"] = False
                # Parkir/budget/pending TIDAK direset repair; reset
                # parkir jalur reauth terpisah.
            if not self.store.save():
                self.store.accounts=_snap
                raise ValueError("state gagal disimpan (fail-closed), akun tidak diubah")
        self.store.log(f"[{nama}] akun {'ditambah' if baru else 'diperbarui'}"
                       f" ({account_state(a)})")
        return a

    def delete_account(self, nama, reauth=False):
        nama=canon_name(nama)
        if not reauth: return "Hapus akun butuh password dashboard (reauth)."
        try:
            with self._quiesce(nama), self._wd_mutation_lock(), self.store.lock:
                _snap=copy.deepcopy(self.store.accounts); _snapd=copy.deepcopy(self.store.deleted)
                a=self.store.find(nama)
                if a:
                    snap={k:copy.deepcopy(a.get(k)) for k in ("feedback_until","feedback_count","feedback_info","feedback_probe","suspend_recheck_at","suspend_info","rest_until","rest_info","sesi_mati","enabled","enabled_at","stopped","stopped_at","pending_task","pending_cleared_at","pending_cleared_id","attempt_history","attempt_released","history","last_action","last_submit","wd_intent","wd_intent_at","wd_intent_cleared_at","wd_armed","wd_error_time","proxy_rotations","proxy_salt","please_wait_count","blocked_tasks","claimed_at","queue_at","queue","claimed","steel_profiles","steel_profile_id","steel_profile_key_id","ua_profiles","user_agent","fingerprint_profiles","fingerprint_pin","device_pin","fingerprint_enrollment_candidate","fingerprint_enrollment_at","pending_cleared_map")}
                    snap["deleted_at"]=time.time()
                    self.store.deleted[nama]=snap
                    for k in identity_keys(a): self.store.deleted[k]=snap
                self.store.accounts=[x for x in self.store.accounts if x["nama"]!=nama]
                self._manual_override.pop(nama,None) if hasattr(self,"_manual_override") and isinstance(self._manual_override,dict) else None
                if not self.store.save():
                    self.store.accounts=_snap; self.store.deleted=_snapd
                    return "State gagal disimpan (fail-closed), akun tidak dihapus."
        except ValueError as e:
            return str(e)
        return f"[{nama}] dihapus dari panel (profile Steel tidak dihapus)."

    def reset_parkir(self, nama, reauth=False):
        nama=canon_name(nama)
        if not reauth: return "Reset parkir butuh password dashboard (reauth)."
        try:
            with self._quiesce(nama), self._wd_mutation_lock(), self.store.lock:
                a=self.store.find(nama)
                if not a: return "Akun tidak ketemu."
                _snap={k:copy.deepcopy(a.get(k)) for k in ("feedback_until","feedback_count","feedback_info","feedback_probe","suspend_recheck_at","suspend_info","rest_until","rest_info","sesi_mati")}
                a.update(feedback_until=0, feedback_count=0, feedback_info="", feedback_probe=False,
                         suspend_recheck_at=0, suspend_info="", rest_until=0,
                         rest_info="", sesi_mati=False)
                if not self.store.save():
                    a.update(_snap)  # rollback: save berikut tidak persist reset gagal
                    return "State gagal disimpan (fail-closed), parkir tidak direset."
        except ValueError as e:
            return str(e)
        return f"[{nama}] parkir Feedback/Suspend dibersihkan manual."

    # ----- auto WD -----
    def maybe_auto_wd(self, a, info_fresh=None):
        if not self.store.settings.get("wd_auto"):
            return None
        if wd_amount(a.get("balance")) is None and not a.get("wd_intent"):
            if not a.get("wd_armed", True):
                a["wd_armed"] = True
                if not self.store.save(): a["wd_armed"]=False
            return None
        return self._withdraw(a, info_fresh=info_fresh)

    def wd_sweep(self):
        """Satu putaran cek Auto WD semua akun lengkap. Saldo fresh
        dicek ke pr.social sebelum submit (di _withdraw), jadi saldo
        lokal basi tidak bikin WD dobel/salah jumlah."""
        self._ensure_runtime()
        if not self._wd_sweep_lock.acquire(blocking=False):
            return  # sweep lain jalan: fetch tidak dobel
        try:
            if getattr(self.store,"state_corrupt_no_backup",False): return
            if self._quiesce_depth>0: return
            if not self.store.settings.get("wd_auto") or self.store.settings.get("fleet_stopped"):
                return
            for a in list(self.store.accounts):
                if account_state(a) != "LENGKAP" or a.get("enabled") is False or a.get("stopped"):
                    continue
                if wd_amount(a.get("balance")) or a.get("wd_intent"):
                    self._withdraw(a)
                elif time.time() - (a.get("balance_time") or 0) > 900:
                    try:
                        _info=self.pr.fetch_wallet(a); self.store.save()
                        self.maybe_auto_wd(a, info_fresh=_info)  # fetch sekali
                    except Exception:
                        pass
        finally:
            self._wd_sweep_lock.release()

    def wd_sweep_async(self):
        threading.Thread(target=self._wd_sweep_aman, daemon=True).start()

    def _wd_sweep_aman(self):
        try:
            self.wd_sweep()
        except Exception:
            pass

    def _wd_loop(self):
        # Cek pertama 10 detik sesudah panel nyala (bukan 5 menit),
        # lalu tiap 60 detik: saldo lewat $0.10 langsung ke-submit.
        _stop=getattr(self,"_wd_stop",None)
        if _stop is not None and _stop.wait(10): return
        while _stop is None or not _stop.is_set():
            self._wd_sweep_aman()
            if _stop is not None and _stop.wait(60): return
            if _stop is None: time.sleep(60)
    def shutdown(self):
        _stop=getattr(self,"_wd_stop",None)
        if _stop is not None: _stop.set()

    def _catat_wd(self, a, status, amount, wid, wallet, message, code=""):
        with self.store.lock:
            _snap_log=list(self.store.wd_log)
            self.store.wd_log.append({
                "time": int(time.time()), "account": a["nama"],
                "amount": round(float(amount or 0), 2), "status": status,
                "withdrawal_id": str(wid or ""),
                "wallet_masked": mask_wallet(wallet),
                "message": str(message or "")[:300], "code": str(code)[:80]})
            if not self.store.save(): self.store.wd_log=_snap_log
        self.store.log(message)

    def _withdraw(self, a, info_fresh=None):
        # Satu WD dalam satu waktu di seluruh panel: worker + wd_loop +
        # sweep sesudah import tidak bisa submit barengan (anti dobel).
        lock = getattr(self, "wd_lock", None)
        if lock is None:
            lock = self.wd_lock = threading.Lock()
        with lock:
            fd=None
            try:
                fd=os.open(os.path.join(self.store.dir,"wd.lock"),os.O_CREAT|os.O_RDWR,0o600)
                (_flock_timeout(fd,30) or (_ for _ in ()).throw(TimeoutError("lock timeout")))
            except Exception:
                if fd is not None:
                    try: os.close(fd)
                    except Exception: pass
                return {"status":"skip","message":f"[{a['nama']}] WD ditahan: lock gagal (fail-closed)."}
            try: return self._withdraw_locked(a, info_fresh=info_fresh)
            finally:
                if fd is not None:
                    try: fcntl.flock(fd,fcntl.LOCK_UN); os.close(fd)
                    except Exception: pass

    def _withdraw_locked(self, a, info_fresh=None):
        self._ensure_runtime()
        nama = a["nama"]
        if self._quiesce_depth>0:
            return {"status":"skip","message":f"[{nama}] WD ditahan mutasi/import."}
        if getattr(self.store,"state_corrupt_no_backup",False):
            return {"status":"skip","message":f"[{nama}] WD ditahan state korup (fail-closed)."}
        # Reload intent/settings dari disk di dalam lock (anti dobel lintas proses).
        if not self._reload_attempts():
            return {"status":"skip","message":f"[{nama}] WD ditahan: state disk rusak (fail-closed)."}
        _fp_awal=credential_fp(a)
        a=self.store.find(nama)
        if a is None or credential_fp(a)!=_fp_awal:
            return {"status":"skip","message":f"[{nama}] WD dibatalkan: akun terhapus/credential berubah, dict lama tidak dipakai."}
        if a.get("enabled") is False or a.get("stopped"):
            return {"status":"skip","message":f"[{nama}] WD dilewati: akun nonaktif/STOP."}
        if self.store.settings.get("fleet_stopped"):
            return {"status":"skip","message":f"[{nama}] WD ditahan STOP SEMUA."}
        canary=canon_name(self.store.settings.get("canary_nama")); until=float(self.store.settings.get("canary_until") or 0)
        if canary and until>time.time():
            if canary!=nama: return {"status":"skip","message":f"[{nama}] WD ditahan observasi canary."}
            if self.store.settings.get("canary_failed"): return {"status":"skip","message":f"[{nama}] WD ditahan canary gagal."}
        if self._circuit_aktif() and canary!=nama:
            return {"status":"skip","message":f"[{nama}] WD ditahan circuit breaker."}
        if not self.store.settings.get("wd_auto"):
            return {"status": "skip", "message": f"[{nama}] Auto WD mati."}
        if time.time() - (a.get("wd_error_time") or 0) < 3600:
            return {"status": "skip", "message": f"[{nama}] WD cooldown error."}
        try:
            # info_fresh dari sweep/fetch barusan (<60 dtk) dipakai
            # ulang; selain itu fetch baru (debit per request di PrClient).
            info = info_fresh if (isinstance(info_fresh,dict)
                    and time.time()-_finite(a.get("balance_time"))<60) else self.pr.fetch_wallet(a)
        except DebitError:
            return {"status":"skip","message":f"[{nama}] WD ditahan attempt budget."}
        except Exception as e:
            a["wd_error_time"] = time.time()
            self.store.save()
            msg = f"[{nama}] WD gagal cek wallet: {type(e).__name__}"
            self._catat_wd(a, "error", 0, "", "", msg, type(e).__name__)
            return {"status": "error", "message": msg}
        if info["balance"] is None:
            return {"status":"skip","message":f"[{nama}] WD ditahan: saldo fresh tidak terbaca (tidak pakai saldo basi)."}
        bal = info["balance"]
        if a.get("wd_intent") is not None and not (isinstance(a.get("wd_intent"),dict) and _finite(a["wd_intent"].get("amount"))>0):
            return {"status":"unknown","message":f"[{nama}] wd_intent rusak, resolve manual reauth, tidak submit."}
        intent = a.get("wd_intent") if isinstance(a.get("wd_intent"), dict) else None
        if intent:
            before=_finite(intent.get("balance_before"),-1); amt=_finite(intent.get("amount"))
            if before>0 and bal <= before-amt+0.01:
                a["wd_intent"], a["wd_armed"], intent = None, True, None; a["wd_intent_cleared_at"]=time.time()
        amount = wd_amount(bal)
        if info["blocked"] or not wallet_valid(info["wallet"]) or amount is None:
            sebab = info["blocked"] or (
                "wallet belum terdaftar/valid di pr.social"
                if not wallet_valid(info["wallet"])
                else f"balance ${bal:.4f} belum lewat $0.10")
            self.store.save()
            return {"status": "skip", "message": f"[{nama}] WD dilewati: {sebab}"}
        if intent:
            # POST lama ambigu: dedupe key server belum terbukti,
            # jangan submit ulang. Rekonsiliasi balance saja.
            msg = (f"[{nama}] WD status unknown, TIDAK submit ulang; "
                   "cek riwayat WD pr.social.")
            if not intent.get("logged"):  # jangan spam Log WD tiap sweep
                intent["logged"] = True
                self.store.save()
                self._catat_wd(a, "unknown", intent.get("amount") or 0, "",
                               info["wallet"], msg, "WD_UNKNOWN")
            return {"status": "unknown", "message": msg}
        if not a.get("wd_armed", True):
            return {"status": "skip",
                    "message": f"[{nama}] WD sudah submit, nunggu balance turun."}
        # Cek gate lagi tepat sebelum POST + debit eksternal.
        _can=canon_name(self.store.settings.get("canary_nama"))
        if a.get("enabled") is False or a.get("stopped") or self.store.settings.get("fleet_stopped") or not self.store.settings.get("wd_auto") or (self._circuit_aktif() and _can!=nama) or (_can and _can!=nama and float(self.store.settings.get("canary_until") or 0)>time.time()):
            return {"status":"skip","message":f"[{nama}] WD dibatalkan sebelum POST (gate)."}
        if not self._reload_attempts():
            return {"status":"skip","message":f"[{nama}] WD dibatalkan sebelum POST: state disk rusak."}
        a=self.store.find(nama)
        if a is None or credential_fp(a)!=_fp_awal:
            return {"status":"skip","message":f"[{nama}] WD dibatalkan sebelum POST: akun terhapus/credential berubah."}
        _can2=canon_name(self.store.settings.get("canary_nama"))
        if a.get("wd_intent") or a.get("enabled") is False or a.get("stopped") or self.store.settings.get("fleet_stopped") or not self.store.settings.get("wd_auto") or not a.get("wd_armed",True) or not (a.get("cookie_token") and a.get("cookie_kd")) or not wallet_valid(info["wallet"]) or info["blocked"] or wd_amount(bal)!=amount or (self._circuit_aktif() and _can2!=nama) or (_can2 and _can2!=nama and float(self.store.settings.get("canary_until") or 0)>time.time()) or self.store.settings.get("canary_failed") and _can2==nama:
            return {"status":"skip","message":f"[{nama}] WD dibatalkan tepat sebelum POST (gate/intent/wallet berubah)."}
        intent = {"key": uuid.uuid4().hex, "amount": amount,
                  "created_at": time.time(), "balance_before": bal}
        a["wd_intent"], a["wd_armed"] = intent, False; a["wd_intent_at"]=time.time()
        if not self.store.save():  # intent WAJIB tersimpan SEBELUM POST
            a["wd_intent"]=None; a["wd_armed"]=True; a["wd_intent_cleared_at"]=time.time()
            return {"status":"skip","message":f"[{nama}] WD dibatalkan: intent gagal disimpan (fail-closed)." }
        # Gate tepat sebelum POST: reload STOP/fleet/canary terbaru.
        _reload_ok=self._reload_attempts(); _a2=self.store.find(nama)
        if not _reload_ok or _a2 is None or credential_fp(_a2)!=_fp_awal:
            a["wd_intent"]=None; a["wd_armed"]=True; a["wd_intent_cleared_at"]=time.time(); self.store.save()
            return {"status":"skip","message":f"[{nama}] WD dibatalkan tepat sebelum POST (akun terhapus/state rusak, POST belum dikirim)."}
        _can3=canon_name(self.store.settings.get("canary_nama"))
        if _a2.get("enabled") is False or _a2.get("stopped") or self.store.settings.get("fleet_stopped") or not self.store.settings.get("wd_auto") or (self._circuit_aktif() and _can3!=nama) or (_can3 and _can3!=nama and _finite(self.store.settings.get("canary_until"))>time.time()) or (self.store.settings.get("canary_failed") and _can3==nama):
            a["wd_intent"]=None; a["wd_armed"]=True; a["wd_intent_cleared_at"]=time.time(); self.store.save()
            return {"status":"skip","message":f"[{nama}] WD dibatalkan tepat sebelum POST (gate berubah, intent dibersihkan: POST belum dikirim)."}
        a=_a2  # dict terkini hasil reload terakhir, bukan dict lama
        try:
            r = self.pr._post(a, "/api/wallet/withdraw", {
                "amount": amount, "method": "usdt_bep20",
                "wallet_address": info["wallet"], "key": intent["key"]},
                referer="/wallet")
        except DebitError:
            # Debit gagal = POST terbukti belum dikirim: intent aman dibersihkan.
            a["wd_intent"]=None; a["wd_armed"]=True; a["wd_intent_cleared_at"]=time.time(); self.store.save()
            return {"status":"skip","message":f"[{nama}] WD ditahan attempt budget sebelum POST (intent dibersihkan)."}
        except Exception as e:
            a["wd_error_time"] = time.time()
            self.store.save()
            msg = (f"[{nama}] WD unknown: POST ambigu "
                   f"({type(e).__name__}), tidak submit ulang.")
            self._catat_wd(a, "unknown", amount, "", info["wallet"], msg,
                           "WD_UNKNOWN")
            return {"status": "unknown", "message": msg}
        if r.get("ok"):
            a["wd_intent"] = None; a["wd_intent_cleared_at"]=time.time()
            wid = r.get("withdrawalId") or ""
            try:
                self.pr.fetch_wallet(a)
            except Exception:
                a["balance"] = max(0.0, bal - amount)
            if wd_amount(a.get("balance")) is None:
                a["wd_armed"] = True
            self.store.save()
            msg = (f"[{nama}] WD terkirim ${amount:.2f} ke "
                   f"{mask_wallet(info['wallet'])}"
                   + (f" (ID {wid})" if wid else ""))
            self._catat_wd(a, "repeated" if r.get("repeated") else "submitted",
                           amount, wid, info["wallet"], msg)
            return {"status": "ok", "message": msg}
        code = str(r.get("code") or r.get("error") or "ditolak")[:80]
        if code.lower() not in ("cooldown","restricted","paused","wallet_invalid","invalid_wallet","email_not_verified","insufficient_balance","amount_too_small","blocked"):
            a["wd_error_time"]=time.time(); self.store.save()
            msg=f"[{nama}] WD respons tidak dikenal ({code}), intent dipertahankan, tidak submit ulang."
            self._catat_wd(a,"unknown",amount,"",info["wallet"],msg,"WD_UNKNOWN")
            return {"status":"unknown","message":msg}
        a["wd_intent"], a["wd_armed"] = None, True; a["wd_intent_cleared_at"]=time.time()
        a["wd_error_time"] = time.time()
        self.store.save()
        msg = f"[{nama}] WD ditolak pr.social: {code}"
        self._catat_wd(a, "error", amount, "", info["wallet"], msg, code)
        return {"status": "error", "message": msg}

    # ----- worker -----
    def _terlarang(self, a):
        larang = set(a.get("queue") or []) | set(a.get("claimed") or []) | {int(k) if str(k).isdigit() else k for k in (a.get("blocked_tasks") or {})}
        with self.lock:
            larang |= {tid for tid, n in self.inflight.items() if n != a["nama"]}
        for lain in self.store.accounts:
            if lain["nama"] != a["nama"]:
                larang |= set(lain.get("queue") or [])
                larang |= set(lain.get("claimed") or [])
                larang |= {int(k) if str(k).isdigit() else k for k in (lain.get("blocked_tasks") or {})}
                pp=valid_pending(lain.get("pending_task"))
                if pp: larang.add(pp["id"])
        return larang

    def _pace_submit(self, a, stop):
        tunggu = (a.get("last_submit") or 0) + SUBMIT_GAP - time.time()
        if tunggu > 0 and not self._sleep(tunggu, stop):
            return False
        a["last_submit"] = time.time()
        return True

    # ----- stok API key + rotasi + Biaya Steel -----
    def tambah_keys(self, teks, label=""):
        with self.store.lock:
            _snap=(copy.deepcopy(self.store.settings.get("steel_api_keys")),
                   copy.deepcopy(self.store.settings.get("key_deleted")),
                   self.store.settings.get("steel_api_key"))
            baru, total = add_keys(self.store.settings, teks, label)
            if not self.store.save():
                (self.store.settings["steel_api_keys"],self.store.settings["key_deleted"],
                 self.store.settings["steel_api_key"])=_snap
                raise ValueError("state gagal disimpan, key tidak ditambah")
        self.store.log(f"Stok API key Steel: +{baru} baru, total {total} key "
                       "(key tersamar, tidak dilog).", "biaya")
        return baru, total

    def hapus_key(self, key_id, reauth=False):
        if not reauth: return "Hapus key butuh password dashboard (reauth)."
        with self.store.lock:
            pool = ensure_key_pool(self.store.settings)
            _row=next((r for r in pool if r["id"]==key_id),None)
            if _row and any(_finite(v)>time.time() for v in (_row.get("in_use_leases") or {}).values()): return "API key lagi dipakai session, hapus ditolak."
            _snap=(copy.deepcopy(pool),self.store.settings.get("steel_api_key"),
                   copy.deepcopy(self.store.settings.get("key_deleted")))
            sisa = [r for r in pool if r["id"] != key_id]
            self.store.settings["steel_api_keys"] = sisa
            _kd=self.store.settings.setdefault("key_deleted",{})
            if isinstance(_kd,dict): _kd[key_id]=time.time()
            # Legacy steel_api_key jangan menghidupkan lagi key yang
            # baru dihapus lewat migrasi ensure_key_pool.
            if self.store.settings.get("steel_api_key") not in {
                    r["key"] for r in sisa}:
                self.store.settings["steel_api_key"] = (
                    sisa[0]["key"] if sisa else "")
            ensure_key_pool(self.store.settings)
            if not self.store.save():
                (self.store.settings["steel_api_keys"],self.store.settings["steel_api_key"],
                 self.store.settings["key_deleted"])=_snap
                return "State gagal disimpan, key tidak dihapus."
        return "API key dihapus dari stok."

    def reset_key(self, key_id, reauth=False):
        if not reauth: return "Reset key butuh password dashboard (reauth)."
        with self.store.lock:
            _snap=copy.deepcopy(self.store.settings.get("steel_api_keys"))
            for r in ensure_key_pool(self.store.settings):
                if r["id"] == key_id:
                    if any(_finite(v)>time.time() for v in (r.get("in_use_leases") or {}).values()): return "API key lagi dipakai session, reset ditolak."
                    r.update(status="sehat", cooldown_until=0, enabled=True,
                             last_error="", status_at=time.time(), enabled_at=time.time())
            ensure_key_pool(self.store.settings)
            if not self.store.save():
                self.store.settings["steel_api_keys"]=_snap; return "State gagal disimpan, key tidak direset."
        return "API key direset sehat (pakai lagi dari urutan stok)."

    def _record_usage(self, key_row, a, hasil, action):
        """Catat tiap session Steel (sukses/error) + bukti videonya.
        Gagal buat session (tanpa ID) tidak menimpa bukti terakhir."""
        cost = float(hasil.get("cost_usd") or 0)
        sid = clean_steel_session_id(hasil.get("session_id"))
        with self.store.lock:
            _snap_usage=list(self.store.steel_usage)
            _snap_key={k:copy.deepcopy(key_row.get(k)) for k in ("usage_usd","sessions","last_used","status","cooldown_until")}
            _snap_a={k:copy.deepcopy(a.get(k)) for k in ("last_steel_session_id","last_steel_session_at","last_steel_status","last_steel_action","last_error_steel_session_id","last_error_steel_session_at","last_error_info")}
            if sid:
                a["last_steel_session_id"] = sid
                a["last_steel_session_at"] = int(time.time())
                a["last_steel_status"] = hasil.get("status") or ""
                a["last_steel_action"] = action
                if hasil.get("status") != "ok":
                    a["last_error_steel_session_id"] = sid
                    a["last_error_steel_session_at"] = int(time.time())
                    a["last_error_info"] = str(hasil.get("info") or "")[:200]
            key_row["usage_usd"] = round(float(key_row.get("usage_usd") or 0) + cost, 4)
            key_row["sessions"] = int(key_row.get("sessions") or 0) + 1
            key_row["last_used"] = time.time()
            if key_row.get("status") == "cooldown" and \
                    float(key_row.get("cooldown_until") or 0) <= time.time():
                key_row["status"] = "sehat"
            self.store.steel_usage.append({
                "time": int(time.time()), "key_id": key_row["id"],
                "key_masked": mask_key(key_row["key"]), "account": a["nama"],
                "action": action, "ok": hasil.get("status") == "ok",
                "status": hasil.get("status") or "",
                "credits_used": hasil.get("credits_used"),
                "cost_usd": cost, "info": str(hasil.get("info") or "")[:200],
                "session_id": sid, "user_agent": hasil.get("user_agent") or account_user_agent(a,self.store.settings),
                "user_agent_effective": str(hasil.get("ua_effective") or "")[:512],
                "ua_match": hasil.get("ua_match"), "cost_estimasi": bool(hasil.get("cost_estimasi")),
                "release_unknown": bool(hasil.get("release_unknown")),
                "orphan_possible": bool(hasil.get("orphan_possible")),
                "steel_session_url": steel_session_url(sid)})
            self.store.steel_usage = self.store.steel_usage[-5000:]
            ensure_key_pool(self.store.settings)
            if not self.store.save():
                # Rollback: usage/key/account tidak persist setengah.
                self.store.steel_usage=_snap_usage; key_row.update(_snap_key); a.update(_snap_a)

    def _ambil_file_lock(self,path):
        """O_EXCL lock + stale takeover terverifikasi: file yang
        di-rename dicek inode/isi/mtime-nya masih basi; kalau ternyata
        heartbeat pemilik hidup, file dikembalikan (link) dan
        takeover batal. Return token atau ''."""
        for _ in range(2):
            try:
                fd=os.open(path,os.O_CREAT|os.O_EXCL|os.O_WRONLY,0o600)
                token=uuid.uuid4().hex
                os.write(fd,f"{os.getpid()} {int(time.time())} panel-steel {token}".encode()); os.close(fd)
                return token
            except FileExistsError:
                try:
                    st=os.stat(path)
                    if time.time()-st.st_mtime<1200: return ""
                    isi=_baca_teks(path)
                    # Pemilik masih hidup (pid ada) walau heartbeat
                    # mati: jangan takeover, fail-closed.
                    try: _pid=int(isi.split()[0])
                    except Exception: _pid=0
                    if _pid>0 and _pid!=os.getpid() and os.path.exists(f"/proc/{_pid}"): return ""
                    stale=path+f".stale{os.getpid()}.{uuid.uuid4().hex[:6]}"
                    os.rename(path,stale)  # atomik: satu penakeover menang
                    st2=os.stat(stale)
                    if st2.st_ino!=st.st_ino or _baca_teks(stale)!=isi or time.time()-st2.st_mtime<1200:
                        # Pemilik ternyata hidup/berubah: kembalikan.
                        try: os.link(stale,path)
                        except Exception: pass
                        os.remove(stale); return ""
                    os.remove(stale)
                except Exception:
                    return ""
        return ""
    @staticmethod
    def _lock_milik(path,token):
        """Token cocok DAN inode sama sebelum/sesudah baca: file yang
        diganti owner baru di tengah baca tidak ikut terhapus/utime."""
        try:
            st1=os.stat(path)
            if token not in _baca_teks(path): return False
            st2=os.stat(path)
            return st1.st_ino==st2.st_ino and st1.st_mtime_ns==st2.st_mtime_ns
        except Exception:
            return False
    def _ambil_lock_akun(self, nama):
        folder = os.environ.get("PANEL_LOCK_DIR") or os.path.join(self.store.dir,"account-locks")
        try:
            if os.path.islink(folder): return ""
            os.makedirs(folder, exist_ok=True)
            os.chmod(folder,0o700)  # gagal chmod = fail-closed
            _fst=os.stat(folder)
            if _fst.st_uid!=os.getuid() or (_fst.st_mode & 0o077): return ""
            _a=self.store.find(nama)
            # Lock nama DAN identitas: ganti sessionid tidak membuka
            # lock kedua untuk akun yang sama, identitas sama beda
            # nama juga terkunci.
            kunci=[canon_name(nama)]+identity_keys(_a or {})
            paths=[os.path.join(folder,hashlib.sha256(k.encode()).hexdigest()[:24]+".lock") for k in dict.fromkeys(kunci)]
            tokens=[]
            for path in paths:
                tok=self._ambil_file_lock(path)
                if not tok:
                    for _p,_t in zip(paths,tokens):
                        try:
                            if self._lock_milik(_p,_t): os.remove(_p)
                        except Exception: pass
                    return ""
                tokens.append(tok)
            berhenti=threading.Event(); hilang=threading.Event()
            def _hb():
                while not berhenti.wait(60):
                    for _p,_t in zip(paths,tokens):
                        try:
                            if self._lock_milik(_p,_t): os.utime(_p,None)
                            else: hilang.set(); return
                        except Exception: hilang.set(); return
            threading.Thread(target=_hb,daemon=True).start()
            return (paths,tokens,berhenti,hilang)
        except Exception:
            return ""
    def _lepas_lock_akun(self, lock):
        if not lock: return
        if isinstance(lock,tuple) and len(lock)>2: lock[2].set()
        paths=lock[0] if isinstance(lock,tuple) else lock
        tokens=lock[1] if isinstance(lock,tuple) else ""
        if isinstance(paths,str): paths=[paths]
        if isinstance(tokens,str): tokens=[tokens]
        for path,token in zip(paths,tokens):
            try:
                if not token or not self._lock_milik(path,token): continue
                os.remove(path)
            except Exception: pass
    def _ambil_slot_steel(self,a,timeout=180):
        folder=os.path.join(self.store.dir,"steel_slots")
        try:
            if os.path.islink(folder): return None
            os.makedirs(folder,exist_ok=True); os.chmod(folder,0o700)
            _fst=os.stat(folder)
            if _fst.st_uid!=os.getuid() or (_fst.st_mode & 0o077): return None
        except Exception: return None
        batas=time.time()+timeout
        while time.time()<batas:
            if a.get("_stop_check") and not a["_stop_check"](): return None
            for i in range(paralel_setting(self.store.settings)):
                path=os.path.join(folder,f"slot{i}.lock")
                slot_tok=self._ambil_file_lock(path)
                if slot_tok:
                    with self.lock: self.active_actions=getattr(self,"active_actions",0)+1
                    berhenti=threading.Event(); hilang=threading.Event()
                    def _hb(pth=path,tok=slot_tok,ev=berhenti,hl=hilang):
                        while not ev.wait(60):
                            try:
                                if self._lock_milik(pth,tok): os.utime(pth,None)
                                else: hl.set(); break
                            except Exception: hl.set(); break
                    threading.Thread(target=_hb,daemon=True).start()
                    return (path,slot_tok,berhenti,hilang)
            time.sleep(0.05)
        return None
    def _lepas_slot_steel(self,slot):
        if not slot: return
        path,token=slot[0],slot[1]
        if len(slot)>2: slot[2].set()
        with self.lock: self.active_actions=max(0,getattr(self,"active_actions",1)-1)
        try:
            if self._lock_milik(path,token): os.remove(path)
        except Exception: pass
    def _lepas_lease_key(self,row,lease):
        if not lease: return
        with self.store.lock:
            if isinstance(row.get("in_use_leases"),dict): row["in_use_leases"].pop(lease,None)
            row.setdefault("in_use_released",{})[lease]=time.time()
            row["in_use"]=len(row.get("in_use_leases") or {})
            self.store.save()
    def _lepas_budget_reservasi(self,btok):
        with self.store.lock:
            self.store.settings.get("steel_budget_reserved",{}).pop(btok,None)
            self.store.settings.setdefault("steel_budget_released",{})[btok]=time.time()
            self.store.save()
    def _bind_profile_cas(self,a,key_id,hasil):
        """CAS bind profile Steel, gate steel_browser OTORITATIF
        (Yus 08:57 + Poki A): bind hanya bila tepat satu flag
        profile_requires_engine_cas (first-bind, expected kosong)
        ATAU profile_bind_allowed (expected terverifikasi sama)
        True, release_ok + fingerprint_verified + session valid +
        fingerprint_pin lengkap + login/UA/egress True, tanpa
        quarantine/release_unknown/orphan/create_failed/mismatch/
        enrollment candidate. Status WAJIB ok + uncertain False +
        akun tidak STOP/disabled/fleet-stopped (Yus 09:15): flag
        sah pada non-ok/uncertain/stopped TIDAK bind, status ok
        tanpa flag = returned audit saja, tidak bind. Atomik lintas proses: state.lock dipegang dari
        cek disk (slot/klaim/tombstone/credential) sampai save;
        dict basi/terhapus/diganti ditolak. Pin disimpan kunci
        profile_id + key_id (lookup steel_browser), bukan
        '<profile>|<key>'."""
        pid=str(hasil.get("returned_profile_id") or "")
        if not pid or not re.fullmatch(r"[A-Za-z0-9_-]{1,40}",str(key_id or "")): return False
        if any(not isinstance(a.get(_dk),dict) for _dk in ("steel_profiles","ua_profiles","fingerprint_profiles")):
            hasil["quarantine"]="profile_mismatch"; return False
        first=hasil.get("profile_requires_engine_cas") is True
        verified=hasil.get("profile_bind_allowed") is True
        expected=str(hasil.get("expected_profile_id") or "")
        pin=fingerprint_bersih(hasil.get("fingerprint_pin"))
        bukti=(hasil.get("status")=="ok" and hasil.get("uncertain") is False
            and not a.get("stopped") and a.get("enabled") is not False
            and (not self.store.settings.get("fleet_stopped") or self._override_aktif(a.get("nama")))
            and first!=verified
            and ((not expected and str(hasil.get("profile_id") or "") in ("",pid))
                 if first else expected==pid==str(hasil.get("profile_id") or ""))
            and hasil.get("release_ok") is True
            and hasil.get("fingerprint_verified") is True
            and hasil.get("login_verified") is True
            and hasil.get("ua_match") is True
            and hasil.get("egress_verified") is True
            and bool(re.fullmatch(r"[A-Za-z0-9_-]{4,80}",str(hasil.get("session_id") or "")))
            and pin is not None
            and hasil.get("fingerprint_enrollment_candidate") is None
            and not hasil.get("quarantine") and not hasil.get("release_unknown")
            and not hasil.get("orphan_possible") and not hasil.get("steel_create_failed")
            and not hasil.get("profile_mismatch") and not hasil.get("profile_missing")
            and re.fullmatch(r"[A-Za-z0-9_-]{4,80}",pid))
        if not bukti:
            return False
        if self.store.find(a.get("nama")) is not a:
            hasil["quarantine"]="profile_mismatch"; return False
        with self.store.lock:
            lockfd=None
            try:
                lockfd=os.open(os.path.join(self.store.dir,"state.lock"),os.O_CREAT|os.O_RDWR,0o600)
                if not _flock_timeout(lockfd,10): raise TimeoutError("state lock timeout")
            except Exception:
                if lockfd is not None:
                    try: os.close(lockfd)
                    except Exception: pass
                hasil["quarantine"]="profile_mismatch"; return False
            try:
                # Cek disk di bawah lock yang sama dengan save:
                # proses lain tidak bisa bind/hapus/ganti credential
                # di antara cek dan tulis (CAS nyata, bukan dict basi).
                if getattr(self.store,"_state_pernah_ada",False) or os.path.exists(self.store.path):
                    if not os.path.exists(self.store.path):
                        hasil["quarantine"]="profile_mismatch"; return False
                    try:
                        disk=json.loads(pathlib.Path(self.store.path).read_text(encoding="utf-8"))
                    except Exception:
                        hasil["quarantine"]="profile_mismatch"; return False
                    if not self.store._valid_state(disk):
                        hasil["quarantine"]="profile_mismatch"; return False
                    tomb=(disk.get("deleted") or {}).get(a["nama"]) or next(((disk.get("deleted") or {}).get(k) for k in identity_keys(a) if (disk.get("deleted") or {}).get(k)),None)
                    if isinstance(tomb,dict) and _finite(tomb.get("deleted_at"))>_finite(a.get("restored_at")):
                        hasil["quarantine"]="profile_mismatch"; return False
                    disk_a=next((r for r in disk.get("accounts") or [] if isinstance(r,dict) and canon_name(r.get("nama"))==a["nama"]),None)
                    if disk_a is None:
                        hasil["quarantine"]="profile_mismatch"; return False
                    _ds_disk=(disk.get("settings") or {})
                    if disk_a.get("stopped") or disk_a.get("enabled") is False or \
                            (_ds_disk.get("fleet_stopped") and not (
                                self._override_aktif(a.get("nama"))
                                and _finite((getattr(self,"_manual_override",{}) or {}).get(a["nama"],(0,0))[1])==_finite(_ds_disk.get("fleet_stopped_at")))):
                        hasil["quarantine"]="profile_mismatch"; return False
                    _pool_disk=_ds_disk.get("steel_api_keys") or []
                    _kd_disk=_ds_disk.get("key_deleted") or {}
                    if key_id in _kd_disk or not any(isinstance(r,dict) and r.get("id")==key_id for r in _pool_disk):
                        hasil["quarantine"]="profile_mismatch"; return False
                    if disk_a is not None:
                        slot_disk=(disk_a.get("steel_profiles") or {}).get(key_id) or (disk_a.get("steel_profile_id") if disk_a.get("steel_profile_key_id")==key_id else "")
                        if slot_disk and slot_disk!=pid:
                            hasil["quarantine"]="profile_mismatch"; return False
                        if any(isinstance(r,dict) and canon_name(r.get("nama"))!=a["nama"] and pid in _profile_ids(r) for r in disk.get("accounts") or []):
                            hasil["quarantine"]="profile_mismatch"; return False
                        if credential_fp(disk_a)!=credential_fp(a):
                            hasil["quarantine"]="profile_mismatch"; return False
                slot=(a.get("steel_profiles") or {}).get(key_id) or (
                    a.get("steel_profile_id") if a.get("steel_profile_key_id")==key_id else "")
                if slot and slot!=pid:
                    hasil["quarantine"]="profile_mismatch"; return False
                if any(x is not a and pid in _profile_ids(x) for x in self.store.accounts):
                    hasil["quarantine"]="profile_mismatch"; return False
                _ua=clean_user_agent(hasil.get("ua_pin") or hasil.get("user_agent") or account_user_agent(a,self.store.settings))
                _ua_lama=(a.get("ua_profiles") or {}).get(key_id) or ""
                _pin_lama=fingerprint_bersih((a.get("fingerprint_profiles") or {}).get(pid))
                if _ua!=account_user_agent(a,self.store.settings) \
                        or pin.get("steel_key_id") not in (None,"",str(key_id)) \
                        or pin.get("profile_id") not in (None,"",pid) \
                        or (_pin_lama and (_pin_lama["model"],_pin_lama["platform_version"],_pin_lama["width"],_pin_lama["height"])
                            !=(pin["model"],pin["platform_version"],pin["width"],pin["height"])) \
                        or (_ua_lama and _ua_lama!=_ua) or (pin.get("ua_pin") and pin["ua_pin"]!=_ua):
                    # Cek SEBELUM mutasi apa pun: mismatch tidak
                    # meninggalkan bind separuh di memori (Yus 09:15).
                    hasil["quarantine"]="profile_mismatch"; return False
                # Pin first-bind lahir dengan seed profile kosong;
                # ikat ulang ke profile+key+UA final supaya session
                # kedua (profile diketahui) seed/pin_key/device sama
                # persis, bukan mismatch -> None. Rumus seed sama
                # steel_browser._fingerprint_pin.
                pin=dict(pin); pin["ua_pin"]=_ua
                pin["ua_sha256"]=hashlib.sha256(_ua.encode()).hexdigest()
                pin["seed_sha256"]=hashlib.sha256("\0".join(
                    ("steel-fingerprint-v2",str(key_id),pid,_ua)).encode()).hexdigest()
                pin["profile_id"]=pid; pin["steel_key_id"]=str(key_id)
                pin["pin_key"]=pid
                snap={k:copy.deepcopy(a.get(k)) for k in
                      ("steel_profiles","steel_profile_id","steel_profile_key_id","ua_profiles","fingerprint_profiles","fingerprint_pin","device_pin","fingerprint_enrollment_candidate","fingerprint_enrollment_at")}
                a.setdefault("steel_profiles",{})[key_id]=pid
                a["steel_profile_id"]=pid; a["steel_profile_key_id"]=key_id
                a.setdefault("ua_profiles",{})[key_id]=_ua
                a.setdefault("fingerprint_profiles",{})[pid]=copy.deepcopy(pin)
                # Kunci key_id lama untuk pin ini dibuang: pin
                # profile ini tidak boleh dipakai first-bind lain.
                if (a["fingerprint_profiles"].get(key_id) or {}).get("profile_id") in (pid,"",None):
                    a["fingerprint_profiles"].pop(key_id,None)
                # Bukan pin global: global terikat key ini akan
                # memacetkan first-bind key lain (Yus 09:28).
                a["fingerprint_pin"]=None; a["device_pin"]=None
                _cand=fingerprint_bersih(a.get("fingerprint_enrollment_candidate"))
                if not _cand or (_cand.get("enrollment_key_id") in (None,"",str(key_id))
                                 and _cand.get("enrollment_profile_id") in (None,"",pid)):
                    a["fingerprint_enrollment_candidate"]=None; a["fingerprint_enrollment_at"]=time.time()
                _ok=self.store.save(_lockfd=lockfd) and self.store.find(a["nama"]) is a
                if _ok:
                    try:
                        _disk=json.loads(pathlib.Path(self.store.path).read_text(encoding="utf-8"))
                        _da=next((r for r in _disk.get("accounts") or []
                                  if isinstance(r,dict) and canon_name(r.get("nama"))==a["nama"]),None)
                        _dpin=((_da or {}).get("fingerprint_profiles") or {}).get(pid) or {}
                        _ok=bool(_da and (_da.get("steel_profiles") or {}).get(key_id)==pid
                                 and _dpin.get("model")==pin["model"]
                                 and _dpin.get("seed_sha256")==pin["seed_sha256"]
                                 and _dpin.get("profile_id")==pid
                                 and (_da.get("ua_profiles") or {}).get(key_id)==_ua
                                 and not _da.get("fingerprint_pin") and not _da.get("device_pin")
                                 and key_id not in ((_da.get("fingerprint_profiles") or {})))
                    except Exception:
                        _ok=False
                if not _ok:
                    for k,v in snap.items():
                        if v is None: a.pop(k,None)
                        else: a[k]=v
                    if not self.store.save(_lockfd=lockfd):
                        hasil["info"]=(str(hasil.get("info") or "")+" (rollback CAS gagal disimpan, state divergen: restart panel + cek profile sebelum jalan lagi)")[:240]
                    hasil["quarantine"]="profile_mismatch"
                    hasil["info"]=(str(hasil.get("info") or "")+" (CAS bind profile gagal disimpan/readback, rollback)")[:240]
                    return False
                return True
            finally:
                try: fcntl.flock(lockfd,fcntl.LOCK_UN); os.close(lockfd)
                except Exception: pass
    def _simpan_enrollment_candidate(self,a,key_id,hasil):
        """Enrollment candidate persisten AUDIT SAJA: tidak bind
        profile, tidak jadi pin, ua_match tetap False. Enrollment
        terkontrol berikutnya membaca candidate ini; session
        berikutnya tetap fail-closed sampai pin resmi tersimpan."""
        cand=fingerprint_bersih(hasil.get("fingerprint_enrollment_candidate"))
        if not cand: return False
        if not (hasil.get("fingerprint_enrollment_candidate") or {}).get("auto_trust") is False: return False
        if hasil.get("orphan_possible") or hasil.get("release_unknown") or hasil.get("steel_create_failed"): return False
        if hasil.get("uncertain") is not False or hasil.get("quarantine") not in (None,"","ua_mismatch"): return False
        if a.get("stopped") or a.get("enabled") is False or (self.store.settings.get("fleet_stopped") and not self._override_aktif(a.get("nama"))): return False
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,40}",str(key_id or "")): return False
        if hasil.get("returned_profile_id") and not re.fullmatch(r"[A-Za-z0-9_-]{4,80}",str(hasil["returned_profile_id"])): return False
        if _finite(a.get("fingerprint_enrollment_at"))>time.time(): return False
        if hasil.get("release_ok") is not True or hasil.get("ua_match") is not False: return False
        if not re.fullmatch(r"[A-Za-z0-9_-]{4,80}",str(hasil.get("session_id") or "")): return False
        if self.store.find(a.get("nama")) is not a: return False
        with self.store.lock:
            snap=(copy.deepcopy(a.get("fingerprint_enrollment_candidate")),a.get("fingerprint_enrollment_at"))
            cand=dict(cand); cand["auto_trust"]=False; cand["requires_engine_cas"]=True
            cand["enrollment_key_id"]=str(key_id)[:40]
            cand["enrollment_profile_id"]=str(hasil.get("returned_profile_id") or "")[:80]
            cand["enrollment_session_id"]=str(hasil.get("session_id") or "")[:80]
            a["fingerprint_enrollment_candidate"]=cand
            a["fingerprint_enrollment_at"]=time.time()
            if not self.store.save():
                a["fingerprint_enrollment_candidate"],a["fingerprint_enrollment_at"]=snap
                return False
            return True
    def resolve_enrollment(self,nama,reauth=False,expected=None,approve=True):
        """Jalur enrollment terkontrol: operator (reauth+expected
        snapshot) menyetujui candidate jadi pin per-profile, atau
        membersihkannya. Tanpa ini candidate audit-only buntu."""
        nama=canon_name(nama)
        if not reauth: return "Enrollment butuh password dashboard (reauth)."
        if not isinstance(expected,dict): return "Enrollment ditolak: expected snapshot wajib."
        try:
            with self._quiesce(nama), self.store.lock:
                if not self._reload_attempts(): return "State disk rusak (fail-closed), enrollment ditolak."
                a=self.store.find(nama)
                cand=fingerprint_bersih((a or {}).get("fingerprint_enrollment_candidate"))
                if not a or not cand: return "Tidak ada enrollment candidate."
                at=_finite(a.get("fingerprint_enrollment_at"))
                if isinstance(expected.get("enrollment_at"),(str,bool)) or abs(_finite(expected.get("enrollment_at"))-at)>0.001 \
                        or str(expected.get("model") or "")!=cand["model"] \
                        or str(expected.get("platform_version") or "")!=cand["platform_version"]:
                    return "Candidate berubah sejak layar dimuat, enrollment ditolak."
                snap={k:copy.deepcopy(a.get(k)) for k in ("steel_profiles","steel_profile_id","steel_profile_key_id","ua_profiles","fingerprint_profiles","fingerprint_pin","device_pin","fingerprint_enrollment_candidate","fingerprint_enrollment_at","user_agent")}
                if not approve:
                    a["fingerprint_enrollment_candidate"]=None; a["fingerprint_enrollment_at"]=time.time()
                    if not self.store.save():
                        a.update(snap); return "State gagal disimpan (fail-closed), candidate tidak dibersihkan."
                    return f"[{nama}] enrollment candidate dibersihkan manual."
                if at<=0 or time.time()-at>7*86400: return "Candidate kedaluwarsa (>7 hari), bersihkan lalu session terkontrol ulang."
                key_id=str(cand.get("enrollment_key_id") or ""); pid=str(cand.get("enrollment_profile_id") or "")
                if not re.fullmatch(r"[A-Za-z0-9_-]{1,40}",key_id) or not re.fullmatch(r"[A-Za-z0-9_-]{4,80}",pid):
                    return "Candidate tidak terikat key/profile, tidak bisa disetujui."
                pool=ensure_key_pool(self.store.settings)
                if key_id in (self.store.settings.get("key_deleted") or {}) or not any(r.get("id")==key_id for r in pool):
                    return "API key candidate sudah tidak ada di stok, enrollment ditolak."
                slot=(a.get("steel_profiles") or {}).get(key_id) or ""
                if slot and slot!=pid: return "Profile candidate beda dari profile ter-bind key ini, enrollment ditolak."
                if any(x is not a and pid in _profile_ids(x) for x in self.store.accounts):
                    return "Profile candidate milik akun lain, enrollment ditolak."
                _ua=account_user_agent(a,self.store.settings)
                if cand.get("ua_sha256") and cand["ua_sha256"]!=hashlib.sha256(_ua.encode()).hexdigest():
                    return "UA candidate beda dari UA akun kini, enrollment ditolak."
                pin=dict(cand); pin["sumber"]="enrollment"; pin.pop("auto_trust",None); pin.pop("requires_engine_cas",None)
                pin["ua_pin"]=_ua; pin["ua_sha256"]=hashlib.sha256(_ua.encode()).hexdigest()
                pin["seed_sha256"]=hashlib.sha256("\0".join(("steel-fingerprint-v2",key_id,pid,_ua)).encode()).hexdigest()
                pin["profile_id"]=pid; pin["steel_key_id"]=key_id; pin["pin_key"]=pid
                a.setdefault("steel_profiles",{})[key_id]=pid
                a["steel_profile_id"]=pid; a["steel_profile_key_id"]=key_id
                a.setdefault("ua_profiles",{})[key_id]=_ua
                a.setdefault("fingerprint_profiles",{})[pid]=pin
                a["fingerprint_profiles"].pop(key_id,None)
                a["fingerprint_pin"]=None; a["device_pin"]=None
                a["fingerprint_enrollment_candidate"]=None; a["fingerprint_enrollment_at"]=time.time()
                if not self.store.save():
                    a.update(snap); return "State gagal disimpan (fail-closed), enrollment di-rollback."
                return f"[{nama}] enrollment disetujui: pin {pin['model']} terikat profile key ini."
        except ValueError as e:
            return str(e)
    def _steel_rotasi(self, a, action, fn):
        """Jalankan fn(api_key). Rotasi key HANYA kalau create session
        terbukti gagal tanpa session (402/401/429 create): session
        yang sudah terbuat / release_unknown / 403 tidak dirotasi
        (canary tepat 1 session, orphan tidak dobel). Maks
        STEEL_ROTASI_MAX key, deadline + plafon biaya per panggilan."""
        self._ensure_runtime(); dicoba=set()
        _mulai=time.time(); _biaya=0.0
        while True:
            if len(dicoba)>=STEEL_ROTASI_MAX or time.time()-_mulai>STEEL_ROTASI_DEADLINE or _biaya>=STEEL_CALL_BUDGET_USD:
                return {"status":"macet","profile_id":"",
                        "user_agent":account_user_agent(a,self.store.settings),
                        "info":"rotasi Steel mencapai batas maksimum key/deadline/budget per panggilan"}
            lease=uuid.uuid4().hex[:16]
            with self.store.lock:
                row=pick_key(self.store.settings, exclude=dicoba)
                if row:
                    row.setdefault("in_use_leases",{})[lease]=time.time()+KEY_LEASE_TTL
                    row["in_use"]=len(row["in_use_leases"])
                    if not self.store.save():
                        row["in_use_leases"].pop(lease,None); row=None
                    elif not any(r is row for r in ensure_key_pool(self.store.settings)):
                        # Row detached sesudah save-merge: lease yatim,
                        # batal sebelum session (key bisa dihapus).
                        row=None; continue
                    else:
                        # CAS lintas proses: save me-merge lease disk;
                        # kalau lease kita di luar cap, kalah -> lepas
                        # dan coba key lain, bukan dobel concurrency.
                        _leases=sorted(((_finite(v),k) for k,v in (row.get("in_use_leases") or {}).items() if _finite(v)>time.time()))
                        if len(_leases)>STEEL_PER_KEY_CAP and lease not in [k for _v,k in _leases[:STEEL_PER_KEY_CAP]]:
                            dicoba.add(row["id"]); self._lepas_lease_key(row,lease); row=None; continue
            if not row:
                return {"status": "macet", "profile_id": "",
                        "user_agent":account_user_agent(a,self.store.settings),
                        "info": "Semua API key Steel di stok habis/cooldown. "
                                "Tambah key baru di Setting > Stok API Key Steel."}
            dicoba.add(row["id"])
            # Legacy terikat key dimigrasi; legacy tanpa ikatan tidak dipakai.
            if a.get("steel_profile_id") and a.get("steel_profile_key_id") and not (a.get("steel_profiles") or {}).get(a["steel_profile_key_id"]):
                a.setdefault("steel_profiles",{})[a["steel_profile_key_id"]]=a["steel_profile_id"]
            a["_steel_key_id"]=row["id"]
            # Snapshot UA per-key: pin key ini, bukan snapshot key
            # sebelumnya (rotasi wajib hitung ulang).
            a.pop("_ua_snapshot",None)
            a["_ua_snapshot"]=account_user_agent(a,self.store.settings)
            def _batal(info):
                self._lepas_lease_key(row,lease); a.pop("_steel_key_id",None)
                return {"status":"macet","info":info,"profile_id":"",
                        "user_agent":account_user_agent(a,self.store.settings)}
            # Profile uniqueness SEBELUM session: profile akun ini
            # tidak boleh diklaim akun lain (key mana pun/legacy).
            _mine=_profile_ids(a)
            _dup_awal=next((x for x in self.store.accounts if x is not a and _mine & _profile_ids(x)),None)
            if _dup_awal is not None:
                h=_batal(f"karantina: profile Steel sama dengan akun {_dup_awal['nama']}, session tidak dibuat")
                h["quarantine"]="profile_mismatch"; return h
            # Bukti egress wajib: IP+negara dari tes proxy snapshot+salt ini.
            _proof=a.get("_egress_proof") if isinstance(a.get("_egress_proof"),dict) else {}
            _snap=a.get("_proxy_snapshot") if isinstance(a.get("_proxy_snapshot"),dict) else self.store.settings
            if not egress_proof_ok(a,_snap):
                return _batal("bukti egress proxy (IP/negara snapshot) tidak ada/basi, session tidak dibuat")
            _lain_ip=next((x for x in self.store.accounts if x["nama"]!=a["nama"] and proxy_ip_cache(x)==_proof["ip"]),None)
            if _lain_ip is not None:
                return _batal(f"IP egress sama dengan akun {_lain_ip['nama']}, session ditahan")
            if len(dicoba)>1:
                if self._reserve_attempt(a,bypass_jeda=True,_rotasi=True) is None:
                    return _batal("attempt budget penuh sebelum rotasi key")
            slot=self._ambil_slot_steel(a)
            if not slot:
                return _batal("semaphore Steel penuh/dihentikan sebelum session")
            btok=uuid.uuid4().hex[:12]; _hb_stop=threading.Event()
            def _lease_hb():
                while not _hb_stop.wait(60):
                    with self.store.lock:
                        if lease not in (row.get("in_use_leases") or {}): return
                        row["in_use_leases"][lease]=time.time()+KEY_LEASE_TTL
                        self.store.save()
            threading.Thread(target=_lease_hb,daemon=True).start()
            try:
                with self.store.lock:
                    self.store.settings.setdefault("steel_budget_reserved",{})[btok]={"amount":0.15,"time":time.time()}
                    _bok=self.store.save()
                if not _bok:
                    return _batal("reservasi budget gagal disimpan (fail-closed)")
                if biaya_summary(self.store).get("budget_stop"):
                    return _batal("budget Steel habis sebelum session")
                # Gate tepat sebelum buat session + debit per request
                # Steel (create session), lalu gate lagi sesudah debit.
                if a.get("_stop_check") and not a["_stop_check"]():
                    return _batal("dihentikan sebelum buat session Steel")
                if len(slot)>3 and slot[3].is_set():
                    return _batal("slot Steel hilang sebelum session (owner lain)")
                if not self._debit_external(a,"steel_session",_fleet_only=True):
                    return _batal("attempt budget penuh sebelum session Steel")
                if a.get("_stop_check") and not a["_stop_check"]():
                    return _batal("dihentikan sebelum buat session Steel")
                _cur=self.store.find(a["nama"])
                _tomb=(self.store.deleted or {}).get(a["nama"]) or next(((self.store.deleted or {}).get(k) for k in identity_keys(a) if (self.store.deleted or {}).get(k)),None)
                if (_cur is not None and _cur is not a) or (_cur is None and isinstance(_tomb,dict) and _finite(_tomb.get("deleted_at"))>_finite(a.get("restored_at"))):
                    return _batal("akun terhapus/diganti sebelum session Steel")
                if not self._canary_consume(a):
                    return _batal("canary sudah 1 session")
                if a.get("_stop_check") and not a["_stop_check"]():
                    return _batal("dihentikan sebelum buat session Steel")
                try:
                    hasil=fn(row["key"])
                    if not isinstance(hasil,dict): hasil={"status":"macet","info":"hasil Steel bukan objek"}
                except Exception as e:
                    hasil={"status":"macet","info":f"exception Steel {type(e).__name__}",
                           "release_unknown":True,"clicked":bool(a.get("_click_attempted"))}
                hasil["user_agent"]=account_user_agent(a,self.store.settings)
                if hasil.get("status")=="ok" and not (hasil.get("login_verified") is True and hasil.get("ua_match") is True and hasil.get("egress_verified") is True):
                    hasil["status"]="uncertain" if hasil.get("clicked") else "macet"
                    hasil["uncertain"]=bool(hasil.get("clicked"))
                    hasil["info"]=(str(hasil.get("info") or "")+" (gate ok engine gagal: login/UA/egress belum lengkap)")[:240]
                if len(slot)>3 and slot[3].is_set() and hasil.get("session_id"):
                    hasil["quarantine"]=hasil.get("quarantine") or "release_unknown"
                    hasil["release_unknown"]=True
                _biaya+=_finite(hasil.get("cost_usd"))
                # 403/profile/UA mismatch = karantina, bukan rotasi/retry.
                # Info 403 saat create gagal juga karantina walau field
                # status hilang (fail-closed, tidak rotasi key).
                if int(_finite(hasil.get("steel_http_status")))==403 or int(_finite(hasil.get("release_http_status")))==403 or (
                        hasil.get("steel_create_failed") and re.search(
                            r"\b403\b|forbidden",str(hasil.get("info") or ""),re.I)):
                    hasil["quarantine"]="steel_403"
                if (hasil.get("profile_mismatch") or hasil.get("profile_missing")) \
                        and not hasil.get("steel_create_failed"):
                    # Create gagal definitif (402/401/429, tanpa
                    # session) memang tidak mengembalikan profile:
                    # profile_missing di situ bukan mismatch dan
                    # tidak boleh memblokir rotasi key (Yus 09:28).
                    hasil["quarantine"]="profile_mismatch"
                if hasil.get("ua_match") is False and hasil.get("session_id"):
                    hasil["quarantine"]=hasil.get("quarantine") or "ua_mismatch"
                if hasil.get("release_unknown") or hasil.get("orphan_possible"):
                    hasil["release_unknown"]=True
                    hasil["quarantine"]=hasil.get("quarantine") or "release_unknown"
                # CAS bind (first-bind returned_profile_id maupun
                # verified profile_id): semua bukti + slot kosong +
                # tidak diklaim akun lain + save atomik, else tolak.
                # Enrollment candidate: simpan audit-only dulu (tidak
                # bind profile/pin, tidak auto-trust).
                if isinstance(hasil.get("fingerprint_enrollment_candidate"),dict):
                    self._simpan_enrollment_candidate(a,row["id"],hasil)
                if (hasil.get("returned_profile_id") or hasil.get("profile_id")):
                    _cas_flag=bool(hasil.get("profile_requires_engine_cas") is True
                                   or hasil.get("profile_bind_allowed") is True)
                    if not self._bind_profile_cas(a,row["id"],hasil) and (_cas_flag or hasil.get("status")=="ok"):
                        if hasil.get("status")=="ok":
                            hasil["status"]="uncertain" if hasil.get("clicked") else "macet"
                            hasil["uncertain"]=bool(hasil.get("clicked"))
                        hasil["quarantine"]=hasil.get("quarantine") or "profile_mismatch"
                        self.store.log(f"[{a['nama']}] CAS bind profile Steel ditolak (flag/bukti/slot/klaim/save), karantina.","error",account=a["nama"])
                try:
                    self._record_usage(row, a, hasil, action)
                except Exception:
                    pass  # usage gagal tidak boleh bocorkan reservasi (finally)
                kind=hasil.get("key_error") or (
                    classify_key_error(hasil.get("info"))
                    if hasil.get("steel_create_failed") else "")
                # Rotasi hanya create gagal terbukti tanpa session/orphan/403.
                _boleh_rotasi=bool(kind and hasil.get("steel_create_failed")
                    and not hasil.get("session_id") and not hasil.get("release_unknown")
                    and not hasil.get("orphan_possible")
                    and not hasil.get("quarantine") and not hasil.get("clicked"))
                if kind:
                    mark_key_error(self.store.settings, row["id"], kind, hasil.get("info") or "")
                    self.store.save()
                if not _boleh_rotasi:
                    return hasil
                sisa=sum(1 for k in public_keys(self.store.settings)
                         if k["enabled"] and k["status"]=="sehat")
                self.store.log(
                    f"API key Steel {row.get('label') or ''} {mask_key(row['key'])} "
                    f"{'HABIS' if kind!='cooldown' else 'rate-limit, cooldown 15 menit'}; "
                    f"rotasi ke key berikutnya (stok sehat tersisa {sisa}).","biaya")
            finally:
                _hb_stop.set()
                self._lepas_slot_steel(slot)
                self._lepas_budget_reservasi(btok)
                self._lepas_lease_key(row,lease)
                a.pop("_steel_key_id",None)

    def _jalankan_steel(self, a, action, fn, proxy_sudah_dites=False, stop=None, gen=None, attempt_token=None, stagger=False):
        """Tes proxy -> session Steel. Retry ganti IP maks 1x, hanya
        proxy_failed/blank tanpa klik, bukan canary/probe/karantina/
        release_unknown (session orphan tidak didobel). Snapshot
        proxy immutable: snapshot tugas yang sudah ada tidak ditimpa
        settings live; proxy berubah di tengah tugas = batal
        (password lama tidak dikirim ke host/port/user baru)."""
        hasil=None; _buang_pin_global(a)
        if biaya_summary(self.store).get("budget_stop"):
            return {"status":"macet","info":"budget/sisa kredit Steel habis, session ditahan","profile_id":""}
        with self.store.lock:
            if not isinstance(a.get("_proxy_snapshot"),dict):
                a["_proxy_snapshot"]={k:self.store.settings.get(k) for k in ("proxy_on","proxy_host","proxy_port","proxy_user","proxy_pass")}
                a["_proxy_salt_snapshot"]=int(a.get("proxy_salt") or 0)
                a["_ua_setting_snapshot"]=user_agent_setting(self.store.settings)
            _snap=a["_proxy_snapshot"]
            _live={k:self.store.settings.get(k) for k in ("proxy_on","proxy_host","proxy_port","proxy_user","proxy_pass")}
            if (_proxy_host_port(_snap)!=_proxy_host_port(_live)
                    or bool(_snap.get("proxy_on"))!=bool(_live.get("proxy_on"))
                    or _clean(_snap.get("proxy_user"))!=_clean(_live.get("proxy_user"))
                    or str(_snap.get("proxy_pass") or "")!=str(_live.get("proxy_pass") or "")
                    or ("_ua_setting_snapshot" in a and a.get("_ua_setting_snapshot")!=user_agent_setting(self.store.settings))):
                a.pop("_proxy_snapshot",None); a.pop("_proxy_salt_snapshot",None)
                self._release_canary_reservation(a)
                return {"status":"macet","profile_id":"","proxy_failed":True,
                        "info":"proxy/UA berubah di tengah tugas, session dibatalkan sebelum claim/session berikutnya"}
        a.pop("_ua_snapshot",None)  # snapshot dihitung per-key di rotasi
        a.pop("_click_attempted",None)
        if not a.get("user_agent"): a["user_agent"]=account_user_agent(a,self.store.settings)
        a["_stop_check"]=lambda: self._alive(a["nama"],stop,gen) and not (a.get("_lock_lost") is not None and a["_lock_lost"].is_set()) and self._gate(a["nama"])
        _mulai=time.time()
        try:
         for percobaan in range(2):
            if time.time()-_mulai>STEEL_ROTASI_DEADLINE:
                return {"status":"macet","info":"deadline total Steel per panggilan habis","profile_id":""}
            if not a["_stop_check"]():
                self._release_canary_reservation(a)
                return {"status":"macet","info":"dihentikan circuit/stop sebelum session","profile_id":"","user_agent":a.get("_ua_snapshot") or account_user_agent(a,self.store.settings)}
            _tunggu=self._reserve_stagger()
            if _tunggu is None:
                self._release_canary_reservation(a)
                return {"status":"macet","info":"stagger lock gagal (fail-closed)","profile_id":""}
            if _tunggu>0:
                if stop is not None:
                    if stop.wait(_tunggu): self._release_canary_reservation(a); return {"status":"macet","info":"dihentikan saat stagger","profile_id":""}
                else: time.sleep(_tunggu)
            if percobaan>0 or attempt_token is None:
                tok=self._reserve_attempt(a,bypass_jeda=True)
                if tok is None:
                    return {"status":"macet","info":"attempt budget penuh sebelum session Steel","profile_id":"","user_agent":a.get("_ua_snapshot") or account_user_agent(a,self.store.settings)}
            else: tok=attempt_token
            a["_attempt_token"]=tok
            if percobaan==0 and attempt_token is None: a["_debit_count"]=0  # cap per tugas, bukan per retry
            if not (proxy_sudah_dites and percobaan==0 and a.get("_egress_proof")):
                ok,_ip,info=self.test_proxy(a)
                if not ok:
                    self._release_canary_reservation(a)
                    return {"status":"macet","profile_id":"","proxy_failed":True,
                            "info":f"proxy gagal sebelum session: {info}"}
            hasil=self._steel_rotasi(a,action,fn)
            if not hasil.get("session_id") and not hasil.get("release_unknown") and not hasil.get("orphan_possible") and (hasil.get("steel_create_failed") or "budget" in str(hasil.get("info") or "") or "semaphore" in str(hasil.get("info") or "") or "dihentikan" in str(hasil.get("info") or "") or "bukti egress" in str(hasil.get("info") or "") or "IP egress sama" in str(hasil.get("info") or "")):
                self._release_canary_reservation(a)
            retryable=(not hasil.get("orphan_possible") and (hasil.get("proxy_failed") or hasil.get("status")=="blank_render")
                and hasil.get("clicked") is False
                and hasil.get("uncertain") is False
                and hasil.get("status") != "uncertain"
                and not hasil.get("release_unknown") and not hasil.get("quarantine")
                and not a.get("feedback_probe") and not self._is_canary(a))
            if not retryable:
                return hasil
            if percobaan<1:
                now=time.time(); rot=[t for t in a.get("proxy_rotations") or [] if now-t<86400]
                if len(rot)>=3: return hasil
                rot.append(now); a["proxy_rotations"]=rot
                self._bump_proxy_salt(a); a["_proxy_salt_snapshot"]=int(a.get("proxy_salt") or 0)
                a.pop("_egress_proof",None)
                self.store.save()
                self.store.log(
                    f"[{a['nama']}] proxy failed di session Steel "
                    f"({str(hasil.get('info') or '')[:100]}), ganti IP lalu ulangi.",
                    "error",steel_session_id=hasil.get("session_id") or "",account=a["nama"])
         if hasil is not None: hasil["user_agent"]=a.get("_ua_snapshot")
         return hasil
        except Exception as e:
            self._release_canary_reservation(a)
            return {"status":"macet","info":f"exception jalankan Steel {type(e).__name__}","profile_id":"","release_unknown":True,"quarantine":"release_unknown"}
        finally:
            a.pop("_ua_snapshot",None); a.pop("_stop_check",None)
            if attempt_token is None:
                a.pop("_attempt_token",None); a.pop("_debit_count",None)
            else:
                # Token milik pemanggil (_satu_tugas): api-check/WD
                # sesudah klik tetap 1 tugas, bukan standalone.
                a["_attempt_token"]=attempt_token
            a.pop("_proxy_salt_snapshot",None); a.pop("_proxy_snapshot",None); a.pop("_canary_active",None); a.pop("_canary_reserved_token",None); a.pop("_egress_proof",None)

    def _catat_incident(self, a, hasil):
        if hasil not in ("suspend","feedback","rate_limit","please_wait",
                         "steel_403","profile_mismatch","ua_mismatch","release_unknown"):
            return
        now = time.time()
        with self.store.lock:
            if any(i.get("account")==a["nama"] and i.get("kind")==hasil and now-float(i.get("time") or 0)<60 for i in self.store.incidents if isinstance(i,dict)):
                if self.store.settings.get("canary_nama")==a["nama"]:
                    self.store.settings["canary_failed"]=True; self.store.settings["canary_updated_at"]=time.time(); self.store.save()
                return  # incident dobel tidak dihitung, canary_failed tetap
            self.store.incidents.append(
                {"time": int(now), "kind": hasil, "account": a["nama"]})
            self.store.incidents = [i for i in self.store.incidents
                                    if now - i["time"] < 86400]
            if self.store.settings.get("canary_nama")==a["nama"]:
                self.store.settings["canary_failed"]=True; self.store.settings["canary_updated_at"]=time.time()
            cluster = [i for i in self.store.incidents if now - i["time"] < 3600]
            if len({i.get("account") for i in cluster}) >= 3:
                self.store.settings["circuit_until"]=now+CIRCUIT_REST
                if len({i.get("account") for i in cluster})==3:
                    self.store.log(f"CIRCUIT BREAKER AKTIF: {len(cluster)} suspend/feedback/429 dalam 1 jam, fleet ditahan 6 jam, hanya 1 canary manual.","sistem")
            self.store.save()

    def _parkir(self, a, hasil, info, steel_session_id=""):
        self._catat_incident(a, hasil)
        now = time.time()
        if hasil == "feedback":
            a["feedback_count"] = int(a.get("feedback_count") or 0) + 1; a["feedback_probe"]=False
            cd = feedback_cooldown(a["feedback_count"], info)
            a["feedback_until"] = now + cd
            a["feedback_info"] = str(info)[:200]
            self.store.log(f"[{a['nama']}] FEEDBACK, berhenti total "
                           f"{cd // 3600} jam lalu recheck 1x. {info[:120]}",
                           steel_session_id=steel_session_id,
                           account=a["nama"])
        elif hasil == "suspend":
            a["feedback_probe"]=False
            a["suspend_recheck_at"] = now + SUSPEND_RECHECK  # 48j, manual-only
            a["suspend_info"] = str(info)[:200]
            self.store.log(f"[{a['nama']}] SUSPEND, berhenti total, "
                           f"istirahat 48 jam, pulihkan manual. {info[:120]}",
                           steel_session_id=steel_session_id,
                           account=a["nama"])
        elif hasil == "rate_limit":
            a["rest_until"] = now + RATE_LIMIT_REST
            a["rest_info"] = "429 Too Many Requests (bukan suspend)"
            self.store.log(f"[{a['nama']}] 429, istirahat 6 jam (bukan suspend).",
                           steel_session_id=steel_session_id,
                           account=a["nama"])
        elif hasil == "please_wait":
            a["please_wait_count"]=int(a.get("please_wait_count") or 0)+1
            tunggu=min(6*3600,PLEASE_WAIT_REST*(2**(a["please_wait_count"]-1)))
            a["rest_until"] = now + tunggu
            a["rest_info"] = "Please wait a few minutes"
            self.store.log(f"[{a['nama']}] PLEASE WAIT, istirahat {tunggu//3600} jam. "
                           f"{str(info)[:120]}",
                           steel_session_id=steel_session_id,
                           account=a["nama"])
        elif hasil in ("steel_403","profile_mismatch","ua_mismatch","release_unknown"):
            a["rest_until"]=now+QUARANTINE_REST
            a["rest_info"]=f"karantina {hasil}: cek manual, tidak claim ulang otomatis"
            a["feedback_probe"]=False
            self.store.log(f"[{a['nama']}] KARANTINA {hasil} 24 jam, incident tercatat, tidak claim ulang. {str(info)[:120]}",
                           steel_session_id=steel_session_id,account=a["nama"])
        elif hasil in ("blank_render","uncertain"):
            a["rest_until"]=now+3600; a["rest_info"]=hasil
            self.store.log(f"[{a['nama']}] {hasil.upper()}, istirahat 1 jam, tidak retry klik.",steel_session_id=steel_session_id,account=a["nama"])
        elif hasil == "login":
            a["sesi_mati"] = True; a["feedback_probe"]=False
            self.store.log(f"[{a['nama']}] SESI MATI, perbaiki sessionid "
                           "lewat Tambah/Perbaiki Akun.",
                           steel_session_id=steel_session_id,
                           account=a["nama"])
        self.store.save()

    def _worker(self, a, stop, manual=False, gen=None):
        nama = a["nama"]
        try:
            while not stop.is_set():
                if not self._alive(nama,stop,gen) or not self._gate(nama,manual):
                    self._set_status(nama,"berhenti","circuit/canary/stop generation"); break
                s = self.store.settings
                now = time.time()
                # Rest/sesi mati dicek SEBELUM recheck suspend/feedback:
                # health-check Steel tidak membuka akun lagi rest.
                if (a.get("rest_until") or 0) > now:
                    self._set_status(nama, "istirahat", a.get("rest_info") or "")
                    if not self._sleep(min(60, a["rest_until"] - now), stop):
                        break
                    continue
                if a.get("sesi_mati"):
                    self._set_status(nama, "SESI MATI", "perbaiki sessionid")
                    break
                # Parkir: berhenti total, tidak claim, tidak follow.
                if a.get("suspend_recheck_at"):
                    if not manual or now < a["suspend_recheck_at"]:
                        self._set_status(nama, "SUSPEND", a.get("suspend_info") or "manual-only 48 jam")
                        break
                    if not self._recheck_suspend(a, stop, gen): break
                    manual=False
                _sanitize_probe(a,now)
                if (a.get("feedback_until") or 0) > now or (a.get("feedback_count") and not a.get("feedback_probe")):
                    if not manual or (a.get("feedback_until") or 0) > now:
                        self._set_status(nama, "FEEDBACK", a.get("feedback_info") or "manual recheck sesudah cooldown")
                        break
                    if not self._recheck_suspend(a, stop, gen): break
                    manual=False
                if (a.get("rest_until") or 0) > now:
                    self._set_status(nama, "istirahat", a.get("rest_info") or "")
                    if not self._sleep(min(60, a["rest_until"] - now), stop):
                        break
                    continue
                if a.get("sesi_mati"):
                    self._set_status(nama, "SESI MATI", "perbaiki sessionid")
                    break
                state, tunggu = cap_wait(a.get("history"), now,
                                         s["max_jam"], s["max_hari"])
                if state != "ok":
                    self._set_status(nama, f"cap {state}",
                                     f"{s['max_jam']}/jam {s['max_hari']}/hari penuh")
                    if not self._sleep(min(300, tunggu), stop):
                        break
                    continue
                jeda = jeda_wait(a.get("last_action") or 0, now, s["jeda_menit"])
                if jeda > 0:
                    self._set_status(nama, "jeda", f"jeda {s['jeda_menit']} menit")
                    if not self._sleep(min(60, jeda), stop):
                        break
                    continue
                fleet_jam = sum(1 for x in self.store.accounts
                                for t in x.get("attempt_history") or []
                                if now - t < 3600)
                if fleet_jam >= int(s.get("fleet_attempt_jam") or 30):
                    self._set_status(nama, "attempt budget fleet",
                                     f"{fleet_jam} attempt/jam, istirahat")
                    if not self._sleep(300, stop):
                        break
                    continue
                if not self._satu_tugas(a, stop, gen):
                    if not self._sleep(60, stop):
                        break
        finally:
            with self.lock:
                if self.running.get(nama) is stop:
                    del self.running[nama]
            if (self.status.get(nama) or {}).get("status") not in (
                    "FEEDBACK", "SUSPEND", "SESI MATI"):
                self._set_status(nama, "berhenti", "")

    def _recheck_suspend(self, a, stop, gen=None):
        """Recheck suspend tiap 1 jam: buka IG di Steel, klasifikasi.
        True = bersih, boleh kerja. False = masih suspend/error."""
        import steel_browser
        self._set_status(a["nama"], "recheck suspend", "")
        if not self._gate(a["nama"],True) or not self._alive(a["nama"],stop,gen): return False
        _tg=self._reserve_stagger()
        if _tg is None: return False
        if _tg>0 and stop.wait(_tg): return False
        lock=self._ambil_lock_akun(a["nama"])
        if not lock: return False
        try:
            hasil = self._jalankan_steel(a, "health", lambda k:
                steel_browser.health_check(k, a, self.store.settings), stop=stop, gen=gen, stagger=True)
        finally: self._lepas_lock_akun(lock)
        if hasil.get("quarantine"):
            self._parkir(a,hasil["quarantine"],hasil.get("info") or "",hasil.get("session_id") or "")
            return False
        if hasil["status"] == "ok" and not (hasil.get("login_verified") is True and hasil.get("ua_match") is True and hasil.get("egress_verified") is True):
            hasil={"status":"macet","info":"health ok tanpa bukti login+UA+egress lengkap, parkir dipertahankan","session_id":hasil.get("session_id") or ""}
        if hasil["status"] == "ok":
            if a.get("feedback_count") and not a.get("suspend_recheck_at"):
                # Health bersih != probe aksi pelaku: count dipertahankan,
                # 1 aksi sukses berikutnya baru reset (eskalasi tetap).
                a["feedback_until"]=0; a["feedback_probe"]=True
            else:
                a["suspend_recheck_at"] = 0; a["suspend_info"] = ""
                a["feedback_until"]=a["feedback_count"]=0; a["feedback_info"]=""; a["feedback_probe"]=False
            self.store.save()
            self.store.log(f"[{a['nama']}] recheck BERSIH{' (probe feedback)' if a.get('feedback_probe') else ''}, jalan lagi.",
                           steel_session_id=hasil.get("session_id") or "",
                           account=a["nama"])
            return True
        if hasil["status"] in ("suspend", "feedback", "login"):
            self._parkir(a, hasil["status"], hasil.get("info") or "",
                         hasil.get("session_id") or "")
        elif hasil["status"] in ("rate_limit","please_wait"):
            self._parkir(a, hasil["status"], hasil.get("info") or "", hasil.get("session_id") or "")
            if a.get("feedback_count") and not a.get("suspend_recheck_at"):
                a["feedback_until"]=max(_finite(a.get("feedback_until")),_finite(a.get("rest_until"))); self.store.save()
        else:
            # Gagal non-IG (proxy/blank/budget/macet) jangan hukum 48 jam.
            non_ig = hasil.get("proxy_failed") or hasil["status"] in ("blank_render","macet","uncertain","rate_limit","please_wait")
            tunggu = 600 if non_ig else SUSPEND_RECHECK
            if a.get("feedback_count") and not a.get("suspend_recheck_at"): a["feedback_until"]=time.time()+tunggu
            elif non_ig and (a.get("suspend_recheck_at") or 0)>time.time(): pass
            else: a["suspend_recheck_at"] = time.time() + tunggu
            self.store.save()
            self.store.log(f"[{a['nama']}] recheck suspend belum bersih "
                           f"({hasil['status']}), coba "
                           f"{'10 menit' if tunggu == 600 else '48 jam/manual'} lagi.",
                           steel_session_id=hasil.get("session_id") or "",
                           account=a["nama"])
        return False

    def _attempt_file_lock(self):
        import contextlib
        @contextlib.contextmanager
        def cm():
            path=os.path.join(self.store.dir,"attempt.lock"); fd=os.open(path,os.O_CREAT|os.O_RDWR,0o600)
            try:
                if not _flock_timeout(fd,10): raise TimeoutError("attempt lock timeout")
                yield
            finally: fcntl.flock(fd,fcntl.LOCK_UN); os.close(fd)
        return cm()
    def _reload_attempts(self):
        """Reload rem/tombstone dari disk. False = state disk ada tapi
        rusak/tidak valid: pemanggil fail-closed, jangan pakai memory
        basi untuk claim/WD/session."""
        try:
            data=json.loads(pathlib.Path(self.store.path).read_text(encoding="utf-8"))
            if not self.store._valid_state(data):
                self._reload_gagal=True; return False
            ds=data.get("settings") or {}; s=self.store.settings
            for k in ("circuit_until",): s[k]=max(_finite(s.get(k)),_finite(ds.get(k)))
            # Canary CAS canary_updated_at: canary baru tidak warisi
            # attempts/failed lama, decrement/release efektif.
            if _finite(ds.get("canary_updated_at"))>_finite(s.get("canary_updated_at")):
                for k in ("canary_nama","canary_until","canary_attempts","canary_failed","canary_reserved","canary_reserved_at","canary_released_at","canary_updated_at","canary_reserved_token"):
                    s[k]=copy.deepcopy(ds.get(k))
            elif _finite(ds.get("canary_updated_at"))==_finite(s.get("canary_updated_at")):
                if _finite(ds.get("canary_until"))>_finite(s.get("canary_until")):
                    s["canary_nama"]=canon_name(ds.get("canary_nama")); s["canary_until"]=_finite(ds.get("canary_until"))
                elif canon_name(ds.get("canary_nama"))==canon_name(s.get("canary_nama")):
                    s["canary_attempts"]=max(int(_finite(s.get("canary_attempts"))),int(_finite(ds.get("canary_attempts"))))
                    s["canary_failed"]=bool(s.get("canary_failed") or ds.get("canary_failed"))
                _res_l=_finite(s.get("canary_reserved_at")); _res_d=_finite(ds.get("canary_reserved_at"))
                _res=max(_res_l,_res_d)
                _rel=max(_finite(s.get("canary_released_at")),_finite(ds.get("canary_released_at")))
                s["canary_reserved_at"],s["canary_released_at"]=_res,_rel
                s["canary_reserved"]=bool(_res>_rel and (s.get("canary_reserved") or ds.get("canary_reserved")))
                s["canary_reserved_token"]=(str(ds.get("canary_reserved_token") or "") if _res_d>_res_l else str(s.get("canary_reserved_token") or "")) if s["canary_reserved"] else ""
            _fs=max(_finite(s.get("fleet_stopped_at")),_finite(ds.get("fleet_stopped_at")))
            _ft=max(_finite(s.get("fleet_started_at")),_finite(ds.get("fleet_started_at")))
            s["fleet_stopped_at"],s["fleet_started_at"]=_fs,_ft
            s["fleet_stopped"]=bool(_fs>=_ft) if (_fs or _ft) else bool(s.get("fleet_stopped") or ds.get("fleet_stopped"))
            for k in ("max_jam","max_hari","fleet_attempt_jam","fleet_attempt_hari","paralel"):
                if k in ds: s[k]=min(int(_finite(s.get(k),999)),int(_finite(ds.get(k),999))) or s.get(k)
            if "jeda_menit" in ds: s["jeda_menit"]=max(int(_finite(s.get("jeda_menit"))),int(_finite(ds.get("jeda_menit"))))
            if "stagger_detik" in ds: s["stagger_detik"]=max(int(_finite(s.get("stagger_detik"))),int(_finite(ds.get("stagger_detik"))))
            s["fleet_external_history"]=sorted(set((s.get("fleet_external_history") or [])+(ds.get("fleet_external_history") or [])))[-1000:]
            for row in data.get("accounts") or []:
                if not isinstance(row,dict): continue
                a=self.store.find(row.get("nama"))
                if a: merge_restrictive(a,row)
            # Tombstone disk menghapus akun lokal (gate/WD tidak
            # memakai dict lama akun terhapus proses lain).
            for _k,_v in (data.get("deleted") or {}).items():
                if not isinstance(_v,dict) or not (0<_finite(_v.get("deleted_at"))<=time.time()+300): continue
                _k=tombstone_key(_k)
                if not _k: continue
                _v=sanitize_tombstone(_v)
                if _k in self.store.deleted:
                    _da=max(_finite(self.store.deleted[_k].get("deleted_at")),_finite(_v.get("deleted_at")))
                    merge_restrictive(self.store.deleted[_k],_v); self.store.deleted[_k]["deleted_at"]=_da
                    self.store.deleted[_k]=sanitize_tombstone(self.store.deleted[_k]); self.store.deleted[_k]["deleted_at"]=_da
                else: self.store.deleted[_k]=_v
            self.store.accounts=[_a for _a in self.store.accounts if not (
                isinstance((self.store.deleted or {}).get(_a["nama"]) or next(((self.store.deleted or {}).get(k) for k in identity_keys(_a) if (self.store.deleted or {}).get(k)),None),dict)
                and _finite(((self.store.deleted or {}).get(_a["nama"]) or next(((self.store.deleted or {}).get(k) for k in identity_keys(_a) if (self.store.deleted or {}).get(k)),{})).get("deleted_at"))>_finite(_a.get("restored_at")))]
            # Orphan resolved proses lain tidak hidup lagi.
            _useen={(u.get("time"),u.get("session_id"),u.get("account")):u for u in self.store.steel_usage if isinstance(u,dict)}
            for u in data.get("steel_usage") or []:
                if not isinstance(u,dict): continue
                _kk=(u.get("time"),u.get("session_id"),u.get("account"))
                if _kk not in _useen: self.store.steel_usage.append(copy.deepcopy(u)); _useen[_kk]=self.store.steel_usage[-1]
                elif u.get("orphan_resolved") and not _useen[_kk].get("orphan_resolved"):
                    _useen[_kk]["orphan_resolved"]=True; _useen[_kk]["orphan_resolved_at"]=_finite(u.get("orphan_resolved_at"))
            normalize_settings(s); self._reload_gagal=False; return True
        except FileNotFoundError:
            if getattr(self.store,"_state_pernah_ada",False) or getattr(self.store,"_disk_hash","") or getattr(self.store,"_snapshot_accounts",None):
                self._reload_gagal=True; return False  # state hilang: fail-closed
            self._reload_gagal=False; return True  # panel baru, belum ada state
        except Exception:
            self._reload_gagal=True; return False
    def _reserve_attempt(self,a,bypass_jeda=False,_rotasi=False):
        """Reservasi atomik lintas proses sebelum claim/session: cap+jeda+fleet jam/hari+per akun jam/hari."""
        self._ensure_runtime()
        try:
         with self.attempt_lock, self._attempt_file_lock():
            if not self._reload_attempts(): return None
            _cur=self.store.find(a["nama"])
            if _cur is None:
                _tomb=(self.store.deleted or {}).get(a["nama"]) or next(((self.store.deleted or {}).get(k) for k in identity_keys(a) if (self.store.deleted or {}).get(k)),None)
                if isinstance(_tomb,dict) and _finite(_tomb.get("deleted_at"))>_finite(a.get("restored_at")):
                    return None  # terhapus: jangan reserve dict lama
            else: a=_cur
            now=time.time(); s=self.store.settings
            state,_=cap_wait(a.get("history"),now,s["max_jam"],s["max_hari"])
            if state!="ok": return None
            if not bypass_jeda and jeda_wait(a.get("last_action") or 0,now,s["jeda_menit"])>0: return None
            fleet_jam=max(sum(1 for x in self.store.accounts for t in x.get("attempt_history") or [] if now-t<3600),
                          len([t for t in s.get("fleet_external_history") or [] if now-t<3600]))
            fleet_hari=max(sum(1 for x in self.store.accounts for t in x.get("attempt_history") or [] if now-t<86400),
                           len([t for t in s.get("fleet_external_history") or [] if now-t<86400]))
            if fleet_jam>=min(FLEET_ATTEMPT_JAM_HARD,int(s.get("fleet_attempt_jam") or 500)): return None
            if fleet_hari>=min(FLEET_ATTEMPT_HARI_HARD,int(s.get("fleet_attempt_hari") or 5000)): return None
            if len([t for t in a.get("attempt_history") or [] if now-t<3600])>=ATTEMPT_PER_AKUN_JAM: return None
            if len([t for t in a.get("attempt_history") or [] if now-t<86400])>=ATTEMPT_PER_AKUN_HARI: return None
            if biaya_summary(self.store,now).get("budget_stop"): return None
            canary=canon_name(self.store.settings.get("canary_nama"))
            _last_action_lama=a.get("last_action")
            if canary and float(self.store.settings.get("canary_until") or 0)>now:
                if canary!=canon_name(a["nama"]) or self.store.settings.get("canary_failed"): return None
                # Rotasi key ke-2 dalam session canary yang sama bukan
                # attempt baru: owner aktif tidak ditolak attempts>=1.
                _owner_rotasi=bool(_rotasi and a.get("_canary_active")
                    and a.get("_canary_active") in (a.get("_canary_reserved_token"),)
                    ) or bool(_rotasi and a.get("_canary_active") and not a.get("_canary_reserved_token"))
                if int(self.store.settings.get("canary_attempts") or 0)>=1 and not _owner_rotasi: return None
                if self.store.settings.get("canary_reserved") and now-_finite(self.store.settings.get("canary_reserved_at"))<CANARY_RESERVE_TTL and not _owner_rotasi: return None
                _ctok=uuid.uuid4().hex
                self.store.settings["canary_reserved"]=True; self.store.settings["canary_reserved_at"]=now; self.store.settings["canary_updated_at"]=now; self.store.settings["canary_reserved_token"]=_ctok; a["_canary_reserved_token"]=_ctok
            elif self._circuit_aktif(now):
                return None
            token=now
            while token in (a.get("attempt_history") or []): token+=0.000001
            a.setdefault("attempt_history",[]).append(token); a["attempt_history"]=[t for t in a["attempt_history"] if now-t<86400]
            a.setdefault("history",[]).append(token); a["last_action"]=now
            if not self.store.save():
                # Rollback reservasi memory: save gagal tidak boleh deadlock canary.
                if token in (a.get("attempt_history") or []): a["attempt_history"].remove(token)
                if token in (a.get("history") or []): a["history"].remove(token)
                a["last_action"]=_last_action_lama
                a.pop("_canary_reserved_token",None)  # settings rollback snapshot
                return None
            return token
        except Exception:
            return None  # flock/state gagal = fail-closed
    def _release_attempt(self,a,token):
        if token is None: return
        self._ensure_runtime()
        with self.attempt_lock, self._attempt_file_lock():
            if not self._reload_attempts(): return
            _cur=self.store.find(a["nama"])
            if _cur is None:
                # Terhapus: hanya lepas reservasi canary milik sendiri.
                _stok=str(self.store.settings.get("canary_reserved_token") or "")
                if a.get("_canary_reserved_token") and a["_canary_reserved_token"]==_stok:
                    self.store.settings["canary_reserved"]=False; self.store.settings["canary_reserved_token"]=""
                    self.store.settings["canary_released_at"]=time.time(); self.store.settings["canary_updated_at"]=time.time(); self.store.save()
                return
            a=_cur
            _snap={k:copy.deepcopy(a.get(k)) for k in ("attempt_history","history","attempt_released")}
            for k in ("attempt_history","history"):
                if token in (a.get(k) or []): a[k].remove(token)
            # Tombstone release: merge union proses lain tidak menghidupkan lagi.
            a["attempt_released"]=sorted(set((a.get("attempt_released") or [])+[token]))[-1000:]
            _stok=str(self.store.settings.get("canary_reserved_token") or "")
            if canon_name(self.store.settings.get("canary_nama"))==canon_name(a["nama"]) and int(self.store.settings.get("canary_attempts") or 0)<1 and a.get("_canary_reserved_token") and a["_canary_reserved_token"]==_stok:
                self.store.settings["canary_reserved"]=False; self.store.settings["canary_reserved_token"]=""; self.store.settings["canary_released_at"]=time.time(); self.store.settings["canary_updated_at"]=time.time(); a.pop("_canary_reserved_token",None)
            if not self.store.save():
                a.update(_snap)  # rollback release yang gagal persist
    def _prune_queue(self,a):
        now=time.time()
        def _ts(v):
            try:
                x=float(v); return x if x==x and abs(x)!=float("inf") else 0.0
            except Exception: return 0.0
        a["blocked_tasks"]={str(k):_ts(v) for k,v in (a.get("blocked_tasks") or {}).items() if _ts(v)>now} if isinstance(a.get("blocked_tasks"),dict) else {}
        ca={str(k):_ts(v) for k,v in (a.get("claimed_at") or {}).items() if _ts(v)>0 and now-_ts(v)<=PENDING_TTL} if isinstance(a.get("claimed_at"),dict) else {}
        a["claimed_at"]=ca
        a["claimed"]=[x for x in (a.get("claimed") or []) if str(x) in ca][-200:]
        qa={str(k):_ts(v) for k,v in (a.get("queue_at") or {}).items() if _ts(v)>0 and now-_ts(v)<=7*86400} if isinstance(a.get("queue_at"),dict) else {}
        for x in a.get("queue") or []:
            qa.setdefault(str(x),now)  # legacy tanpa timestamp: TTL mulai sekarang
        a["queue_at"]=qa
        a["queue"]=[x for x in (a.get("queue") or []) if str(x) in qa][-200:]
    def _clear_pending(self,a,p=None):
        _p=p or valid_pending(a.get("pending_task"))
        if _p:
            a["pending_cleared_at"]=time.time(); a["pending_cleared_id"]=int(_p["id"])
            _m=a.setdefault("pending_cleared_map",{})
            if isinstance(_m,dict):
                _m[str(int(_p["id"]))]=a["pending_cleared_at"]
                a["pending_cleared_map"]={k:v for k,v in sorted(_m.items(),key=lambda x:_finite(x[1]))[-50:]}
        a["pending_task"]=None
    def _satu_tugas(self, a, stop, gen=None):
        """True = ada progres (lanjut loop), False = istirahat 60s."""
        import steel_browser
        nama = a["nama"]; self._prune_queue(a)
        if not self._alive(nama,stop,gen) or not self._gate(nama): return True
        lock_awal=self._ambil_lock_akun(nama)
        if not lock_awal:
            self._set_status(nama,"macet","akun lagi jalan di panel lain (lock anti-dobel)"); return False
        if isinstance(lock_awal,tuple) and len(lock_awal)>3: a["_lock_lost"]=lock_awal[3]
        try: return self._satu_tugas_locked(a,stop,gen)
        finally:
            a.pop("_attempt_token",None); a.pop("_proxy_snapshot",None); a.pop("_proxy_salt_snapshot",None); a.pop("_lock_lost",None)
            self._lepas_lock_akun(lock_awal)
    def _satu_tugas_locked(self,a,stop,gen=None):
        import steel_browser
        nama=a["nama"]
        p=valid_pending(a.get("pending_task")); a["pending_task"]=p
        if p and time.time()-p["claimed_at"]>PENDING_TERMINAL:
            # Jalan keluar terminal: tugas lama diblokir, pending
            # dibersihkan, tidak klik/claim ulang tugas itu.
            a.setdefault("blocked_tasks",{})[str(p["id"])]=time.time()+7*86400
            self._clear_pending(a,p); a["rest_until"]=max(_finite(a.get("rest_until")),time.time()+3600)
            a["rest_info"]="pending >7 hari diselesaikan terminal, tugas diblokir"
            self.store.save(); self.store.log(f"[{nama}] pending tugas {p['id']} >7 hari, terminal diblokir.","error",account=nama)
            return True
        # action_started = klik mungkin sudah terjadi: JANGAN klik ulang,
        # hanya api-check (sama uncertain).
        if p and p["state"] in ("api_check","uncertain","action_started"):
            if p["state"]!="api_check" and time.time()-p["claimed_at"]>PENDING_TTL:
                a["rest_until"]=time.time()+6*3600; a["rest_info"]="pending uncertain lama: eskalasi manual, tidak klik ulang"
                self.store.save(); self.store.log(f"[{nama}] PENDING UNCERTAIN lama tugas {p['id']}, cek manual pr.social.","error",account=nama)
                return True
            ok=self._api_check(a,p["id"],{},stop,gen,safe_resolve=bool(p["state"]=="api_check" and pending_confirmed(p,a)))
            if not ok:
                # Pending uncertain TIDAK hilang karena api-check/gate/stop gagal.
                a["pending_task"]=p; a["rest_until"]=time.time()+600; a["rest_info"]="pending uncertain dipertahankan, tidak klik ulang"
            else:
                self._clear_pending(a,p)
                if p["state"]!="api_check": a["rest_until"]=max(_finite(a.get("rest_until")),time.time()+3600); a["rest_info"]="uncertain/action_started, tidak klik ulang"
            self.store.save(); return True
        resume=p if p and p["state"] in ("claiming","claimed") and time.time()-p["claimed_at"]<=PENDING_TTL else None
        resume_confirmed=pending_confirmed(resume,a)
        if p and not resume:
            ok=self._api_check(a,p["id"],{},stop,gen)
            if ok: self._clear_pending(a,p)
            else: a["pending_task"]=p
            if not ok: a["rest_until"]=time.time()+600; a["rest_info"]="claimed kedaluwarsa, pending dipertahankan"
            self.store.save(); return True
        token=self._reserve_attempt(a)
        a["_attempt_token"]=token
        if token is None:
            self._set_status(nama,"attempt budget","cap/jeda/fleet/per-akun penuh"); return False
        a["_debit_count"]=0
        with self.store.lock:
            a["_proxy_snapshot"]={k:self.store.settings.get(k) for k in ("proxy_on","proxy_host","proxy_port","proxy_user","proxy_pass")}
        a["_proxy_salt_snapshot"]=int(a.get("proxy_salt") or 0)
        ok, _ip, info = self.test_proxy(a)
        if not ok:
            self._release_canary_reservation(a)
            a["rest_until"] = time.time() + 600
            a["rest_info"] = f"proxy gagal: {info}"
            self.store.save()
            self._set_status(nama, "macet", f"proxy gagal: {info}")
            a.pop("_proxy_snapshot",None)  # attempt tetap terhitung (eksternal sudah jalan)
            self.store.log(
                f"[{nama}] PROXY GAGAL sebelum claim ({info}), "
                "istirahat 10 menit. Cek Setting proxy "
                "(DataImpulse: gw.dataimpulse.com port 823).",
                "error", account=nama)
            return True
        try:
            if not a.get("account_id"):
                self.pr.fetch_profile(a)  # debit per request di PrClient
                if not self.store.save(): raise Exception("state gagal disimpan")
            if resume:
                # Bukti claim = claim_confirmed dari POST start ok.
                # Fetch daftar tugas (subset) BUKAN bukti claim dan
                # ketiadaannya bukan uncertain: tidak dipakai.
                # Belum terkonfirmasi -> POST start ulang di bawah
                # untuk bukti server, crash sebelum POST tidak klik.
                tugas_list=[{"row":{"id":resume["id"]},"action":resume["action"]}]
            else:
                tugas_list=self.pr.fetch_tasks(a, self._terlarang(a))
        except Exception as e:
            self._release_canary_reservation(a)
            a.pop("_proxy_snapshot",None); self._set_status(nama, "macet", f"pr.social: {e}"); return False
        if not tugas_list:
            self._release_canary_reservation(a)
            a.pop("_proxy_snapshot",None); self._set_status(nama, "nunggu", "tidak ada tugas tersisa >500"); return False
        for tugas in tugas_list[:3]:
            if stop.is_set():
                a.pop("_proxy_snapshot",None); return True
            row, tid = tugas["row"], tugas["row"].get("id")
            target = resume["target"] if resume else (parse_like_target(row) if tugas["action"] == "like" else follow_target(row))
            with self.lock:
                if tid in self.inflight:
                    continue
                self.inflight[tid] = nama
            try:
                if resume_confirmed:
                    r={}
                else:
                    if not self._alive(nama,stop,gen) or not self._gate(nama): a.pop("_proxy_snapshot",None); return True
                    if not self._pace_submit(a, stop):
                        a.pop("_proxy_snapshot",None); return True
                    if not self._alive(nama,stop,gen) or not self._gate(nama):
                        a.pop("_proxy_snapshot",None); return True
                    a["pending_task"]={"id":tid,"action":tugas["action"],"target":target,
                        "claimed_at":resume["claimed_at"] if resume else time.time(),
                        "state":"claiming","claim_confirmed":False,"click_attempted":False,"fp":credential_fp(a)}
                    if not self.store.save():  # pending WAJIB persisten sebelum POST claim
                        a["pending_task"]=resume; self._release_canary_reservation(a)
                        a.pop("_proxy_snapshot",None); return False
                    if not self._alive(nama,stop,gen) or not self._gate(nama):
                        a.pop("_proxy_snapshot",None); return True
                    try:
                        r = self.pr._post(a, f"/api/tasks/{tid}/start",
                                          {"social_account_id": int(a["account_id"])})
                    except DebitError:
                        a["pending_task"]=resume  # POST terbukti belum dikirim
                        self.store.save(); a.pop("_proxy_snapshot",None); return False
                    except Exception:
                        a["pending_task"]["state"]="uncertain"; a["rest_until"]=max(_finite(a.get("rest_until")),time.time()+3600)
                        a["rest_info"]="claim ambigu, tidak claim/klik ulang"; self.store.save()
                        a.pop("_proxy_snapshot",None); return True
                if not resume_confirmed and not r.get("ok"):
                    kode = r.get("code") or ""
                    if kode in ("SLOTS_TAKEN","ALREADY_CLAIMED"):
                        self._clear_pending(a)
                        a.setdefault("blocked_tasks",{})[str(tid)]=time.time()+3600; self.store.save(); continue
                    if kode=="TASK_IN_PROGRESS":
                        a["pending_task"]["state"]="uncertain"
                        a.setdefault("blocked_tasks",{})[str(tid)]=time.time()+3600
                        a["rest_until"]=max(_finite(a.get("rest_until")),time.time()+3600); a["rest_info"]="claim TASK_IN_PROGRESS, pending uncertain tidak klik"
                        self.store.save(); a.pop("_proxy_snapshot",None); return True
                    if kode!="COOLDOWN":
                        a["pending_task"]["state"]="uncertain"; a["rest_until"]=max(_finite(a.get("rest_until")),time.time()+3600)
                        a["rest_info"]=f"claim kode tidak dikenal {kode}, pending uncertain"; self.store.save()
                        a.pop("_proxy_snapshot",None); return True
                    self._clear_pending(a); self.store.save()
                    if kode == "COOLDOWN":
                        tunggu = parse_cooldown_wait(r)
                        self._set_status(nama, "cooldown pr.social",
                                         f"tunggu {tunggu}s")
                        self._sleep(tunggu, stop); a.pop("_proxy_snapshot",None); return True
                    a.pop("_proxy_snapshot",None); self._set_status(nama, "macet", f"start: {kode or r}"); return False
                if tid not in a.setdefault("claimed", []): a["claimed"].append(tid)
                claimed_at=resume["claimed_at"] if resume else time.time()
                a.setdefault("claimed_at",{})[str(tid)]=claimed_at
                a["pending_task"]={"id":tid,"action":tugas["action"],"target":target,"claimed_at":claimed_at,"state":"claimed","claim_confirmed":True,"click_attempted":False,"fp":credential_fp(a)}
                if not self.store.save():
                    a["pending_task"]["state"]="uncertain"; a["rest_until"]=max(_finite(a.get("rest_until")),time.time()+3600)
                    a["rest_info"]="bukti claim gagal disimpan, tidak klik"; self._release_canary_reservation(a)
                    a.pop("_proxy_snapshot",None); return True
                self._set_status(nama, tugas["action"], "", target)
                if not self._alive(nama,stop,gen) or not self._gate(nama): return True
                a["pending_task"]["state"]="action_started"; a["pending_task"]["click_attempted"]=True
                if not self.store.save():
                    a["pending_task"]["state"]="uncertain"; self._release_canary_reservation(a); return True
                hasil = self._jalankan_steel(
                    a, tugas["action"], lambda k:
                    steel_browser.do_action(k, a, self.store.settings,
                                            tugas["action"], target),
                    proxy_sudah_dites=True, stop=stop, gen=gen, attempt_token=token)
                if hasil["status"] != "ok" or hasil.get("quarantine"):
                    if hasil.get("uncertain") or hasil.get("clicked"): a["pending_task"]["state"]="uncertain"
                    else:
                        self._clear_pending(a)
                        a.setdefault("blocked_tasks",{})[str(tid)]=time.time()+7*86400
                    self.store.save()
                    self._parkir(a, hasil.get("quarantine") or hasil["status"], hasil.get("info") or "",
                                 hasil.get("session_id") or "")
                    if a.get("feedback_probe") and hasil["status"] not in ("feedback","suspend","login"):
                        a["feedback_probe"]=False
                        a["feedback_until"]=time.time()+feedback_cooldown(a.get("feedback_count") or 1,"")
                        self.store.save()
                    if hasil["status"] == "macet":
                        if hasil.get("proxy_failed"):
                            # Sudah ganti IP + retry 3 session: istirahat
                            # 10 menit, jangan claim tugas berikutnya.
                            a["rest_until"] = time.time() + 600
                            a["rest_info"] = "proxy failed berulang"
                            self.store.save()
                        self._set_status(nama, "macet", hasil.get("info") or "")
                        self.store.log(
                            f"[{nama}] {tugas['action']} {target} MACET: "
                            f"{str(hasil.get('info') or '')[:160]}", "error",
                            steel_session_id=hasil.get("session_id") or "",
                            account=nama)
                    return True
                if str(hasil.get("info") or "").startswith("klik"):
                    a["feedback_until"] = a["feedback_count"] = 0
                    a["feedback_info"] = ""; a["feedback_probe"]=False
                elif a.get("feedback_probe"):
                    # Probe tepat 1 aksi: sudah follow/like bukan bukti pulih.
                    a["feedback_probe"]=False
                    a["feedback_until"]=time.time()+feedback_cooldown(a.get("feedback_count") or 1,"")
                    self.store.save()
                a["please_wait_count"]=0
                a["pending_task"]["state"]="api_check"
                if not self.store.save():
                    a["rest_until"]=time.time()+600; a["rest_info"]="state api_check gagal disimpan, pending dipertahankan"; return True
                if not self._api_check(a, tid, r, stop, gen, safe_resolve=True):
                    a["rest_until"]=time.time()+600; a["rest_info"]="api-check gagal, pending dipertahankan (tidak klik ulang)"
                    self.store.save(); self._set_status(nama,"macet","api-check belum ketemu"); return True
                self._clear_pending(a)
                if tid not in a.setdefault("queue", []):
                    a["queue"].append(tid); a.setdefault("queue_at",{})[str(tid)]=time.time()
                self.store.save()
                self.store.log(f"[{nama}] {tugas['action']} {target} OK, "
                               f"tugas {tid} masuk antrean verifikasi.",
                               steel_session_id=hasil.get("session_id") or "",
                               account=nama)
                try:
                    _info=self.pr.fetch_wallet(a); self.store.save(); self.maybe_auto_wd(a,info_fresh=_info)
                except Exception:
                    pass
                return True
            except Exception as e:
                self._set_status(nama, "macet", f"{type(e).__name__}: {e}")
                return False
            finally:
                with self.lock:
                    self.inflight.pop(tid, None)
        self._set_status(nama, "nunggu", "semua tugas penuh, istirahat")
        return False

    def resolve_pending(self, nama, reauth=False, expected=None):
        """Selesaikan pending manual (reauth, semua state): hanya
        sesudah Egi cek pr.social sendiri. Tidak klik ulang.
        Quiesce + rollback save gagal."""
        nama=canon_name(nama)
        if not reauth: return "Resolve pending butuh password dashboard (reauth)."
        if not isinstance(expected,dict): return "Resolve pending ditolak: expected snapshot wajib."
        try:
            with self._quiesce(nama), self._wd_mutation_lock(), self.store.lock:
                if not self._reload_attempts(): return "State disk rusak (fail-closed), pending tidak diselesaikan."
                a=self.store.find(nama)
                p=valid_pending(a.get("pending_task")) if a else None
                if not a or not p: return "Tidak ada pending."
                if (isinstance(expected.get("claimed_at"),(str,bool))
                        or expected.get("id")!=p["id"] or expected.get("state")!=p["state"]
                        or ("action" in expected and expected.get("action")!=p.get("action"))
                        or ("target" in expected and str(expected.get("target"))!=str(p.get("target")))
                        or abs(_finite(expected.get("claimed_at"))-p["claimed_at"])>0.001):
                    return "Pending berubah sejak layar dimuat, resolve ditolak (expected tidak cocok di dalam quiesce)."
                _snap=(copy.deepcopy(a.get("pending_task")),copy.deepcopy(a.get("blocked_tasks")),
                       a.get("rest_until"),a.get("rest_info"),a.get("pending_cleared_at"),a.get("pending_cleared_id"),
                       copy.deepcopy(a.get("pending_cleared_map")))
                self._clear_pending(a,p); a.setdefault("blocked_tasks",{})[str(p["id"])]=time.time()+7*86400
                a["rest_until"]=max(_finite(a.get("rest_until")),time.time()+3600); a["rest_info"]="pending diselesaikan manual, tugas diblokir 7 hari"
                if not self.store.save():
                    (a["pending_task"],a["blocked_tasks"],a["rest_until"],a["rest_info"],
                     a["pending_cleared_at"],a["pending_cleared_id"],a["pending_cleared_map"])=_snap
                    return "State gagal disimpan (fail-closed), pending tidak diselesaikan."
        except ValueError as e:
            return str(e)
        self.store.log(f"[{nama}] pending tugas {p['id']} diselesaikan manual (reauth).","sistem",account=nama)
        return f"[{nama}] pending diselesaikan manual, tugas {p['id']} diblokir 7 hari."
    def resolve_wd_intent(self,nama,reauth=False,expected=None):
        nama=canon_name(nama)
        if not reauth: return "Resolve WD butuh password dashboard (reauth)."
        if not isinstance(expected,dict): return "Resolve WD ditolak: expected snapshot wajib."
        try:
            with self._quiesce(nama), self._wd_mutation_lock(), self.store.lock:
                if not self._reload_attempts(): return "State disk rusak (fail-closed), wd_intent tidak diselesaikan."
                a=self.store.find(nama)
                if not a or not isinstance(a.get("wd_intent"),dict): return "Tidak ada wd_intent."
                if (isinstance(expected.get("amount"),(str,bool)) or isinstance(expected.get("created_at"),(str,bool))
                        or abs(_finite(expected.get("amount"))-_finite(a["wd_intent"].get("amount")))>0.0001
                        or abs(_finite(expected.get("created_at"))-_finite(a["wd_intent"].get("created_at")))>0.001):
                    return "wd_intent berubah sejak layar dimuat, resolve ditolak (expected tidak cocok di dalam quiesce)."
                _snap=(copy.deepcopy(a.get("wd_intent")),a.get("wd_armed"),
                       a.get("wd_intent_cleared_at"),a.get("wd_error_time"))
                a["wd_intent"]=None; a["wd_armed"]=False; a["wd_intent_cleared_at"]=time.time(); a["wd_error_time"]=time.time()
                if not self.store.save():
                    a["wd_intent"],a["wd_armed"],a["wd_intent_cleared_at"],a["wd_error_time"]=_snap
                    return "State gagal disimpan (fail-closed), wd_intent tidak diselesaikan."
        except ValueError as e:
            return str(e)
        return f"[{nama}] wd_intent diselesaikan manual; WD tidak armed sampai saldo turun."
    def orphan_sessions(self):
        if time.time()-getattr(self,"_orphan_reload_at",0)>5:
            self._orphan_reload_at=time.time(); self._reload_attempts()
        return [{"session_id":clean_steel_session_id(u.get("session_id")),"account":u.get("account") or "",
                 "time":u.get("time") or 0,"url":steel_session_url(u.get("session_id")),
                 "resolve_ready":True,"resolve_cmd":"resolve_orphan"}
                for u in self.store.steel_usage if isinstance(u,dict)
                and (u.get("release_unknown") or u.get("orphan_possible"))
                and not u.get("orphan_resolved")][-500:]
    def resolve_orphan(self,session_id,reauth=False,expected=None):
        """Tandai orphan sudah dicek manual di dashboard Steel
        (reauth). Backend siap UI: cmd resolve_orphan + session_id."""
        if not reauth: return "Resolve orphan butuh password dashboard (reauth)."
        if not isinstance(expected,dict): return "Resolve orphan ditolak: expected snapshot wajib."
        sid=clean_steel_session_id(session_id)
        if not sid and not (isinstance(expected,dict) and expected.get("account")
                            and isinstance(expected.get("time"),(int,float))):
            return "session_id orphan tidak valid."
        with self.store.lock:
            if not self._reload_attempts(): return "State disk rusak (fail-closed), orphan tidak diselesaikan."
            _snap=copy.deepcopy(self.store.steel_usage)
            _rows=[u for u in self.store.steel_usage if isinstance(u,dict)
                   and (clean_steel_session_id(u.get("session_id"))==sid if sid else
                        (not clean_steel_session_id(u.get("session_id"))
                         and str(u.get("account") or "")==str(expected.get("account") or "")
                         and abs(_finite(u.get("time"))-_finite(expected.get("time")))<=0.001))
                   and (u.get("release_unknown") or u.get("orphan_possible"))
                   and not u.get("orphan_resolved")]
            if not _rows: return "Orphan tidak ketemu."
            if len(_rows)>1: return "Orphan dobel (session_id sama >1 baris), resolve ditolak: cek manual."
            u=_rows[0]
            if (isinstance(expected.get("time"),(str,bool))
                    or str(expected.get("account") or "")!=str(u.get("account") or "")
                    or abs(_finite(expected.get("time"))-_finite(u.get("time")))>0.001):
                return "Orphan berubah sejak layar dimuat, resolve ditolak (expected tidak cocok)."
            u["orphan_resolved"]=True; u["orphan_resolved_at"]=time.time()
            if not self.store.save():
                self.store.steel_usage=_snap
                return "State gagal disimpan (fail-closed), orphan tidak diselesaikan."
        return f"Orphan session {sid} ditandai sudah dicek manual."
    def _api_check(self, a, tid, start_resp, stop, gen=None, safe_resolve=False):
        """True hanya kalau pr.social mengakui/queue; gagal != OK.
        Gate tepat sebelum tiap POST; safe_resolve EKSPLISIT dari
        pemanggil, hanya pending api_check terkonfirmasi fp (lihat
        _gate) yang boleh bypass circuit/canary, STOP tetap tutup."""
        if not self._gate(a["nama"],safe_resolve=safe_resolve): return False
        try: attempts=max(1,min(5,int((start_resp or {}).get("attempts_max") or 5)))
        except Exception: attempts=5
        try: wait0=max(0,min(30,float((start_resp or {}).get("submit_after_sec") or 5)+2))
        except Exception: wait0=7
        self._sleep(wait0, stop)
        for _ in range(attempts):
            if stop.is_set() or not self._alive(a["nama"],stop,gen) or not self._gate(a["nama"],safe_resolve=safe_resolve) or not self._pace_submit(a, stop):
                return False
            if not self._alive(a["nama"],stop,gen) or not self._gate(a["nama"],safe_resolve=safe_resolve): return False
            try:
                c = self.pr._post(a, f"/api/tasks/{tid}/api-check")
            except Exception:
                return False
            if c.get("found") or c.get("status") in ("approved", "done", "ok"):
                return True
            if c.get("code") == "queued" or c.get("wait_min") or c.get("status") == "pending_review":
                return True
            try: w=max(0,min(30,float(c.get("wait") or 3)+2))
            except Exception: w=5
            if not self._sleep(w, stop):
                return False
        return False

    # ----- status publik (tanpa secret) -----
    def cek(self):
        st=self.public_status()["stats"]
        return (f"CEK: {st['total']} akun, {st['aktif']} aktif, "
                f"{st['feedback']} Feedback, {st['suspend']} Suspend, "
                f"saldo ${st['saldo']:.4f}.")

    def public_status(self):
        now = time.time()
        akun = []
        for a in self.store.accounts:
            rt = self.status.get(a["nama"]) or {}
            akun.append({
                "nama": a["nama"], "tab": account_tab(a, now),
                "state": account_state(a),
                "running": a["nama"] in self.running,
                "status": rt.get("status") or account_state(a),
                "info": rt.get("info") or a.get("feedback_info")
                        or a.get("suspend_info") or "",
                "target": rt.get("target") or "-",
                "balance": a.get("balance"), "approved": a.get("approved"),
                "review": a.get("review", -1),
                "enabled": a.get("enabled") is not False, "stopped": bool(a.get("stopped")),
                "feedback_probe": bool(a.get("feedback_probe")),
                "jeda_sisa": max(0, int((a.get("feedback_until") or a.get("suspend_recheck_at") or a.get("rest_until") or 0)-now)),
                "siap_wd": bool((a.get("balance") or 0) > 0.10),
                "queue": len(a.get("queue") or []),
                "hari_ini": len([t for t in a.get("history") or []
                                 if now - t < 86400]),
                "jam_ini": len([t for t in a.get("history") or []
                                if now - t < 3600]),
                "feedback_until": a.get("feedback_until") or 0,
                "suspend_recheck_at": a.get("suspend_recheck_at") or 0,
                "profile_set": bool(a.get("steel_profile_id")),
                "last_steel_session_id": clean_steel_session_id(
                    a.get("last_steel_session_id")),
                "last_steel_session_url": steel_session_url(
                    a.get("last_steel_session_id")),
                "last_steel_session_at": a.get("last_steel_session_at") or 0,
                "last_steel_status": a.get("last_steel_status") or "",
                "last_steel_action": a.get("last_steel_action") or "",
                "last_error_steel_session_id": clean_steel_session_id(
                    a.get("last_error_steel_session_id")),
                "last_error_steel_session_url": steel_session_url(
                    a.get("last_error_steel_session_id")),
                "last_error_steel_session_at":
                    a.get("last_error_steel_session_at") or 0,
                "last_error_info": a.get("last_error_info") or "",
                "proxy_ip": proxy_ip_cache(a,now),
                "proxy_on": bool(self.store.settings.get("proxy_on")),
                "feedback_count": a.get("feedback_count") or 0,
                "pending_task": ({k:v for k,v in valid_pending(a.get("pending_task")).items() if k!="fp"} if valid_pending(a.get("pending_task")) else None),
                "pending_manual": bool(valid_pending(a.get("pending_task")) and now-valid_pending(a.get("pending_task"))["claimed_at"]>PENDING_TTL),
                "pending_resolve_ready": bool(valid_pending(a.get("pending_task"))),
                "pending_resolve_cmd": "resolve_pending" if valid_pending(a.get("pending_task")) else "",
                "pending_age_sec": int(now-valid_pending(a.get("pending_task"))["claimed_at"]) if valid_pending(a.get("pending_task")) else 0,
                "pending_ttl_sisa_sec": max(0,int(PENDING_TTL-(now-valid_pending(a.get("pending_task"))["claimed_at"]))) if valid_pending(a.get("pending_task")) else 0,
                "pending_terminal_at": int(valid_pending(a.get("pending_task"))["claimed_at"]+PENDING_TERMINAL) if valid_pending(a.get("pending_task")) else 0,
                "wd_unknown": bool(a.get("wd_intent")),
                "wd_resolve_ready": bool(a.get("wd_intent")),
                "wd_resolve_cmd": "resolve_wd_intent" if a.get("wd_intent") else "",
                "wd_intent_amount": _finite((a.get("wd_intent") or {}).get("amount")) if isinstance(a.get("wd_intent"),dict) else 0,
                "wd_intent_age_sec": int(now-_finite((a.get("wd_intent") or {}).get("created_at"))) if isinstance(a.get("wd_intent"),dict) and _finite((a.get("wd_intent") or {}).get("created_at")) else 0,
                "rest_until": a.get("rest_until") or 0,
                "enrollment": ({"model":_c["model"],"platform_version":_c["platform_version"],
                                "enrollment_at":_finite(a.get("fingerprint_enrollment_at"))}
                               if (_c:=fingerprint_bersih(a.get("fingerprint_enrollment_candidate"))) else None),
            })
        stats={"total":len(akun),"aktif":sum(1 for x in akun if x["running"]),
               "feedback":sum(1 for x in akun if x["tab"]=="feedback"),
               "suspend":sum(1 for x in akun if x["tab"]=="suspend"),
               "jeda":sum(1 for x in akun if x["running"] and "jeda" in str(x["status"]).lower()),
               "stop":sum(1 for x in akun if not x["running"] and x["tab"]=="akun"),
               "macet":sum(1 for x in akun if x["status"]=="macet"),
               "siap_wd":sum(1 for x in akun if x["siap_wd"]),
               "running":bool(self.running),
               "saldo":round(sum(x["balance"] for x in akun if (x["balance"] or 0)>0),4)}
        events = []
        for e in reversed(self.store.events[-200:]):
            e = dict(e)
            sid = clean_steel_session_id(e.get("steel_session_id"))
            e["steel_session_id"] = sid
            e["steel_session_url"] = steel_session_url(sid)
            events.append(e)
        # Semua session Steel tercatat (tiap tugas/health/recheck),
        # terbaru dulu — linknya bukti video di app.steel.dev.
        steel_sessions = []
        for u in reversed(self.store.steel_usage[-100:]):
            sid = clean_steel_session_id(u.get("session_id"))
            steel_sessions.append({
                "time": u.get("time") or 0, "account": u.get("account") or "",
                "action": u.get("action") or "", "ok": bool(u.get("ok")),
                "status": u.get("status") or "",
                "info": u.get("info") or "",
                "cost_usd": u.get("cost_usd") or 0,
                "session_id": sid, "steel_session_url": steel_session_url(sid)})
        return {"settings": public_settings(self.store.settings),"stats":stats,
                "corrupt_restored": bool(getattr(self.store,"corrupt_restored",False)), "state_corrupt_no_backup": bool(getattr(self.store,"state_corrupt_no_backup",False)),
                "accounts": akun, "biaya": biaya_summary(self.store, now),
                "circuit_until": self.store.settings.get("circuit_until") or 0, "canary_nama": self.store.settings.get("canary_nama") or "", "circuit_info_1jam": sum(
                    1 for i in self.store.incidents
                    if now - float(i.get("time") or 0) < 3600),
                "orphan_sessions": self.orphan_sessions(),
                "orphan_count": len(self.orphan_sessions()),
                "wd_log": list(reversed(self.store.wd_log[-100:])),
                "events": events, "steel_sessions": steel_sessions,
                "now": now}

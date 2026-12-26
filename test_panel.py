"""Test mock/static Panel Steel BARU. Semua dummy, tanpa network/live.
Jalankan: python3 test_panel.py
"""
import json
import os
import pathlib
import sys
import tempfile
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
os.environ["PANEL_DATA_DIR"] = tempfile.mkdtemp(prefix="panel-steel-test-")

import engine as eng
import steel_browser as sb

LULUS = 0


def cek(nama, kondisi):
    global LULUS
    assert kondisi, f"GAGAL: {nama}"
    LULUS += 1
    print(f"ok - {nama}")


AKUN = {"nama": "akun_contoh", "sessionid": "123%3Adummy",
        "steel_profile_id": "prof-dummy", "proxy_salt": 0, "ua": ""}
SETTING = dict(eng.DEFAULT_SETTINGS, steel_api_key="dummy-key")


# ---------- steel: retry hanya sebelum klik ----------
def test_retry_sebelum_klik():
    panggilan = {"n": 0}
    tidur = []

    def attempt(api_key, account, settings, url, aksi, deps):
        panggilan["n"] += 1
        if panggilan["n"] < 3:
            raise sb.StageTimeout("goto", "TimeoutError")
        return {"status": "ok", "info": "klik follow", "clicked": True,
                "profile_id": "prof-dummy"}

    hasil = sb.do_action("k", dict(AKUN), dict(SETTING, retry_tugas=2), "follow", "target_contoh",
                         _deps={"attempt_once": attempt,
                                "sleep": tidur.append})
    cek("timeout goto di-retry sampai berhasil (3 percobaan)",
        hasil["status"] == "ok" and panggilan["n"] == 3
        and hasil["attempts"] == 3)
    cek("backoff antar retry pendek", tidur == [2, 5])


def test_timeout_habis():
    def attempt(*a):
        raise sb.StageTimeout("connect CDP", "TimeoutError")

    hasil = sb.do_action("k", dict(AKUN), dict(SETTING, retry_tugas=2), "follow", "target_contoh",
                         _deps={"attempt_once": attempt,
                                "sleep": lambda s: None})
    cek("timeout habis: status timeout, klik belum terjadi, tahap jelas",
        hasil["status"] == "timeout" and not hasil["clicked"]
        and not hasil["uncertain"] and hasil["attempts"] == 3
        and "connect CDP" in hasil["info"])


def test_tidak_retry_klik_uncertain():
    panggilan = {"n": 0}

    def attempt(*a):
        panggilan["n"] += 1
        raise sb.ClickUncertain("klik follow uncertain: TimeoutError")

    hasil = sb.do_action("k", dict(AKUN), SETTING, "follow", "target_contoh",
                         _deps={"attempt_once": attempt,
                                "sleep": lambda s: None})
    cek("klik uncertain TIDAK di-retry (1 percobaan saja)",
        panggilan["n"] == 1 and hasil["uncertain"] and hasil["clicked"])


# ---------- steel: release selalu terpanggil ----------
class FakePage:
    url = "https://www.instagram.com/target_contoh/"

    def goto(self, url, **kw):
        raise TimeoutError("goto timeout dummy")

    def wait_for_timeout(self, ms):
        pass


class FakeContext:
    pages = [FakePage()]

    def add_cookies(self, cookies):
        self._cookies = cookies

    def clear_cookies(self, **kw):
        self._cookies = []

    def cookies(self, url=None):
        return getattr(self, "_cookies", [])

    def new_page(self):
        return FakePage()


class FakeBrowser:
    contexts = [FakeContext()]

    def close(self):
        pass


def test_release_selalu():
    dilepas = []

    def create(api_key, account, settings):
        return {"id": "sess-dummy", "websocketUrl": "ws://dummy",
                "profileId": "prof-dummy"}

    def release(api_key, sid):
        dilepas.append(sid)
        return 0.01

    hasil = sb.do_action(
        "k", AKUN, dict(SETTING, retry_tugas=2), "follow", "target_contoh",
        _deps={"create_session": create, "release_session": release,
               "connect": lambda s: FakeBrowser(),
               "sleep": lambda s: None})
    cek("release terpanggil di tiap percobaan timeout goto (3x)",
        dilepas == ["sess-dummy"] * 3 and hasil["status"] == "timeout")

    # error create session: tidak ada session, release tidak dipanggil
    dilepas.clear()

    def create_gagal(api_key, account, settings):
        raise sb.SteelError("Steel buat session gagal: dummy")

    hasil = sb.do_action(
        "k", AKUN, SETTING, "follow", "target_contoh",
        _deps={"create_session": create_gagal,
               "release_session": release, "sleep": lambda s: None})
    cek("create gagal: macet jelas, tanpa retry membabi buta",
        hasil["status"] == "macet" and hasil["attempts"] == 1
        and dilepas == [])


def test_klasifikasi():
    cek("challenge = suspend",
        eng.classify_page("", "https://www.instagram.com/challenge/") == "suspend")
    cek("action blocked = feedback",
        eng.classify_page("Action Blocked, try again later") == "feedback")
    cek("halaman kosong = blank", eng.classify_page("") == "blank")
    cek("login terdeteksi",
        eng.classify_page("", "https://www.instagram.com/accounts/login/")
        == "login")
    cek("proxy gagal terdeteksi",
        eng.classify_page("net::ERR_TUNNEL_CONNECTION_FAILED")
        == "proxy_failed")
    cek("halaman normal = ok",
        eng.classify_page("Follow 100 posts") == "ok")
    cek("private terdeteksi",
        eng.classify_page("This account is private") == "private"
        and eng.classify_page("Akun ini privat") == "private")
    cek("not found terdeteksi",
        eng.classify_page("Sorry, this page isn't available")
        == "not_found")
    rahasia = "123456789:AbCdEfGhIjKlMnOp:28:XyZ123456789abcd"
    bersih = eng.redact_secret(f"sessionid={rahasia} token=abc123")
    cek("log masker sessionid/token",
        rahasia not in bersih and "abc123" not in bersih
        and "•••" in bersih)


# ---------- engine: cap/gap/paralel ----------
def test_cap_gap():
    now = 1_000_000
    cek("cap jam penuh", eng.cap_wait([now - 60] * 10, now)[0] == "jam")
    cek("cap hari penuh",
        eng.cap_wait([now - 7200] * 240, now)[0] == "hari")
    cek("cap longgar ok", eng.cap_wait([now - 60] * 3, now)[0] == "ok")
    cek("jeda belum habis", eng.jeda_wait(now - 60, now, 6) > 0)
    cek("jeda habis", eng.jeda_wait(now - 400, now, 6) == 0)
    cek("paralel maks 50", eng.clamp_paralel(50) == 50 and eng.clamp_paralel(999) == 50)
    cek("paralel default 50", eng.clamp_paralel(None) == 50
        and eng.clamp_paralel(0) == 1)


# ---------- engine: parkir feedback/suspend, recheck manual ----------
def buat_engine():
    tmp = tempfile.mkdtemp(prefix="panel-steel-eng-")
    store = eng.Store(tmp)
    store.settings["steel_api_key"] = "dummy"
    store.settings.update(proxy_on=True, proxy_host="proxy.contoh",
                          proxy_port=823, proxy_user="user__cr.id",
                          proxy_pass="dummy-pass")
    e = eng.Engine(store, wd_loop=False)
    # Test dummy: proxy dianggap sehat kecuali test proxy sendiri.
    e.cek_proxy_akun = lambda a, paksa=False: True
    return e, store


def test_parkir():
    e, store = buat_engine()
    a = e.add_account("akun_contoh", '[{"name":"token","value":"t"},'
                      '{"name":"kd","value":"k"}]', "123%3Adummy")
    e._parkir(a, "feedback", "action blocked dummy")
    cek("feedback parkir + tab feedback",
        a["feedback_until"] > time.time()
        and eng.account_tab(a) == "feedback")
    cek("akun feedback tidak bisa start sebelum cooldown",
        "parkir Feedback" in e.start("akun_contoh"))
    e._parkir(a, "suspend", "challenge dummy")
    cek("suspend parkir total + tab suspend",
        a["suspend_parked"] and eng.account_tab(a) == "suspend")
    cek("akun suspend tidak auto-jalan, harus recheck manual",
        "recheck manual" in e.start("akun_contoh"))
    cek("reset parkir manual membersihkan",
        "dibersihkan" in e.reset_parkir("akun_contoh")
        and not a["suspend_parked"] and eng.account_tab(a) == "akun")


def test_pending_uncertain_tidak_diklik_ulang():
    e, store = buat_engine()
    a = e.add_account("akun_contoh", '[{"name":"token","value":"t"},'
                      '{"name":"kd","value":"k"}]', "123%3Adummy")
    a["pending"] = {"task_id": 999, "action": "follow",
                    "target": "target_contoh", "clicked": True,
                    "uncertain": True, "time": time.time()}
    a["claimed"] = [999]
    cek("tugas pending uncertain masuk daftar terlarang",
        999 in e._terlarang(a))


# ---------- store atomik + backup ----------
def test_store_atomik():
    tmp = tempfile.mkdtemp(prefix="panel-steel-store-")
    store = eng.Store(tmp)
    store.accounts.append(eng.new_account("akun_contoh"))
    store.save()
    store.accounts[0]["balance"] = 1.23
    store.save()
    cek("state.json + .bak ada",
        os.path.exists(store.path) and os.path.exists(store.path + ".bak"))
    with open(store.path + ".bak", encoding="utf-8") as f:
        bak = json.load(f)
    cek(".bak berisi versi sebelumnya",
        bak["accounts"][0]["balance"] == -1)
    store2 = eng.Store(tmp)
    cek("load ulang membaca state terbaru",
        store2.accounts[0]["balance"] == 1.23)
    # state rusak -> fallback .bak
    with open(store.path, "w") as f:
        f.write("{rusak")
    store3 = eng.Store(tmp)
    cek("state rusak fallback ke .bak",
        len(store3.accounts) == 1
        and store3.accounts[0]["nama"] == "akun_contoh")


def test_wd_amount():
    cek("WD di bawah minimum tidak jalan", eng.wd_amount(0.10) is None)
    cek("WD floor ke sen", eng.wd_amount(0.239) == 0.23)


def test_payload_profile_proxy():
    akun = dict(AKUN)
    body = eng.steel_payload(akun, SETTING)
    cek("profile per akun dipakai ulang",
        body.get("profileId") == "prof-dummy"
        and body.get("persistProfile") is True)
    s = dict(SETTING, proxy_on=True, proxy_host="proxy.contoh",
             proxy_port=823, proxy_user="user__cr.id",
             proxy_pass="dummy-pass")
    url = eng.proxy_url(s, "akun_contoh", 0)
    cek("proxy rotate tanpa sessid/sessttl",
        url == "http://user__cr.id:dummy-pass@proxy.contoh:823"
        and "sessid" not in url and "sessttl" not in url)
    s_sticky_lama = dict(s, proxy_user="user__cr.id;sessid.abc;sessttl.3600")
    cek("parameter sticky lama di setting dibuang",
        eng.proxy_url(s_sticky_lama, "akun_contoh", 0) == url)
    cek("proxy mati = opsional, tanpa proxyUrl, tidak ada yang kurang",
        "proxyUrl" not in eng.steel_payload(akun, SETTING)
        and eng.proxy_missing(SETTING) == []
        and eng.DEFAULT_SETTINGS["proxy_on"] is False)
    cek("proxy nyala tapi kosong = kurang, harus lengkap/matikan",
        eng.proxy_missing(dict(SETTING, proxy_on=True)))
    body2 = eng.steel_payload(akun, s, "key-dummy")
    kue = {c["name"]: c for c in eng.ig_cookies(akun)}
    cek("cookie IG inject Playwright domain/path/secure + ds",
        kue["sessionid"]["domain"] == ".instagram.com"
        and kue["sessionid"]["path"] == "/"
        and kue["sessionid"]["secure"] is True
        and kue["ds_user_id"]["value"] == "123")
    cek("payload cara lama: tanpa userAgent/dimensions/sessionContext",
        set(body2) == {"persistProfile", "timeout", "profileId",
                       "proxyUrl"}
        and body2["timeout"] == 900000
        and body2["proxyUrl"].startswith("http://user__cr.id:")
        and "sessid" not in body2["proxyUrl"]
        and "sessttl" not in body2["proxyUrl"])
    cek("normalize sessionid label/kutip/cookie lain",
        eng.normalize_sessionid(' sessionid="123%3Aabc"; csrftoken=x ')
        == "123%3Aabc")
    # create session TANPA proxy boleh (proxy opsional default mati)
    bodies_np = []
    class RespNP:
        status_code = 200
        def json(self): return {"id": "s1", "websocketUrl": "ws://x",
                                "profileId": "prof-dummy"}
    asli_post_np = sb.requests.post
    sb.requests.post = lambda url, headers=None, json=None, timeout=None: (
        bodies_np.append(json) or RespNP())
    try:
        sess_np = sb.create_session("k", akun, SETTING)
    finally:
        sb.requests.post = asli_post_np
    cek("create session tanpa proxy jalan, body tanpa proxyUrl",
        sess_np["id"] == "s1" and "proxyUrl" not in bodies_np[0])
    try:
        sb.create_session("k", akun, dict(SETTING, proxy_on=True))
        cek("proxy nyala tapi kosong ditolak", False)
    except sb.SteelError as e:
        cek("proxy nyala tapi kosong ditolak",
            "belum lengkap" in str(e))
    # injeksi: cookie lama dibersihkan, bukti tanpa secret
    ctx = FakeContext()
    ctx._cookies = [{"name": "sessionid", "value": "lama"}]
    bukti = sb._inject_cookies(ctx, akun)
    teks_bukti = sb._bukti_login(bukti, s, "prof-dummy")
    cek("inject bersih + bukti nama cookie/ds/proxy tanpa secret",
        bukti["sessionid_ada"] and bukti["ds_match"]
        and "sessionid,ds_user_id" in teks_bukti.replace(" ", "")
        or ("ds_user_id" in teks_bukti and "sessionid" in teks_bukti))
    cek("bukti login tidak memuat nilai sessionid",
        "123%3Adummy" not in teks_bukti
        and "dummy-pass" not in teks_bukti)
    # cookie pr.social token/kd: parse + header tidak tertukar
    c = eng.parse_pr_cookie('[{"name":"kd","value":"KD1"},'
                            '{"name":"token","value":"TK1"},'
                            '{"name":"door","value":"new"}]')
    hdr = eng.PrClient(SETTING)._headers(
        {"cookie_door": c["cookie_door"],
         "cookie_token": c["cookie_token"],
         "cookie_kd": c["cookie_kd"]})
    cek("cookie pr.social token/kd tidak tertukar di header",
        hdr["cookie"] == "door=new; token=TK1; kd=KD1")


# ---------- v2: setting Render ----------
def test_clean_settings():
    s = eng.clean_settings({
        "mode_akun": "bergantian", "jenis_tugas": "like",
        "pr_login_timeout_ms": 999999, "tunggu_follow_ms": 5,
        "retry_tugas": 99, "paralel": 50, "pr_base_url": "http://jahat",
        "kuota_refill_per_jam": 10, "batas_log": 10,
        "unfollow_jeda_min_detik": 80, "unfollow_jeda_max_detik": 45,
        "steel_api_key": "tidak-boleh-lewat-sini"})
    cek("mode/jenis valid diterima",
        s["mode_akun"] == "bergantian" and s["jenis_tugas"] == "like")
    cek("timing di-clamp rentang aman",
        s["pr_login_timeout_ms"] == 300000
        and s["tunggu_follow_ms"] == 1000 and s["retry_tugas"] == 5)
    cek("paralel 50 diterima", s["paralel"] == 50)
    cek("URL pr.social non-https ditolak, tetap bawaan",
        s["pr_base_url"] == "https://pr.social")
    cek("batas log minimum 100", s["batas_log"] == 100)
    cek("jeda unfollow maks >= min",
        s["unfollow_jeda_max_detik"] >= s["unfollow_jeda_min_detik"])
    cek("secret tidak lewat clean_settings",
        s["steel_api_key"] == "")
    cek("paralel efektif mode bergantian = 1",
        eng.paralel_efektif(s) == 1)
    cek("paralel efektif bersamaan = setting",
        eng.paralel_efektif(dict(s, mode_akun="bersamaan")) == 50)


def test_retry_dari_setting():
    panggilan = {"n": 0}
    def attempt(*a):
        panggilan["n"] += 1
        raise sb.StageTimeout("goto", "TimeoutError")
    hasil = sb.do_action("k", dict(AKUN), dict(SETTING, retry_tugas=1),
                         "follow", "target_contoh",
                         _deps={"attempt_once": attempt,
                                "sleep": lambda x: None})
    cek("retry_tugas=1 -> total 2 percobaan",
        panggilan["n"] == 2 and hasil["attempts"] == 2)
    panggilan["n"] = 0
    hasil = sb.do_action("k", dict(AKUN), dict(SETTING, retry_tugas=0),
                         "like", "https://www.instagram.com/p/ABC123/",
                         _deps={"attempt_once": attempt,
                                "sleep": lambda x: None})
    cek("retry_tugas=0 -> 1 percobaan", panggilan["n"] == 1)


def test_pr_client_setting():
    pr = eng.PrClient(dict(eng.DEFAULT_SETTINGS,
                           pr_login_timeout_ms=90000, pr_ua="UA-Dummy"))
    cek("timeout pr.social dari setting (90 detik)",
        pr.timeout == (10, 90.0))
    cek("UA pr.social dari setting",
        pr._headers(AKUN)["user-agent"] == "UA-Dummy")
    pr2 = eng.PrClient(dict(eng.DEFAULT_SETTINGS, pr_ua=""))
    cek("UA kosong = bawaan",
        pr2._headers(AKUN)["user-agent"] == eng.UA_DEFAULT)
    cek("base pr.social dari setting", pr.base == "https://pr.social")


def test_kuota():
    s = dict(eng.DEFAULT_SETTINGS, kuota_aktif=True, kuota_maks=3,
             kuota_refill_per_jam=10, kuota_follow=1, kuota_like=0.5,
             kuota_min_like=2)
    a = eng.new_account("akun_contoh")
    now = 2_000_000
    cek("kuota awal penuh", eng.kuota_sekarang(a, s, now) == 3)
    eng.kuota_pakai(a, s, "follow", now)
    cek("kuota follow berkurang 1", eng.kuota_sekarang(a, s, now) == 2)
    cek("like boleh saat kuota = min 2",
        eng.kuota_cukup(a, s, "like", now)[0])
    eng.kuota_pakai(a, s, "like", now)
    cukup, tunggu = eng.kuota_cukup(a, s, "like", now)
    cek("like ditahan di bawah min, ada estimasi tunggu",
        not cukup and tunggu > 0)
    cek("kuota refill sesudah 1 jam",
        eng.kuota_sekarang(a, s, now + 3600) == 3)
    cek("kuota mati = selalu cukup",
        eng.kuota_cukup(a, dict(s, kuota_aktif=False), "follow", now)[0])


def test_istirahat_dan_earn():
    cek("istirahat action block dari setting",
        eng.feedback_cooldown(1, 24) == 86400
        and eng.feedback_cooldown(2, 24) == 172800)
    a = eng.new_account("akun_contoh")
    a["balance"] = 0.05
    now = 1767225600  # 2026-01-01 UTC
    eng.catat_saldo(a, 0.09, eng.DEFAULT_SETTINGS, now)
    cek("penghasilan hari ini dari kenaikan saldo",
        abs(a["earn_today"] - 0.04) < 1e-9)
    eng.catat_saldo(a, 0.01, eng.DEFAULT_SETTINGS, now)
    cek("saldo turun (WD) tidak mengurangi penghasilan",
        abs(a["earn_today"] - 0.04) < 1e-9)


def test_unfollow_whitelist():
    now = 2_000_000
    a = eng.new_account("akun_contoh")
    a["followed"] = [
        {"target": "lama_ok", "time": now - 90000},
        {"target": "baru", "time": now - 3600},
        {"target": "putih", "time": now - 90000}]
    s = dict(eng.DEFAULT_SETTINGS, unfollow_whitelist="putih, lain")
    cek("unfollow hanya >24 jam + bukan whitelist",
        eng.pilih_unfollow(a, s, now) == ["lama_ok"])


def test_batas_log_dan_mode_satu():
    e, store = buat_engine()
    store.settings["batas_log"] = 100
    for i in range(150):
        store.log(f"log dummy {i}")
    cek("log dipotong sesuai batas_log", len(store.events) == 100)
    a = e.add_account("akun_satu", '[{"name":"token","value":"t"},'
                      '{"name":"kd","value":"k"}]', "123%3Adummy")
    e.add_account("akun_dua", '[{"name":"token","value":"t"},'
                  '{"name":"kd","value":"k"}]', "456%3Adummy")
    store.settings["mode_akun"] = "satu"
    # simulasikan akun_satu jalan tanpa thread asli
    e.running["akun_satu"] = threading.Event()
    hasil = e.start("akun_dua")
    cek("mode satu menolak akun kedua saat satu jalan",
        "mode Satu akun" in hasil)
    e.running.clear()
    e.desired.clear()


def test_batal_macet_dan_reset_setting():
    e, store = buat_engine()
    a = e.add_account("akun_contoh", '[{"name":"token","value":"t"},'
                      '{"name":"kd","value":"k"}]', "123%3Adummy")
    a["pending"] = {"task_id": 111, "action": "follow",
                    "target": "x", "clicked": False,
                    "uncertain": False, "time": time.time() - 9999}
    a["claimed"] = [111]
    store.settings["steel_api_key"] = "dummy"
    store.settings.update(proxy_on=True, proxy_host="proxy.contoh",
                          proxy_port=823, proxy_user="user__cr.id",
                          proxy_pass="dummy-pass")
    # start akan spawn worker; tahan dengan cap penuh? cukup cek
    # pembatalan terjadi sebelum worker jalan jauh, lalu stop.
    pesan = e.start("akun_contoh")
    e.stop("akun_contoh")
    cek("tugas macet non-uncertain dibatalkan lokal saat mulai",
        a["pending"] is None and 111 in a["claimed"])
    store.settings["max_jam"] = 99
    e.reset_settings()
    cek("reset setting ke bawaan, API key tetap",
        store.settings["max_jam"] == 10
        and store.settings["paralel"] == 50
        and store.settings["stagger_detik"] == 15
        and store.settings["proxy_on"] is False
        and store.settings["steel_api_key"] == "dummy")


def test_public_status_kartu():
    e, store = buat_engine()
    a = e.add_account("akun_contoh", '[{"name":"token","value":"t"},'
                      '{"name":"kd","value":"k"}]', "123%3Adummy")
    now = time.time()
    a["history_aksi"] = [{"t": now, "action": "follow", "target": "x"},
                         {"t": now, "action": "like", "target": "y"}]
    a["balance"] = 0.25
    a["rest_until"] = now + 3600
    st = e.public_status()
    akun = st["accounts"][0]
    cek("kartu follow/like hari ini",
        akun["follow_hari_ini"] == 1 and akun["like_hari_ini"] == 1)
    cek("kartu sisa istirahat", 3500 < akun["rest_sisa_detik"] <= 3600)
    cek("dompet total di stats", st["stats"]["saldo"] == 0.25)
    cek("setting publik tanpa secret",
        "steel_api_key" not in st["settings"]
        and st["settings"]["tunggu_follow_ms"] == 20000)


def test_adaptasi_50_akun():
    import base64 as _b64, io as _io, json as _json, zipfile as _zip
    cek("username rotate bersih dari sessid/sessttl",
        eng.proxy_user_bersih("user__cr.it;sessid.x;sessttl.3600")
        == "user__cr.it")
    keys = eng.steel_keys({"steel_api_keys": "k1\nk2\nk3\nk4\nk5",
                           "steel_api_key": "k1"})
    cek("stok 5 key unik", keys == ["k1", "k2", "k3", "k4", "k5"])
    pub = eng.public_settings(dict(eng.DEFAULT_SETTINGS,
                                   steel_api_keys=keys))
    cek("public count/needed 5/5, secret tidak bocor",
        pub["steel_api_key_count"] == 5
        and pub["steel_api_key_needed"] == 5
        and "steel_api_keys" not in pub and "steel_api_key" not in pub)
    store = eng.Store(tempfile.mkdtemp())
    store.settings["steel_api_keys"] = keys
    e = eng.Engine(store, wd_loop=False)
    diambil = [e.acquire_key() for _ in range(50)]
    from collections import Counter
    cek("50 browser tersebar maks 10/key",
        Counter(diambil) == Counter({k: 10 for k in keys}))
    for k in diambil:
        e.release_key(k)
    cek("key dilepas semua", all(v == 0 for v in e.key_load.values()))
    # import backup panel lama: username + camelCase + password
    lama = _json.dumps([{"username": "akunlama", "cookieToken": "t",
                         "cookieKd": "kd", "sessionid": "123:abc"}])
    baru, ganti = e.import_data(lama, password="pwbackup")
    a = store.find("akunlama")
    cek("import panel lama username/camelCase",
        (baru, ganti) == (1, 0) and a["cookie_token"] == "t"
        and a["cookie_kd"] == "kd")
    # ZIP berpassword (ZipCrypto via zipfile tidak bisa nulis enkripsi;
    # pakai zip polos + password salah path diuji terpisah di bawah)
    buf = _io.BytesIO()
    with _zip.ZipFile(buf, "w") as z:
        z.writestr("backup.json", _json.dumps(
            {"accounts": [{"nama": "akunzip", "sessionid": "9:x"}]}))
    baru, _ = e.import_data(
        data_b64=_b64.b64encode(buf.getvalue()).decode(),
        filename="backup.zip", password="apaaja")
    cek("import ZIP berisi JSON", baru == 1 and store.find("akunzip"))
    try:
        e.import_data("{rusak", password="x")
        cek("JSON rusak ditolak jelas", False)
    except ValueError as ex:
        cek("JSON rusak ditolak jelas", "password backup" in str(ex))
    dash = (pathlib.Path(__file__).parent / "dashboard.py").read_text()
    cek("dashboard tanpa re-auth export/import",
        "Password dashboard salah" not in dash
        and "ISI PASSWORD BACKUP PANEL LAMA" in dash
        and "1 KEY PER BARIS" in dash)
    cek("polling tidak rerender isi saat fokus/dirty, statistik saja",
        "function inputSedangDipakai()" in dash
        and '["INPUT","TEXTAREA","SELECT"].includes(aktif.tagName)' in dash
        and "Object.keys(dirtyInputs).length>0" in dash
        and 'if(!paksa&&inputSedangDipakai()&&$("isi").innerHTML.trim())return;' in dash
        and 'oninput="cari=this.value" onchange="gambar(true)"' in dash)
    cek("polling tidak menghapus input Setting dirty",
        "dirtyInputs" in dash
        and 'addEventListener("input",catatDirty)' in dash
        and 'addEventListener("change",catatDirty)' in dash
        and "pulihkanDirty(fokus)" in dash
        and 'hapusDirty("s_")' in dash
        and "el.setSelectionRange(fokus.awal,fokus.akhir)" in dash)



class FakeLoc:
    def __init__(self, items):
        self.items = items
    @property
    def first(self):
        return self.items[0] if self.items else FakeBtn("", False)
    def count(self):
        return len(self.items)
    def nth(self, i):
        return self.items[i]
    def filter(self, has_text=None):
        if has_text is None:
            return self
        return FakeLoc([b for b in self.items
                        if has_text.search(b.text or "")])


class FakeBtn:
    def __init__(self, text="", visible=True, on_click=None):
        self.text = text
        self.visible = visible
        self.on_click = on_click
        self.clicked = 0
    def is_visible(self):
        return self.visible
    def inner_text(self):
        return self.text
    def click(self, timeout=None):
        self.clicked += 1
        if self.on_click:
            self.on_click()


class FakeIGPage:
    """Halaman IG dummy: role exact meleset, teks tombol nested."""
    def __init__(self, teks_halaman="", tombol=None, ikon=None):
        self.url = "https://www.instagram.com/target/"
        self.teks = teks_halaman
        self.tombol = tombol or []
        self.ikon = ikon or []
    def get_by_role(self, role, name=None, exact=False):
        return FakeLoc([])  # exact role sengaja gagal
    def locator(self, selector):
        if "aria-label" in selector or "title=" in selector:
            return FakeLoc([b for b in self.ikon
                            if f'"{b.text}"' in selector])
        return FakeLoc(self.tombol)
    def evaluate(self, js):
        return self.teks
    def wait_for_timeout(self, ms):
        pass


def test_tombol_follow_like_private_blank():
    # Follow private: tombol teks nested tetap ketemu + diklik
    state = {"following": False}
    btn_follow = FakeBtn(" Follow ")
    btn_following = FakeBtn("Following", visible=False)
    def sesudah_follow():
        btn_follow.visible = False
        btn_following.visible = True
    btn_follow.on_click = sesudah_follow
    page = FakeIGPage("This account is private",
                      tombol=[btn_follow, btn_following])
    hasil = sb._klik_follow(page, tunggu_ms=1000)
    cek("follow private: tombol ketemu walau role exact meleset",
        btn_follow.clicked == 1 and "berhasil" in hasil)
    # Like: ikon aria-label ketemu, sesudah klik Unlike
    ikon_like = FakeBtn("Like")
    ikon_unlike = FakeBtn("Unlike", visible=False)
    def sesudah_like():
        ikon_like.visible = False
        ikon_unlike.visible = True
    ikon_like.on_click = sesudah_like
    page = FakeIGPage("postingan", ikon=[ikon_like, ikon_unlike])
    hasil = sb._klik_like(page, tunggu_ms=1000)
    cek("like: ikon ketemu + verifikasi Unlike",
        ikon_like.clicked == 1 and "berhasil" in hasil)
    # Like private: jelas, tanpa klik
    page = FakeIGPage("This account is private")
    try:
        sb._klik_like(page, tunggu_ms=1000)
        cek("like private ditolak jelas", False)
    except sb.TargetUnavailable as e:
        cek("like private ditolak jelas",
            e.status == "private" and "klik belum terjadi" in str(e))
    # Blank: jelas, tanpa klik
    page = FakeIGPage("")
    try:
        sb._klik_follow(page, tunggu_ms=10)
        cek("follow blank ditolak jelas", False)
    except sb.TargetUnavailable as e:
        cek("follow blank ditolak jelas",
            e.status == "blank" and "klik belum terjadi" in str(e))
    dash = (pathlib.Path(__file__).parent / "dashboard.py").read_text()
    cek("sessionid + cookie dimasker type=password",
        'id="f_sess" type="password"' in dash
        and 'id="f_cookie" type="password"' in dash
        and '<textarea id="f_sess"' not in dash)



def test_filter_tugas_follow_like_saja():
    follow = [
        {"id": 1, "action": "follow", "target": "a", "left": 999, "reward": 1},
        {"id": 2, "action": "comment", "target": "b", "left": 999},
        {"id": 3, "type": "share", "target": "c", "left": 999},
        {"id": 4, "action": "like", "target": "d", "left": 999},
        {"id": 5, "target": "e", "left": 999, "reward": 2},
        {"id": 6, "action": "Follow_User", "target": "f", "left": 999},
        {"id": 7, "action": "follow", "net": "tiktok", "target": "g"},
        "bukan-dict",
    ]
    like = [
        {"id": 11, "action": "LIKE", "left": 999},
        {"id": 12, "task_type": "view", "left": 999},
        {"id": 13, "action": "follow", "left": 999},
        {"id": 14, "action": "like_post", "left": 999},
        {"id": 1, "action": "like", "left": 999},
    ]
    hasil = eng.merge_tasks(follow, like)
    ids = [(t["row"]["id"], t["action"]) for t in hasil]
    cek("filter tugas: hanya follow/like valid, lain+mismatch skip",
        ids == [(5, "follow"), (1, "follow"), (6, "follow"),
                (11, "like"), (14, "like")])
    cek("task_action jenis lain ditolak",
        eng.task_action({"action": "subscribe"}, "follow") is None
        and eng.task_action({"kind": "comment"}, "like") is None
        and eng.task_action({}, "follow") == "follow")


def test_pending_penuh_cap_lanjut():
    e, store = buat_engine()
    a = e.add_account("akun_contoh", '[{"name":"token","value":"t"},'
                      '{"name":"kd","value":"k"}]', "123%3Adummy")
    a["account_id"] = 1
    store.settings.update(tahan_tugas_detik=0, max_jam=25, max_hari=999)
    store.settings = eng.clean_settings(store.settings)
    cek("cap setting dikunci maks 10/jam 240/hari",
        store.settings["max_jam"] == 10
        and store.settings["max_hari"] == 240)
    now = time.time()
    cek("cap tunggu benar walau history lewat cap",
        eng.cap_wait([now - 3500] * 12, now, 10, 240)[1] <= 100)
    cek("history ms/masa depan dibersihkan",
        eng.clean_history([now * 1000, now + 99999, "x"], now)
        == [now])
    # pending uncertain lama: dibersihkan, tugas diblokir, tidak parkir
    a["pending"] = {"task_id": 999, "action": "follow", "target": "x",
                    "clicked": True, "uncertain": True, "time": now - 9999}
    a["claimed"] = [888]
    eng.normalize_account(a, now)
    cek("pending lama clear + uncertain diblokir, claimed tidak "
        "diblokir ulang tiap restart",
        a["pending"] is None and a["claimed"] == []
        and 999 in e._terlarang(a) and 888 not in e._terlarang(a))
    # semua tugas penuh ronde 1 -> fetch lagi tugas lain; gagal
    # sebelum klik tidak kena cap/jeda, pending tidak nyangkut
    tugas = {
        1: [{"row": {"id": 1, "target": "penuh", "left": 999},
             "action": "follow"}],
        2: [{"row": {"id": 2, "target": "blank", "left": 999},
             "action": "follow"}],
        3: [{"row": {"id": 3, "target": "bagus", "left": 999},
             "action": "follow"}],
    }
    antre = [tugas[1], tugas[2], tugas[3]]
    e.pr.fetch_tasks = lambda akun, larang: antre.pop(0)
    e.pr._post = lambda akun, path, body=None: (
        {"ok": False, "code": "SLOTS_TAKEN"} if "/1/" in path
        else {"ok": True})
    e.pr.fetch_wallet = lambda akun: {"balance": 0}
    e._pace_submit = lambda akun, stop: True
    e._api_check = lambda *x: None
    e.acquire_key = lambda stop=None, exclude=None: "k"
    e.release_key = lambda k: None
    hasil_steel = [
        {"status": "blank", "info": "blank", "clicked": False,
         "uncertain": False, "attempts": 1},
        {"status": "ok", "info": "klik", "clicked": True,
         "uncertain": False, "attempts": 1},
    ]
    asli = sb.do_action
    sb.do_action = lambda *x, **k: hasil_steel.pop(0)
    try:
        stop = threading.Event()
        cek("tugas penuh di-skip, lanjut tugas lain ronde berikut",
            e._satu_tugas(a, stop) is True)
        cek("gagal sebelum klik: cap/jeda tidak dicatat, pending clear",
            a["history"] == [] and a["last_action"] == 0
            and a["pending"] is None and 2 in e._terlarang(a)
            and 1 in e._terlarang(a))
        cek("tugas berikutnya jalan sesudah gagal/penuh",
            e._satu_tugas(a, stop) is True
            and len(a["history"]) == 1 and a["pending"] is None)
        # klik uncertain: pending clear, cap 1, tugas diblokir
        antre.append([{"row": {"id": 4, "target": "ragu", "left": 999},
                       "action": "follow"}])
        hasil_steel.append({"status": "macet", "info": "klik uncertain",
                            "clicked": True, "uncertain": True,
                            "attempts": 1})
        cek("klik uncertain: pending clear, cap dicatat, diblokir",
            e._satu_tugas(a, stop) is True and a["pending"] is None
            and len(a["history"]) == 2 and 4 in e._terlarang(a))
    finally:
        sb.do_action = asli


def test_log_profile_backoff_gone_bukti():
    # profile expired/org lain -> recreate tanpa profileId sekali
    bodies = []
    class Resp:
        def __init__(self, code, data): self.status_code, self._d = code, data
        def json(self): return self._d
    asli_post = sb.requests.post
    def post(url, headers=None, json=None, timeout=None):
        bodies.append(json)
        if len(bodies) == 1:
            return Resp(404, {"message": "Profile 'x' not found. It may "
                              "have expired or belong to a different "
                              "organization."})
        return Resp(200, {"id": "sess-baru", "websocketUrl": "ws://x",
                          "profileId": "prof-baru"})
    sb.requests.post = post
    try:
        sess = sb.create_session("k", AKUN, dict(SETTING, proxy_on=True, proxy_host="proxy.contoh", proxy_user="u", proxy_pass="p"))
    finally:
        sb.requests.post = asli_post
    cek("profile expired/org: recreate profile baru sekali",
        sess["profileId"] == "prof-baru" and sess["_profile_recreated"]
        and bodies[0].get("profileId") == "prof-dummy"
        and "profileId" not in bodies[1])
    e, store = buat_engine()
    a = e.add_account("akun_log", '[{"name":"token","value":"t"},'
                      '{"name":"kd","value":"k"}]', "123%3Adummy")
    a["account_id"] = 1
    e._pace_submit = lambda akun, stop: True
    antre = [[{"row": {"id": 10, "target": "gone", "left": 999},
               "action": "follow"},
              {"row": {"id": 11, "target": "gone", "left": 999},
               "action": "follow"}]]
    e.pr.fetch_tasks = lambda akun, larang: antre.pop(0) if antre else []
    starts = []
    def post_pr(akun, path, body=None):
        starts.append(path)
        return {"ok": False, "code": "IG_ACCOUNT_GONE"}
    e.pr._post = post_pr
    cek("IG_ACCOUNT_GONE: target sama di-skip tanpa start ulang",
        e._satu_tugas(a, threading.Event()) is False
        and len(starts) == 1 and 10 in e._terlarang(a))
    antre.append([{"row": {"id": 12, "target": "ramai", "left": 999},
                   "action": "follow"}])
    e.pr._post = lambda akun, path, body=None: {
        "ok": False, "error": "Too many requests. Please slow down."}
    cek("start Too many requests: backoff global, bukan spam tugas lain",
        e._satu_tugas(a, threading.Event()) is True
        and e.start_backoff_until > time.time() + 50
        and 12 not in eng.blocked_ids(a))
    e._catat_steel(a, {"profile_id": "", "session_id": "sess-bukti",
                       "attempts": 1, "info": "bukti"}, "k")
    cek("profile expired dibersihkan + bukti session tersimpan",
        a["steel_profile_id"] == ""
        and a["steel_last_session_id"] == "sess-bukti")
    dash = pathlib.Path(__file__).with_name("dashboard.py").read_text()
    cek("dashboard link bukti session Steel",
        "app.steel.dev/sessions/" in dash
        and "Bukti session terakhir" in dash)



def test_fix_egi_proxy_dan_pacing():
    d = eng.DEFAULT_SETTINGS
    cek("default Egi paralel50 stagger15 proxy mati cap10 jeda2 reuse720 pacing4",
        d["paralel"] == 50 and d["stagger_detik"] == 15
        and d["proxy_on"] is False
        and d["pacing_global_detik"] == 4
        and d["max_jam"] == 10 and d["jeda_menit"] == 2
        and d["reuse_session_detik"] == 720
        and d["tahan_tugas_detik"] == 60
        and d["jeda_cek_kosong_detik"] == 60
        and d["retry_tugas"] == 2 and d["klik_timeout_ms"] == 15000
        and d["auto_start"] is False and d["kuota_aktif"] is False
        and d["unfollow_aktif"] is False and d["surfing_aktif"] is False)
    # setting live lama proxy nyala/stagger2: migrasi sekali ke
    # proxy mati + stagger15 (keputusan Egi), paralel50 tetap
    tmp = tempfile.mkdtemp()
    st0 = eng.Store(tmp)
    st0.settings.update(paralel=50, stagger_detik=2, proxy_on=True,
                        jeda_menit=6, reuse_session_detik=0,
                        pacing_global_detik=1)
    # file live lama: belum ada flag migrasi
    st0.settings.pop("migrasi_proxy_opsional", None)
    st0.settings.pop("migrasi_session_reuse", None)
    st0.settings.pop("migrasi_pacing_pr", None)
    st0.save()
    st1 = eng.Store(tmp)
    cek("migrasi lama: paralel50 proxy mati stagger15 jeda2 reuse720 cap10",
        st1.settings["paralel"] == 50
        and st1.settings["stagger_detik"] == 15
        and st1.settings["jeda_menit"] == 2
        and st1.settings["reuse_session_detik"] == 720
        and st1.settings["max_jam"] == 10
        and st1.settings["proxy_on"] is False
        and st1.settings["pacing_global_detik"] == 4
        and not any("di-clamp" in e["text"] for e in st1.events))
    # sesudah migrasi, pilihan Egi dihormati (nyalakan lagi boleh)
    st1.settings.update(proxy_on=True, stagger_detik=2, jeda_menit=6,
                        pacing_global_detik=1)
    st1.save()
    st2 = eng.Store(tmp)
    cek("sesudah migrasi pilihan proxy/stagger Egi tetap",
        st2.settings["proxy_on"] is True
        and st2.settings["stagger_detik"] == 2
        and st2.settings["jeda_menit"] == 6
        and st2.settings["pacing_global_detik"] == 1)
    # start_all stagger: delay i*15, bukan serentak
    e_st, store_st = buat_engine()
    store_st.settings.update(proxy_on=False, stagger_detik=15)
    delays = []
    e_st.start = lambda nama, delay=0: delays.append(delay) or "ok"
    for nm in ("st_a", "st_b", "st_c"):
        e_st.add_account(nm, '[{"name":"token","value":"t"},'
                         '{"name":"kd","value":"k"}]', "123%3Adummy")
    e_st.start_all()
    cek("Jalankan Semua stagger 0/15/30 detik, tidak serentak",
        delays == [0, 15, 30])
    # proxy mati: cek_proxy tidak memarkir, _proxy_sehat True
    e_np, store_np = buat_engine()
    e_np.cek_proxy_akun = lambda a, paksa=False: eng.Engine.cek_proxy_akun(e_np, a, paksa)
    store_np.settings["proxy_on"] = False
    a_np = e_np.add_account("akun_np", '[{"name":"token","value":"t"},'
                            '{"name":"kd","value":"k"}]', "123%3Adummy")
    a_np["proxy_until"] = time.time() + 9999
    a_np["proxy_cek_ok"] = False
    a_np["rest_info"] = "proxy gagal lama"
    a_np["rest_until"] = time.time() + 9999
    cek("proxy mati sehat + sisa jeda proxy lama dibersihkan",
        e_np._proxy_sehat(a_np) is True
        and a_np["proxy_until"] == 0 and a_np["rest_until"] == 0
        and "MATI" in e_np.cek_proxy("akun_np"))
    # pacing global: slot kedua menunggu gap
    e, store = buat_engine()
    store.settings["pacing_global_detik"] = 1
    t0 = time.time()
    e._pace_global({"nama": "a"})
    e._pace_global({"nama": "b"})
    cek("pacing global antar akun", time.time() - t0 >= 0.9)
    # semaphore sebelum claim: fetch tidak jalan saat slot penuh
    e2, store2 = buat_engine()
    store2.settings["paralel"] = 1
    e2.refresh_semaphore()
    a2 = e2.add_account("akun_sem", '[{"name":"token","value":"t"},'
                        '{"name":"kd","value":"k"}]', "123%3Adummy")
    a2["account_id"] = 1
    fetch = {"n": 0}
    e2.pr.fetch_tasks = lambda akun, larang: fetch.__setitem__(
        "n", fetch["n"] + 1) or []
    e2.semaphore.acquire()
    th = threading.Thread(target=e2._satu_tugas,
                          args=(a2, threading.Event()), daemon=True)
    th.start()
    time.sleep(0.3)
    cek("semaphore sebelum fetch/claim", fetch["n"] == 0)
    e2.semaphore.release()
    th.join(5)
    cek("fetch jalan sesudah slot bebas", fetch["n"] == 1)
    # backoff diperpanjang + circuit breaker + log grup
    e._catat_start_rate_limit("a")
    sampai1 = e.start_backoff_until
    e._catat_start_rate_limit("b")
    cek("backoff tidak diperpanjang request in-flight bersamaan",
        e.start_backoff_until == sampai1)
    e.start_backoff_until = time.time() - 1
    e._catat_start_rate_limit("c")
    cek("kena lagi sesudah backoff habis naik level 120",
        e.start_backoff_until > time.time() + 100)
    e.start_backoff_until = 0
    for _ in range(eng.CIRCUIT_BATAS):
        e._catat_start_error("a", "dummy")
    cek("circuit breaker pause global",
        e.circuit_until > time.time() + 60)
    n0 = len(store.events)
    for _ in range(3):
        store.log("error sama dummy", "error", "a")
    cek("log error berulang digrup hitungan",
        len(store.events) == n0 + 1
        and store.events[-1]["count"] == 3)
    # blacklist persisten lintas restart + dedupe lintas akun
    e.gone_until["999"] = time.time() + 3600
    e.gone_until["targetgone"] = time.time() + 3600
    store.save()
    st2 = eng.Store(store.dir)
    cek("blacklist IG_ACCOUNT_GONE persisten",
        "999" in st2.gone_until and "targetgone" in st2.gone_until)
    # parsing proxy format umum + error tanpa password
    for teks, scheme in [
            ("user:pass@proxy.contoh:8080", "http"),
            ("http://user:pass@proxy.contoh:8080", "http"),
            ("socks5://user:pass@proxy.contoh:1080", "socks5"),
            ("proxy.contoh:8080:user:pass", "http"),
            ("proxy.contoh:8080", "http")]:
        hasil = eng.parse_proxy(teks)
        cek(f"parse proxy {scheme} {teks.split('@')[-1]}",
            hasil["proxy_scheme"] == scheme
            and hasil["proxy_host"] == "proxy.contoh")
    try:
        eng.parse_proxy("user:rahasia@proxy.contoh:bukanport")
        cek("parse proxy rusak ditolak", False)
    except ValueError as ex:
        cek("parse proxy rusak jelas tanpa password",
            "rahasia" not in str(ex) and "port" in str(ex))
    # auth diteruskan ke Steel proxyUrl, scheme + encoding
    sp = dict(SETTING, proxy_on=True, proxy_scheme="socks5",
              proxy_host="proxy.contoh", proxy_port=1080,
              proxy_user="user__cr.id", proxy_pass="p@ss:word")
    body = eng.steel_payload(dict(AKUN), sp, "k")
    cek("auth proxy diteruskan ke proxyUrl Steel",
        body["proxyUrl"].startswith("socks5://user__cr.id:")
        and "sessid" not in body["proxyUrl"]
        and "p%40ss%3Aword@proxy.contoh:1080" in body["proxyUrl"])
    # tidak ada fallback tanpa proxy: format kotor -> session ditolak
    panggilan = {"n": 0}
    asli_post = sb.requests.post
    sb.requests.post = lambda *a, **k: panggilan.__setitem__(
        "n", panggilan["n"] + 1)
    try:
        try:
            sb.create_session("k", dict(AKUN), dict(
                sp, proxy_host="http://proxy.contoh:1080"))
            cek("proxy format kotor ditolak", False)
        except sb.SteelError as ex:
            cek("tidak ada fallback tanpa proxy",
                panggilan["n"] == 0 and "proxy" in str(ex).lower())
    finally:
        sb.requests.post = asli_post
    # klasifikasi error proxy
    cek("error proxy terklasifikasi",
        "auth" in eng.classify_proxy_error("407", 407)
        and "TUNNEL" in eng.classify_proxy_error(
            "ERR_TUNNEL_CONNECTION_FAILED")
        and "CLOSED" in eng.classify_proxy_error(
            "ERR_CONNECTION_CLOSED")
        and "timeout" in eng.classify_proxy_error("timed out"))
    # cek proxy gagal = jeda + tidak claim; ok = exit IP
    e3, store3 = buat_engine()
    e3.cek_proxy_akun = eng.Engine.cek_proxy_akun.__get__(e3)
    a3 = e3.add_account("akun_proxy", '[{"name":"token","value":"t"},'
                        '{"name":"kd","value":"k"}]', "123%3Adummy")
    a3["account_id"] = 1
    asli_get = eng.requests.get
    def get_gagal(*a, **k):
        raise eng.requests.ConnectionError(
            "ERR_TUNNEL_CONNECTION_FAILED dummy-pass")
    eng.requests.get = get_gagal
    try:
        pesan = e3.cek_proxy("akun_proxy")
    finally:
        eng.requests.get = asli_get
    cek("cek proxy gagal: jeda + error ringkas tanpa password",
        "PROXY GAGAL" in pesan and "TUNNEL" in pesan
        and a3["rest_until"] > time.time()
        and "dummy-pass" not in pesan
        and all("dummy-pass" not in ev["text"]
                for ev in store3.events))
    fetch3 = {"n": 0}
    e3.pr.fetch_tasks = lambda akun, larang: fetch3.__setitem__(
        "n", fetch3["n"] + 1) or []
    eng.requests.get = get_gagal
    try:
        a3["proxy_cek_time"] = 0
        e3._satu_tugas(a3, threading.Event())
    finally:
        eng.requests.get = asli_get
    cek("proxy gagal: tugas tidak di-claim/fetch", fetch3["n"] == 0)
    class RespIP:
        status_code = 200
        def raise_for_status(self): pass
        def json(self): return {"ip": "203.0.113.7"}
    eng.requests.get = lambda *a, **k: RespIP()
    try:
        pesan = e3.cek_proxy("akun_proxy")
    finally:
        eng.requests.get = asli_get
    cek("cek proxy ok tampil exit IP + jeda bersih",
        "PROXY OK" in pesan and "203.0.113.7" in pesan
        and a3["proxy_cek_ok"] and a3["rest_until"] == 0)
    # profile recover tanpa profileId di respons create
    bodies = []
    class Resp:
        def __init__(self, code, data):
            self.status_code, self._d = code, data
        def json(self): return self._d
    def post2(url, headers=None, json=None, timeout=None):
        bodies.append(json)
        if len(bodies) == 1:
            return Resp(404, {"message": "Profile 'x' not found. "
                              "expired different organization"})
        return Resp(200, {"id": "sess-recover",
                          "websocketUrl": "ws://x"})
    asli_get_sb = sb.requests.get
    sb.requests.post = post2
    sb.requests.get = lambda *a, **k: (_ for _ in ()).throw(
        AssertionError("GET session/profiles tidak boleh dipanggil"))
    try:
        sess = sb.create_session("k", dict(AKUN), sp)
    finally:
        sb.requests.post = asli_post
        sb.requests.get = asli_get_sb
    cek("profile recover cara lama: tanpa GET session endpoint",
        "profileId" not in sess and sess["_profile_recreated"]
        and "profileId" in bodies[0] and "profileId" not in bodies[1])
    a3["steel_profiles"] = {}
    e3._catat_steel(a3, {"profile_id": "", "profile_recreated": True,
                         "session_id": "sess-x", "attempts": 1}, "key1")
    cek("profile recover tanpa ID: marker pending per key tersimpan",
        a3["steel_profiles"][eng.steel_key_id("key1")]
        == "pending:sess-x"
        and "profileId" not in eng.steel_payload(a3, sp, "key1"))
    # tombol hilang klasifikasi + klik timeout terverifikasi
    page = FakeIGPage("Log in to Instagram")
    try:
        sb._klik_follow(page, tunggu_ms=10)
        cek("tombol hilang login terklasifikasi", False)
    except sb.TargetUnavailable as ex:
        cek("tombol hilang login terklasifikasi", ex.status == "login")
    state = {"following": False}
    btn = FakeBtn("Follow")
    btn_fol = FakeBtn("Following", visible=False)
    def klik_timeout():
        btn.visible = False
        btn_fol.visible = True
        raise TimeoutError("klik timeout dummy")
    btn.on_click = klik_timeout
    page = FakeIGPage("profil", tombol=[btn, btn_fol])
    hasil = sb._klik_follow(page, tunggu_ms=1000, klik_ms=15000)
    cek("klik timeout diverifikasi sebelum uncertain",
        "terverifikasi" in hasil)
    cek("klik timeout dari setting 15 detik",
        sb._klik_ms({"klik_timeout_ms": 15000}) == 15000
        and sb._klik_ms({}) == 15000)
    # pacing 0 = mati, tidak menunggu
    e.store.settings["pacing_global_detik"] = 0
    e._pace_next = time.time() + 30
    t0 = time.time()
    e._pace_global({"nama": "a"})
    cek("pacing 0 mati tidak menunggu", time.time() - t0 < 0.5)
    e.store.settings["pacing_global_detik"] = 1
    # cek proxy semua: 12 akun bersamaan, semua ok
    e4, store4 = buat_engine()
    for i in range(12):
        a4 = e4.add_account(f"akun_cp{i}", '[{"name":"token","value":"t"},'
                            '{"name":"kd","value":"k"}]', "123%3Adummy")
        a4["account_id"] = i + 1
    e4.cek_proxy_akun = lambda a, paksa=False: True
    cek("cek proxy semua 12 akun ok",
        "12 OK, 0 GAGAL" in e4.cek_proxy())
    # bind publik default
    dash = (pathlib.Path(__file__).parent / "dashboard.py").read_text()
    inst = (pathlib.Path(__file__).parent / "install.sh").read_text()
    cek("bind dashboard publik default + cek proxy di UI",
        'DASHBOARD_BIND", "0.0.0.0"' in dash
        and "DASHBOARD_BIND=0.0.0.0" in inst
        and "CEK PROXY" in dash and "PROXY GAGAL" in dash
        and "dummy-pass" not in dash)


def test_pacing_pr_anti_too_many():
    # GET daftar tugas single-flight: 10 akun bersamaan halaman sama
    # = 1 fetch nyata, sisanya pakai cache (anti stampede).
    pr = eng.PrClient({})
    hit = {"n": 0}
    def fake_get(a, path, referer="/tasks"):
        hit["n"] += 1
        time.sleep(0.05)
        return {"list": {"rows": [{"id": 1}]}}
    pr._get = fake_get
    ths = [threading.Thread(target=pr._task_rows,
                            args=({"nama": f"a{i}"}, "follow", 1))
           for i in range(10)]
    [t.start() for t in ths]; [t.join() for t in ths]
    cek("GET tugas single-flight 10 akun 1 fetch", hit["n"] == 1)
    # Wallet tidak fetch tiap sukses: saldo segar <2mnt dilewati,
    # paksa tetap fetch.
    pr2 = eng.PrClient({})
    hit2 = {"n": 0}
    pr2._get = lambda a, path, referer="/wallet": hit2.__setitem__(
        "n", hit2["n"] + 1) or {"ok": True, "balance": 0.05}
    akun = {"nama": "w", "balance": 0.05, "balance_time": time.time()}
    pr2.fetch_wallet(akun)
    cek("wallet segar tidak fetch ulang", hit2["n"] == 0)
    pr2.fetch_wallet(akun, paksa=True)
    cek("wallet paksa tetap fetch", hit2["n"] == 1)
    # Rotate key maks 10/key: 25 reservasi akun tersebar 10/10/5,
    # akun ke-26 menunggu (tidak ada key ke-4) bukan tembus 11.
    e, store = buat_engine()
    store.settings["steel_api_key"] = ""
    store.settings["steel_api_keys"] = ["k1", "k2", "k3"]
    keys = [e.acquire_key_akun(f"akun{i}") for i in range(30)]
    from collections import Counter
    cek("rotate key maks 10 browser/key (30 akun 3 key)",
        sorted(Counter(keys).values()) == [10, 10, 10])


def test_stagger_countdown_wake():
    e, store = buat_engine()
    a = e.add_account("akun_stagger", '[{"name":"token","value":"t"},'
                      '{"name":"kd","value":"k"}]', "123%3Adummy")
    a["account_id"] = 1
    # Worker stagger 2 detik: wake_at terisi, lalu bangun & ambil tugas
    ambil = {"n": 0}
    def fetch_kosong(akun, larang):
        ambil["n"] += 1
        return []
    e.pr.fetch_tasks = fetch_kosong
    store.settings["jeda_cek_kosong_detik"] = 60
    t0 = time.time()
    e.start("akun_stagger", delay=2)
    time.sleep(0.3)
    st = e.public_status()["accounts"][0]
    cek("stagger countdown wake_at live, bukan teks statis",
        st["status"] == "stagger" and st["wake_at"] > time.time()
        and 0 < st["wake_sisa_detik"] <= 2
        and "mulai dalam" not in st["info"])
    batas = time.time() + 5
    while ambil["n"] == 0 and time.time() < batas:
        time.sleep(0.1)
    cek("worker bangun sesudah stagger 2 detik, ambil tugas",
        ambil["n"] >= 1 and time.time() - t0 < 5)
    st = e.public_status()["accounts"][0]
    cek("status stagger basi dibersihkan sesudah bangun",
        st["status"] != "stagger")
    e.stop("akun_stagger")
    # GET daftar tugas bebas antre pacing, POST tetap kena gap
    e2, store2 = buat_engine()
    store2.settings["pacing_global_detik"] = 5
    e2._pace_next = time.time() + 30
    t0 = time.time()
    e2._pace_global({"nama": "a"}, kind="get")
    cek("GET tugas tidak antre pacing menit-menitan",
        time.time() - t0 < 0.5)
    # Antre pacing tanpa reservasi hantu: 5 penunggu POST bersamaan
    # tidak memesan slot 5x gap ke masa depan.
    e3, store3 = buat_engine()
    store3.settings["pacing_global_detik"] = 1
    e3._pace_global({"nama": "pertama"})
    hasil = []
    def antre(nama):
        e3._pace_global({"nama": nama})
        hasil.append(nama)
    ths = [threading.Thread(target=antre, args=(f"akun{i}",),
                            daemon=True) for i in range(5)]
    for th in ths:
        th.start()
    time.sleep(0.3)
    cek("pacing tanpa reservasi slot hantu jauh",
        e3._pace_next - time.time() <= 1.1)
    for th in ths:
        th.join(10)
    cek("semua antre pacing akhirnya bangun", len(hasil) == 5)
    # Dashboard countdown tick 1 detik tanpa rerender
    dash = (pathlib.Path(__file__).parent / "dashboard.py").read_text()
    cek("dashboard countdown live data-wake",
        "data-wake" in dash and "sisaDetik" in dash
        and "bangun, lanjut" in dash)



def test_splash_proxy_lambat_retry_ip_baru():
    # Timeout goto/splash: tiap retry session baru IP rotate (salt naik),
    # bukan IP lambat yang sama.
    akun = dict(AKUN, proxy_salt=0)
    salt_terlihat = []
    def attempt_timeout(api_key, account, settings, url, aksi, deps):
        salt_terlihat.append(account.get("proxy_salt"))
        if len(salt_terlihat) < 3:
            raise sb.StageTimeout("IG splash/blank", "15 detik")
        return {"status": "ok", "info": "klik follow", "clicked": True,
                "profile_id": "prof-dummy"}
    hasil = sb.do_action("k", akun, dict(SETTING, retry_tugas=2),
                         "follow", "target_contoh",
                         _deps={"attempt_once": attempt_timeout,
                                "sleep": lambda x: None})
    cek("splash timeout retry IP rotate tiap percobaan",
        hasil["status"] == "ok" and salt_terlihat == [0, 1, 2]
        and hasil["proxy_salt"] == 2 and akun["proxy_salt"] == 2)
    # proxy_failed sebelum klik ikut retry IP baru, bukan langsung jeda
    akun = dict(AKUN, proxy_salt=5)
    salt_terlihat.clear()
    def attempt_proxy(api_key, account, settings, url, aksi, deps):
        salt_terlihat.append(account.get("proxy_salt"))
        if len(salt_terlihat) < 3:
            return {"status": "proxy_failed", "info": "tunnel gagal",
                    "clicked": False, "profile_id": "prof-dummy"}
        return {"status": "ok", "info": "klik follow", "clicked": True,
                "profile_id": "prof-dummy"}
    hasil = sb.do_action("k", akun, dict(SETTING, retry_tugas=2),
                         "follow", "target_contoh",
                         _deps={"attempt_once": attempt_proxy,
                                "sleep": lambda x: None})
    cek("proxy_failed retry IP rotate sebelum jeda",
        hasil["status"] == "ok" and salt_terlihat == [5, 6, 7])
    # goto wait_until=commit timeout pendek; splash dipotong
    # T_SPLASH_MS, tidak nunggu full load/domcontentloaded.
    class LocKosong:
        def count(self):
            return 0
        @property
        def first(self):
            return self
        def filter(self, **kw):
            return self
        def nth(self, i):
            return self
        def is_visible(self):
            return False
    class PageSplash:
        url = "https://www.instagram.com/target_contoh/"
        goto_kw = None
        def goto(self, url, **kw):
            PageSplash.goto_kw = kw
        def evaluate(self, js):
            return ""
        def get_by_role(self, *a, **kw):
            return LocKosong()
        def locator(self, selector):
            return LocKosong()
        def wait_for_timeout(self, ms):
            time.sleep(0.01)
    class CtxSplash(FakeContext):
        pages = [PageSplash()]
    class BrowserSplash:
        contexts = [CtxSplash()]
        def close(self):
            pass
    splash_asli = sb.T_SPLASH_MS
    sb.T_SPLASH_MS = 200
    try:
        hasil = sb.do_action(
            "k", dict(AKUN), dict(SETTING, retry_tugas=0),
            "follow", "target_contoh",
            _deps={"create_session": lambda *a: {
                       "id": "sess-dummy", "websocketUrl": "ws://dummy",
                       "profileId": "prof-dummy"},
                   "release_session": lambda *a: 0.0,
                   "connect": lambda s: BrowserSplash(),
                   "sleep": lambda x: None})
    finally:
        sb.T_SPLASH_MS = splash_asli
    cek("goto commit timeout 20 detik, splash dipotong jadi timeout",
        PageSplash.goto_kw == {"wait_until": "commit",
                               "timeout": sb.T_GOTO_MS}
        and sb.T_GOTO_MS == 20_000 and sb.T_SPLASH_MS == 15_000
        and hasil["status"] == "timeout" and not hasil["clicked"]
        and "splash" in hasil["info"])
    # Tombol muncul walau teks body kosong: langsung siap, tidak
    # nunggu full load.
    page = FakeIGPage("", tombol=[FakeBtn("Follow")])
    cek("tombol follow terlihat = siap walau splash teks kosong",
        sb._tunggu_siap(page, "follow") == "ok")


def test_sisa_istirahat_proxy_lama_bangun():
    # Load state lama proxy MATI: sisa PROXY GAGAL clear sejak load,
    # jeda non-proxy (429) tetap dihormati.
    tmp = tempfile.mkdtemp()
    st0 = eng.Store(tmp)
    st0.settings.update(proxy_on=False, migrasi_proxy_opsional=True)
    a0 = eng.new_account("akun_proxy_lama")
    a0.update(proxy_until=time.time() + 9999, proxy_info="tunnel",
              proxy_cek_ok=False, proxy_cek_time=int(time.time()),
              proxy_cek_error="tunnel proxy gagal", proxy_ip="1.2.3.4",
              rest_until=time.time() + 9999,
              rest_info="proxy gagal sesudah retry ganti IP, jeda 20 menit")
    b0 = eng.new_account("akun_429")
    b0.update(rest_until=time.time() + 9999,
              rest_info="429 Too Many Requests (bukan suspend)")
    c0 = eng.new_account("akun_tanpa_proxy")
    c0.update(rest_until=time.time() + 9999,
              rest_info="koneksi IG gagal tanpa proxy, jeda 10 menit")
    st0.accounts = [a0, b0, c0]
    st0.save()
    st1 = eng.Store(tmp)
    a1, b1, c1 = st1.accounts
    cek("load proxy mati: sisa istirahat PROXY GAGAL lama clear",
        a1["rest_until"] == 0 and a1["rest_info"] == ""
        and a1["proxy_until"] == 0 and a1["proxy_cek_ok"] is None
        and a1["proxy_cek_error"] == "" and a1["proxy_ip"] == "")
    cek("load proxy mati: jeda 429 + koneksi tanpa proxy tetap",
        b1["rest_until"] > time.time()
        and c1["rest_until"] > time.time())
    # Worker sedang tidur istirahat proxy, proxy dimatikan di tengah:
    # bangun <5 detik dan ambil tugas, tidak menunggu sisa jeda.
    e, store = buat_engine()
    a = e.add_account("akun_bangun", '[{"name":"token","value":"t"},'
                      '{"name":"kd","value":"k"}]', "123%3Adummy")
    a["account_id"] = 1
    a.update(proxy_until=time.time() + 9999, proxy_cek_ok=False,
             proxy_cek_error="tunnel proxy gagal",
             rest_until=time.time() + 9999,
             rest_info="proxy gagal sesudah retry ganti IP, jeda 20 menit")
    ambil = {"n": 0}
    e.pr.fetch_tasks = lambda akun, larang: ambil.__setitem__(
        "n", ambil["n"] + 1) or []
    store.settings["jeda_cek_kosong_detik"] = 60
    e.start("akun_bangun")
    time.sleep(0.4)
    cek("worker tidur istirahat proxy saat proxy masih nyala",
        ambil["n"] == 0
        and e.public_status()["accounts"][0]["proxy_gagal"] is True)
    store.settings["proxy_on"] = False
    n = e.bersihkan_sisa_proxy_semua()
    batas = time.time() + 5
    while ambil["n"] == 0 and time.time() < batas:
        time.sleep(0.1)
    st = e.public_status()["accounts"][0]
    cek("proxy dimatikan: worker bangun + ambil tugas tanpa proxy",
        n == 1 and ambil["n"] >= 1 and a["rest_until"] == 0)
    cek("proxy mati: kartu tidak PROXY GAGAL, sisa istirahat 0",
        st["proxy_gagal"] is False and st["rest_sisa_detik"] == 0
        and st["proxy_cek_error"] == "" and st["proxy_on"] is False)
    e.stop("akun_bangun")
    # Start langsung saat proxy mati juga clear (tidak tidur dulu)
    e2, store2 = buat_engine()
    store2.settings["proxy_on"] = False
    a2 = e2.add_account("akun_start", '[{"name":"token","value":"t"},'
                        '{"name":"kd","value":"k"}]', "123%3Adummy")
    a2["account_id"] = 1
    a2.update(rest_until=time.time() + 9999,
              rest_info="proxy wajib NYALA (Setting > Proxy rotate)")
    ambil2 = {"n": 0}
    e2.pr.fetch_tasks = lambda akun, larang: ambil2.__setitem__(
        "n", ambil2["n"] + 1) or []
    store2.settings["jeda_cek_kosong_detik"] = 60
    e2.start("akun_start")
    batas = time.time() + 5
    while ambil2["n"] == 0 and time.time() < batas:
        time.sleep(0.1)
    cek("start proxy mati: sisa proxy wajib lama clear, langsung jalan",
        ambil2["n"] >= 1 and a2["rest_until"] == 0)
    e2.stop("akun_start")
    dash = (pathlib.Path(__file__).parent / "dashboard.py").read_text()
    cek("dashboard simpan proxy mati ikut clear sisa proxy",
        "bersihkan_sisa_proxy_semua" in dash)



def test_session_reuse_idle_dan_suspend_stop_total():
    # --- session Steel dipakai ulang idle antar tugas maks 12 menit ---
    sb.release_all_pooled()
    buat = {"n": 0}
    lepas = []

    class PageReuse(FakeIGPage):
        def goto(self, url, **kw):
            self.url = url
            # target baru: tombol Follow tampil lagi
            for b in self.tombol:
                b.visible = b.text.strip() == "Follow"

    btn_follow = FakeBtn("Follow")
    btn_following = FakeBtn("Following", visible=False)
    btn_follow.on_click = lambda: (
        setattr(btn_follow, "visible", False),
        setattr(btn_following, "visible", True))
    page = PageReuse("profil target", tombol=[btn_follow, btn_following])

    class CtxReuse(FakeContext):
        pages = [page]

    class BrowserReuse:
        contexts = [CtxReuse()]

        def close(self):
            pass

    def create(api_key, account, settings):
        buat["n"] += 1
        return {"id": f"sess-reuse-{buat['n']}",
                "websocketUrl": "ws://dummy", "profileId": "prof-dummy"}

    def release(api_key, sid):
        lepas.append(sid)
        return 0.01

    deps = {"create_session": create, "release_session": release,
            "connect": lambda s: BrowserReuse(),
            "sleep": lambda x: None}
    akun = dict(AKUN, nama="akun_reuse")
    setting = dict(SETTING, proxy_on=False, jeda_menit=2,
                   reuse_session_detik=720, retry_tugas=0)
    h1 = sb.do_action("k", akun, setting, "follow", "target_satu",
                      _deps=deps)
    h2 = sb.do_action("k", akun, setting, "follow", "target_dua",
                      _deps=deps)
    cek("session idle dipakai ulang antar tugas, tidak bikin baru",
        h1["status"] == h2["status"] == "ok"
        and buat["n"] == 1 and lepas == []
        and h1["session_alive"] and h2["session_alive"]
        and h2["session_reused"] and h2["sessions_created"] == 0
        and sb.pooled_info("akun_reuse") is not None)
    # Umur >12 menit: session lama dilepas, buat baru.
    sb._POOL["akun_reuse"]["dibuat"] -= 721
    h3 = sb.do_action("k", akun, setting, "follow", "target_tiga",
                      _deps=deps)
    cek("session umur >12 menit dilepas + buat baru",
        h3["status"] == "ok" and buat["n"] == 2
        and lepas == ["sess-reuse-1"] and not h3["session_reused"])
    # STOP akun: session idle langsung dilepas.
    sb.release_pooled("akun_reuse")
    cek("STOP lepas session idle",
        lepas == ["sess-reuse-1", "sess-reuse-2"]
        and sb.pooled_info("akun_reuse") is None)
    # SUSPEND: session tidak dipakai ulang, langsung dilepas.
    page.teks = "We suspended your account"
    h4 = sb.do_action("k", akun, setting, "follow", "target_empat",
                      _deps=deps)
    cek("suspend: session langsung dilepas, tidak idle",
        h4["status"] == "suspend" and not h4["session_alive"]
        and lepas[-1] == "sess-reuse-3"
        and sb.pooled_info("akun_reuse") is None)
    page.teks = "profil target"

    # --- engine: SUSPEND langsung tab Suspend + STOP total ---
    e, store = buat_engine()
    store.settings.update(proxy_on=False, jeda_menit=2,
                          reuse_session_detik=720, stagger_detik=15,
                          tahan_tugas_detik=0, pacing_global_detik=0)
    a = e.add_account("akun_suspend", '[{"name":"token","value":"t"},'
                      '{"name":"kd","value":"k"}]', "123%3Adummy")
    a["account_id"] = 1
    ambil = {"n": 0}

    def fetch_tasks(akun_, larang):
        ambil["n"] += 1
        return [{"action": "follow",
                 "row": {"id": 77, "reward": 0.001, "left": 999,
                         "target": "target_suspend"}}]

    e.pr.fetch_tasks = fetch_tasks
    e.pr._post = lambda akun_, path, body=None: {"ok": True}
    asli = sb.do_action
    sb.do_action = lambda *x, **k: {
        "status": "suspend", "info": "challenge_required dummy",
        "clicked": False, "attempts": 1, "sessions_created": 1,
        "session_alive": False, "profile_id": "prof-dummy",
        "session_id": "sess-suspend"}
    try:
        e.start("akun_suspend")
        batas = time.time() + 5
        while "akun_suspend" in e.running and time.time() < batas:
            time.sleep(0.05)
        time.sleep(0.3)
    finally:
        sb.do_action = asli
    st = e.public_status()
    kartu = [x for x in st["accounts"] if x["nama"] == "akun_suspend"][0]
    cek("SUSPEND langsung tab Suspend + STOP total, tidak jalan lagi",
        a["suspend_parked"] and kartu["tab"] == "suspend"
        and kartu["status"] == "SUSPEND" and not kartu["running"]
        and "akun_suspend" not in e.running
        and "akun_suspend" not in e.desired
        and ambil["n"] == 1 and st["stats"]["suspend"] == 1)
    cek("SUSPEND tidak ikut Jalankan Semua / start ditolak",
        "recheck manual" in e.start("akun_suspend"))
    e.stop_all()


def test_login_stop_logout_stop_total():
    # Klasifikasi halaman login dari log live: tombol Open
    # Instagram / Log in / Sign up = LOGOUT, bukan MACET.
    cek("tombol open instagram+log in+sign up = login",
        eng.classify_page("open instagram,log in,sign up") == "login"
        and eng.classify_page("Log in Sign up") == "login"
        and eng.classify_page("Masuk Daftar") == "login")
    cek("profil normal tidak salah login",
        eng.classify_page("Follow 100 posts Following") == "ok"
        and eng.classify_page("Follow Log in") == "ok")

    e, store = buat_engine()
    store.settings.update(proxy_on=False, stagger_detik=0)
    a = e.add_account("akun_logout", '[{"name":"token","value":"t"},'
                      '{"name":"kd","value":"k"}]', "123%3Adummy")
    a["pending"] = {"task_id": 99, "uncertain": False}
    ev = threading.Event()
    e.running["akun_logout"] = ev
    e.desired.add("akun_logout")
    e._parkir(a, "login", "tombol follow tidak ketemu, halaman login")
    st = e.public_status()
    kartu = [x for x in st["accounts"] if x["nama"] == "akun_logout"][0]
    cek("LOGIN langsung tab STOP/LOGOUT + STOP total",
        a["logout_parked"] and a["sesi_mati"] and a["pending"] is None
        and kartu["tab"] == "logout" and kartu["status"] == "LOGOUT"
        and kartu["state"] == "LOGOUT" and not kartu["running"]
        and "akun_logout" not in e.running
        and "akun_logout" not in e.desired and ev.is_set()
        and st["stats"]["logout"] == 1)
    cek("LOGOUT start ditolak, arahkan perbaiki sessionid",
        "STOP/LOGOUT" in e.start("akun_logout"))
    cek("LOGOUT tidak ikut Jalankan Semua",
        "Tidak ada akun" in e.start_all()
        and "akun_logout" not in e.running)
    # State lama sesi_mati (sebelum tab ini ada) ikut tab logout.
    lama = eng.new_account("akun_lama")
    lama.update(sessionid="123%3Adummy", cookie_token="t",
                cookie_kd="k", sesi_mati=True)
    cek("state lama sesi_mati masuk tab STOP/LOGOUT",
        eng.account_tab(lama) == "logout"
        and eng.account_state(lama) == "LOGOUT")
    # Perbaiki sessionid: parkir bersih, balik tab Akun.
    e.add_account("akun_logout", "", "456%3Adummybaru")
    cek("sessionid baru membersihkan LOGOUT, balik tab Akun",
        not a["logout_parked"] and not a["sesi_mati"]
        and eng.account_tab(a) == "akun"
        and eng.account_state(a) == "LENGKAP")
    # Dashboard: tab + tombol perbaiki sessionid ada.
    dash = pathlib.Path(__file__).with_name("dashboard.py").read_text()
    cek("dashboard tab STOP/LOGOUT + PERBAIKI SESSIONID",
        '"logout","STOP/LOGOUT"' in dash
        and "PERBAIKI SESSIONID" in dash
        and "perbaikiSessionid" in dash)
    e.stop_all()


def test_rotate_key_penuh_kredit_lanjut_tugas_sama():
    import steel_browser as sb
    cek("pesan kredit habis terdeteksi",
        sb._key_habis_pesan("Insufficient credits", 402) == "kredit"
        and sb._key_habis_pesan("quota exceeded") == "kredit")
    cek("pesan penuh 10 browser terdeteksi",
        sb._key_habis_pesan("concurrency limit reached") == "penuh"
        and sb._key_habis_pesan("Too many requests", 429) == "penuh"
        and sb._key_habis_pesan("profile not found") == "")
    e, store = buat_engine()
    store.settings["steel_api_key"] = ""
    store.settings["steel_api_keys"] = ["k1", "k2", "k3"]
    store.settings["steel_api_key"] = "k1"
    a = e.add_account("akun_rotate", '[ {"name":"token","value":"t"},'
                      '{"name":"kd","value":"k"}]', "123%3Adummy")
    a["pending"] = {"task_id": 7, "action": "follow",
                    "target": "target_sama", "clicked": False}
    panggilan = []
    def fn(api_key):
        panggilan.append(api_key)
        if api_key == "k1":
            return {"status": "key_habis", "key_habis": "kredit",
                    "info": "kredit habis", "clicked": False,
                    "attempts": 1, "sessions_created": 0,
                    "session_alive": False}
        if api_key == "k2":
            return {"status": "key_habis", "key_habis": "penuh",
                    "info": "penuh 10 browser", "clicked": False,
                    "attempts": 1, "sessions_created": 0,
                    "session_alive": False}
        return {"status": "ok", "info": "klik berhasil",
                "clicked": True, "attempts": 1,
                "sessions_created": 1, "session_alive": False}
    hasil, dipakai = e._steel_rotate("akun_rotate", a, fn)
    cek("key kredit habis+penuh rotate, tugas sama lanjut sampai ok",
        panggilan == ["k1", "k2", "k3"] and dipakai == "k3"
        and hasil["status"] == "ok"
        and a["pending"]["task_id"] == 7)
    cek("key kredit habis ditandai skip berikutnya",
        eng.steel_key_id("k1") in e._key_habis
        and e.acquire_key(exclude={eng.steel_key_id("k2"),
                                   eng.steel_key_id("k3")}) == "")
    # Semua key habis: hasil key_habis, pending tidak dibuang.
    e2, store2 = buat_engine()
    store2.settings["steel_api_keys"] = ["only"]
    store2.settings["steel_api_key"] = "only"
    a2 = e2.add_account("akun_habis", '[ {"name":"token","value":"t"},'
                        '{"name":"kd","value":"k"}]', "123%3Adummy")
    a2["pending"] = {"task_id": 8, "clicked": False}
    hasil2, _ = e2._steel_rotate(
        "akun_habis", a2, lambda k: {
            "status": "key_habis", "key_habis": "kredit",
            "info": "kredit habis", "clicked": False, "attempts": 1,
            "sessions_created": 0, "session_alive": False})
    cek("semua key habis: tidak skip, pending tetap",
        hasil2["status"] == "key_habis"
        and a2["pending"]["task_id"] == 8)
    # 10 browser di k1 penuh -> acquire berikutnya rotate k2.
    e3, store3 = buat_engine()
    store3.settings["steel_api_keys"] = ["ka", "kb"]
    store3.settings["steel_api_key"] = "ka"
    diambil = [e3.acquire_key() for _ in range(11)]
    from collections import Counter as _C
    cek("11 browser tersebar rotate 2 key maks 10/key",
        _C(diambil) == _C({"ka": 6, "kb": 5}))
    dash = pathlib.Path(__file__).with_name("dashboard.py").read_text()
    cek("dashboard teks rotate otomatis lanjut tugas sama",
        "rotate otomatis" in dash and "tidak skip" in dash)
    # Suspend/logout: session browser dihapus, slot key bebas.
    import steel_browser as _sb
    for status, nama_akun in (("suspend", "akun_susp_slot"),
                              ("login", "akun_log_slot")):
        e4, store4 = buat_engine()
        store4.settings["steel_api_keys"] = ["ks"]
        store4.settings["steel_api_key"] = "ks"
        a4 = e4.add_account(nama_akun, '[ {"name":"token","value":"t"},'
                            '{"name":"kd","value":"k"}]', "123%3Adummy")
        key4 = e4.acquire_key_akun(nama_akun)
        dilepas = []
        _sb._POOL[nama_akun] = {
            "nama": nama_akun, "lock": threading.Lock(),
            "browser": None, "api_key": key4,
            "session": {"id": "sess-slot"}, "sudah_lepas": False,
            "release_fn": lambda k, sid: dilepas.append(sid) or 0.0,
            "on_release": lambda n=nama_akun: e4._lepas_reservasi(n)}
        e4._parkir(a4, status, "dummy")
        cek(f"{status}: session browser dihapus + slot key bebas",
            nama_akun not in _sb._POOL and dilepas == ["sess-slot"]
            and nama_akun not in e4._key_reservasi
            and e4.key_load.get(eng.steel_key_id("ks"), 0) == 0)
        e4.stop_all()
    e.stop_all(); e2.stop_all(); e3.stop_all()



def test_playwright_satu_thread_force_release():
    # Bug live 26 Des: "Playwright Sync API inside the asyncio
    # loop" — session idle dibuat worker satu, dipakai worker lain,
    # force release suspend/logout menutup browser dari thread lain.
    # Semua sentuhan Playwright satu session wajib thread khusus.
    sb.release_all_pooled()
    sentuh = []  # (aksi, thread_id)
    lepas = []

    class PageThread(FakeIGPage):
        def goto(self, url, **kw):
            sentuh.append(("goto", threading.get_ident()))
            self.url = url
            for b in self.tombol:
                b.visible = b.text.strip() == "Follow"

    btn_follow = FakeBtn("Follow")
    btn_following = FakeBtn("Following", visible=False)
    btn_follow.on_click = lambda: (
        sentuh.append(("klik", threading.get_ident())),
        setattr(btn_follow, "visible", False),
        setattr(btn_following, "visible", True))
    page = PageThread("profil target",
                      tombol=[btn_follow, btn_following])

    class CtxThread(FakeContext):
        pages = [page]

    class BrowserThread:
        contexts = [CtxThread()]

        def close(self):
            sentuh.append(("close", threading.get_ident()))

    def connect(session):
        sentuh.append(("connect", threading.get_ident()))
        return BrowserThread()

    deps = {"create_session": lambda k, a, st: {
                "id": "sess-thread", "websocketUrl": "ws://dummy",
                "profileId": "prof-dummy"},
            "release_session": lambda k, sid: lepas.append(sid) or 0.01,
            "connect": connect, "sleep": lambda x: None}
    akun = dict(AKUN, nama="akun_thread")
    setting = dict(SETTING, proxy_on=False, jeda_menit=2,
                   reuse_session_detik=720, retry_tugas=0)
    hasil = {}

    def kerja(nama, target):
        hasil[nama] = sb.do_action("k", akun, setting, "follow",
                                   target, _deps=deps)

    # Tugas 1 worker A, tugas 2 (reuse idle) worker B.
    t_a = threading.Thread(target=kerja, args=("a", "target_satu"))
    t_a.start(); t_a.join()
    t_b = threading.Thread(target=kerja, args=("b", "target_dua"))
    t_b.start(); t_b.join()
    # Force release suspend/logout dari thread C.
    t_c = threading.Thread(
        target=lambda: sb.release_pooled("akun_thread", paksa=True))
    t_c.start(); t_c.join()
    thread_sentuh = {tid for _, tid in sentuh}
    cek("playwright satu thread: connect/goto/klik/close sama",
        hasil["a"]["status"] == hasil["b"]["status"] == "ok"
        and hasil["b"]["session_reused"]
        and [a for a, _ in sentuh].count("close") == 1
        and len(thread_sentuh) == 1
        and thread_sentuh.isdisjoint(
            {t_a.ident, t_b.ident, t_c.ident,
             threading.get_ident()})
        and lepas == ["sess-thread"]
        and sb.pooled_info("akun_thread") is None)



def test_full_cookie_ig_profile_tetap_tanpa_reinject():
    # Export cookie-editor: semua cookie IG dipertahankan,
    # domain lain dibuang, kedaluwarsa dibuang, sameSite dinormalkan.
    penuh_json = json.dumps([
        {"name": "sessionid", "value": "123%3Adummy",
         "domain": ".instagram.com", "path": "/", "secure": True,
         "httpOnly": True, "sameSite": "no_restriction",
         "expirationDate": 4102444800},
        {"name": "ds_user_id", "value": "123",
         "domain": ".instagram.com", "path": "/", "secure": True},
        {"name": "csrftoken", "value": "csrf-dummy",
         "domain": ".instagram.com", "path": "/", "secure": True},
        {"name": "mid", "value": "mid-dummy",
         "domain": ".instagram.com", "path": "/", "secure": True},
        {"name": "ig_did", "value": "did-dummy",
         "domain": "www.instagram.com", "path": "/", "secure": True},
        {"name": "datr", "value": "datr-dummy",
         "domain": ".instagram.com", "path": "/", "secure": True},
        {"name": "jahat", "value": "x", "domain": ".contoh.com",
         "path": "/"},
        {"name": "kedaluwarsa", "value": "x",
         "domain": ".instagram.com", "path": "/",
         "expirationDate": 1000000000},
    ])
    e, store = buat_engine()
    a = e.add_account(
        "akun_full", '[{"name":"token","value":"t"},'
        '{"name":"kd","value":"k"}]', "",
        steel_profile_id="prof-tetap", ig_cookie_text=penuh_json)
    nama_cookie = eng.ig_cookie_names(a)
    cek("full cookie IG JSON: semua cookie tersimpan, sessionid ikut",
        a["sessionid"] == "123%3Adummy"
        and {"sessionid", "ds_user_id", "csrftoken", "mid",
             "ig_did", "datr"} <= set(nama_cookie)
        and "jahat" not in nama_cookie
        and "kedaluwarsa" not in nama_cookie
        and eng.account_state(a) == "LENGKAP")
    kue = {c["name"]: c for c in eng.ig_cookies(a)}
    cek("full cookie format Playwright domain/sameSite/expires",
        kue["ig_did"]["domain"] == ".instagram.com"
        and kue["sessionid"]["sameSite"] == "None"
        and kue["sessionid"]["secure"] is True
        and kue["sessionid"]["expires"] == 4102444800)
    # Sesi 1 profile kosong: inject SEMUA sekali + marker tersimpan.
    ctx = FakeContext()
    ctx._cookies = []
    tambah = []
    asli_add = ctx.add_cookies
    ctx.add_cookies = lambda cs: (tambah.append(list(cs)),
                                  asli_add(cs))[1]
    bukti1 = sb._inject_cookies(ctx, a, profile_id="prof-tetap",
                                api_key="key1")
    cek("profile baru/kosong: full cookie di-inject semua sekali",
        bukti1["injected"] and len(tambah) == 1
        and {c["name"] for c in tambah[0]} >= {
            "sessionid", "csrftoken", "mid", "ig_did", "datr"}
        and bukti1["sessionid_ada"] and bukti1["ds_match"]
        and a["ig_cookie_profiles"]["prof-tetap"]
        == eng.ig_cookie_fingerprint(a))
    # Sesi 2+ profile tetap yang sama: cookie profile dipakai,
    # TIDAK reinject sessionid/full cookie lagi.
    bukti2 = sb._inject_cookies(ctx, a, profile_id="prof-tetap",
                                api_key="key1")
    bukti3 = sb._inject_cookies(ctx, a, profile_id="prof-tetap",
                                api_key="key1")
    cek("sesi berikutnya profile tetap: tanpa reinject",
        not bukti2["injected"] and not bukti3["injected"]
        and len(tambah) == 1 and bukti2["sessionid_ada"])
    teks = sb._bukti_login(bukti2, SETTING, "prof-tetap")
    cek("bukti tanpa reinject + tanpa nilai cookie",
        "tanpa reinject" in teks and "csrf-dummy" not in teks
        and "123%3Adummy" not in teks)
    # Cookie berubah: inject sekali lagi ke profile yang sama.
    a["ig_cookies"] = eng.parse_ig_cookies(
        penuh_json.replace("csrf-dummy", "csrf-baru"))
    bukti4 = sb._inject_cookies(ctx, a, profile_id="prof-tetap",
                                api_key="key1")
    cek("full cookie berubah: inject ulang sekali",
        bukti4["injected"] and len(tambah) == 2)
    # Profile dibuat ulang (expired/org lain): inject ke profile baru.
    ctx2 = FakeContext()
    ctx2._cookies = []
    bukti5 = sb._inject_cookies(ctx2, a, profile_id="prof-baru",
                                api_key="key1",
                                profile_recreated=True)
    cek("profile baru hasil recreate: full cookie di-inject",
        bukti5["injected"] and bukti5["sessionid_ada"])
    # Marker hasil aksi dipersist engine (profile tetap berikutnya).
    e._catat_steel(a, {"profile_id": "prof-tetap",
                       "ig_cookie_marker": bukti2["marker"],
                       "sessions_created": 0})
    cek("marker inject tersimpan per profile",
        a["ig_cookie_profiles"]["prof-tetap"]
        == bukti2["marker"]["fingerprint"])
    # Status publik: jumlah/nama saja, nilai cookie tidak bocor.
    kartu = [x for x in e.public_status()["accounts"]
             if x["nama"] == "akun_full"][0]
    cek("kartu full cookie tanpa nilai secret",
        kartu["ig_full_cookie"] and kartu["ig_cookie_count"] >= 6
        and "csrftoken" in kartu["ig_cookie_names"]
        and "csrf-baru" not in str(kartu))
    # Full cookie tanpa sessionid ditolak jelas.
    try:
        e.add_account("akun_rusak", "", "",
                      ig_cookie_text='[{"name":"mid","value":"x",'
                      '"domain":".instagram.com"}]')
        cek("full cookie tanpa sessionid ditolak", False)
    except ValueError as err:
        cek("full cookie tanpa sessionid ditolak",
            "tidak ada sessionid" in str(err))
    # Dashboard: kotak full cookie dimasker + dikirim ke API.
    dash = pathlib.Path(__file__).with_name("dashboard.py").read_text()
    cek("dashboard full cookie IG dimasker + terkirim",
        'id="f_ig_cookie" type="password"' in dash
        and "ig_cookie:$" in dash
        and "tanpa reinject" in dash
        or "tidak di-reinject" in dash)
    e.stop_all()

def test_stuck_cek_tugas_blokir_akun_lain():
    # Regresi 26 Des: union blocked_tasks semua akun menghabiskan
    # daftar tugas, akun lama stuck "cek tugas lagi" >30 menit.
    e, store = buat_engine()
    store.settings.update(proxy_on=False)
    a = e.add_account("akun_lama", '[{"name":"token","value":"t"},'
                      '{"name":"kd","value":"k"}]', "123%3Adummy")
    b = e.add_account("akun_lain", '[{"name":"token","value":"t"},'
                      '{"name":"kd","value":"k"}]', "456%3Adummy")
    eng.block_task(b, 111, eng.BLOCK_UNCERTAIN_DETIK)   # sukses akun lain
    eng.block_task(b, 222, eng.BLOCK_CLAIMED_DETIK)
    eng.block_task(a, 333, eng.BLOCK_GAGAL_DETIK)       # blokir sendiri
    b["pending"] = {"task_id": 444, "action": "follow",
                    "target": "x", "time": time.time()}
    larang = e._terlarang(a)
    cek("blokir tugas akun lain tidak melarang akun ini",
        111 not in larang and 222 not in larang)
    cek("blokir sendiri + pending akun lain tetap dilarang",
        333 in larang and 444 in larang)
    # Cek tugas kosong: slot key tidak ditahan, alasan tampil.
    a["account_id"] = 1
    e.pr.fetch_tasks = lambda akun, larang: []
    stop = threading.Event()
    cek("tugas kosong return False + reservasi key dilepas",
        e._satu_tugas(a, stop) is False
        and "akun_lama" not in e._key_reservasi
        and "tidak ada tugas" in e.status["akun_lama"]["info"])
    e.stop_all()


def test_antrean_q_basi_dan_cari_tugas_dalam():
    # Regresi 26 Des: Q 16-18 tapi follow 0, status tidak ada
    # tugas >500. Q basi harus kedaluwarsa, claimed/queue lama
    # tidak diblokir ulang tiap restart, dan fetch cari >9 halaman.
    now = time.time()
    a = eng.new_account("akun_q")
    a["queue"] = [1, 2, 3]
    a["queue_ts"] = {"1": now - 3 * 3600, "2": now - 60}
    eng.normalize_account(a, now)
    cek("Q review >2 jam dibuang, yang segar tetap",
        a["queue"] == [2, 3])
    eng.normalize_account(a, now + 3 * 3600)
    cek("Q legacy tanpa ts ikut kedaluwarsa, tidak hidup selamanya",
        a["queue"] == [])
    a["claimed"] = [777]
    a["queue"] = [778]
    a["queue_ts"] = {"778": now}
    eng.normalize_account(a, now)
    cek("restart tidak memperpanjang blokir claimed/queue",
        777 not in eng.blocked_ids(a, now)
        and 778 not in eng.blocked_ids(a, now))
    # Halaman 1-12 semua left<=500 / terlarang, halaman 13 bersih.
    pr = eng.PrClient(dict(eng.DEFAULT_SETTINGS, jenis_tugas="follow"))
    panggilan = []
    def fake_get(akun, path, referer="/tasks"):
        panggilan.append(path)
        page = int(path.split("p=")[1].split("&")[0])
        if page < 13:
            rows = [{"id": page * 10 + i, "target": f"t{page}_{i}",
                     "left": 100, "reward": 1} for i in range(3)]
        elif page == 13:
            rows = [{"id": 9999, "target": "target_bersih",
                     "left": 900, "reward": 1}]
        else:
            rows = []
        return {"list": {"rows": rows}}
    pr._get = fake_get
    hasil = pr.fetch_tasks({"nama": "akun_q"}, set())
    cek("fetch cari tugas bersih lewat 9 halaman",
        [t["row"]["id"] for t in hasil] == [9999]
        and pr.last_fetch_info["halaman"] == 13)
    n = len(panggilan)
    hasil2 = pr.fetch_tasks({"nama": "akun_q2"}, set())
    cek("halaman tugas di-cache antar akun, tidak fetch ulang",
        [t["row"]["id"] for t in hasil2] == [9999]
        and len(panggilan) == n)
    # Halaman mengulang id sama: berhenti, tidak muter 25 halaman.
    pr2 = eng.PrClient(dict(eng.DEFAULT_SETTINGS, jenis_tugas="follow"))
    hitung = {"n": 0}
    def fake_get_ulang(akun, path, referer="/tasks"):
        hitung["n"] += 1
        return {"list": {"rows": [
            {"id": 5, "target": "sama", "left": 100, "reward": 1}]}}
    pr2._get = fake_get_ulang
    cek("halaman mengulang berhenti + alasan left<=500 tercatat",
        pr2.fetch_tasks({"nama": "x"}, set()) == []
        and hitung["n"] == 2
        and pr2.last_fetch_info["left_kecil"] == 1)


if __name__ == "__main__":
    test_retry_sebelum_klik()
    test_timeout_habis()
    test_tidak_retry_klik_uncertain()
    test_release_selalu()
    test_klasifikasi()
    test_cap_gap()
    test_parkir()
    test_pending_uncertain_tidak_diklik_ulang()
    test_store_atomik()
    test_wd_amount()
    test_payload_profile_proxy()
    test_clean_settings()
    test_retry_dari_setting()
    test_pr_client_setting()
    test_kuota()
    test_istirahat_dan_earn()
    test_unfollow_whitelist()
    test_batas_log_dan_mode_satu()
    test_batal_macet_dan_reset_setting()
    test_public_status_kartu()
    test_adaptasi_50_akun()
    test_tombol_follow_like_private_blank()
    test_filter_tugas_follow_like_saja()
    test_pending_penuh_cap_lanjut()
    test_log_profile_backoff_gone_bukti()
    test_fix_egi_proxy_dan_pacing()
    test_pacing_pr_anti_too_many()
    test_stagger_countdown_wake()
    test_splash_proxy_lambat_retry_ip_baru()
    test_sisa_istirahat_proxy_lama_bangun()
    test_session_reuse_idle_dan_suspend_stop_total()
    test_login_stop_logout_stop_total()
    test_rotate_key_penuh_kredit_lanjut_tugas_sama()
    test_playwright_satu_thread_force_release()
    test_full_cookie_ig_profile_tetap_tanpa_reinject()
    test_stuck_cek_tugas_blokir_akun_lain()
    test_antrean_q_basi_dan_cari_tugas_dalam()
    print(f"\n{LULUS} test lulus, 0 gagal.")

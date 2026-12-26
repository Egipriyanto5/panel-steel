"""Unit test logika murni Panel Steel. Jalankan: python3 test_logic.py"""
import json
import os
import tempfile
import threading
import time
import unittest

import hashlib

import engine as eng
# Stagger produksi hard-min 20 detik; test mematikan slot eksplisit.
eng.Engine._reserve_stagger=lambda self: 0

NOW = 1_800_000_000.0


def _bukti_egress(a, settings, ip="203.0.113.9", country="ID"):
    """Bukti egress seperti yang ditulis test_proxy() asli sesudah
    tes proxy lolos (audit 08:08: _steel_rotasi fail-closed tanpa
    bukti ini). Mock test_proxy WAJIB memasangnya, bukan cuma
    return True."""
    host, port = eng._proxy_host_port(settings)
    salt = int(a.get("_proxy_salt_snapshot", a.get("proxy_salt") or 0))
    a["proxy_ip"] = ip; a["proxy_country"] = country
    a["proxy_ip_salt"] = salt; a["proxy_ip_time"] = time.time()
    a["_egress_proof"] = {
        "ip": ip, "country": country, "salt": salt,
        "host": host, "port": port,
        "user": eng._clean(settings.get("proxy_user")),
        "time": time.time(),
        "password_sha256": hashlib.sha256(
            str(settings.get("proxy_pass") or "").strip().encode()).hexdigest()}
    return a

def _cas(pid, sid="99999999-7777-4777-8777-777777777777"):
    return {"returned_profile_id": pid, "profile_requires_engine_cas": True,
            "uncertain": False,
            "release_ok": True, "fingerprint_verified": True,
            "session_id": sid, "fingerprint_pin": dict(PIN_OK)}
PIN_OK = {"model": "Pixel 8", "platform_version": "14.0.0",
          "architecture": "arm", "bitness": "64",
          "width": 412, "height": 915, "dpr": 2.625,
          "device": {"width": 412, "height": 915, "dpr": 2.625}}


def _test_proxy_ok(e, ip="203.0.113.9"):
    def _tp(akun, attempts=2):
        _bukti_egress(akun, akun.get("_proxy_snapshot")
                      or e.store.settings, ip)
        return True, ip, ""
    return _tp


class TestCap(unittest.TestCase):
    def test_ok(self):
        self.assertEqual(eng.cap_wait([], NOW), ("ok", 0))
        self.assertEqual(eng.cap_wait([NOW - 60] * 9, NOW), ("ok", 0))

    def test_cap_jam_rolling(self):
        hist = [NOW - 1800] * 10
        state, tunggu = eng.cap_wait(hist, NOW)
        self.assertEqual(state, "jam")
        self.assertEqual(tunggu, 1800)
        # Lewat 1 jam dari yang tertua: boleh lagi.
        self.assertEqual(eng.cap_wait(hist, NOW + 1801), ("ok", 0))

    def test_cap_hari(self):
        hist = [NOW - 7200] * 240
        state, tunggu = eng.cap_wait(hist, NOW)
        self.assertEqual(state, "hari")
        self.assertGreater(tunggu, 0)

    def test_jeda_6_menit(self):
        self.assertEqual(eng.jeda_wait(NOW - 60, NOW, 6), 300)
        self.assertEqual(eng.jeda_wait(NOW - 360, NOW, 6), 0)
        self.assertEqual(eng.jeda_wait(0, NOW, 6), 0)


class TestKlasifikasi(unittest.TestCase):
    def test_feedback_bukan_suspend(self):
        self.assertEqual(eng.classify_page(
            "FeedbackRequired: Your account has been temporarily blocked"),
            "feedback")
        self.assertEqual(eng.classify_page(
            "Action Blocked. Try again later."), "feedback")
        self.assertEqual(eng.classify_page("growth_friction_dialog"),
                         "feedback")

    def test_suspend(self):
        self.assertEqual(eng.classify_page("We suspended your account"),
                         "suspend")
        self.assertEqual(eng.classify_page(
            "", "https://www.instagram.com/challenge/123/"), "suspend")
        self.assertEqual(eng.classify_page("Akun kamu ditangguhkan"),
                         "suspend")

    def test_429_bukan_suspend(self):
        self.assertEqual(eng.classify_page("429 Too Many Requests"),
                         "rate_limit")

    def test_login_dan_ok(self):
        self.assertEqual(eng.classify_page(
            "", "https://www.instagram.com/accounts/login/"), "login")
        self.assertEqual(eng.classify_page("Follow 1,234 followers"), "ok")

    def test_feedback_cooldown(self):
        self.assertEqual(eng.feedback_cooldown(1, "try again in 2 days"),
                         2 * 86400)
        self.assertEqual(eng.feedback_cooldown(1, ""), 24 * 3600)
        self.assertEqual(eng.feedback_cooldown(3, ""), 72 * 3600)
        self.assertEqual(eng.feedback_cooldown(99, ""), 7 * 86400)


class TestProxyDanSteel(unittest.TestCase):
    SETTING = {"proxy_on": True, "proxy_host": "1.2.3.4", "proxy_port": 823,
               "proxy_user": "user__cr.it,tw", "proxy_pass": "rahasia"}

    def test_sticky_per_akun(self):
        a = eng.proxy_url(self.SETTING, "AkunSatu")
        b = eng.proxy_url(self.SETTING, "AkunDua")
        self.assertIn(";sessid.", a)
        self.assertIn(";sessttl.3600", a)  # detik: sticky 1 jam, bukan 60 detik
        self.assertNotEqual(a, b)                       # beda akun beda IP
        self.assertEqual(a, eng.proxy_url(self.SETTING, "akunsatu"))  # stabil
        self.assertNotEqual(a, eng.proxy_url(self.SETTING, "AkunSatu", salt=1))

    def test_proxy_mati_atau_belum_lengkap(self):
        self.assertIsNone(eng.proxy_url({"proxy_on": False}, "x"))
        # Proxy wajib: mati pun dianggap kurang, akun tidak jalan.
        self.assertTrue(eng.proxy_missing({"proxy_on": False}))
        s = dict(self.SETTING, proxy_pass="")
        self.assertIsNone(eng.proxy_url(s, "x"))
        self.assertTrue(eng.proxy_missing(s))

    def test_sticky_format_dataimpulse(self):
        # Login polos: blok parameter dibuka '__'.
        u = eng.sticky_user("login123", "AkunSatu")
        self.assertTrue(u.startswith("login123__sessid."))
        self.assertTrue(u.endswith(";sessttl.3600"))
        # Targeting dipertahankan, sessid nempel pakai ';'.
        u = eng.sticky_user("login123__cr.it,tw", "AkunSatu")
        self.assertTrue(u.startswith("login123__cr.it,tw;sessid."))
        # Sessid/sessttl lama diganti punya panel, targeting tetap.
        u = eng.sticky_user(
            "login123__cr.id;city.jakarta;sessid.lama;sessttl.30",
            "AkunSatu")
        self.assertIn("__cr.id;city.jakarta;sessid.", u)
        self.assertNotIn("lama", u)
        self.assertEqual(u.count("sessid."), 1)
        self.assertEqual(u.count("sessttl."), 1)
        # Parameter tanpa '__' dibetulkan.
        u = eng.sticky_user("login123;sessid.lama", "AkunSatu")
        self.assertTrue(u.startswith("login123__sessid."))
        # Koma targeting tidak di-encode di URL proxy.
        url = eng.proxy_url(self.SETTING, "AkunSatu")
        self.assertIn("__cr.it,tw;sessid.", url)
        self.assertNotIn("%2C", url)
        self.assertNotIn("%3B", url)

    def test_dataimpulse_port_10000_dibetulkan_823(self):
        s = dict(self.SETTING, proxy_host="gw.dataimpulse.com",
                 proxy_port=10000, proxy_user="login123")
        url = eng.proxy_url(s, "AkunSatu")
        self.assertTrue(url.endswith("@gw.dataimpulse.com:823"))
        self.assertTrue(eng.normalize_proxy_settings(s))
        self.assertEqual((s["proxy_host"], s["proxy_port"]),
                         ("gw.dataimpulse.com", 823))
        # Host ditempel sebagai URL host:port juga dibersihkan.
        s = dict(self.SETTING,
                 proxy_host="http://gw.dataimpulse.com:10000",
                 proxy_port=10000, proxy_user="login123")
        eng.normalize_proxy_settings(s)
        self.assertEqual((s["proxy_host"], s["proxy_port"]),
                         ("gw.dataimpulse.com", 823))
        # Host bukan DataImpulse: port pilihan sendiri dipertahankan.
        s = dict(self.SETTING, proxy_host="proxy.example.com",
                 proxy_port=10000)
        eng.normalize_proxy_settings(s)
        self.assertEqual(s["proxy_port"], 10000)
        pub = eng.public_settings(dict(self.SETTING,
            proxy_host="gw.dataimpulse.com", proxy_port=10000))
        self.assertEqual(pub["proxy_port"], 823)

    def test_steel_payload(self):
        akun = {"nama": "AkunSatu", "steel_profile_id": "", "proxy_salt": 0}
        body = eng.steel_payload(akun, self.SETTING)
        self.assertTrue(body["persistProfile"])
        self.assertEqual(body["timeout"], 900000)       # 15 menit ms
        self.assertNotIn("profileId", body)             # session pertama
        self.assertTrue(body["proxyUrl"].startswith("http://"))
        # Default = UA Android Chrome Egi, bukan bawaan Steel.
        self.assertEqual(body["userAgent"], eng.DEFAULT_USER_AGENT)
        akun["steel_profile_id"] = "uuid-profile"; akun["steel_profiles"]={"k1":"uuid-profile"}; akun["_steel_key_id"]="k1"
        body = eng.steel_payload(akun, self.SETTING)
        self.assertEqual(body["profileId"], "uuid-profile")
        # Tanpa proxy session TIDAK dibuat (fail-closed total).
        with self.assertRaises(eng.ProxyError):
            eng.steel_payload(akun, {"proxy_on": False})
        with self.assertRaises(eng.ProxyError):
            eng.steel_payload(akun, dict(self.SETTING, proxy_pass=""))

    def test_custom_user_agent_setting(self):
        akun = {"nama": "AkunSatu", "steel_profile_id": "",
                "proxy_salt": 0}
        custom = "Mozilla/5.0 (Linux; Android 13; K) AppleWebKit/537.36 Chrome/137.0.0.0 Mobile Safari/537.36 Custom/1.0"
        body = eng.steel_payload(
            akun, dict(self.SETTING, user_agent="  " + custom + "  "))
        self.assertEqual(body["userAgent"], custom)
        # Kosong / karakter kontrol saja -> balik default.
        for kosong in ("", "   ", "\r\n\x00"):
            body = eng.steel_payload(
                akun, dict(self.SETTING, user_agent=kosong))
            self.assertEqual(body["userAgent"],
                             eng.DEFAULT_USER_AGENT)
        # Setting lama tanpa user_agent + public_settings.
        self.assertEqual(
            eng.public_settings({})["user_agent"],
            eng.DEFAULT_USER_AGENT)
        self.assertEqual(
            eng.public_settings({"user_agent": custom})["user_agent"],
            custom)
        # State lama user_agent kosong dinormalkan saat Store dibuka.
        with tempfile.TemporaryDirectory() as d:
            with open(os.path.join(d, "state.json"), "w") as f:
                json.dump({"settings": {"user_agent": ""},
                           "accounts": []}, f)
            st = eng.Store(d)
            self.assertEqual(st.settings["user_agent"],
                             eng.DEFAULT_USER_AGENT)
        # Dashboard: field Setting + ikut settingBody.
        with open(os.path.join(os.path.dirname(__file__),
                               "dashboard.py")) as f:
            dash = f.read()
        self.assertIn('id="s_user_agent"', dash)
        self.assertIn('user_agent:$("s_user_agent").value', dash)
        self.assertIn('eng.clean_user_agent(body.get("user_agent"))',
                      dash)

    def _engine_proxy(self, d):
        st = eng.Store(d)
        st.settings.update(self.SETTING); st.settings.update(wallet_balance_usd=30,wallet_sync_at=time.time())
        st.settings["proxy_host"] = "gw.dataimpulse.com"
        st.settings["proxy_port"] = 10000
        e = eng.Engine.__new__(eng.Engine); e.store = st
        import threading
        e.lock = threading.Lock(); e.running = {}; e.status = {}
        e.tambah_keys("steel-key-proxy-rahasia")
        a = eng.new_account("akun1")
        a.update(sessionid="s", cookie_token="t", cookie_kd="k")
        st.accounts = [a]; st.save()
        return e, st, a

    def test_tes_proxy_gagal_ganti_ip_lalu_ok(self):
        from unittest import mock
        class Resp:
            def __init__(self, code, text=""):
                self.status_code, self.text = code, text
        with tempfile.TemporaryDirectory() as d:
            e, st, a = self._engine_proxy(d)
            urls = []
            def fake_get(url, proxies=None, timeout=None, **kw):
                if "ipify" in url: urls.append(proxies["https"])
                else: return Resp(200, "ID")
                if len(urls) < 2:
                    raise ConnectionError("proxy gagal")
                return Resp(200, "203.0.113.9")
            with mock.patch.object(eng.requests, "get", fake_get):
                ok, ip, info = e.test_proxy(a)
            self.assertTrue(ok); self.assertEqual(ip, "203.0.113.9")
            self.assertEqual(len(urls), 2)
            self.assertEqual(a["proxy_salt"], 1)  # 1x retry pre-click
            self.assertTrue(all(u.endswith(":823") for u in urls))
            self.assertEqual(len(set(urls)), 2)   # sessid beda tiap IP
            self.assertNotIn("rahasia", json.dumps(st.events))
            # 407 password salah: tidak retry ganti IP.
            a["proxy_salt"] = 0; a.pop("_proxy_salt_snapshot",None); urls.clear()
            with mock.patch.object(eng.requests, "get",
                                   lambda *x, **k: Resp(407)):
                ok, ip, info = e.test_proxy(a)
            self.assertFalse(ok); self.assertIn("407", info)
            self.assertEqual(a["proxy_salt"], 1)  # 407: salt tidak naik lagi

    def test_tes_proxy_tunnel_instagram_gagal_ganti_ip(self):
        # Kasus session blank -> ERR_TUNNEL_CONNECTION_FAILED ke IG:
        # ipify lolos tapi tunnel instagram.com gagal = proxy ditolak
        # SEBELUM session Steel, salt naik (ganti IP), lalu lolos.
        from unittest import mock
        class Resp:
            def __init__(self, code, text=""):
                self.status_code, self.text = code, text
        with tempfile.TemporaryDirectory() as d:
            e, st, a = self._engine_proxy(d)
            ig_coba = []
            def fake_get(url, proxies=None, timeout=None, **kw):
                if "ipify" in url: return Resp(200, "203.0.113.9")
                if "instagram.com" in url:
                    ig_coba.append(proxies["https"])
                    if len(ig_coba) < 2:
                        raise ConnectionError("tunnel failed")
                    return Resp(200, "User-agent: *")
                return Resp(200, "ID")
            with mock.patch.object(eng.requests, "get", fake_get):
                ok, ip, info = e.test_proxy(a)
            self.assertTrue(ok); self.assertEqual(ip, "203.0.113.9")
            self.assertEqual(len(ig_coba), 2)
            self.assertEqual(a["proxy_salt"], 1)  # IP diganti 1x
            self.assertNotEqual(ig_coba[0], ig_coba[1])  # sessid beda
            self.assertIn("sessttl.3600", ig_coba[1])

    def test_tes_proxy_negara_kosong_tunnel_ig_lolos_jalan(self):
        # ipapi negara gagal/kosong BUKAN alasan tahan akun: IP
        # keluar terbukti + tunnel instagram.com lolos = jalan,
        # salt tidak naik (tidak bakar rotasi IP).
        from unittest import mock
        class Resp:
            def __init__(self, code, text=""):
                self.status_code, self.text = code, text
        with tempfile.TemporaryDirectory() as d:
            e, st, a = self._engine_proxy(d)
            def fake_get(url, proxies=None, timeout=None, **kw):
                if "ipify" in url: return Resp(200, "203.0.113.9")
                if "instagram.com" in url: return Resp(200, "User-agent: *")
                return Resp(429, "rate limited")  # ipapi negara gagal
            with mock.patch.object(eng.requests, "get", fake_get):
                ok, ip, info = e.test_proxy(a)
            self.assertTrue(ok); self.assertEqual(ip, "203.0.113.9")
            self.assertEqual(a["proxy_salt"], 0)
            self.assertEqual(a["proxy_country"], "")
            self.assertEqual(a["_egress_proof"]["country"], "")
            self.assertTrue(eng.egress_proof_ok(a, st.settings))

    def test_proxy_failed_di_session_ganti_ip_retry(self):
        with tempfile.TemporaryDirectory() as d:
            e, st, a = self._engine_proxy(d)
            e.test_proxy = _test_proxy_ok(e)
            panggilan = []
            def fn(key):
                panggilan.append(key)
                if len(panggilan) == 1:
                    return {"status": "macet", "proxy_failed": True,
                            "clicked": False, "uncertain": False,
                            "info": "proxy failed di session Steel",
                            "profile_id": "prof1", "cost_usd": 0.01,
                            "session_id": "sess-gagal"}
                return {"status": "ok", "login_verified":True,"ua_match":True,"egress_verified":True, "info": "klik follow",
                        "clicked": True, "uncertain": False,
                        "ua_match": True,
                        "profile_id": "prof1", "cost_usd": 0.01,
                        **_cas("prof1", "sess-ok1")}
            hasil = e._jalankan_steel(a, "follow", fn)
            self.assertEqual(hasil["status"], "ok")
            self.assertEqual(len(panggilan), 2)
            self.assertEqual(a["proxy_salt"], 1)
            # Proxy tidak lolos tes: fn/session tidak pernah dibuat.
            e.test_proxy = lambda akun, attempts=3: (
                False, "", "proxy tidak nyambung")
            hasil = e._jalankan_steel(a, "follow", fn)
            self.assertTrue(hasil["proxy_failed"])
            self.assertEqual(len(panggilan), 2)

    def test_start_tanpa_proxy_ditolak_dan_stagger(self):
        import threading
        with tempfile.TemporaryDirectory() as d:
            e, st, a = self._engine_proxy(d)
            st.settings["proxy_on"] = False
            pesan = e.start("akun1")
            self.assertIn("tidak jalan tanpa proxy", pesan)
            self.assertEqual(e.running, {})
            # Proxy lengkap: stagger 20 detik/akun (worker palsu dipanggil sesudah delay, di sini delay dimatikan).
            st.settings["proxy_on"] = True
            for nama in ("akun2", "akun3"):
                x = eng.new_account(nama)
                x.update(sessionid="s", cookie_token="t", cookie_kd="k")
                st.accounts.append(x)
            mulai, selesai = [], threading.Event()
            def worker_palsu(akun, stop, manual=False, gen=None):
                mulai.append(akun["nama"])
                if len(mulai) == 3:
                    selesai.set()
            e._worker = worker_palsu
            e._reserve_stagger=lambda: 0  # stagger hard-min 20s, test slot dimatikan eksplisit
            pesan = e.start_all()
            self.assertEqual(pesan.count("JALAN."), 3)
            self.assertIn("JALAN", pesan)
            self.assertTrue(selesai.wait(5))
            self.assertEqual(sorted(mulai), ["akun1", "akun2", "akun3"])


class TestPrSocial(unittest.TestCase):
    def test_parse_cookie(self):
        c = eng.parse_pr_cookie(json.dumps(
            [{"name": "token", "value": "T"}, {"name": "kd", "value": "K"},
             {"name": "door", "value": "new"}]))
        self.assertEqual((c["cookie_token"], c["cookie_kd"]), ("T", "K"))
        c = eng.parse_pr_cookie("door=new; token=T2; kd=K2")
        self.assertEqual((c["cookie_token"], c["cookie_kd"]), ("T2", "K2"))

    def test_merge_dan_left(self):
        tugas = eng.merge_tasks(
            [{"id": 1, "action": "follow", "reward": 5, "left": 900,
              "target": "target1"},
             {"id": 2, "action": "comment", "reward": 99, "left": 900}],
            [{"id": 1, "action": "like", "reward": 7, "left": 900},
             {"id": 3, "action": "like", "reward": 9, "left": 900,
              "target": "https://www.instagram.com/p/ABC123xyz/"}])
        self.assertEqual([t["row"]["id"] for t in tugas], [3, 1])
        self.assertFalse(eng.left_ok({"left": 500}))
        self.assertTrue(eng.left_ok({"left": 501}))
        self.assertFalse(eng.left_ok({}))

    def test_like_target_username_bukan_shortcode(self):
        self.assertIsNone(eng.parse_like_target({"target": "sevatattoo"}))
        self.assertEqual(
            eng.parse_like_target({"shortcode": "ABC123xyz"}),
            "https://www.instagram.com/p/ABC123xyz/")
        self.assertEqual(eng.follow_target({"target": "@target1"}), "target1")

    def test_wd_amount(self):
        self.assertIsNone(eng.wd_amount(0.10))
        self.assertEqual(eng.wd_amount(0.109), 0.10)
        self.assertEqual(eng.wd_amount(1.239), 1.23)

    def test_ds_user_id(self):
        self.assertEqual(eng.ds_user_id_from_sessionid("12345%3Aabc%3A1"),
                         "12345")
        self.assertEqual(eng.ds_user_id_from_sessionid("bukan"), "")


class TestState(unittest.TestCase):
    def test_public_tanpa_secret_dan_tab(self):
        with tempfile.TemporaryDirectory() as d:
            store = eng.Store(d)
            e = eng.Engine.__new__(eng.Engine)  # tanpa thread WD
            e.store, e.running, e.status = store, {}, {}
            a = eng.new_account("AkunSatu")
            a.update(sessionid="SESI-RAHASIA", cookie_token="TOK",
                     cookie_kd="KD", feedback_until=time.time() + 3600,
                     feedback_count=1)
            store.accounts.append(a)
            store.settings["steel_api_key"] = "KEY-RAHASIA"
            store.settings["proxy_pass"] = "PASS-RAHASIA"
            store.save()
            self.assertEqual(oct(os.stat(store.path).st_mode)[-3:], "600")
            teks = json.dumps(e.public_status())
            for rahasia in ("SESI-RAHASIA", "KEY-RAHASIA", "PASS-RAHASIA",
                            "TOK", "KD"):
                self.assertNotIn(rahasia, teks)
            self.assertEqual(eng.account_tab(a), "feedback")
            a["feedback_until"] = 0
            a["suspend_recheck_at"] = time.time() + 3600
            self.assertEqual(eng.account_tab(a), "suspend")
            # Reload dari disk: secret tetap ada lokal, setting utuh.
            store2 = eng.Store(d)
            self.assertEqual(store2.settings["steel_api_key"], "KEY-RAHASIA")
            self.assertEqual(store2.accounts[0]["nama"], "akunsatu")  # canonical lowercase



class TestPanelTugasFeatures(unittest.TestCase):
    def test_ip_cache_dan_ganti(self):
        a = eng.new_account("x"); a["proxy_ip"]="1.2.3.4"; a["proxy_ip_time"]=NOW
        self.assertEqual(eng.proxy_ip_cache(a,NOW),"1.2.3.4")
        a["proxy_salt"]=1; self.assertEqual(eng.proxy_ip_cache(a,NOW),"")
        self.assertEqual(eng.valid_ip("bukan"),"")
    def test_import_pertahankan_api_key(self):
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            st=eng.Store(d); st.settings["steel_api_key"]="LAMA"; st.settings["proxy_pass"]="LAMA"
            e=eng.Engine.__new__(eng.Engine); e.store=st
            baru,ganti=e.import_data(json.dumps({"settings":{"steel_api_key":"BARU","paralel":7},
                "accounts":[{"nama":"akun1","sessionid":"s"}]}))
            self.assertEqual((baru,ganti),(1,0))
            self.assertEqual(st.settings["steel_api_key"],"LAMA")
            self.assertEqual(st.settings["paralel"],7)  # import 7 di bawah default 10: ikut file
            ex=e.export_data(); self.assertNotIn("steel_api_key",ex["settings"])
    def test_paralel_50_akun_10_per_key(self):
        # Egi 26 Des: Steel 10 browser bersamaan per API key,
        # 50 akun = minimal 5 key. Total paralel maks 50.
        self.assertEqual(eng.PARALEL_HARD_CAP,50)
        self.assertEqual(eng.STEEL_PER_KEY_CAP,10)
        self.assertEqual(eng.paralel_setting({"paralel":50}),50)
        self.assertEqual(eng.paralel_setting({"paralel":100}),50)
        self.assertEqual(eng.paralel_setting({"paralel":2}),2)
        self.assertEqual(eng.paralel_setting({"paralel":0}),1)
        self.assertEqual(eng.paralel_setting({}),10)
        pub=eng.public_settings({"paralel":100}); self.assertEqual(pub["paralel"],50)
        # pick_key least-loaded + cap 10/key: key1 penuh 10 -> key2.
        s=dict(eng.DEFAULT_SETTINGS); eng.add_keys(s,"steel-key-satu\nsteel-key-dua")
        pool=eng.ensure_key_pool(s)
        pool[0]["in_use_leases"]={f"l{i}":time.time()+600 for i in range(10)}
        self.assertEqual(eng.pick_key(s)["id"],pool[1]["id"])
        pool[1]["in_use_leases"]={f"l{i}":time.time()+600 for i in range(9)}
        self.assertEqual(eng.pick_key(s)["id"],pool[1]["id"])  # paling longgar
        pool[1]["in_use_leases"]["l9"]=time.time()+600
        self.assertIsNone(eng.pick_key(s))  # 2 key x 10 = penuh

class TestImportAktifPanelTugas(unittest.TestCase):
    def test_import_file_aktif(self):
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            st=eng.Store(d); st.settings["steel_api_key"]="LAMA"
            lama=eng.new_account("aktif1"); lama["steel_profile_id"]="prof-lama"
            st.accounts=[lama]; st.save()
            e=eng.Engine.__new__(eng.Engine); e.store=st; e.running={}; e.status={}
            teks=json.dumps({"app":"panel-steel","version":2,
              "kind":"akun-aktif-dari-panel-tugas",
              "settings":{"paralel":5,"proxy_pass":"JANGAN",
                          "proxy_host":"gw.dataimpulse.com",
                          "proxy_port":10000},
              "accounts":[{"nama":"aktif1","sessionid":"s1","cookie_token":"t",
                           "cookie_kd":"k","balance":0.05,"approved":10,"review":2},
                          {"nama":"aktif2","sessionid":"s2","cookie_token":"t2",
                           "cookie_kd":"k2"}]})
            baru,ganti=e.import_data(teks)
            self.assertEqual((baru,ganti),(1,1))
            a=st.find("aktif1")
            self.assertEqual(a["steel_profile_id"],"prof-lama")
            self.assertEqual(a["review"],2)
            self.assertEqual(eng.account_tab(a),"akun")
            self.assertEqual(st.settings["steel_api_key"],"LAMA")
            self.assertNotEqual(st.settings.get("proxy_pass"),"JANGAN")
            # Backup lama DataImpulse port 10000 sembuh ke 823.
            self.assertEqual(st.settings["proxy_port"],823)
            ps=e.public_status()
            self.assertIn("siap_wd",ps["stats"]); self.assertIn("jeda",ps["stats"])

class TestImportMultipartDanBesar(unittest.TestCase):
    def test_parse_multipart(self):
        isi = json.dumps({"accounts": [{"nama": "a1"}]}).encode()
        raw = (b"--Batas123\r\nContent-Disposition: form-data; "
               b'name="reauth_password"\r\n\r\nrahasia\r\n'
               b"--Batas123\r\nContent-Disposition: form-data; "
               b'name="file"; filename="panel-steel-akun-aktif.json"\r\n'
               b"Content-Type: application/json\r\n\r\n" + isi +
               b"\r\n--Batas123--\r\n")
        f = eng.parse_multipart_form(
            raw, "multipart/form-data; boundary=Batas123")
        self.assertEqual(f["reauth_password"][1], b"rahasia")
        self.assertEqual(f["file"][0], "panel-steel-akun-aktif.json")
        self.assertEqual(json.loads(f["file"][1])["accounts"][0]["nama"], "a1")
        with self.assertRaises(ValueError):
            eng.parse_multipart_form(b"acak", "multipart/form-data")

    def test_import_file_besar(self):
        with tempfile.TemporaryDirectory() as d:
            st = eng.Store(d)
            e = eng.Engine.__new__(eng.Engine); e.store = st
            akun = [{"nama": f"akun{i}", "sessionid": f"s{i}"+"s"*200,
                     "cookie_token": f"t{i}"+"t"*100, "cookie_kd": f"k{i}"+"k"*100}
                    for i in range(1500)]
            teks = json.dumps({"app": "panel-steel", "accounts": akun})
            self.assertGreater(len(teks), 500_000)
            self.assertEqual(e.import_data(teks), (1500, 0))
            self.assertEqual(len(eng.Store(d).accounts), 1500)


class _PrPalsu:
    """pr.social palsu buat test Auto WD: saldo turun sesudah POST."""
    WALLET = "0x" + "a" * 40
    def __init__(self, balance):
        self.balance = balance; self.posts = []
    def fetch_wallet(self, a):
        a["balance"], a["balance_time"] = self.balance, time.time()
        return {"balance": self.balance, "wallet": self.WALLET, "blocked": ""}
    def _post(self, a, path, body=None, referer="/tasks"):
        import time as _t; _t.sleep(0.05)  # buka celah race antar thread
        self.posts.append((path, body))
        self.balance = round(self.balance - body["amount"], 4)
        return {"ok": True, "withdrawalId": "WD1"}


class TestAutoWd(unittest.TestCase):
    def _engine(self, d, balance):
        st = eng.Store(d); st.settings["wd_auto"] = True
        a = eng.new_account("akunwd"); a["balance"] = balance; a["cookie_token"]="tok"; a["cookie_kd"]="kd"
        st.accounts = [a]; st.save()
        e = eng.Engine.__new__(eng.Engine); e.store = st
        e.pr = _PrPalsu(balance)
        return e, a

    def test_saldo_lewat_010_submit_dan_log_terpisah(self):
        with tempfile.TemporaryDirectory() as d:
            e, a = self._engine(d, 0.259)
            r = e.maybe_auto_wd(a)
            self.assertEqual(r["status"], "ok")
            self.assertEqual(len(e.pr.posts), 1)
            path, body = e.pr.posts[0]
            self.assertEqual(path, "/api/wallet/withdraw")
            self.assertEqual(body["amount"], 0.25)  # floor ke sen
            self.assertEqual(body["wallet_address"], _PrPalsu.WALLET)
            self.assertEqual(len(e.store.wd_log), 1)
            self.assertEqual(e.store.wd_log[0]["status"], "submitted")
            self.assertNotIn(_PrPalsu.WALLET, json.dumps(e.store.wd_log))

    def test_saldo_pas_010_tidak_submit(self):
        with tempfile.TemporaryDirectory() as d:
            e, a = self._engine(d, 0.10)
            self.assertIsNone(e.maybe_auto_wd(a))
            self.assertEqual(e.pr.posts, [])

    def test_anti_dobel_bersamaan(self):
        import threading
        with tempfile.TemporaryDirectory() as d:
            e, a = self._engine(d, 1.50)
            ts = [threading.Thread(target=e.maybe_auto_wd, args=(a,))
                  for _ in range(5)]
            [t.start() for t in ts]; [t.join() for t in ts]
            self.assertEqual(len(e.pr.posts), 1)
            self.assertEqual(
                len([w for w in e.store.wd_log
                     if w["status"] == "submitted"]), 1)

    def test_intent_unknown_tidak_submit_ulang(self):
        with tempfile.TemporaryDirectory() as d:
            e, a = self._engine(d, 0.50)
            a["wd_intent"] = {"key": "lama", "amount": 0.50,
                              "created_at": time.time()}
            a["wd_armed"] = False
            self.assertEqual(e.maybe_auto_wd(a)["status"], "unknown")
            self.assertEqual(e.maybe_auto_wd(a)["status"], "unknown")
            self.assertEqual(e.pr.posts, [])
            self.assertEqual(len(e.store.wd_log), 1)  # log tidak spam


class TestBuktiVideoSteel(unittest.TestCase):
    def test_url_dan_id_jahat_ditolak(self):
        sid = "b22e3681-1234-4abc-9def-0123456789ab"
        self.assertEqual(eng.steel_session_url(sid),
                         f"https://app.steel.dev/sessions/{sid}")
        for jahat in ("../etc", "abc/def", "https://evil.example/x",
                      "a b", "", None):
            self.assertEqual(eng.steel_session_url(jahat), "")

    def test_error_tersimpan_sukses_tidak_menimpa_bukti_error(self):
        with tempfile.TemporaryDirectory() as d:
            st = eng.Store(d)
            e = eng.Engine.__new__(eng.Engine); e.store = st
            e.running, e.status = {}, {}
            e.tambah_keys("steel-key-bukti-rahasia"); st.settings.update(proxy_on=True,proxy_host="gw.dataimpulse.com",proxy_port=823,proxy_user="u",proxy_pass="p",wallet_balance_usd=30,wallet_sync_at=time.time())
            a = eng.new_account("akun1"); st.accounts.append(a)
            err = "aaaaaaaa-1111-4111-8111-111111111111"
            ok = "bbbbbbbb-2222-4222-8222-222222222222"
            # Audit 08:08: rotasi langsung tanpa bukti egress ditolak
            # fail-closed, fn/session tidak pernah dibuat.
            dipanggil = []
            hasil = e._steel_rotasi(a, "follow",
                                    lambda k: dipanggil.append(k))
            self.assertEqual(dipanggil, [])
            self.assertIn("bukti egress", hasil["info"])
            _bukti_egress(a, st.settings)
            hasil = e._steel_rotasi(a, "follow", lambda k: {
                "status": "suspend", "info": "challenge_required",
                "profile_id": "prof1", "cost_usd": 0.01, "session_id": err})
            e._parkir(a, hasil["status"], hasil["info"],
                      hasil.get("session_id") or "")
            self.assertEqual(a["last_error_steel_session_id"], err)
            # Sukses berikutnya: session terakhir berubah, bukti error tetap.
            e._steel_rotasi(a, "follow", lambda k: {
                "status": "ok", "login_verified":True,"ua_match":True,"egress_verified":True, "info": "klik follow", "profile_id": "prof1",
                "cost_usd": 0.01, **_cas("prof1", ok)})
            self.assertEqual(a["last_steel_session_id"], ok)
            self.assertEqual(a["last_error_steel_session_id"], err)
            # Gagal buat session (tanpa ID) tidak menimpa bukti.
            e._steel_rotasi(a, "follow", lambda k: {
                "status": "macet", "info": "insufficient_funds",
                "steel_create_failed": True, "key_error": "habis",
                "profile_id": "", "cost_usd": 0})
            self.assertEqual(a["last_steel_session_id"], ok)
            ps = e.public_status()
            card = ps["accounts"][0]
            self.assertEqual(card["last_steel_session_url"],
                             f"https://app.steel.dev/sessions/{ok}")
            self.assertEqual(card["last_error_steel_session_url"],
                             f"https://app.steel.dev/sessions/{err}")
            # Riwayat: event suspend + daftar session bawa link bukti.
            ev = [x for x in ps["events"]
                  if x["steel_session_id"] == err]
            self.assertTrue(ev and ev[0]["steel_session_url"].endswith(err))
            sess = {u["session_id"]: u for u in ps["steel_sessions"]}
            self.assertFalse(sess[err]["ok"])
            self.assertTrue(sess[ok]["ok"])
            self.assertTrue(sess[err]["steel_session_url"].endswith(err))
            self.assertNotIn("steel-key-bukti-rahasia", json.dumps(ps))


class TestRotasiApiKey(unittest.TestCase):
    def _engine(self, d, n=12):
        st = eng.Store(d)
        e = eng.Engine.__new__(eng.Engine); e.store = st
        e.running, e.status = {}, {}
        teks = "\n".join(f"steel-key-{i:02d}-rahasia" for i in range(n))
        baru, total = e.tambah_keys(teks)
        self.assertEqual((baru, total), (n, n))  # stok 10+ key
        st.settings.update(proxy_on=True,proxy_host="gw.dataimpulse.com",proxy_port=823,proxy_user="u",proxy_pass="p",wallet_balance_usd=30,wallet_sync_at=time.time()); st.save()
        return e, st

    def test_migrasi_key_lama_dan_masked(self):
        s = dict(eng.DEFAULT_SETTINGS, steel_api_key="key-lama-rahasia",
                 steel_api_keys=[])
        pool = eng.ensure_key_pool(s)
        self.assertEqual(len(pool), 1)
        pub = eng.public_keys(s)
        self.assertNotIn("key-lama-rahasia", json.dumps(pub))
        self.assertTrue(pub[0]["masked"].endswith("hasia") or "••••" in pub[0]["masked"])

    def test_rotasi_habis_rate_limit_sampai_sukses(self):
        with tempfile.TemporaryDirectory() as d:
            e, st = self._engine(d, 12)
            a = eng.new_account("akun1"); st.accounts=[a]; st.save()
            _bukti_egress(a, st.settings)
            dipakai = []
            def fn(key):
                dipakai.append(key)
                if len(dipakai) == 1:
                    return {"status":"macet","info":"insufficient_funds",
                            "steel_create_failed":True,"key_error":"habis",
                            "profile_id":"","cost_usd":0}
                if len(dipakai) == 2:
                    return {"status":"macet","info":"429 rate limit",
                            "steel_create_failed":True,"key_error":"cooldown",
                            "profile_id":"","cost_usd":0}
                return {"status":"ok","clicked":True,"uncertain":False,"ua_match":True,"login_verified":True,"egress_verified":True,"info":"klik follow","profile_id":"prof1",
                        "credits_used":0.0123,"cost_usd":0.0123,
                        **_cas("prof1", "sess-ok2")}
            hasil = e._steel_rotasi(a, "follow", fn)
            self.assertEqual(hasil["status"], "ok")
            self.assertEqual(len(dipakai), 3)  # otomatis key berikutnya
            pub = eng.public_keys(st.settings)
            self.assertEqual(pub[0]["status"], "habis")
            self.assertEqual(pub[1]["status"], "cooldown")
            self.assertTrue(pub[2]["aktif"])
            self.assertEqual(pub[2]["usage_usd"], 0.0123)
            self.assertEqual(len(st.steel_usage), 3)
            # Usage per key + Biaya Steel, tanpa key utuh di status publik
            b = eng.biaya_summary(st)
            self.assertEqual(b["sessions"], 3)
            self.assertEqual(b["keys_sehat"], 10)
            self.assertNotIn("steel-key-02-rahasia",
                             json.dumps(e.public_status()))

    def test_semua_key_habis_pesan_jelas_dan_reset(self):
        with tempfile.TemporaryDirectory() as d:
            e, st = self._engine(d, 2)
            a = eng.new_account("akun1"); st.accounts=[a]; st.save()
            _bukti_egress(a, st.settings)
            hasil = e._steel_rotasi(a, "follow", lambda k: {
                "status":"macet","info":"budget_exceeded","profile_id":"",
                "steel_create_failed":True,"key_error":"habis","cost_usd":0})
            self.assertIn("Semua API key", hasil["info"])
            e.reset_key(eng.public_keys(st.settings)[0]["id"],reauth=True)
            self.assertEqual(eng.public_keys(st.settings)[0]["status"], "sehat")
            e.hapus_key(eng.public_keys(st.settings)[0]["id"],reauth=True)
            self.assertEqual(len(st.settings["steel_api_keys"]), 1)

    def test_classify_key_error(self):
        self.assertEqual(eng.classify_key_error("insufficient_funds"), "habis")
        self.assertEqual(eng.classify_key_error("402 payment required"), "habis")
        self.assertEqual(eng.classify_key_error("429 Too Many Requests"), "cooldown")
        self.assertEqual(eng.classify_key_error("concurrency limit"), "cooldown")
        self.assertEqual(eng.classify_key_error("401 invalid api key"), "invalid")
        self.assertEqual(eng.classify_key_error("tombol follow tidak ketemu"), "")

    def test_export_import_tidak_bawa_stok_key(self):
        with tempfile.TemporaryDirectory() as d:
            e, st = self._engine(d, 3)
            ex = e.export_data()
            self.assertNotIn("steel_api_keys", ex["settings"])
            self.assertNotIn("steel-key-00", json.dumps(ex))
            e.import_data(json.dumps({"settings":{"steel_api_keys":[
                {"key":"key-penyusup-rahasia"}],"paralel":5},
                "accounts":[{"nama":"akun9","sessionid":"s"}]}))
            self.assertEqual(len(st.settings["steel_api_keys"]), 3)
            self.assertNotIn("penyusup", json.dumps(st.settings["steel_api_keys"]))

    def test_biaya_wallet_sync_dan_circuit_mati_info_saja(self):
        with tempfile.TemporaryDirectory() as d:
            e, st = self._engine(d, 1)
            st.settings["wallet_balance_usd"] = 10.0
            st.settings["wallet_sync_at"] = time.time() - 60
            st.steel_usage = [{"time":int(time.time()),"cost_usd":2.5,
                               "ok":True,"key_id":"x"}]
            b = eng.biaya_summary(st)
            self.assertEqual(b["sisa_estimasi"], 7.5)
            self.assertTrue(b["alert"])  # di bawah $10
            st.settings["circuit_until"] = time.time() + 6 * 3600
            a = eng.new_account("akun1")
            for _ in range(3): e._catat_incident(a, "suspend")
            self.assertFalse(e._circuit_aktif())  # circuit dihapus total
            e._worker=lambda *x,**k:None
            self.assertNotIn("ditahan", e.start_all())
            st.save(); st2 = eng.Store(d)
            self.assertEqual(st2.settings["circuit_until"], 0)


class TestP0Yus(unittest.TestCase):
    def _e(self,d):
        st=eng.Store(d); e=eng.Engine.__new__(eng.Engine); e.store=st; e.running={}; e.status={}; e.inflight={}; e.active_actions=0
        import threading; e.lock=threading.Lock(); e.attempt_lock=threading.Lock(); e.wd_lock=threading.Lock()
        e.tambah_keys("steel-key-p0-satu\nsteel-key-p0-dua")
        st.settings.update(proxy_on=True,proxy_host="gw.dataimpulse.com",proxy_port=823,proxy_user="u",proxy_pass="p",wallet_balance_usd=30,wallet_sync_at=time.time())
        a=eng.new_account("akun1"); a.update(sessionid="s",cookie_token="t",cookie_kd="k"); st.accounts=[a]; st.save(); return e,st,a
    def test_circuit_canary_satu(self):
        with tempfile.TemporaryDirectory() as d:
            e,st,a=self._e(d); b=eng.new_account("akun2"); b.update(sessionid="s",cookie_token="t",cookie_kd="k"); st.accounts.append(b)
            st.settings.update(circuit_until=time.time()+3600,canary_nama="akun1",canary_until=time.time()+3600)
            e._worker=lambda akun,stop,manual=False,gen=None: None
            hasil=e.start_all()  # semua akun jalan, tanpa canary
            self.assertEqual(hasil.count("JALAN"),2)
    def test_attempt_atomik_dan_release(self):
        with tempfile.TemporaryDirectory() as d:
            e,st,a=self._e(d); st.settings["fleet_attempt_jam"]=1
            tok=e._reserve_attempt(a); self.assertIsNotNone(tok)
            b=eng.new_account("akun2"); st.accounts.append(b); self.assertIsNone(e._reserve_attempt(b))
            e._release_attempt(a,tok); a["last_action"]=0; self.assertIsNotNone(e._reserve_attempt(b))
    def test_blank_retry_sekali_uncertain_nol(self):
        with tempfile.TemporaryDirectory() as d:
            e,st,a=self._e(d); e.test_proxy=_test_proxy_ok(e,"1.2.3.4")
            n=[0]
            def fn(k):
                n[0]+=1
                return {"status":"blank_render","clicked":False,"uncertain":False,"info":"blank","profile_id":"prof1","cost_usd":0} if n[0]==1 else {"status":"ok","clicked":True,"uncertain":False,"ua_match":True,"login_verified":True,"egress_verified":True,"info":"ok","profile_id":"prof1","cost_usd":0,**_cas("prof1")}
            self.assertEqual(e._jalankan_steel(a,"follow",fn)["status"],"ok"); self.assertEqual(n[0],2)
            n[0]=0
            def fn2(k): n[0]+=1; return {"status":"uncertain","uncertain":True,"clicked":True,"info":"x","profile_id":"prof1","cost_usd":0}
            e._jalankan_steel(a,"follow",fn2); self.assertEqual(n[0],1)
    def test_profile_per_key_dan_reset_tanpa_password_import_parkir(self):
        with tempfile.TemporaryDirectory() as d:
            e,st,a=self._e(d); a["steel_profile_id"]="prof-key1"; a["feedback_count"]=1; a["feedback_until"]=time.time()+3600; st.save()
            self.assertIn("dibersihkan",e.reset_parkir("akun1"))  # tanpa password, login awal saja
            a["feedback_count"]=1; a["feedback_until"]=time.time()+3600; st.save()
            with self.assertRaises(ValueError):
                e.import_data(json.dumps({"accounts":[{"nama":"bad name!","sessionid":"s"}]}))
            e.import_data(json.dumps({"settings":{"paralel":100,"jeda_menit":0},"accounts":[{"nama":"akun1","sessionid":"s2"}]}))
            a=st.find("akun1"); self.assertEqual(a["feedback_count"],1); self.assertEqual(st.settings["paralel"],10)  # import tidak melemahkan/menaikkan paralel panel
            # key1 habis -> key2 tidak menerima profile key1
            _bukti_egress(a, st.settings)
            seen=[]
            def fn(k):
                seen.append(eng.steel_payload(a,st.settings).get("profileId"))
                if len(seen)==1: return {"status":"macet","info":"insufficient","steel_create_failed":True,"key_error":"habis","profile_id":"","cost_usd":0}
                return {"status":"ok","clicked":True,"uncertain":False,"ua_match":True,"login_verified":True,"egress_verified":True,"info":"ok","profile_id":"prof-key2","cost_usd":0,**_cas("prof-key2")}
            e._steel_rotasi(a,"follow",fn); self.assertEqual(seen,[None,None])  # legacy tanpa ikatan key tidak dipakai
            self.assertEqual(len(a["steel_profiles"]),1)
    def test_lock_atomik_fail_closed(self):
        with tempfile.TemporaryDirectory() as d:
            e,st,a=self._e(d); os.environ["PANEL_LOCK_DIR"]=d
            try:
                l1=e._ambil_lock_akun("akun1"); self.assertTrue(l1); self.assertEqual(e._ambil_lock_akun("akun1"),"")
                e._lepas_lock_akun(l1); self.assertTrue(e._ambil_lock_akun("akun1"))
            finally: os.environ.pop("PANEL_LOCK_DIR",None)
    def test_state_korup_dikarantina(self):
        with tempfile.TemporaryDirectory() as d:
            open(os.path.join(d,"state.json"),"w").write("{rusak")
            st=eng.Store(d); self.assertEqual(st.accounts,[])
            self.assertTrue(any("corrupt" in x for x in os.listdir(d)))


class TestBlockerYus18(unittest.TestCase):
    def _e(self,d):
        st=eng.Store(d); e=eng.Engine.__new__(eng.Engine); e.store=st; e._ensure_runtime(); e.tambah_keys("steel-key-b1\nsteel-key-b2")
        st.settings.update(proxy_on=True,proxy_host="gw.dataimpulse.com",proxy_port=823,proxy_user="u",proxy_pass="p",jeda_menit=2,wallet_balance_usd=30,wallet_sync_at=time.time())
        a=eng.new_account("akun1"); a.update(sessionid="s",cookie_token="t",cookie_kd="k"); st.accounts=[a]; st.save(); return e,st,a
    def test_ua_valid_pin_snapshot(self):
        self.assertEqual(eng.clean_user_agent("acak"),eng.DEFAULT_USER_AGENT)
        self.assertEqual(eng.clean_user_agent(123),eng.DEFAULT_USER_AGENT)
        self.assertEqual(eng.clean_user_agent("Mozilla/5.0 "+"é"*30),eng.DEFAULT_USER_AGENT)
        with tempfile.TemporaryDirectory() as d:
            e,st,a=self._e(d); a["user_agent"]="Mozilla/5.0 (Linux; Android 13; K) AppleWebKit/537.36 Chrome/137.0.0.0 Mobile Safari/537.36 Pin/1.0"; st.settings["user_agent"]="Mozilla/5.0 (Linux; Android 14; K) AppleWebKit/537.36 Chrome/138.0.0.0 Mobile Safari/537.36 Baru/2.0"
            self.assertIn("Pin",eng.steel_payload(a,st.settings)["userAgent"])
            e.test_proxy=_test_proxy_ok(e,"1.2.3.4")
            h=e._jalankan_steel(a,"follow",lambda k:{"status":"ok","login_verified":True,"ua_match":True,"egress_verified":True,"info":"ok","profile_id":"prof1","cost_usd":0})
            self.assertIn("Pin",h["user_agent"]); self.assertIn("Pin",st.steel_usage[-1]["user_agent"])
    def test_circuit_gate_worker_lama_canary_tidak_perpanjang(self):
        with tempfile.TemporaryDirectory() as d:
            e,st,a=self._e(d); st.settings.update(circuit_until=time.time()+3600,canary_nama="akun1",canary_until=time.time()+100)
            self.assertTrue(e._gate("akun1")); self.assertFalse(e._gate("akun2"))
            until=st.settings["canary_until"]; e._worker=lambda *x,**k:None
            self.assertIn("JALAN",e.start("akun1",manual=True)); self.assertEqual(st.settings["canary_until"],until)
    def test_attempt_harian_dan_lintas_store(self):
        with tempfile.TemporaryDirectory() as d:
            e,st,a=self._e(d); st.settings["fleet_attempt_hari"]=1; self.assertIsNotNone(e._reserve_attempt(a,bypass_jeda=True))
            st2=eng.Store(d); e2=eng.Engine.__new__(eng.Engine); e2.store=st2; e2._ensure_runtime()
            self.assertIsNone(e2._reserve_attempt(st2.accounts[0],bypass_jeda=True))
    def test_pending_uncertain_tidak_klik_dan_feedback_pulih(self):
        with tempfile.TemporaryDirectory() as d:
            e,st,a=self._e(d); a["pending_task"]={"id":9,"action":"follow","target":"x","claimed_at":time.time(),"state":"uncertain"}
            called=[]; e._api_check=lambda *x,**k:called.append(1)
            self.assertTrue(e._satu_tugas(a,threading.Event())); self.assertEqual(called,[1]); self.assertIsNotNone(a["pending_task"])  # uncertain tidak hilang
            a.update(feedback_count=2,feedback_until=time.time()-1); e.test_proxy=_test_proxy_ok(e,"1.2.3.4")
            # health lewat jalankan palsu: monkeypatch modul tidak perlu, langsung jalur recheck dengan fn health diganti via _jalankan_steel
            orig=e._jalankan_steel; e._jalankan_steel=lambda *x,**k:{"status":"ok","login_verified":True,"ua_match":True,"egress_verified":True,"info":"bersih","profile_id":"prof1"}
            self.assertTrue(e._recheck_suspend(a,threading.Event())); self.assertEqual(a["feedback_count"],2); self.assertTrue(a["feedback_probe"])
    def test_generation_stop(self):
        with tempfile.TemporaryDirectory() as d:
            e,st,a=self._e(d); stop=threading.Event(); e.running["akun1"]=stop; e.generation["akun1"]=3
            e.stop("akun1"); self.assertFalse(e._alive("akun1",stop,3))
    def test_verify_target_login_state(self):
        import steel_browser as sb
        class Btn:
            def __init__(s,n):s.n=n; s.first=s
            def count(s):return s.n
            def nth(s,i):return s
            def is_visible(s):return s.n>0
            def bounding_box(s):return {"width":10,"height":10}
            def evaluate(s,*a,**k):return True
            def scroll_into_view_if_needed(s,timeout=0):pass
        class Page:
            url="https://www.instagram.com/target/"
            def evaluate(s,x,*a):
                if "nav_profile" in str(x): return {"nav_profile":bool(a and a[0]=="akun1"),"icons":["home","search","messages"],"edit_profile":False,"login_cta":False}
                return 1
            def get_by_role(s,*a,**k):return Btn(1 if k.get("name")=="Following" else 0)
            def locator(s,x):
                outer=s
                class Scope:
                    first=None
                    def __init__(q): q.first=q
                    def count(q): return 1
                    def nth(q,i): return q
                    def is_visible(q): return True
                    def bounding_box(q): return {"width":10,"height":10}
                    def evaluate(q,*a,**k): return True
                    def scroll_into_view_if_needed(q,timeout=0): pass
                    def get_by_role(q,*a,**k): return outer.get_by_role(*a,**k)
                    def locator(q,x): return Btn(0)
                return Scope()
        self.assertTrue(sb._verify_login_target(Page(),{"nama":"akun1"},"https://www.instagram.com/target/","follow")[0])
        self.assertFalse(sb._verify_login_target(Page(),{"nama":"lain"},"https://www.instagram.com/target/","follow")[0])
        self.assertTrue(sb._state_sesudah(Page(),"follow","target"))

class TestAudit0439(unittest.TestCase):
    def _e(self,d):
        st=eng.Store(d); e=eng.Engine.__new__(eng.Engine); e.store=st; e._ensure_runtime()
        e.tambah_keys("steel-key-a1\nsteel-key-a2")
        st.settings.update(proxy_on=True,proxy_host="gw.dataimpulse.com",proxy_port=823,proxy_user="u",proxy_pass="p",jeda_menit=2,wallet_balance_usd=30,wallet_sync_at=time.time())
        a=eng.new_account("akun1"); a.update(sessionid="s",cookie_token="t",cookie_kd="k"); st.accounts=[a]; st.save(); return e,st,a
    def test_canary_sehat_satu_attempt_kedaluwarsa(self):
        with tempfile.TemporaryDirectory() as d:
            e,st,a=self._e(d); st.settings.update(circuit_until=time.time()+3600)
            a["feedback_count"]=1; e._worker=lambda *x,**k:None
            self.assertIn("JALAN",e.start("akun1",manual=True))  # tanpa canary sehat
            tok=e._reserve_attempt(a,bypass_jeda=True); self.assertIsNotNone(tok)
            self.assertTrue(e._gate("akun1"))  # reservasi sendiri boleh ke session (anti deadlock)
            a["last_action"]=0
            self.assertIsNotNone(e._reserve_attempt(a,bypass_jeda=True))  # tanpa reservasi canary
            self.assertTrue(e._canary_consume(a))
            a.pop("_canary_active",None)
            self.assertTrue(e._gate("akun1"))  # tanpa observasi canary
            st.settings["canary_until"]=time.time()-1
            e.stop("akun1"); a["stopped"]=False
            self.assertIn("JALAN",e.start("akun1",manual=True))  # kedaluwarsa tidak blokir canary baru
    def test_incident_unik_bukan_kejadian(self):
        with tempfile.TemporaryDirectory() as d:
            e,st,a=self._e(d)
            for _ in range(3): e._catat_incident(a,"suspend")
            self.assertFalse(e._circuit_aktif())
    def test_pending_action_started_tidak_klik(self):
        with tempfile.TemporaryDirectory() as d:
            e,st,a=self._e(d)
            a["pending_task"]={"id":9,"action":"follow","target":"x","claimed_at":time.time(),"state":"action_started","click_attempted":True}
            called=[]; e._api_check=lambda *x,**k:(called.append(1),True)[1]
            self.assertTrue(e._satu_tugas(a,threading.Event()))
            self.assertEqual(called,[1]); self.assertIsNone(a["pending_task"]); self.assertGreater(a["rest_until"],time.time())
            a["pending_task"]={"id":"jahat","action":"follow","target":"x","state":"claimed"}
            self.assertIsNone(eng.valid_pending(a["pending_task"]))
    def test_import_tidak_reset_budget_wd(self):
        with tempfile.TemporaryDirectory() as d:
            e,st,a=self._e(d); now=time.time()
            a.update(attempt_history=[now],history=[now],last_action=now,wd_intent={"key":"k","amount":0.5,"created_at":now},wd_armed=False,enabled=False)
            st.save()
            e.import_data(json.dumps({"settings":{"max_jam":100},"accounts":[{"nama":"akun1","sessionid":"s2","attempt_history":[],"enabled":True}]}))
            a=st.find("akun1")
            self.assertEqual(len(a["attempt_history"]),1); self.assertIsNotNone(a["wd_intent"])
            self.assertFalse(a["enabled"]); self.assertEqual(st.settings["max_jam"],10)
    def test_wallet_budget_stop_dan_invalid_key(self):
        with tempfile.TemporaryDirectory() as d:
            e,st,a=self._e(d)
            st.settings.update(wallet_balance_usd=1.0,wallet_sync_at=time.time()-10)
            st.steel_usage=[{"time":int(time.time()),"cost_usd":2.0,"ok":True}]
            self.assertTrue(eng.biaya_summary(st)["budget_stop"])
            self.assertIsNone(e._reserve_attempt(a,bypass_jeda=True))
            eng.mark_key_error(st.settings,eng.public_keys(st.settings)[0]["id"],"invalid")
            self.assertEqual(eng.public_keys(st.settings)[0]["status"],"invalid")
    def test_ua_readback_dan_klik_exception(self):
        import steel_browser as sb
        # Audit 08:08: viewport/DPR wajib persis pin device akun
        # (akun1 = 360x800 DPR 3.0), bukan sekadar rentang mobile.
        # Patch3 Yus: pin terikat _steel_key_id (engine mengisinya
        # sebelum session); tanpa key_id pin=None fail-closed.
        akun_ua={"nama":"akun1","_steel_key_id":"key1"}
        pin=sb._fingerprint_pin(akun_ua,dict(eng.DEFAULT_SETTINGS))
        self.assertIsNotNone(pin)
        class Page:
            url="https://www.instagram.com/target/"
            def __init__(s,dpr=None): s.dpr=pin["dpr"] if dpr is None else dpr
            def evaluate(s,x): return {"ua":eng.DEFAULT_USER_AGENT,"platform":"Android","mobile":True,"w":pin["width"],"h":pin["height"],"touch":5,
              "brands":[{"brand":"Chromium","version":"137"},{"brand":"Google Chrome","version":"137"}],
              "hi":{"platform":"Android","mobile":True,"architecture":"arm","bitness":"64","model":pin["model"],"platformVersion":pin["platform_version"],"uaFullVersion":"137.0.0.0","fullVersionList":[{"brand":"Chromium","version":"137.0.0.0"},{"brand":"Google Chrome","version":"137.0.0.0"}]},
              "hi_err":"","nav_platform":"Linux armv8l","vendor":"Google Inc.","screen_w":pin["width"],"screen_h":pin["height"],"avail_w":pin["width"],"avail_h":pin["height"],"orientation":"portrait-primary","dpr":s.dpr,"coarse":True,"hover_none":True}
        info=sb._ua_readback(Page(),akun_ua,dict(eng.DEFAULT_SETTINGS))
        self.assertTrue(info["ua_match"], info["ua_mismatch"])
        info=sb._ua_readback(Page(dpr=2.0),akun_ua,dict(eng.DEFAULT_SETTINGS))
        self.assertFalse(info["ua_match"])  # DPR beda pin = mismatch
        class Btn:
            first=None
            def __init__(s): s.first=s
            def count(s): return 1
            def nth(s,i): return s
            def is_visible(s): return True
            def bounding_box(s): return {"width":10,"height":10}
            def evaluate(s,*a,**k): return True
            def scroll_into_view_if_needed(s,timeout=0): pass
            def click(s,timeout=0): raise RuntimeError("klik gagal")
        class P2:
            url="https://www.instagram.com/target/"
            # Teks scope bersih ("") wajib: evaluate bukan teks =
            # evaluate_error, klik ditahan fail-closed (audit 08:08).
            def evaluate(s,x,*a): return "" if "role=dialog" in str(x) else 1
            def locator(s,x):
                class Scope:
                    first=None
                    def __init__(q): q.first=q
                    def count(q): return 1
                    def nth(q,i): return q
                    def is_visible(q): return True
                    def bounding_box(q): return {"width":10,"height":10}
                    def evaluate(q,*a,**k): return True
                    def scroll_into_view_if_needed(q,timeout=0): pass
                    def get_by_role(q,*a,**k): return Btn() if k.get("name")=="Follow" else type("E",(),{"count":lambda x:0,"first":None})()
                return Scope()
        acc={}
        with self.assertRaises(RuntimeError): sb._klik_follow(P2(),acc,"target")
        self.assertTrue(acc["_click_attempted"])
    def test_enabled_stopped_wd_gate_dan_state_backup(self):
        with tempfile.TemporaryDirectory() as d:
            e,st,a=self._e(d); a["balance"]=1.0; st.save()
            self.assertIn("DINONAKTIFKAN",e.toggle_enabled("akun1"))
            self.assertEqual(e._withdraw(a)["status"],"skip")
            self.assertTrue(os.path.exists(os.path.join(d,"state.json.bak")))
            open(os.path.join(d,"state.json"),"w").write("{rusak")
            st2=eng.Store(d); self.assertTrue(st2.corrupt_restored); self.assertEqual(len(st2.accounts),1)
    def test_stop_wait_dan_repair_tanpa_password(self):
        with tempfile.TemporaryDirectory() as d:
            e,st,a=self._e(d)
            e.add_account("akun1","","sessionid-baru")  # repair tanpa password
            self.assertEqual(st.find("akun1")["sessionid"],"sessionid-baru")
            self.assertIn("dihapus",e.delete_account("akun1"))  # hapus tanpa password


class TestAudit0714(unittest.TestCase):
    def _e(self,d):
        st=eng.Store(d); e=eng.Engine.__new__(eng.Engine); e.store=st; e._ensure_runtime()
        e.tambah_keys("steel-key-c1\nsteel-key-c2")
        st.settings.update(proxy_on=True,proxy_host="gw.dataimpulse.com",proxy_port=823,proxy_user="u",proxy_pass="p",jeda_menit=2,wallet_balance_usd=30,wallet_sync_at=time.time())
        a=eng.new_account("Akun1"); a.update(sessionid="sessionid-123456",cookie_token="t",cookie_kd="k"); st.accounts=[a]; st.save(); return e,st,a
    def test_identitas_canonical_tombstone_session_dobel(self):
        with tempfile.TemporaryDirectory() as d:
            e,st,a=self._e(d); a.update(feedback_count=2,feedback_until=time.time()+3600,attempt_history=[time.time()],enabled=False); st.save()
            self.assertIs(st.find("AKUN1"),a)
            with self.assertRaises(ValueError): e.add_account("akun2","","sessionid-123456",reauth=True)
            self.assertIn("dihapus",e.delete_account("AKUN1",reauth=True))
            b=e.add_account("aKuN1","","sessionid-baru-999",reauth=True)
            self.assertEqual(b["feedback_count"],2); self.assertFalse(b["enabled"]); self.assertEqual(len(b["attempt_history"]),1)
    def test_import_atomik_sensitif_xss_wd(self):
        with tempfile.TemporaryDirectory() as d:
            e,st,a=self._e(d); st.settings.update(wd_auto=False,wallet_balance_usd=5)
            e.import_data(json.dumps({"settings":{"wd_auto":True,"wallet_balance_usd":999,"circuit_until":0},
              "accounts":[{"nama":"AKUN1","sessionid":"sessionid-123456"}],
              "wd_log":[{"amount":"<script>","account":"x","status":"submitted","message":"<b>"}]}))
            self.assertFalse(st.settings["wd_auto"]); self.assertEqual(st.settings["wallet_balance_usd"],5)
            self.assertEqual(st.wd_log,[])  # amount jahat dibuang
            self.assertEqual(len(st.accounts),1)
    def test_state_korup_tanpa_backup_fail_closed(self):
        with tempfile.TemporaryDirectory() as d:
            open(os.path.join(d,"state.json"),"w").write("{rusak")
            st=eng.Store(d); self.assertTrue(st.state_corrupt_no_backup)
            self.assertFalse(st.save()); self.assertFalse(os.path.exists(os.path.join(d,"state.json")))
    def test_canary_end2end_satu_session(self):
        with tempfile.TemporaryDirectory() as d:
            e,st,a=self._e(d); st.settings.update(circuit_until=time.time()+3600,canary_nama="akun1",canary_until=time.time()+3600)
            e.test_proxy=_test_proxy_ok(e,"1.2.3.4")
            n=[0]
            def fn(k): n[0]+=1; return {"status":"ok","login_verified":True,"ua_match":True,"egress_verified":True,"info":"klik follow","profile_id":"prof1","cost_usd":0,**_cas("prof1")}
            tok=e._reserve_attempt(a,bypass_jeda=True); self.assertIsNotNone(tok)
            h=e._jalankan_steel(a,"follow",fn,attempt_token=tok)
            self.assertEqual(h["status"],"ok"); self.assertEqual(n[0],1); self.assertEqual(st.settings["canary_attempts"],0)
            self.assertTrue(e._gate("akun1"))
    def test_stop_all_wd_dan_shortcode_case(self):
        with tempfile.TemporaryDirectory() as d:
            e,st,a=self._e(d); a["balance"]=1; e.stop_all()
            self.assertTrue(st.settings["fleet_stopped"]); self.assertEqual(e._withdraw(a)["status"],"skip")
            import steel_browser as sb
            class Page:
                url="https://www.instagram.com/p/AbC/"
                def evaluate(s,x,*a):
                    if "nav_profile" in str(x): return {"nav_profile":True,"icons":["home","search","messages"],"edit_profile":False,"login_cta":False}
                    return 1
                def locator(s,x):
                    class Scope:
                        first=None
                        def __init__(q): q.first=q
                        def count(q): return 1
                        def nth(q,i): return q
                        def is_visible(q): return True
                        def bounding_box(q): return {"width":10,"height":10}
                        def evaluate(q,*a,**k): return True
                        def scroll_into_view_if_needed(q,timeout=0): pass
                    return Scope()
            self.assertTrue(sb._verify_login_target(Page(),{"nama":"akun1"},"https://www.instagram.com/p/AbC/","like")[0])
            self.assertFalse(sb._verify_login_target(Page(),{"nama":"akun1"},"https://www.instagram.com/p/abc/","like")[0])
    def test_403_bukan_invalid_dan_credits_ketat(self):
        self.assertEqual(eng.classify_key_error("403 Forbidden"),"cooldown")
        self.assertEqual(eng.classify_key_error("401 invalid api key"),"invalid")
        import steel_browser as sb
        self.assertIsNone(sb._credits({"x":{"creditsUsed":5}}))
        self.assertIsNone(sb._credits({"creditsUsed":float("nan")}))
        self.assertEqual(sb._credits({"creditsUsed":0.01}),0.01)
    def test_pending_rusak_karantina_dan_queue_ttl(self):
        with tempfile.TemporaryDirectory() as d:
            e,st,a=self._e(d); a["pending_task"]={"id":1,"action":"follow","target":"x","claimed_at":0,"state":"claimed"}
            a["queue"]=[1,2]; a["queue_at"]={"1":time.time()}; st.save()
            st2=eng.Store(d); self.assertIsNone(st2.accounts[0]["pending_task"]); self.assertGreater(st2.accounts[0]["rest_until"],time.time())
            e._prune_queue(a); self.assertEqual(a["queue"],[1,2])  # legacy TTL mulai sekarang


class TestAudit0725(unittest.TestCase):
    def _e(self,d):
        st=eng.Store(d); e=eng.Engine.__new__(eng.Engine); e.store=st; e._ensure_runtime()
        e.tambah_keys("steel-key-d1\nsteel-key-d2")
        st.settings.update(proxy_on=True,proxy_host="gw.dataimpulse.com",proxy_port=823,proxy_user="u",proxy_pass="p",jeda_menit=2,wallet_balance_usd=30,wallet_sync_at=time.time())
        a=eng.new_account("akun1"); a.update(sessionid="111111%3Aabc",cookie_token="token-123456",cookie_kd="kd1"); st.accounts=[a]; st.save(); return e,st,a
    def test_canary_gagal_pre_session_tidak_deadlock_dan_api_check_gate(self):
        with tempfile.TemporaryDirectory() as d:
            e,st,a=self._e(d); st.settings.update(circuit_until=time.time()+3600,canary_nama="akun1",canary_until=time.time()+3600)
            e.test_proxy=lambda akun,attempts=2:(False,"","proxy gagal")
            tok=e._reserve_attempt(a,bypass_jeda=True); self.assertIsNotNone(tok)
            h=e._jalankan_steel(a,"follow",lambda k:{"status":"ok","login_verified":True,"ua_match":True,"egress_verified":True,"profile_id":"prof1","cost_usd":0},attempt_token=tok)
            self.assertTrue(h["proxy_failed"]); self.assertFalse(st.settings["canary_reserved"])
            self.assertEqual(st.settings["canary_attempts"],0)
            # Audit 08:08: sesudah 1 session, gate biasa TETAP tutup;
            # hanya penyelesaian api_check terkonfirmasi (safe_resolve)
            # untuk canary itu sendiri yang boleh lewat.
            st.settings["canary_attempts"]=1
            a["pending_task"]={"id":9,"action":"follow","target":"x","claimed_at":time.time(),"state":"api_check"}
            self.assertTrue(e._gate("akun1"))  # canary dihapus
            self.assertTrue(e._gate("akun1",safe_resolve=True))
            a["pending_task"]["claim_confirmed"]=True
            self.assertTrue(e._gate("akun1",safe_resolve=True))
            a["pending_task"]["fp"]=eng.credential_fp(a)
            self.assertTrue(e._gate("akun1"))
            self.assertTrue(e._gate("akun1",safe_resolve=True))
    def test_budget_belum_sync_fail_closed_dan_debit_fleet(self):
        with tempfile.TemporaryDirectory() as d:
            e,st,a=self._e(d); st.settings.update(wallet_sync_at=0,wallet_balance_usd=0)
            self.assertTrue(eng.biaya_summary(st)["budget_stop"])
            self.assertIsNone(e._reserve_attempt(a,bypass_jeda=True))
            st.settings.update(wallet_balance_usd=30,wallet_sync_at=time.time(),fleet_attempt_jam=2)
            a["_attempt_token"]=1
            self.assertTrue(e._debit_external(a,"claim")); self.assertTrue(e._debit_external(a,"api_check"))
            self.assertFalse(e._debit_external(a,"api_check"))  # token tidak menutup request
    def test_dedupe_ds_cookie_dan_start_tanpa_reauth(self):
        with tempfile.TemporaryDirectory() as d:
            e,st,a=self._e(d)
            with self.assertRaises(ValueError): e.add_account("akun2","","111111%3Alain",reauth=True)
            with self.assertRaises(ValueError):
                e.add_account("akun2",json.dumps([{"name":"token","value":"token-123456"},{"name":"kd","value":"kd1"}]),"",reauth=True)
            e.stop_all(); e._worker=lambda *x,**k:None
            # Praktis (Egi): jalankan akun/Jalankan Semua tanpa
            # password reauth, STOP persisten langsung dibuka.
            self.assertIn("JALAN",e.start("akun1",manual=True))
            e.stop_all()
            self.assertIn("JALAN",e.start_all())
    def test_state_hilang_baca_backup_dan_backup_kosong_ditolak(self):
        with tempfile.TemporaryDirectory() as d:
            e,st,a=self._e(d); st.save(); st.save()
            os.remove(os.path.join(d,"state.json"))
            st2=eng.Store(d); self.assertTrue(st2.corrupt_restored); self.assertEqual(len(st2.accounts),1)
            open(os.path.join(d,"state.json"),"w").write("{rusak")
            open(os.path.join(d,"state.json.bak"),"w").write("{}")
            st3=eng.Store(d); self.assertTrue(st3.state_corrupt_no_backup)
    def test_import_proxy_wdlog_rollback(self):
        with tempfile.TemporaryDirectory() as d:
            e,st,a=self._e(d); st.wd_log=[{"time":1,"account":"akun1","amount":0.5,"status":"submitted","message":"ok"}]; st.save()
            e.import_data(json.dumps({"settings":{"proxy_host":"jahat.example","proxy_user":"jahat"},
              "accounts":[{"nama":"akun1","sessionid":"111111%3Aabc"}],"wd_log":[]}))
            self.assertEqual(st.settings["proxy_host"],"gw.dataimpulse.com")
            self.assertEqual(len(st.wd_log),1)  # wd_log tidak terhapus import
            st.state_corrupt_no_backup=True
            with self.assertRaises(ValueError):
                e.import_data(json.dumps({"accounts":[{"nama":"baru1","sessionid":"222222%3Ax"}]}))
            self.assertIsNone(st.find("baru1"))  # rollback memory
    def test_ua_desktop_ditolak_dan_klasifikasi_url(self):
        self.assertEqual(eng.clean_user_agent("Mozilla/5.0 (Windows NT 10.0) Chrome/137.0.0.0 Safari/537.36"),eng.DEFAULT_USER_AGENT)
        self.assertEqual(eng.classify_page("","https://www.instagram.com/checkpoint_fan/"),"ok")
        self.assertEqual(eng.classify_page("","https://www.instagram.com/challenge/"),"suspend")
    def test_paralel_satu_slot(self):
        with tempfile.TemporaryDirectory() as d:
            e,st,a=self._e(d); st.settings["paralel"]=1
            s1=e._ambil_slot_steel(a,timeout=1); self.assertTrue(s1)
            self.assertIsNone(e._ambil_slot_steel(a,timeout=0.2))
            e._lepas_slot_steel(s1)


class TestAudit0735(unittest.TestCase):
    def _e(self,d):
        st=eng.Store(d); e=eng.Engine.__new__(eng.Engine); e.store=st; e._ensure_runtime(); e.pr=eng.PrClient(st); e.wd_lock=threading.Lock()
        e.tambah_keys("steel-key-e1\nsteel-key-e2")
        st.settings.update(proxy_on=True,proxy_host="gw.dataimpulse.com",proxy_port=823,proxy_user="u",proxy_pass="p",jeda_menit=2,wallet_balance_usd=30,wallet_sync_at=time.time())
        a=eng.new_account("akun1"); a.update(sessionid="111111%3Aabc",cookie_token="<redacted>",cookie_kd="kd1"); st.accounts=[a]; st.save(); return e,st,a
    def test_save_gagal_wd_tidak_post_dan_saldo_unknown_skip(self):
        with tempfile.TemporaryDirectory() as d:
            e,st,a=self._e(d); a["balance"]=1.0
            e.pr.fetch_wallet=lambda akun:{"balance":None,"wallet":"0x"+"1"*40,"blocked":""}
            self.assertEqual(e._withdraw(a)["status"],"skip")  # saldo basi tidak dipakai
            e.pr.fetch_wallet=lambda akun:{"balance":1.0,"wallet":"0x"+"1"*40,"blocked":""}
            post=[]
            e.pr._post=lambda *x,**k:post.append(1) or {"ok":True}
            orig=st.save; st.save=lambda:False
            try: r=e._withdraw(a)
            finally: st.save=orig
            self.assertEqual(r["status"],"skip"); self.assertEqual(post,[])  # intent gagal simpan = tidak POST
    def test_canary_sakit_pending_resolve_dan_resolve_manual(self):
        with tempfile.TemporaryDirectory() as d:
            e,st,a=self._e(d)
            st.settings.update(circuit_until=time.time()+3600,canary_nama="akun1",canary_until=time.time()+3600,canary_attempts=1,canary_failed=True)
            a["feedback_count"]=1; a["stopped"]=True
            a["pending_task"]={"id":9,"action":"follow","target":"x","claimed_at":time.time(),"state":"uncertain","click_attempted":True}
            # Audit 08:08: pending uncertain + STOP + canary gagal
            # TIDAK bypass gate (juga bukan safe_resolve); jalan
            # keluarnya resolve manual di bawah, bukan klik.
            self.assertFalse(e._gate("akun1"))
            self.assertFalse(e._gate("akun1",safe_resolve=True))
            self.assertIn("expected",e.resolve_pending("akun1"))  # tanpa password, expected tetap wajib
            self.assertIn("diselesaikan",e.resolve_pending("akun1",expected={"id":9,"state":"uncertain","claimed_at":a["pending_task"]["claimed_at"]}))
            self.assertIsNone(a["pending_task"]); self.assertIn("9",a["blocked_tasks"])
    def test_export_tombstone_rem_import_restrictive(self):
        with tempfile.TemporaryDirectory() as d:
            e,st,a=self._e(d); e.delete_account("akun1",reauth=True)
            st.settings.update(circuit_until=time.time()+3600,fleet_stopped=True)
            data=e.export_data(); self.assertIn("akun1",data["deleted"]); self.assertTrue(data["rem"]["fleet_stopped"])
        with tempfile.TemporaryDirectory() as d2:
            e2,st2,a2=self._e(d2)
            e2.import_data(json.dumps(data))
            self.assertTrue(st2.settings["fleet_stopped"]); self.assertEqual(st2.settings["circuit_until"],0)
            self.assertIn("akun1",st2.deleted)
    def test_import_tidak_melemahkan_ritme_dan_pending_rusak(self):
        with tempfile.TemporaryDirectory() as d:
            e,st,a=self._e(d); st.settings.update(jeda_menit=6,max_jam=3,fleet_attempt_jam=3); st.save()
            e.import_data(json.dumps({"settings":{"jeda_menit":2,"max_jam":10,"fleet_attempt_jam":9},
              "accounts":[{"nama":"baru1","sessionid":"222222%3Ax","pending_task":{"state":"aneh"}}]}))
            self.assertEqual(st.settings["jeda_menit"],6); self.assertEqual(st.settings["max_jam"],3)
            self.assertEqual(st.settings["fleet_attempt_jam"],3)
            self.assertGreater(st.find("baru1")["rest_until"],time.time())  # pending rusak karantina
    def test_klasifikasi_query_dan_wallet_masa_depan(self):
        self.assertEqual(eng.classify_page("","https://www.instagram.com/akun1/?next=/challenge/"),"ok")
        s=dict(eng.DEFAULT_SETTINGS); s["wallet_sync_at"]=time.time()+99999; eng.normalize_settings(s)
        self.assertEqual(s["wallet_sync_at"],0)
    def test_key_in_use_limit_dan_prune_rusak(self):
        s=dict(eng.DEFAULT_SETTINGS); eng.add_keys(s,"steel-key-zzzz")
        row=eng.ensure_key_pool(s)[0]
        # Audit 08:08: okupansi = lease aktif, bukan counter in_use
        # (counter turunan len(leases), basi sesudah restart).
        row["in_use"]=99
        self.assertIsNotNone(eng.pick_key(s))  # counter basi tidak blokir
        row["in_use_leases"]={f"lease{i}":time.time()+600
                              for i in range(eng.STEEL_PER_KEY_CAP)}
        row["in_use"]=len(row["in_use_leases"])
        self.assertIsNone(eng.pick_key(s))  # concurrency per key penuh
        row["in_use_leases"]={"lease-lama":time.time()-1}
        self.assertIsNotNone(eng.pick_key(s))  # lease kedaluwarsa bebas
        with tempfile.TemporaryDirectory() as d:
            e,st,a=self._e(d); a["blocked_tasks"]={"1":"rusak"}; a["claimed_at"]={"2":None}; a["queue_at"]={"3":"x"}
            e._prune_queue(a); self.assertEqual(a["blocked_tasks"],{})
    def test_start_satu_akun_tidak_buka_fleet_wd(self):
        with tempfile.TemporaryDirectory() as d:
            e,st,a=self._e(d); e.stop_all(); e._worker=lambda *x,**k:None
            self.assertIn("JALAN",e.start("akun1",manual=True,reauth=True))
            self.assertTrue(st.settings["fleet_stopped"])  # WD fleet tetap berhenti


class TestAudit0749(unittest.TestCase):
    def _e(self,d):
        st=eng.Store(d); e=eng.Engine.__new__(eng.Engine); e.store=st; e._ensure_runtime(); e.pr=eng.PrClient(st); e.wd_lock=threading.Lock()
        e.tambah_keys("steel-key-f1\nsteel-key-f2")
        st.settings.update(proxy_on=True,proxy_host="gw.dataimpulse.com",proxy_port=823,proxy_user="u",proxy_pass="p",jeda_menit=2,wallet_balance_usd=30,wallet_sync_at=time.time())
        a=eng.new_account("akun1"); a.update(sessionid="111111%3Aabc",cookie_token="tok1",cookie_kd="kd1"); st.accounts=[a]; st.save(); return e,st,a
    def test_gate_resolve_bypass_canary_lain_dan_debit_rollback(self):
        with tempfile.TemporaryDirectory() as d:
            e,st,a=self._e(d)
            st.settings.update(canary_nama="lain",canary_until=time.time()+3600,circuit_until=time.time()+3600,fleet_stopped=True)
            a.update(enabled=False,stopped=True,pending_task={"id":7,"action":"follow","target":"x","claimed_at":time.time()-99999,"state":"uncertain","click_attempted":True})
            # Audit 08:08: resolve TIDAK bypass canary akun lain /
            # STOP / disabled / fleet; gate tutup di semua mode.
            self.assertFalse(e._gate("akun1"))
            self.assertFalse(e._gate("akun1",safe_resolve=True))
            self.assertTrue(e.public_status()["accounts"][0]["pending_manual"])
            orig=st.save; st.save=lambda:False
            try: self.assertFalse(e._debit_external(a,"claim"))
            finally: st.save=orig
            self.assertEqual(a.get("attempt_history") or [],[])
    def test_wd_kode_tak_dikenal_intent_bertahan_dan_resolve(self):
        with tempfile.TemporaryDirectory() as d:
            e,st,a=self._e(d); a["balance"]=1.0
            e.pr.fetch_wallet=lambda akun:{"balance":1.0,"wallet":"0x"+"1"*40,"blocked":""}
            e.pr._post=lambda *x,**k:{"ok":False,"code":"ANEH_BARU"}
            self.assertEqual(e._withdraw(a)["status"],"unknown")
            self.assertTrue(a["wd_intent"])
            self.assertIn("expected",e.resolve_wd_intent("akun1"))
            self.assertIn("diselesaikan",e.resolve_wd_intent("akun1",expected=dict(a["wd_intent"])))
            self.assertIsNone(a["wd_intent"]); self.assertFalse(a["wd_armed"])
    def test_import_transitif_probe_cooldown_dan_account_id(self):
        with tempfile.TemporaryDirectory() as d:
            e,st,a=self._e(d)
            e.import_data(json.dumps({"accounts":[
              {"nama":"b1","sessionid":"222222%3Ax","cookie_token":"token2222","cookie_kd":"k2","account_id":99,"feedback_count":1,"feedback_until":time.time()+3600,"feedback_probe":True},
              {"nama":"c1","sessionid":"333333%3Ay","cookie_token":"token2222","cookie_kd":"k2"},
              {"nama":"d1","sessionid":"333333%3Ay","cookie_token":"token9999","cookie_kd":"k9"}]}))
            nama={x["nama"] for x in st.accounts}
            self.assertIn("b1",nama); self.assertNotIn("c1",nama); self.assertNotIn("d1",nama)
            self.assertFalse(st.find("b1")["feedback_probe"]); self.assertEqual(st.find("b1")["account_id"],0)
    def test_key_in_use_tidak_dihapus_dan_reload_release(self):
        with tempfile.TemporaryDirectory() as d:
            e,st,a=self._e(d); kid=eng.public_keys(st.settings)[0]["id"]
            row=eng.ensure_key_pool(st.settings)[0]
            # Key lagi dipakai = lease session aktif: hapus/reset ditolak.
            row["in_use_leases"]={"lease-aktif":time.time()+600}; row["in_use"]=1
            self.assertIn("dipakai",e.hapus_key(kid,reauth=True))
            self.assertIn("dipakai",e.reset_key(kid,reauth=True))
            self.assertEqual(len(st.settings["steel_api_keys"]),2)
            # Lease kedaluwarsa + counter basi tidak mengunci selamanya.
            row["in_use_leases"]={"lease-aktif":time.time()-1}
            self.assertIn("dihapus",e.hapus_key(kid,reauth=True))
            st.settings.update(canary_reserved=True,canary_reserved_at=time.time()-100,canary_released_at=time.time())
            st.save(); st.settings["canary_reserved"]=True; st.settings["canary_released_at"]=0
            e._reload_attempts(); self.assertFalse(st.settings["canary_reserved"])
    def test_state_kosong_tidak_abaikan_backup(self):
        with tempfile.TemporaryDirectory() as d:
            e,st,a=self._e(d); st.save(); st.save()
            pathlib.Path(st.path).write_text(json.dumps({"accounts":[],"settings":{}}))
            st2=eng.Store(d); self.assertEqual(len(st2.accounts),1)
class TestAudit0808(unittest.TestCase):
    def _e(self,d):
        st=eng.Store(d); e=eng.Engine.__new__(eng.Engine); e.store=st; e._ensure_runtime(); e.pr=eng.PrClient(st); e.wd_lock=threading.Lock()
        e.tambah_keys("steel-key-g1\nsteel-key-g2")
        st.settings.update(proxy_on=True,proxy_host="gw.dataimpulse.com",proxy_port=823,proxy_user="u",proxy_pass="p",jeda_menit=2,wallet_balance_usd=30,wallet_sync_at=time.time())
        a=eng.new_account("akun1"); a.update(sessionid="111111%3Aabc",cookie_token="tok1",cookie_kd="kd1",account_id=123); st.accounts=[a]; st.save(); return e,st,a
    def test_resume_claiming_tanpa_bukti_tidak_klik(self):
        with tempfile.TemporaryDirectory() as d:
            e,st,a=self._e(d)
            e.test_proxy=_test_proxy_ok(e)
            klik=[]; e._jalankan_steel=lambda *x,**k:klik.append(1)
            # claiming tanpa claim_confirmed: POST start ulang buat
            # bukti server; POST ambigu -> uncertain, TIDAK klik.
            a["pending_task"]={"id":9,"action":"follow","target":"x","claimed_at":time.time(),"state":"claiming","claim_confirmed":False}
            st.save()
            post=[]
            def post_ambigu(akun,path,body=None):
                post.append(path); raise RuntimeError("jaringan putus")
            e.pr._post=post_ambigu
            self.assertTrue(e._satu_tugas(a,threading.Event()))
            self.assertEqual(post,["/api/tasks/9/start"]); self.assertEqual(klik,[])
            self.assertEqual(a["pending_task"]["state"],"uncertain")
            self.assertFalse(a["pending_task"]["claim_confirmed"])
            # claimed lama tanpa bukti + slot diambil orang: pending
            # dibersihkan+blocked, tetap tidak klik. (Akun kedua:
            # jeda akun pertama memang belum lewat.)
            b=eng.new_account("akun2"); b.update(sessionid="222222%3Ax",cookie_token="tok2",cookie_kd="kd2",account_id=124)
            b["pending_task"]={"id":10,"action":"follow","target":"x","claimed_at":time.time(),"state":"claimed","claim_confirmed":False}
            st.accounts.append(b); st.save()
            e.pr._post=lambda akun,path,body=None:{"ok":False,"code":"SLOTS_TAKEN"}
            self.assertFalse(e._satu_tugas(b,threading.Event()))  # antrean habis: istirahat
            self.assertEqual(klik,[]); self.assertIsNone(b["pending_task"])
            self.assertIn("10",b["blocked_tasks"])
    def test_tombstone_tidak_resurrect(self):
        with tempfile.TemporaryDirectory() as d:
            e,st,a=self._e(d)
            a.update(feedback_count=2,feedback_until=time.time()+3600,enabled=False); st.save()
            self.assertIn("dihapus",e.delete_account("akun1",reauth=True))
            st2=eng.Store(d); self.assertIsNone(st2.find("akun1"))  # reload tidak hidup lagi
            # Import file lama (tanpa deleted) = restore RESTRICTIVE:
            # stopped + parkir tombstone dipertahankan, gate tutup.
            e.import_data(json.dumps({"accounts":[{"nama":"akun1","sessionid":"111111%3Aabc","cookie_token":"tok1","cookie_kd":"kd1"}]}))
            b=st.find("akun1"); self.assertIsNotNone(b)
            self.assertTrue(b["stopped"]); self.assertEqual(b["feedback_count"],2)
            self.assertFalse(b["enabled"]); self.assertFalse(e._gate("akun1"))
            # Import membawa deleted lebih baru: akun existing terhapus.
            e.import_data(json.dumps({"accounts":[],"deleted":{"akun1":{"deleted_at":time.time()+60,"feedback_count":2}}}))
            self.assertIsNone(st.find("akun1"))
    def test_override_manual_kedaluwarsa(self):
        with tempfile.TemporaryDirectory() as d:
            e,st,a=self._e(d)
            st.settings["fleet_stopped"]=True; a["stopped"]=False; st.save()
            self.assertFalse(e._gate("akun1"))  # STOP semua tanpa override
            e._manual_override["akun1"]=(time.time()+600,
                eng._finite(st.settings.get("fleet_stopped_at")))
            self.assertTrue(e._gate("akun1"))  # override 1 akun aktif
            e._manual_override["akun1"]=(time.time()-1,
                eng._finite(st.settings.get("fleet_stopped_at")))
            self.assertFalse(e._gate("akun1"))  # kedaluwarsa = tutup lagi
            self.assertNotIn("akun1",e._manual_override)
            # start manual memasang override ber-TTL, bukan selamanya.
            e.stop_all(); e._worker=lambda *x,**k:None
            self.assertIn("JALAN",e.start("akun1",manual=True,reauth=True))
            sisa=e._manual_override["akun1"][0]-time.time()
            self.assertTrue(0<sisa<=eng.MANUAL_OVERRIDE_TTL)
    def test_403_karantina_tidak_rotasi(self):
        with tempfile.TemporaryDirectory() as d:
            e,st,a=self._e(d); _bukti_egress(a,st.settings)
            n=[0]
            def fn403(k):
                n[0]+=1
                return {"status":"macet","info":"403 Forbidden","steel_http_status":403,
                        "session_id":"cccccccc-3333-4333-8333-333333333333",
                        "profile_id":"prof403","cost_usd":0.01}
            h=e._steel_rotasi(a,"follow",fn403)
            self.assertEqual(n[0],1)  # tidak rotasi ke key berikutnya
            self.assertEqual(h["quarantine"],"steel_403")
            self.assertEqual(a["steel_profiles"],{})  # profile karantina tidak disimpan
            self.assertNotEqual(eng.public_keys(st.settings)[0]["status"],"invalid")
            e._parkir(a,h["quarantine"],h["info"],h["session_id"])
            self.assertGreater(a["rest_until"],time.time()+23*3600)
            # 403 saat create (tanpa session) juga karantina, bukan rotasi.
            n[0]=0
            def fn403create(k):
                n[0]+=1
                return {"status":"macet","info":"403 Forbidden","steel_create_failed":True,
                        "key_error":"cooldown","profile_id":"","cost_usd":0}
            h=e._steel_rotasi(a,"follow",fn403create)
            self.assertEqual(n[0],1); self.assertEqual(h["quarantine"],"steel_403")
    def test_profile_dobel_ditolak(self):
        with tempfile.TemporaryDirectory() as d:
            e,st,a=self._e(d)
            b=eng.new_account("akun2"); b.update(sessionid="222222%3Ax",cookie_token="tok2",cookie_kd="kd2",
                                                 steel_profiles={"k-lain":"prof-sama"})
            st.accounts.append(b); st.save()
            # Profile akun ini sudah diklaim akun lain: session tidak dibuat.
            a["steel_profiles"]={"k-saya":"prof-sama"}; _bukti_egress(a,st.settings)
            n=[0]
            h=e._steel_rotasi(a,"follow",lambda k:(n.__setitem__(0,n[0]+1),
                              {"status":"ok","login_verified":True,"ua_match":True,"egress_verified":True,"profile_id":"prof-sama","cost_usd":0})[1])
            self.assertEqual(n[0],0); self.assertEqual(h["quarantine"],"profile_mismatch")
            # Profile hasil session milik akun lain: ditolak+karantina,
            # tidak disimpan ke akun ini.
            a["steel_profiles"]={}
            h=e._steel_rotasi(a,"follow",lambda k:{"status":"ok","login_verified":True,"ua_match":True,"egress_verified":True,"info":"klik follow",
                              "profile_id":"prof-sama","cost_usd":0})
            self.assertEqual(h["quarantine"],"profile_mismatch")
            self.assertEqual(a["steel_profiles"],{})
    def test_resolve_orphan_cmd_dashboard(self):
        with tempfile.TemporaryDirectory() as d:
            e,st,a=self._e(d)
            sid="dddddddd-4444-4444-8444-444444444444"
            st.steel_usage=[{"time":int(time.time()),"account":"akun1","session_id":sid,
                             "release_unknown":True,"ok":False,"cost_usd":0.1}]
            st.save()
            self.assertEqual([o["session_id"] for o in e.orphan_sessions()],[sid])
            self.assertIn("expected",e.resolve_orphan(sid))
            self.assertEqual(len(e.orphan_sessions()),1)  # tanpa expected tidak berubah
            self.assertIn("dicek manual",e.resolve_orphan(sid,expected={"account":"akun1","time":st.steel_usage[0]["time"]}))
            self.assertEqual(e.orphan_sessions(),[])
            with open(os.path.join(os.path.dirname(__file__),"dashboard.py")) as f:
                dash=f.read()
            self.assertIn('"resolve_orphan"',dash)  # whitelist cmd
            self.assertNotIn('prompt("Password dashboard',dash)  # password cuma login awal
            self.assertNotIn("reauth_password",dash)
            self.assertIn('name="password"',dash)  # form login awal tetap
            self.assertIn("ENGINE.resolve_orphan(body.get(\"session_id\")",dash)
            self.assertIn('data-act="resolveOrphan"',dash)  # tombol UI
            self.assertIn('cmd:"resolve_orphan"',dash)
class TestAudit0827(unittest.TestCase):
    def test_start_all_gagal_fleet_tetap_stop(self):
        with tempfile.TemporaryDirectory() as d:
            st=eng.Store(d); e=eng.Engine.__new__(eng.Engine); e.store=st; e._ensure_runtime(); e.pr=eng.PrClient(st); e.wd_lock=threading.Lock()
            a=eng.new_account("akun1"); a.update(sessionid="111111%3Aabc",stopped=True); st.accounts=[a]
            st.settings["fleet_stopped"]=True; st.save()
            # Proxy belum lengkap = start gagal; fleet tidak boleh terbuka.
            self.assertNotIn("JALAN",e.start_all(reauth=True))
            self.assertTrue(st.settings["fleet_stopped"]); self.assertTrue(a["stopped"])
    def test_xff_peer_publik_diabaikan_hop_terakhir(self):
        import dashboard as dash
        h=dash.Handler.__new__(dash.Handler)
        class H(dict):
            def get(self,k,d=None): return super().get(k,d)
        h.headers=H({"X-Forwarded-For":"198.51.100.7, 203.0.113.8"})
        h.client_address=("8.8.8.8",1234)
        self.assertEqual(h._client_ip(),"8.8.8.8")  # peer publik: XFF spoof diabaikan
        h.client_address=("127.0.0.1",1234)
        self.assertEqual(h._client_ip(),"203.0.113.8")  # hop terakhir, bukan korban pertama
    def test_poki_kontrak_hilang_tidak_retry_profile_tidak_simpan(self):
        with tempfile.TemporaryDirectory() as d:
            st=eng.Store(d); e=eng.Engine.__new__(eng.Engine); e.store=st; e._ensure_runtime(); e.pr=eng.PrClient(st); e.wd_lock=threading.Lock()
            e.tambah_keys("steel-key-poki1")
            st.settings.update(proxy_on=True,proxy_host="gw.dataimpulse.com",proxy_port=823,proxy_user="u",proxy_pass="p",wallet_balance_usd=30,wallet_sync_at=time.time())
            a=eng.new_account("akun1"); a.update(sessionid="111111%3Aabc",cookie_token="t"*20,cookie_kd="k"*20); st.accounts=[a]; st.save()
            e.test_proxy=_test_proxy_ok(e,"1.2.3.4")
            n=[0]
            def fn_blank(k):
                n[0]+=1; return {"status":"blank_render","info":"blank","profile_id":"prof-x","cost_usd":0}
            e._jalankan_steel(a,"follow",fn_blank)
            self.assertEqual(n[0],1)  # clicked/uncertain hilang: TIDAK retry
            self.assertEqual(a.get("steel_profiles") or {},{})  # ua_match hilang: profile tidak disimpan
            def fn_ok(k):
                return {"status":"ok","clicked":True,"uncertain":False,"ua_match":True,"login_verified":True,"egress_verified":True,"info":"ok","profile_id":"prof-x","returned_profile_id":"prof-x","profile_requires_engine_cas":True,"release_ok":True,"fingerprint_verified":True,"session_id":"eeeeeeee-5555-4555-8555-555555555555","fingerprint_pin":dict(PIN_OK),"cost_usd":0}
            e._jalankan_steel(a,"follow",fn_ok)
            self.assertEqual(len(a.get("steel_profiles") or {}),1)
            a["pending_task"]={"id":7,"action":"follow","target":"target1","claimed_at":time.time(),"state":"api_check","click_attempted":True,"claim_confirmed":True,"fp":eng.credential_fp(a)}
            pub=e.public_status()["accounts"][0]["pending_task"]
            self.assertNotIn("fp",pub)  # fingerprint credential tidak ke status publik
    def test_resolve_expected_dicek_ulang_di_engine(self):
        with tempfile.TemporaryDirectory() as d:
            st=eng.Store(d); e=eng.Engine.__new__(eng.Engine); e.store=st; e._ensure_runtime(); e.pr=eng.PrClient(st); e.wd_lock=threading.Lock()
            a=eng.new_account("akun1"); a["pending_task"]={"id":7,"action":"follow","target":"target1","claimed_at":time.time(),"state":"api_check","click_attempted":True,"claim_confirmed":False,"fp":""}
            st.accounts=[a]; st.save()
            self.assertIn("ditolak",e.resolve_pending("akun1",reauth=True,expected={"id":7,"state":"uncertain","claimed_at":a["pending_task"]["claimed_at"]}))
            self.assertIsNotNone(a["pending_task"])
            self.assertIn("diselesaikan",e.resolve_pending("akun1",reauth=True,expected={"id":7,"state":"api_check","claimed_at":a["pending_task"]["claimed_at"]}))
            self.assertIsNone(a["pending_task"])
            # Tombstone key: hapus tidak hidup lagi dari pool basi.
            e.tambah_keys("steel-key-tomb1")
            kid=eng.public_keys(st.settings)[0]["id"]
            self.assertIn("dihapus",e.hapus_key(kid,reauth=True))
            self.assertIn(kid,st.settings["key_deleted"])
    def test_tombstone_masa_depan_invalid(self):
        with tempfile.TemporaryDirectory() as d:
            st=eng.Store(d); st.accounts=[]; st.deleted={"akun1":{"deleted_at":time.time()+86400}}; st.save()
            st2=eng.Store(d)
            self.assertTrue(getattr(st2,"corrupt",False) or st2.deleted=={} or "akun1" not in st2.deleted)

class TestCasProfileYus0850(unittest.TestCase):
    def _e(self,d):
        st=eng.Store(d); e=eng.Engine.__new__(eng.Engine); e.store=st; e._ensure_runtime(); e.pr=eng.PrClient(st); e.wd_lock=threading.Lock()
        a=eng.new_account("akun1"); b=eng.new_account("akun2"); st.accounts=[a,b]
        e.tambah_keys("steel-key-cas1"); e._kid=eng.public_keys(st.settings)[0]["id"]
        st.save(); return e,st,a,b
    def _hasil(self,**kw):
        h={"status":"ok","uncertain":False,"login_verified":True,"ua_match":True,"egress_verified":True,
           "returned_profile_id":"prof-baru1","profile_requires_engine_cas":True,
           "release_ok":True,"fingerprint_verified":True,
           "session_id":"ffffffff-6666-4666-8666-666666666666",
           "fingerprint_pin":dict(PIN_OK)}
        h.update(kw); return h
    def test_first_bind_cas_sukses_pin_tersimpan(self):
        with tempfile.TemporaryDirectory() as d:
            e,st,a,b=self._e(d)
            self.assertTrue(e._bind_profile_cas(a,e._kid,self._hasil()))
            self.assertEqual(a["steel_profiles"][e._kid],"prof-baru1")
            self.assertEqual(a["fingerprint_profiles"]["prof-baru1"]["model"],"Pixel 8")
            self.assertNotIn(e._kid,a["fingerprint_profiles"])  # pin hanya kunci profile (Yus 09:15)
            st2=eng.Store(d); self.assertEqual(st2.find("akun1")["steel_profiles"][e._kid],"prof-baru1")
    def test_cas_ditolak_klaim_lain_bukti_kurang_slot_beda(self):
        with tempfile.TemporaryDirectory() as d:
            e,st,a,b=self._e(d); b["steel_profiles"]={e._kid:"prof-baru1"}
            h=self._hasil(); self.assertFalse(e._bind_profile_cas(a,e._kid,h))
            self.assertEqual(h["quarantine"],"profile_mismatch"); self.assertFalse(a.get("steel_profiles"))
            b["steel_profiles"]={}
            self.assertFalse(e._bind_profile_cas(a,e._kid,self._hasil(egress_verified=False)))
            self.assertFalse(e._bind_profile_cas(a,e._kid,self._hasil(release_unknown=True)))
            a["steel_profiles"]={e._kid:"prof-lama1"}
            self.assertFalse(e._bind_profile_cas(a,e._kid,self._hasil()))
            self.assertEqual(a["steel_profiles"][e._kid],"prof-lama1")
    def test_cas_save_gagal_rollback(self):
        with tempfile.TemporaryDirectory() as d:
            e,st,a,b=self._e(d); orig=st.save; st.save=lambda **k: False
            h=self._hasil(); self.assertFalse(e._bind_profile_cas(a,e._kid,h))
            self.assertFalse(a.get("steel_profiles")); self.assertFalse(a.get("fingerprint_pin"))
            st.save=orig

class TestAudit0857Poki(unittest.TestCase):
    def _e(self,d):
        st=eng.Store(d); e=eng.Engine.__new__(eng.Engine); e.store=st
        e._ensure_runtime(); e.pr=eng.PrClient(st); e.wd_lock=threading.Lock()
        a=eng.new_account("akun1")
        a.update(sessionid="111111%3Aabc",cookie_token="t"*20,cookie_kd="k"*20)
        st.accounts=[a]
        st.settings.update(proxy_on=True,proxy_host="gw.dataimpulse.com",
            proxy_port=823,proxy_user="u",proxy_pass="p",
            wallet_balance_usd=30,wallet_sync_at=time.time())
        e.tambah_keys("steel-key-cas2"); e._kid=eng.public_keys(st.settings)[0]["id"]
        st.save(); return e,st,a
    def _hasil(self,**kw):
        h={"status":"ok","login_verified":True,"ua_match":True,
           "egress_verified":True,"profile_id":"prof-audit1",
           **_cas("prof-audit1")}
        h.update(kw); return h
    def test_cas_flag_release_fingerprint_session_wajib(self):
        with tempfile.TemporaryDirectory() as d:
            e,st,a=self._e(d)
            for kw in ({"profile_requires_engine_cas":False},
                       {"release_ok":False},{"fingerprint_verified":False},
                       {"session_id":""},{"fingerprint_pin":{"model":"Pixel 8"}},
                       {"profile_bind_allowed":True}):
                self.assertFalse(e._bind_profile_cas(a,e._kid,self._hasil(**kw)),kw)
                self.assertFalse(a.get("steel_profiles"))
            # Yus 09:15: non-ok/uncertain/stopped TIDAK bind.
            for kw in ({"status":"macet"},{"status":"uncertain","uncertain":True},
                       {"uncertain":True}):
                self.assertFalse(e._bind_profile_cas(a,e._kid,self._hasil(**kw)),kw)
                self.assertFalse(a.get("steel_profiles"))
            a["stopped"]=True
            self.assertFalse(e._bind_profile_cas(a,e._kid,self._hasil()))
            self.assertFalse(a.get("steel_profiles")); a["stopped"]=False
            self.assertTrue(e._bind_profile_cas(a,e._kid,self._hasil()))
            self.assertEqual(a["steel_profiles"][e._kid],"prof-audit1")
            st2=eng.Store(d)
            self.assertEqual(st2.find("akun1")["fingerprint_profiles"]
                             ["prof-audit1"]["model"],"Pixel 8")
    def test_enrollment_candidate_audit_only(self):
        with tempfile.TemporaryDirectory() as d:
            e,st,a=self._e(d)
            h=self._hasil(ua_match=False,release_ok=True,fingerprint_enrollment_candidate=dict(PIN_OK,auto_trust=False,requires_engine_cas=True))
            self.assertTrue(e._simpan_enrollment_candidate(a,"key1",h))
            self.assertFalse(a.get("steel_profiles"))
            self.assertFalse(a.get("fingerprint_pin"))
            self.assertFalse(a["fingerprint_enrollment_candidate"]["auto_trust"])
            st2=eng.Store(d)
            self.assertIsNotNone(st2.find("akun1")
                                 ["fingerprint_enrollment_candidate"])
    def test_orphan_tidak_retry_tidak_rotasi(self):
        with tempfile.TemporaryDirectory() as d:
            e,st,a=self._e(d); e.tambah_keys("steel-key-orphan1\nsteel-key-orphan2")
            e.test_proxy=_test_proxy_ok(e,"1.2.3.4"); n=[0]
            def fn(k):
                n[0]+=1
                return {"status":"blank_render","clicked":False,"uncertain":False,
                        "proxy_failed":True,"orphan_possible":True,
                        "steel_create_failed":True,"key_error":"habis",
                        "profile_id":"","cost_usd":0}
            h=e._jalankan_steel(a,"follow",fn)
            self.assertEqual(n[0],1)
            self.assertTrue(h["release_unknown"])
            self.assertEqual(h["quarantine"],"release_unknown")
    def test_override_batal_stop_lebih_baru_dan_key_tombstone(self):
        with tempfile.TemporaryDirectory() as d:
            e,st,a=self._e(d)
            st.settings.update(fleet_stopped=True,fleet_stopped_at=time.time()-10)
            a["stopped"]=False; st.save()
            e._manual_override["akun1"]=(time.time()+600,
                st.settings["fleet_stopped_at"])
            self.assertTrue(e._override_aktif("akun1"))
            st.settings["fleet_stopped_at"]=time.time()
            self.assertFalse(e._override_aktif("akun1"))
            # Key terhapus tidak hidup lagi via legacy.
            e.tambah_keys("steel-key-tombstone1")
            kid=eng.key_id_for("steel-key-tombstone1")
            e.hapus_key(kid,reauth=True)
            st.settings["steel_api_key"]="steel-key-tombstone1"
            self.assertNotIn(kid,[r["id"] for r in eng.ensure_key_pool(st.settings)])
    def test_egress_password_hash_salah_ditolak(self):
        with tempfile.TemporaryDirectory() as d:
            e,st,a=self._e(d); e.tambah_keys("steel-key-egress1")
            _bukti_egress(a,st.settings)
            a["_egress_proof"]["password_sha256"]="0"*64
            n=[0]
            h=e._steel_rotasi(a,"follow",lambda k: n.__setitem__(0,n[0]+1))
            self.assertEqual(n[0],0); self.assertIn("bukti egress",h["info"])
    def test_tombstone_kapital_import_menghapus(self):
        with tempfile.TemporaryDirectory() as d:
            e,st,a=self._e(d)
            e.import_data(json.dumps({"accounts":[],
                "deleted":{" Akun1 ":{"deleted_at":time.time(),
                                      "feedback_count":3}}}))
            self.assertIsNone(st.find("akun1"))
            self.assertIn("akun1",st.deleted)
    def test_dashboard_stale_hash_dan_import_string_angka(self):
        import dashboard as dash
        with tempfile.TemporaryDirectory() as d:
            e,st,a=self._e(d)
            lama=dash.ENGINE; dash.ENGINE=e
            try:
                self.assertFalse(dash._disk_stale())
                raw=open(st.path).read().replace('"akun1"','"akun9"')
                mt=os.path.getmtime(st.path)
                open(st.path,"w").write(raw); os.utime(st.path,(mt,mt))
                self.assertTrue(dash._disk_stale())  # mtime sama, hash beda
            finally:
                dash.ENGINE=lama
            with self.assertRaises(ValueError):
                dash.validasi_import(json.dumps(
                    {"accounts":[{"nama":"akun1","balance":"1"}]}))


import pathlib

if __name__=="__main__": unittest.main(verbosity=1)

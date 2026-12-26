"""Test mock/static Panel Steel BARU. Semua dummy, tanpa network/live.
Jalankan: python3 test_panel.py
"""
import base64
import json
import subprocess
import os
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

    hasil = sb.do_action("k", AKUN, SETTING, "follow", "target_contoh",
                         _deps={"attempt_once": attempt,
                                "sleep": tidur.append})
    cek("timeout goto di-retry sampai berhasil (3 percobaan)",
        hasil["status"] == "ok" and panggilan["n"] == 3
        and hasil["attempts"] == 3)
    cek("backoff antar retry", tidur == [3, 8])


def test_timeout_habis():
    def attempt(*a):
        raise sb.StageTimeout("connect CDP", "TimeoutError")

    hasil = sb.do_action("k", AKUN, SETTING, "follow", "target_contoh",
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

    hasil = sb.do_action("k", AKUN, SETTING, "follow", "target_contoh",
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
        pass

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
        "k", AKUN, SETTING, "follow", "target_contoh",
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


# ---------- engine: cap/gap/paralel ----------
def test_cap_gap():
    now = 1_000_000
    cek("cap jam penuh", eng.cap_wait([now - 60] * 10, now)[0] == "jam")
    cek("cap hari penuh",
        eng.cap_wait([now - 7200] * 240, now)[0] == "hari")
    cek("cap longgar ok", eng.cap_wait([now - 60] * 3, now)[0] == "ok")
    cek("jeda belum habis", eng.jeda_wait(now - 60, now, 6) > 0)
    cek("jeda habis", eng.jeda_wait(now - 400, now, 6) == 0)
    cek("paralel maks 50", eng.clamp_paralel(50) == 50
        and eng.clamp_paralel(99) == 50)
    cek("paralel default 50", eng.clamp_paralel(None) == 50
        and eng.clamp_paralel(0) == 1)
    cek("stok 5 key unik + legacy",
        eng.steel_keys({"steel_api_keys": "k1\nk2\nk3\nk4\nk5\nk5",
                        "steel_api_key": "k1"})
        == ["k1", "k2", "k3", "k4", "k5"])


# ---------- engine: parkir feedback/suspend, recheck manual ----------
def buat_engine():
    tmp = tempfile.mkdtemp(prefix="panel-steel-eng-")
    store = eng.Store(tmp)
    store.settings["steel_api_key"] = "dummy"
    return eng.Engine(store, wd_loop=False), store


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
    cek("proxy sticky per akun sessttl 3600",
        url and "sessid." in url and "sessttl.3600" in url
        and "sessttl.60" not in url.replace("sessttl.3600", ""))
    akun2 = dict(AKUN, steel_profile_id="prof-legacy",
                 steel_profiles={eng.steel_key_id("k2"): "prof-k2"})
    cek("profile Steel per API key",
        eng.steel_payload(akun2, SETTING, "k2")["profileId"] == "prof-k2"
        and "profileId" not in eng.steel_payload(akun2, SETTING, "k3"))
    cek("proxy mati = tanpa proxyUrl",
        "proxyUrl" not in eng.steel_payload(akun, SETTING))


def test_pool_key_10_per_key():
    e, store = buat_engine()
    store.settings["steel_api_keys"] = [f"k{i}" for i in range(1, 6)]
    store.settings["steel_api_key"] = ""
    keys = [e.acquire_key() for _ in range(50)]
    cek("50 browser tersebar 10 per key x 5 key",
        all(keys.count(f"k{i}") == 10 for i in range(1, 6)))
    for k in keys:
        e.release_key(k)
    cek("slot key bebas lagi sesudah release",
        e.acquire_key() == "k1")


def test_import_feedback():
    e, store = buat_engine()
    baru, ganti = e.import_data(json.dumps({"accounts": [
        {"username": "akun_import", "sessionid": "123%3Adummy",
         "cookie_token": "t", "cookie_kd": "k"}]}))
    cek("import username panel lama masuk", (baru, ganti) == (1, 0)
        and store.find("akun_import")["cookie_token"] == "t")
    baru, ganti = e.import_data(json.dumps([
        {"nama": "akun_import", "sessionid": "456%3Adummy"}]))
    cek("import list root mengganti akun sama", (baru, ganti) == (0, 1))
    for teks, kata in [("{rusak", "bukan JSON"), ('{"accounts":[]}', "0 akun"),
                       ('{"accounts":[{}]}', "tidak ada akun valid")]:
        try:
            e.import_data(teks); ok = False
        except ValueError as ex:
            ok = kata in str(ex)
        cek(f"import error jelas: {kata}", ok)
    dash = open(os.path.join(os.path.dirname(__file__), "dashboard.py"),
                encoding="utf-8").read()
    cek("import tanpa password ulang + status dekat tombol",
        'body.get("password")' not in dash.split("/api/export")[1][:500]
        and "b_status" in dash and "Import GAGAL" in dash
        and "importFile" in dash)

    # backup panel lama JSON polos + password re-auth diterima
    baru, ganti = e.import_data(json.dumps({"app": "Panel Tugas",
        "backupVersion": 1, "accounts": [
            {"nama": "akun_lama", "sessionid": "789%3Adummy",
             "cookieToken": "tok", "cookieKd": "kd"}]}),
        password="dummy-pass")
    cek("backup panel lama + password masuk, cookie camelCase",
        (baru, ganti) == (1, 0)
        and store.find("akun_lama")["cookie_token"] == "tok")
    # ZIP berpassword (ZipCrypto) berisi JSON backup
    with tempfile.TemporaryDirectory() as td:
        jf = os.path.join(td, "panel-tugas-backup.json")
        zf = os.path.join(td, "backup.zip")
        open(jf, "w").write(json.dumps({"accounts": [
            {"nama": "akun_zip", "sessionid": "111%3Adummy",
             "cookie_token": "tz", "cookie_kd": "kz"}]}))
        subprocess.run(["zip", "-j", "-P", "dummy-pass", zf, jf],
                       check=True, capture_output=True)
        b64 = base64.b64encode(open(zf, "rb").read()).decode()
        try:
            e.import_data(password="salah", filename="backup.zip",
                          data_b64=b64); ok = False
        except ValueError as ex:
            ok = "password backup salah" in str(ex)
        cek("ZIP backup password salah ditolak jelas", ok)
        baru, ganti = e.import_data(password="dummy-pass",
                                    filename="backup.zip",
                                    data_b64=b64)
        cek("ZIP backup berpassword ter-decrypt + import",
            (baru, ganti) == (1, 0)
            and store.find("akun_zip")["cookie_token"] == "tz")
    cek("dashboard ada input password backup",
        "ISI PASSWORD BACKUP PANEL LAMA" in dash
        and "backup_password" in dash and ".zip" in dash)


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
    test_pool_key_10_per_key()
    test_import_feedback()
    print(f"\n{LULUS} test lulus, 0 gagal.")

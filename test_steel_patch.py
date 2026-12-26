"""Test mock/static patch steel_browser (tanpa network/live).

Jalankan: python3 -m unittest test_steel_patch -v
Semua requests/Playwright/page dimock; tidak ada session Steel,
IG, atau endpoint egress asli yang disentuh.
"""
import copy
import hashlib
import json
import math
import sys
import time
import types
import unittest
from unittest import mock

import steel_browser as sb
from engine import account_user_agent

PROXY = {"proxy_on": True, "proxy_host": "proxy.example",
         "proxy_port": 823, "proxy_user": "user1",
         "proxy_pass": "secret-pass"}


def buat_account(**ubah):
    account = {
        "nama": "akun_satu",
        "sessionid": "123456%3Aabc",
        "_steel_key_id": "key1",
        "steel_profiles": {},
        "steel_profile_id": "",
        "steel_profile_key_id": "",
        "_proxy_snapshot": copy.deepcopy(PROXY),
        "_proxy_salt_snapshot": 3,
        "proxy_salt": 3,
        "proxy_ip": "203.0.113.10",
        "proxy_country": "ID",
        "proxy_ip_salt": 3,
        "_egress_proof": {
            "ip": "203.0.113.10", "country": "ID", "salt": 3,
            "host": "proxy.example", "port": 823, "user": "user1",
            "password_sha256": hashlib.sha256(
                b"secret-pass").hexdigest(),
            "time": time.time(),
        },
    }
    account.update(ubah)
    settings = dict(PROXY)
    account["_ua_snapshot"] = account_user_agent(account, settings)
    return account, settings


class FakeResponse:
    def __init__(self, status=200, data=None, json_error=False):
        self.status_code = status
        self._data = data
        self._json_error = json_error

    def json(self):
        if self._json_error:
            raise ValueError("bukan json")
        return self._data


class FakePage:
    def __init__(self, evaluate_result=None, url="https://www.instagram.com/"):
        self.evaluate_result = evaluate_result
        self.url = url
        self.evaluate_calls = []
        self.goto_calls = []
        self.timeouts = []
        self.screenshot_calls = []

    def set_default_timeout(self, timeout):
        self.timeouts.append(timeout)

    def evaluate(self, script, arg=None):
        self.evaluate_calls.append((script, arg))
        if callable(self.evaluate_result):
            return self.evaluate_result(script, arg)
        return self.evaluate_result

    def goto(self, url, **kwargs):
        self.goto_calls.append((url, kwargs))
        return types.SimpleNamespace(status=200)

    def screenshot(self, **kwargs):
        self.screenshot_calls.append(kwargs)
        return kwargs.pop("_png")


def fake_playwright_gagal():
    """Modul playwright palsu: connect tidak pernah network."""
    pw = types.ModuleType("playwright")
    sync_api = types.ModuleType("playwright.sync_api")

    def sync_playwright():
        raise RuntimeError("playwright mock berhenti")

    sync_api.sync_playwright = sync_playwright
    pw.sync_api = sync_api
    return {"playwright": pw, "playwright.sync_api": sync_api}


KONTRAK = ("status", "clicked", "uncertain", "session_id",
           "profile_id", "returned_profile_id", "profile_bind_allowed",
           "profile_requires_engine_cas", "release_unknown",
           "orphan_possible", "steel_create_failed", "ua_effective",
           "ua_match", "login_verified", "egress_ip",
           "egress_country", "egress_verified", "device_pin",
           "fingerprint", "fingerprint_pin", "cost_usd")


class ProfileTest(unittest.TestCase):
    def test_decision_mismatch_first_bind_verified_missing(self):
        d = sb._profile_decision("expected123", "returned456")
        self.assertEqual(d["profile_id"], "")
        self.assertEqual(d["returned_profile_id"], "returned456")
        self.assertFalse(d["profile_bind_allowed"])
        self.assertFalse(d["profile_requires_engine_cas"])
        self.assertTrue(d["profile_mismatch"])

        d = sb._profile_decision("", "newprofile123")
        self.assertEqual(d["profile_id"], "")
        self.assertEqual(d["returned_profile_id"], "newprofile123")
        self.assertFalse(d["profile_bind_allowed"])
        self.assertTrue(d["profile_requires_engine_cas"])
        self.assertTrue(d["profile_first_bind"])

        d = sb._profile_decision("same123", "same123")
        self.assertEqual(d["profile_id"], "same123")
        self.assertTrue(d["profile_bind_allowed"])
        self.assertFalse(d["profile_requires_engine_cas"])

        d = sb._profile_decision("same123", "!!invalid!!")
        self.assertEqual(d["profile_id"], "")
        self.assertEqual(d["returned_profile_id"], "")
        self.assertTrue(d["profile_missing"])

    def test_jalankan_profile_mismatch_fail_closed(self):
        account, settings = buat_account(
            steel_profiles={"key1": "expected123"})
        session = {"id": "session123", "profileId": "returned456",
                   "websocketUrl": "wss://steel.example/sessions/session123"}
        with mock.patch.object(sb, "create_session",
                               return_value=session), \
                mock.patch.object(sb, "_release_session_status",
                                  return_value=(True, None, 200)) as rel:
            hasil = sb._jalankan("key", account, settings,
                                 "https://www.instagram.com/akun_satu/",
                                 aksi=None)
        rel.assert_called_once()
        for kunci in KONTRAK:
            self.assertIn(kunci, hasil)
        self.assertEqual(hasil["status"], "macet")
        self.assertEqual(hasil["profile_id"], "")
        self.assertEqual(hasil["returned_profile_id"], "returned456")
        self.assertFalse(hasil["profile_bind_allowed"])
        self.assertFalse(hasil["profile_requires_engine_cas"])
        self.assertTrue(hasil["profile_mismatch"])
        self.assertEqual(hasil["session_id"], "session123")
        self.assertTrue(math.isfinite(hasil["cost_usd"]))

    def test_jalankan_first_bind_tidak_auto_bind(self):
        account, settings = buat_account()
        session = {"id": "session123", "profileId": "newprofile123",
                   "websocketUrl": "wss://steel.example/sessions/session123"}
        with mock.patch.object(sb, "create_session",
                               return_value=session), \
                mock.patch.object(sb, "_release_session_status",
                                  return_value=(True, None, 200)), \
                mock.patch.dict(sys.modules, fake_playwright_gagal()):
            hasil = sb._jalankan("key", account, settings,
                                 "https://www.instagram.com/akun_satu/",
                                 aksi=None)
        # Session berhenti di mock Playwright, tapi kontrak bind
        # first-bind tetap: profile_id kosong agar engine lama
        # tidak auto-bind, returned + CAS flag eksplisit.
        self.assertEqual(hasil["profile_id"], "")
        self.assertEqual(hasil["returned_profile_id"], "newprofile123")
        self.assertFalse(hasil["profile_bind_allowed"])
        self.assertTrue(hasil["profile_requires_engine_cas"])
        self.assertTrue(hasil["profile_first_bind"])


class OrphanCreateTest(unittest.TestCase):
    def test_create_2xx_malformed_orphan_no_retry(self):
        account, settings = buat_account()
        kasus = [
            ("non-json", FakeResponse(200, json_error=True)),
            ("json-list", FakeResponse(200, data=["x"])),
            ("websocket-invalid", FakeResponse(200, data={
                "id": "session123", "profileId": "profile123",
                "websocketUrl": "https://bukan-websocket"})),
            ("session-id-invalid", FakeResponse(200, data={
                "id": "!!", "profileId": "profile123",
                "websocketUrl": "wss://steel.example/sessions/session123"})),
            ("session-id-hilang", FakeResponse(200, data={
                "profileId": "profile123",
                "websocketUrl": "wss://steel.example/ws"})),
            ("id-beda-websocket", FakeResponse(200, data={
                "id": "session123", "profileId": "profile123",
                "websocketUrl": "wss://steel.example/sessions/session999"})),
        ]
        for nama, resp in kasus:
            with self.subTest(nama=nama), \
                    mock.patch.object(sb.requests, "post",
                                      return_value=resp):
                with self.assertRaises(sb.SteelError) as cm:
                    sb.create_session("key", account, settings)
            e = cm.exception
            self.assertTrue(e.orphan_possible)
            self.assertTrue(e.release_unknown)
            self.assertFalse(e.steel_create_failed)

    def test_create_network_orphan_dan_4xx_definitif(self):
        account, settings = buat_account()
        with mock.patch.object(sb.requests, "post",
                               side_effect=TimeoutError("x")):
            with self.assertRaises(sb.SteelError) as cm:
                sb.create_session("key", account, settings)
        self.assertTrue(cm.exception.orphan_possible)
        self.assertFalse(cm.exception.steel_create_failed)

        resp = FakeResponse(401, data={"message": "unauthorized"})
        with mock.patch.object(sb.requests, "post", return_value=resp):
            with self.assertRaises(sb.SteelError) as cm:
                sb.create_session("key", account, settings)
        self.assertFalse(cm.exception.orphan_possible)
        self.assertTrue(cm.exception.steel_create_failed)

    def test_jalankan_orphan_malformed_cost_maksimum_finite(self):
        account, settings = buat_account()
        resp = FakeResponse(200, json_error=True)
        with mock.patch.object(sb.requests, "post", return_value=resp), \
                mock.patch.object(sb, "_release_session_status") as rel:
            hasil = sb._jalankan("key", account, settings,
                                 "https://www.instagram.com/akun_satu/",
                                 aksi=None)
        rel.assert_not_called()  # tidak ada id untuk di-release
        self.assertTrue(hasil["orphan_possible"])
        self.assertTrue(hasil["release_unknown"])
        self.assertFalse(hasil["steel_create_failed"])
        self.assertEqual(hasil["session_id"], "")
        self.assertGreaterEqual(hasil["cost_usd"], sb._ORPHAN_COST_USD)
        self.assertTrue(math.isfinite(hasil["cost_usd"]))

    def test_jalankan_websocket_invalid_id_tetap_direlease_flag_tetap(self):
        account, settings = buat_account()
        resp = FakeResponse(200, data={
            "id": "session123", "profileId": "profile123",
            "websocketUrl": "bukan-ws"})
        with mock.patch.object(sb.requests, "post", return_value=resp), \
                mock.patch.object(sb, "_release_session_status",
                                  return_value=(True, None, 200)) as rel:
            hasil = sb._jalankan("key", account, settings,
                                 "https://www.instagram.com/akun_satu/",
                                 aksi=None)
        rel.assert_called_once()
        self.assertEqual(rel.call_args[0][1], "session123")
        # Release sukses tidak membersihkan flag orphan/no-retry.
        self.assertTrue(hasil["orphan_possible"])
        self.assertTrue(hasil["release_unknown"])
        self.assertFalse(hasil["steel_create_failed"])
        self.assertGreaterEqual(hasil["cost_usd"], sb._ORPHAN_COST_USD)

    def test_api_key_kosong_sebelum_post_bukan_orphan(self):
        account, settings = buat_account()
        with mock.patch.object(sb.requests, "post") as post:
            with self.assertRaises(sb.SteelError) as cm:
                sb.create_session("", account, settings)
        post.assert_not_called()
        self.assertFalse(cm.exception.orphan_possible)
        self.assertFalse(cm.exception.release_unknown)

        account, settings = buat_account()
        with mock.patch.object(sb.requests, "post") as post:
            hasil = sb._jalankan("", account, settings,
                                 "https://www.instagram.com/akun_satu/",
                                 aksi=None)
        post.assert_not_called()
        self.assertFalse(hasil["orphan_possible"])
        self.assertFalse(hasil["release_unknown"])
        self.assertEqual(hasil["cost_usd"], 0.0)


class ScopeTest(unittest.TestCase):
    def test_scope_ambigu_matched_bukan_satu_fail_closed(self):
        for matched in (0, 2, 3):
            page = FakePage(evaluate_result=matched)
            page.locator = mock.Mock(
                side_effect=AssertionError("locator tidak boleh dipakai"))
            self.assertIsNone(sb._scope(page, "header", "target",
                                        deadline=time.time() + 60))
            js = page.evaluate_calls[0][0]
            self.assertIn("matched.length !== 1", js)
            # Binding header unik: link/heading, bukan leaf lemah.
            self.assertNotIn("const leaf", js)

    def test_scope_unik_diterima(self):
        page = FakePage(evaluate_result=1)
        loc = mock.Mock()
        loc.count.return_value = 1
        page.locator = mock.Mock(return_value=loc)
        with mock.patch.object(sb, "_loc_seen", return_value=True):
            self.assertIs(sb._scope(page, "article", "ABC123",
                                    deadline=time.time() + 60), loc)


class EgressTest(unittest.TestCase):
    def _cek_gagal_tanpa_goto(self, account, settings):
        page = FakePage()
        ok, ip, negara, info = sb._egress_dalam_session(
            page, account, time.time() + 60, settings=settings)
        self.assertFalse(ok)
        self.assertEqual(page.goto_calls, [])
        self.assertTrue(info)

    def test_egress_expected_kosong(self):
        account, settings = buat_account(_egress_proof={})
        self._cek_gagal_tanpa_goto(account, settings)
        account, settings = buat_account(proxy_ip="")
        self._cek_gagal_tanpa_goto(account, settings)

    def test_egress_salt_beda(self):
        account, settings = buat_account()
        account["_egress_proof"]["salt"] = 99
        self._cek_gagal_tanpa_goto(account, settings)

    def test_egress_password_tak_terikat(self):
        account, settings = buat_account()
        del account["_egress_proof"]["password_sha256"]
        self._cek_gagal_tanpa_goto(account, settings)
        account, settings = buat_account()
        account["_egress_proof"]["password_sha256"] = "0" * 64
        self._cek_gagal_tanpa_goto(account, settings)

    def test_egress_snapshot_berubah(self):
        account, settings = buat_account()
        settings_berubah = dict(settings, proxy_pass="password-lain")
        self._cek_gagal_tanpa_goto(account, settings_berubah)
        # Live settings berubah dari beku juga fail-closed.
        err = sb._snapshot_error(account, settings, account,
                                 settings_berubah)
        self.assertIn("berubah", err)

    def test_egress_cocok_dari_dalam_session(self):
        account, settings = buat_account()
        page = FakePage(evaluate_result=json.dumps(
            {"ip": "203.0.113.10", "country_code": "ID"}))
        ok, ip, negara, _info = sb._egress_dalam_session(
            page, account, time.time() + 60, settings=settings,
            stop_check=lambda: True)
        self.assertTrue(ok)
        self.assertEqual((ip, negara), ("203.0.113.10", "ID"))
        self.assertEqual(len(page.goto_calls), 1)
        self.assertIn("timeout", page.goto_calls[0][1])

    def test_snapshot_payload_tidak_pakai_live_settings(self):
        account, settings = buat_account()
        settings_live = dict(settings, proxy_host="live.example",
                             proxy_pass="live-pass")
        resp = FakeResponse(200, data={
            "id": "session123", "profileId": "profile123",
            "websocketUrl": "wss://steel.example/sessions/session123"})
        with mock.patch.object(sb.requests, "post",
                               return_value=resp) as post:
            sb.create_session("key", account, settings_live)
        payload = post.call_args.kwargs["json"]
        self.assertIn("proxy.example", payload["proxyUrl"])
        self.assertNotIn("live.example", payload["proxyUrl"])
        self.assertNotIn("live-pass", payload["proxyUrl"])


class StopCheckTest(unittest.TestCase):
    def test_stop_tepat_sebelum_create(self):
        account, settings = buat_account()
        with mock.patch.object(sb.requests, "post") as post:
            with self.assertRaises(sb.SteelError) as cm:
                sb.create_session("key", account, settings,
                                  stop_check=lambda: False)
        post.assert_not_called()
        self.assertTrue(cm.exception.stopped)
        self.assertFalse(cm.exception.orphan_possible)

        account, settings = buat_account(_stop_check=lambda: False)
        with mock.patch.object(sb, "create_session") as create:
            hasil = sb._jalankan("key", account, settings,
                                 "https://www.instagram.com/akun_satu/",
                                 aksi=None)
        create.assert_not_called()
        self.assertTrue(hasil["stopped"])

    def test_stop_sebelum_goto_egress_dialog_dan_klik(self):
        account, settings = buat_account()
        page = FakePage()
        ok, _ip, _neg, _info = sb._egress_dalam_session(
            page, account, time.time() + 60, settings=settings,
            stop_check=lambda: False)
        self.assertFalse(ok)
        self.assertEqual(page.goto_calls, [])

        page = FakePage()
        page.get_by_role = mock.Mock(
            side_effect=AssertionError("dialog tidak boleh disentuh"))
        self.assertFalse(sb._dismiss_dialogs(
            page, {"_stop_check": lambda: False},
            deadline=time.time() + 60))

        page = FakePage()
        self.assertIsNone(sb._klik_follow(
            page, {"_stop_check": lambda: False}, "target",
            deadline=time.time() + 60))
        self.assertEqual(page.evaluate_calls, [])

    def test_dismiss_tombol_eksplisit_dan_recheck_sinyal(self):
        for tag, boleh_klik in (("DIV", False), ("BUTTON", True)):
            with self.subTest(tag=tag):
                btn = mock.Mock()
                btn.evaluate.return_value = {
                    "tag": tag, "label": "Not Now", "wadah": "Not Now"}
                btns = mock.Mock()
                btns.count.return_value = 1
                btns.nth.return_value = btn
                kosong = mock.Mock()
                kosong.count.return_value = 0
                page = FakePage()
                page.get_by_role = mock.Mock(
                    side_effect=[btns, kosong, kosong, kosong, kosong])
                page.wait_for_timeout = mock.Mock()
                with mock.patch.object(sb, "_loc_seen",
                                       return_value=True), \
                        mock.patch.object(
                            sb, "_classify_scoped",
                            side_effect=["ok", "feedback"]) as klas:
                    ada = sb._dismiss_dialogs(
                        page, {}, deadline=time.time() + 60)
                if boleh_klik:
                    btn.click.assert_called_once()
                    self.assertIn("timeout", btn.click.call_args.kwargs)
                    self.assertTrue(ada)
                    # Recheck sesudah dismiss menangkap feedback.
                    self.assertEqual(klas.call_count, 2)
                else:
                    btn.click.assert_not_called()
                    self.assertFalse(ada)


class FingerprintTest(unittest.TestCase):
    def _readback_data(self, account, settings, pin, **ubah_hi):
        hi = {"platform": "Android", "mobile": True,
              "model": pin["model"],
              "platformVersion": pin["platform_version"],
              "architecture": pin["architecture"],
              "bitness": pin["bitness"],
              "uaFullVersion": "137.0.0.0",
              "fullVersionList": [
                  {"brand": "Chromium", "version": "137.0.0.0"},
                  {"brand": "Google Chrome", "version": "137.0.0.0"}]}
        hi.update(ubah_hi)
        return {
            "ua": pin["ua_pin"], "platform": "Android", "mobile": True,
            "brands": [{"brand": "Chromium", "version": "137"},
                       {"brand": "Google Chrome", "version": "137"}],
            "hi": hi, "hi_err": "",
            "nav_platform": "Linux armv8l", "vendor": "Google Inc.",
            "w": pin["width"], "h": pin["height"],
            "screen_w": pin["width"], "screen_h": pin["height"],
            "avail_w": pin["width"], "avail_h": pin["height"],
            "orientation": "portraitPrimary", "dpr": pin["dpr"],
            "touch": 5, "coarse": True, "hover_none": True,
        }

    def test_pin_deterministik_account_profile_ua(self):
        account, settings = buat_account()
        pin1 = sb._fingerprint_pin(account, settings, "profile123")
        pin2 = sb._fingerprint_pin(account, settings, "profile123")
        self.assertEqual(pin1, pin2)
        pin_lain = sb._fingerprint_pin(account, settings, "profile999")
        self.assertNotEqual(pin1["seed_sha256"],
                            pin_lain["seed_sha256"])
        for kunci in ("model", "platform_version", "platform",
                      "mobile", "architecture", "bitness", "width",
                      "height", "dpr", "device", "ua_pin"):
            self.assertIn(kunci, pin1)
        # Pin tersimpan engine menang; rusak = None fail-closed.
        account2, settings2 = buat_account(fingerprint_profiles={
            "profile123": {"model": "Pixel 8",
                           "platform_version": "14.0.0",
                           "width": 412, "height": 915, "dpr": 2.625,
                           "architecture": "arm", "bitness": "64"}})
        pin = sb._fingerprint_pin(account2, settings2, "profile123")
        self.assertEqual(pin["model"], "Pixel 8")
        self.assertEqual(pin["sumber"], "pin")
        account3, settings3 = buat_account(fingerprint_profiles={
            "profile123": {"model": "Pixel 8"}})
        self.assertIsNone(sb._fingerprint_pin(
            account3, settings3, "profile123"))

    def test_readback_cocok_dan_mismatch_model_platform_version(self):
        account, settings = buat_account()
        pin = sb._fingerprint_pin(account, settings, "profile123")
        page = FakePage(evaluate_result=self._readback_data(
            account, settings, pin))
        hasil = sb._ua_readback(page, account, settings,
                                device=pin["device"],
                                fingerprint_pin=pin,
                                deadline=time.time() + 60)
        self.assertTrue(hasil["ua_match"], hasil["ua_mismatch"])
        for kunci in ("model", "platform_version", "architecture",
                      "bitness", "ua_full_version", "full_version_list",
                      "brands", "viewport", "screen", "dpr", "touch",
                      "device_pin", "pin"):
            self.assertIn(kunci, hasil["fingerprint"])

        for ubah in ({"model": "ModelLain"},
                     {"platformVersion": "9.0.0"}):
            page = FakePage(evaluate_result=self._readback_data(
                account, settings, pin, **ubah))
            hasil = sb._ua_readback(page, account, settings,
                                    device=pin["device"],
                                    fingerprint_pin=pin,
                                    deadline=time.time() + 60)
            self.assertFalse(hasil["ua_match"])
            self.assertTrue(any("fingerprint pin" in a or
                                "platformVersion" in a
                                for a in hasil["ua_mismatch"]))


class DeadlineDanGateTest(unittest.TestCase):
    def test_deadline_sebelum_locator_dan_screenshot(self):
        loc = mock.Mock()
        self.assertFalse(sb._loc_seen(loc, deadline=time.time() - 1))
        loc.is_visible.assert_not_called()

        page = FakePage()
        cdp = mock.Mock()
        ok, _info = sb._viewport_bukti_independen(
            page, cdp, {"width": 412, "height": 915, "dpr": 2.625},
            deadline=time.time() - 1)
        self.assertFalse(ok)
        cdp.send.assert_not_called()
        self.assertEqual(page.screenshot_calls, [])

    def test_screenshot_timeout_eksplisit(self):
        device = {"width": 412, "height": 915, "dpr": 2.625}
        png = (b"\x89PNG\r\n\x1a\n" + b"\x00" * 8 +
               round(412 * 2.625).to_bytes(4, "big") +
               round(915 * 2.625).to_bytes(4, "big"))
        page = FakePage()
        page.screenshot = mock.Mock(return_value=png)
        cdp = mock.Mock()
        cdp.send.return_value = {
            "cssLayoutViewport": {"clientWidth": 412,
                                  "clientHeight": 915},
            "cssVisualViewport": {"clientWidth": 412,
                                  "clientHeight": 915}}
        ok, _info = sb._viewport_bukti_independen(
            page, cdp, device, deadline=time.time() + 60)
        self.assertTrue(ok)
        timeout = page.screenshot.call_args.kwargs["timeout"]
        self.assertTrue(0 < timeout <= 10000)

    def test_health_ok_hanya_tiga_bukti(self):
        holder = {"login_verified": True, "ua_match": True,
                  "ua_effective": "UA", "egress_verified": False,
                  "egress_ip": "203.0.113.10", "egress_country": "ID"}
        hasil = sb._finalize_contract(
            {"status": "ok", "clicked": False}, holder, aksi=None)
        self.assertEqual(hasil["status"], "macet")
        holder["egress_verified"] = True
        hasil = sb._finalize_contract(
            {"status": "ok", "clicked": False}, holder, aksi=None)
        self.assertEqual(hasil["status"], "ok")
        for kunci in KONTRAK:
            self.assertIn(kunci, hasil)
        self.assertTrue(math.isfinite(hasil["cost_usd"]))


if __name__ == "__main__":
    unittest.main()

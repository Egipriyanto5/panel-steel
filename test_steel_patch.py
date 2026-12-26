"""Test mock/static patch steel_browser (tanpa network/live).

Jalankan: python3 -m unittest test_steel_patch -v
Semua requests/Playwright/page dimock; tidak ada session Steel,
IG, atau endpoint egress asli yang disentuh.
"""
import base64
import copy
import hashlib
import io
import json
import math
import os
import sys
import threading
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
    """Respons requests stream mock: body bytes/chunks + headers."""

    def __init__(self, status=200, data=None, json_error=False,
                 raw=None, chunks=None, headers=None):
        self.status_code = status
        self._data = data
        self._json_error = json_error
        if chunks is not None:
            self._chunks = list(chunks)
        elif raw is not None:
            self._chunks = [raw]
        elif json_error:
            self._chunks = [b"bukan json"]
        elif data is None:
            self._chunks = []
        else:
            self._chunks = [json.dumps(data).encode()]
        self.headers = dict(headers or {})
        self.closed = False

    def iter_content(self, chunk_size=1024):
        for chunk in self._chunks:
            if callable(chunk):
                chunk = chunk()
            yield chunk

    def close(self):
        self.closed = True

    def json(self):
        if self._json_error:
            raise ValueError("bukan json")
        return self._data


class FakeTransport:
    """Mock subprocess worker transport Steel (tanpa network).

    Parent _post_steel_json spawn worker; helper ini mengganti
    Popen dengan FakeProc ber-output JSON worker dari FakeResponse
    antrean. Request parent (url/headers/payload/budget) dibaca
    dari stdin pipe FakeProc sesudah panggilan."""

    def __init__(self, responses):
        self._responses = list(responses)
        self.procs = []
        self.popen_calls = []
        self._calls = []
        self._patcher = None

    def __enter__(self):
        self._patcher = mock.patch.object(
            sb.subprocess, "Popen", side_effect=self._popen)
        self._patcher.start()
        return self

    def __exit__(self, *exc):
        self._patcher.stop()
        return False

    def _popen(self, argv, **kwargs):
        self.popen_calls.append((argv, kwargs))
        if "--steel-transport-worker" not in argv:
            raise AssertionError(f"bukan worker transport: {argv}")
        if not self._responses:
            raise AssertionError("transport dipanggil tanpa respons mock")
        resp = self._responses.pop(0)
        if isinstance(resp, Exception):
            hasil = {"error_type": type(resp).__name__}
        elif isinstance(resp, dict):
            hasil = resp
        else:
            body = b"".join(
                chunk() if callable(chunk) else chunk
                for chunk in resp._chunks)
            panjang = resp.headers.get("Content-Length")
            terlalu_besar = len(body) > sb._HTTP_BODY_CAP or (
                panjang is not None and
                int(panjang) > sb._HTTP_BODY_CAP)
            hasil = {
                "status": resp.status_code,
                "body_b64": base64.b64encode(
                    b"" if terlalu_besar else body).decode("ascii"),
                "too_large": bool(terlalu_besar)}
            resp.closed = True
        proc = FakeProc(
            pid=525252 + len(self.procs), returncode=0,
            output=json.dumps(hasil).encode() + b"\n")
        self.procs.append(proc)
        return proc

    @property
    def call_count(self):
        return len(self.procs)

    @property
    def calls(self):
        while len(self._calls) < len(self.procs):
            proc = self.procs[len(self._calls)]
            os.set_blocking(proc.stdin_read.fileno(), False)
            mentah = proc.stdin_read.read() or b""
            self._calls.append(json.loads(mentah.decode()))
        return self._calls

    def assert_not_called(self):
        if self.procs:
            raise AssertionError("transport tidak boleh dipanggil")

    def assert_called_once(self):
        if len(self.procs) != 1:
            raise AssertionError(
                f"transport dipanggil {len(self.procs)}x, wajib 1x")


def patch_transport(responses=None, return_value=None,
                    side_effect=None):
    if side_effect is not None:
        antrean = side_effect if isinstance(side_effect, list) \
            else [side_effect]
    elif return_value is not None:
        antrean = [return_value]
    elif responses is None:
        antrean = []
    elif isinstance(responses, list):
        antrean = responses
    else:
        antrean = [responses]
    return FakeTransport(antrean)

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
                   "websocketUrl": "wss://api.steel.dev/sessions/session123"}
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
                   "websocketUrl": "wss://api.steel.dev/sessions/session123"}
        cdp_gagal = {"exception": {"type": "RuntimeError",
                                   "message": "playwright mock"},
                     "holder": {}, "click_attempted": False}
        with mock.patch.object(sb, "create_session",
                               return_value=session), \
                mock.patch.object(sb, "_release_session_status",
                                  return_value=(True, None, 200)), \
                mock.patch.object(sb, "_run_cdp_subprocess",
                                  return_value=cdp_gagal):
            hasil = sb._jalankan("key", account, settings,
                                 "https://www.instagram.com/akun_satu/",
                                 aksi=None)
        # CDP gagal sebelum fingerprint/egress/login terverifikasi:
        # returned hanya audit, flag CAS/bind tidak keluar walau
        # release sukses.
        self.assertEqual(hasil["profile_id"], "")
        self.assertEqual(hasil["returned_profile_id"], "newprofile123")
        self.assertFalse(hasil["profile_bind_allowed"])
        self.assertFalse(hasil["profile_requires_engine_cas"])
        self.assertTrue(hasil["profile_first_bind"])
        self.assertTrue(hasil["profile_returned_audit_only"])
        self.assertTrue(hasil["release_ok"])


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
                "websocketUrl": "wss://api.steel.dev/sessions/session123"})),
            ("session-id-hilang", FakeResponse(200, data={
                "profileId": "profile123",
                "websocketUrl": "wss://api.steel.dev/ws"})),
            ("id-beda-websocket", FakeResponse(200, data={
                "id": "session123", "profileId": "profile123",
                "websocketUrl": "wss://api.steel.dev/sessions/session999"})),
        ]
        for nama, resp in kasus:
            with self.subTest(nama=nama), \
                    patch_transport(
                                      return_value=resp):
                with self.assertRaises(sb.SteelError) as cm:
                    sb.create_session("key", account, settings)
            e = cm.exception
            self.assertTrue(e.orphan_possible)
            self.assertTrue(e.release_unknown)
            self.assertFalse(e.steel_create_failed)

    def test_create_network_orphan_dan_4xx_definitif(self):
        account, settings = buat_account()
        with patch_transport(
                               side_effect=TimeoutError("x")):
            with self.assertRaises(sb.SteelError) as cm:
                sb.create_session("key", account, settings)
        self.assertTrue(cm.exception.orphan_possible)
        self.assertFalse(cm.exception.steel_create_failed)

        resp = FakeResponse(401, data={"message": "unauthorized"})
        with patch_transport( return_value=resp):
            with self.assertRaises(sb.SteelError) as cm:
                sb.create_session("key", account, settings)
        self.assertFalse(cm.exception.orphan_possible)
        self.assertTrue(cm.exception.steel_create_failed)

    def test_jalankan_orphan_malformed_cost_maksimum_finite(self):
        account, settings = buat_account()
        resp = FakeResponse(200, json_error=True)
        with patch_transport( return_value=resp), \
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
        with patch_transport( return_value=resp), \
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
        with patch_transport() as post:
            with self.assertRaises(sb.SteelError) as cm:
                sb.create_session("", account, settings)
        post.assert_not_called()
        self.assertFalse(cm.exception.orphan_possible)
        self.assertFalse(cm.exception.release_unknown)

        account, settings = buat_account()
        with patch_transport() as post:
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

    def test_egress_negara_kosong_ip_cocok_lolos(self):
        # Negara best-effort: proof tanpa negara + dalam session
        # hanya IP terbukti cocok = lolos, tidak ditahan.
        account, settings = buat_account(proxy_country="")
        account["_egress_proof"]["country"] = ""
        page = FakePage(evaluate_result=json.dumps(
            {"ip": "203.0.113.10"}))
        ok, ip, negara, _info = sb._egress_dalam_session(
            page, account, time.time() + 60, settings=settings,
            stop_check=lambda: True)
        self.assertTrue(ok)
        self.assertEqual(ip, "203.0.113.10")

    def test_snapshot_payload_tidak_pakai_live_settings(self):
        account, settings = buat_account()
        settings_live = dict(settings, proxy_host="live.example",
                             proxy_pass="live-pass")
        resp = FakeResponse(200, data={
            "id": "session123", "profileId": "profile123",
            "websocketUrl": "wss://api.steel.dev/sessions/session123"})
        with patch_transport(
                               return_value=resp) as post:
            sb.create_session("key", account, settings_live)
        payload = post.calls[0]["payload"]
        self.assertIn("proxy.example", payload["proxyUrl"])
        self.assertNotIn("live.example", payload["proxyUrl"])
        self.assertNotIn("live-pass", payload["proxyUrl"])


class StopCheckTest(unittest.TestCase):
    def test_stop_tepat_sebelum_create(self):
        account, settings = buat_account()
        with patch_transport() as post:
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


class FakeLoc:
    """Locator mock: count/nth saja, seen dimock terpisah."""

    def __init__(self, n=0):
        self._n = n
        self.candidates = [mock.Mock() for _ in range(n)]
        for cand in self.candidates:
            cand.evaluate.side_effect = lambda script, arg=None: {
                "ok": True, "clicked": True,
                "token": "0123456789abcdef-%s-0" % (
                    arg[1] if arg and len(arg) > 1 else "like")}
            cand.page = None
        self.page = None

    def count(self):
        return self._n

    def nth(self, i):
        return self.candidates[i]


def holder_terverifikasi(**ubah):
    device = {"width": 412, "height": 915, "dpr": 2.625}
    pin = {
        "model": "Pixel 8", "platform_version": "14.0.0",
        "platform": "Android", "mobile": True,
        "architecture": "arm64", "bitness": "64",
        "width": 412, "height": 915, "dpr": 2.625,
        "device": dict(device), "ua_pin": "UA",
        "ua_sha256": hashlib.sha256(b"UA").hexdigest(),
        "profile_id": "", "steel_key_id": "key1",
        "pin_key": "key1", "seed_sha256": "0" * 64,
        "sumber": "katalog",
    }
    fingerprint = {
        "model": "Pixel 8", "platform_version": "14.0.0",
        "platform": "Android", "mobile": True,
        "architecture": "arm", "bitness": "64",
        "ua_pin": "UA", "ua_effective": "UA",
        "viewport": "412x915", "screen": "412x915",
        "dpr": 2.625, "touch": 5, "coarse": True,
        "hover_none": True, "device_pin": dict(device),
        "pin": {k: pin[k] for k in (
            "model", "platform_version", "platform", "mobile",
            "architecture", "bitness", "width", "height", "dpr",
            "sumber")},
        "enrollment_candidate": None,
    }
    holder = {
        "ua_pin": "UA", "ua_effective": "UA", "ua_match": True,
        "profile_id": "", "returned_profile_id": "newprofile123",
        "expected_profile_id": "", "profile_first_bind": True,
        "profile_mismatch": False, "profile_missing": False,
        "session_id": "session123", "release_ok": True,
        "release_unknown": False, "orphan_possible": False,
        "steel_create_failed": False, "login_verified": True,
        "egress_ip": "203.0.113.10", "egress_country": "ID",
        "egress_verified": True, "device_pin": dict(device),
        "fingerprint": fingerprint,
        "fingerprint_pin": pin,
        "fingerprint_enrollment_candidate": None,
    }
    holder.update(ubah)
    return holder


class SnapshotAllowlistTest(unittest.TestCase):
    def test_lock_event_callable_tidak_dideepcopy(self):
        account, settings = buat_account(
            _lock_lost=threading.Event(), _lock=threading.Lock(),
            _stop_check=lambda: True, objek_lain=object())
        settings = dict(settings, _lock=threading.RLock(),
                        callback=lambda: None)
        snap_a = sb._snapshot_allowlist(
            account, sb._SNAPSHOT_ACCOUNT_KEYS)
        snap_s = sb._snapshot_allowlist(
            settings, sb._SNAPSHOT_SETTINGS_KEYS)
        self.assertNotIn("_lock_lost", snap_a)
        self.assertNotIn("_stop_check", snap_a)
        self.assertNotIn("_lock", snap_s)
        self.assertEqual(snap_a["nama"], "akun_satu")
        # Jalur penuh pra-CDP: mismatch profile, tanpa crash
        # deepcopy Event dan tanpa network (create dimock).
        account, settings = buat_account(
            steel_profiles={"key1": "expected123"},
            _lock_lost=threading.Event(), _lock=threading.Lock())
        session = {"id": "session123", "profileId": "returned456",
                   "websocketUrl":
                       "wss://api.steel.dev/sessions/session123"}
        with mock.patch.object(sb, "create_session",
                               return_value=session), \
                mock.patch.object(sb, "_release_session_status",
                                  return_value=(True, None, 200)):
            hasil = sb._jalankan(
                "key", account, settings,
                "https://www.instagram.com/akun_satu/", aksi=None)
        self.assertEqual(hasil["status"], "macet")
        self.assertFalse(hasil["orphan_possible"])

    def test_data_allowlist_non_polos_kontrak_macet_orphan_false(self):
        for ubah_account, ubah_settings in (
                ({"fingerprint_profiles":
                  {"key1": {"event": threading.Event()}}}, {}),
                ({"_egress_proof": {"lock": threading.Lock()}}, {}),
                ({}, {"proxy_pass": threading.Event()})):
            account, settings = buat_account(**ubah_account)
            settings = dict(settings, **ubah_settings)
            with mock.patch.object(sb, "create_session") as create:
                hasil = sb._jalankan(
                    "key", account, settings,
                    "https://www.instagram.com/akun_satu/", aksi=None)
            create.assert_not_called()
            self.assertEqual(hasil["status"], "macet")
            self.assertTrue(hasil["snapshot_error"])
            self.assertFalse(hasil["orphan_possible"])
            self.assertFalse(hasil["release_unknown"])
            self.assertFalse(hasil["steel_create_failed"])
            self.assertEqual(hasil["cost_usd"], 0.0)
            for kunci in KONTRAK:
                self.assertIn(kunci, hasil)

    def test_snapshot_live_event_di_field_terbanding_fail_closed(self):
        account, settings = buat_account()
        beku = sb._snapshot_allowlist(
            account, sb._SNAPSHOT_ACCOUNT_KEYS)
        live = dict(account, fingerprint_profiles={
            "key1": threading.Event()})
        err = sb._snapshot_error(beku, settings, live, settings)
        self.assertIn("fail-closed", err)


class LikeScopeTest(unittest.TestCase):
    def test_kandidat_lebih_cap_fail_bukan_dipotong(self):
        loc = FakeLoc(21)
        with mock.patch.object(sb, "_loc_seen", return_value=True):
            self.assertIsNone(sb._visible_candidates(
                loc, cap=20, deadline=time.time() + 60))
            self.assertIsNone(sb._unique_visible(
                loc, cap=20, deadline=time.time() + 60))
            self.assertIsNone(sb._state_count(
                loc, cap=20, deadline=time.time() + 60))
        loc = FakeLoc(2)
        with mock.patch.object(sb, "_loc_seen", return_value=True):
            self.assertEqual(len(sb._visible_candidates(
                loc, deadline=time.time() + 60)), 2)
            self.assertIsNone(sb._unique_visible(
                loc, deadline=time.time() + 60))
            self.assertEqual(sb._state_count(
                loc, deadline=time.time() + 60), 2)

    def test_action_bar_hanya_post_bukan_komentar(self):
        scope = mock.Mock()
        scope.page = None
        scope.evaluate.return_value = {"like": 1, "unlike": 0}
        like_loc, unlike_loc = FakeLoc(1), FakeLoc(0)
        scope.locator.side_effect = [like_loc, unlike_loc]
        hasil = sb._like_action_bar(scope,
                                    deadline=time.time() + 60)
        self.assertIs(hasil[0], like_loc)
        self.assertEqual(hasil[2], {"like": 1, "unlike": 0})
        js = scope.evaluate.call_args[0][0]
        for penanda in ("data-panel-like", "data-panel-like-token",
                        "Comment", "Share", "header,ul,li",
                        "inOverlay", "inNestedArticle",
                        "inSuggested", "postCode", "closest('article')"):
            self.assertIn(penanda, js)

    def _klik_like_mock(self, n_like, n_unlike):
        page = FakePage()
        token_loc = mock.Mock()
        token_loc.count.return_value = 1
        token_loc.page = None
        token_loc.evaluate.return_value = {
            "ok": True, "token": "0123456789abcdef-like-0"}
        page.token_loc = token_loc
        page.locator = mock.Mock(return_value=token_loc)
        scope = mock.Mock()
        like_loc, unlike_loc = FakeLoc(n_like), FakeLoc(n_unlike)
        bar = (like_loc, unlike_loc,
               {"like": n_like, "unlike": n_unlike})
        account = {}
        with mock.patch.object(sb, "_scope", return_value=scope), \
                mock.patch.object(sb, "_like_action_bar",
                                  return_value=bar), \
                mock.patch.object(sb, "_loc_seen",
                                  return_value=True), \
                mock.patch.object(sb, "_classify_scoped",
                                  return_value="ok"):
            hasil = sb._klik_like(page, account, "ABC123",
                                  deadline=time.time() + 60)
        return hasil, like_loc, account

    def test_klik_like_unik_action_bar_dan_state_unik(self):
        hasil, like_loc, account = self._klik_like_mock(1, 0)
        self.assertEqual(hasil, "klik like")
        # Klik lewat locator token unik, bukan kandidat nth.
        like_loc.candidates[0].click.assert_not_called()
        self.assertTrue(account["_click_attempted"])

        hasil, _loc, _acc = self._klik_like_mock(0, 1)
        self.assertEqual(hasil, "sudah like")
        # Ambigu: 2 Unlike, Like+Unlike bersamaan, 2 Like.
        for n_like, n_unlike in ((0, 2), (1, 1), (2, 0), (21, 0)):
            hasil, like_loc, account = self._klik_like_mock(
                n_like, n_unlike)
            self.assertIsNone(hasil, (n_like, n_unlike))
            for cand in like_loc.candidates:
                cand.click.assert_not_called()

    def test_state_sesudah_like_unik_action_bar(self):
        page = FakePage()
        scope = mock.Mock()
        for n_like, n_unlike, mau in ((0, 1, True), (1, 1, False),
                                      (0, 2, False), (0, 0, False)):
            bar = (FakeLoc(n_like), FakeLoc(n_unlike),
                   {"like": n_like, "unlike": n_unlike})
            with mock.patch.object(sb, "_scope",
                                   return_value=scope), \
                    mock.patch.object(sb, "_like_action_bar",
                                      return_value=bar), \
                    mock.patch.object(sb, "_loc_seen",
                                      return_value=True):
                self.assertIs(sb._state_sesudah(
                    page, "like", "ABC123",
                    deadline=time.time() + 60), mau)


class BindGateTest(unittest.TestCase):
    def test_gate_lengkap_cas_dan_bind(self):
        hasil = sb._finalize_contract(
            {"status": "ok", "clicked": False},
            holder_terverifikasi(), aksi=None)
        self.assertTrue(hasil["profile_requires_engine_cas"])
        self.assertFalse(hasil["profile_bind_allowed"])
        self.assertEqual(hasil["profile_id"], "")
        self.assertFalse(hasil["profile_returned_audit_only"])

        hasil = sb._finalize_contract(
            {"status": "ok", "clicked": False},
            holder_terverifikasi(
                expected_profile_id="newprofile123",
                profile_first_bind=False), aksi=None)
        self.assertTrue(hasil["profile_bind_allowed"])
        self.assertFalse(hasil["profile_requires_engine_cas"])
        self.assertEqual(hasil["profile_id"], "newprofile123")

    def test_gate_gagal_satu_saja_returned_audit(self):
        kasus = [
            {"release_ok": False},
            {"orphan_possible": True},
            {"release_unknown": True},
            {"steel_create_failed": True},
            {"profile_mismatch": True},
            {"profile_missing": True},
            {"ua_match": False},
            {"fingerprint": {}},
            {"fingerprint_enrollment_candidate": {"model": "X"}},
            {"egress_verified": False},
            {"login_verified": False},
            {"session_id": ""},
        ]
        for ubah in kasus:
            with self.subTest(ubah=ubah):
                hasil = sb._finalize_contract(
                    {"status": "macet", "clicked": False},
                    holder_terverifikasi(**ubah), aksi=None)
                self.assertFalse(hasil["profile_bind_allowed"])
                self.assertFalse(hasil["profile_requires_engine_cas"])
                self.assertEqual(hasil["profile_id"], "")
                self.assertEqual(hasil["returned_profile_id"],
                                 "newprofile123")
                self.assertTrue(hasil["profile_returned_audit_only"])
        hasil = sb._finalize_contract(
            {"status": "macet", "clicked": False},
            holder_terverifikasi(returned_profile_id="!!"),
            aksi=None)
        self.assertEqual(hasil["returned_profile_id"], "")
        self.assertFalse(hasil["profile_requires_engine_cas"])

    def test_jalankan_cas_hanya_release_ok_dan_terverifikasi(self):
        account, settings = buat_account()
        session = {"id": "session123", "profileId": "newprofile123",
                   "websocketUrl":
                       "wss://api.steel.dev/sessions/session123"}
        pin = sb._fingerprint_pin(account, settings,
                                  "newprofile123")
        holder = holder_terverifikasi(
            ua_pin=pin["ua_pin"], ua_effective=pin["ua_pin"],
            device_pin=dict(pin["device"]),
            fingerprint_pin=pin,
            fingerprint={
                "model": pin["model"],
                "platform_version": pin["platform_version"],
                "platform": "Android", "mobile": True,
                "architecture": "arm", "bitness": "64",
                "ua_pin": pin["ua_pin"],
                "ua_effective": pin["ua_pin"],
                "viewport": f'{pin["width"]}x{pin["height"]}',
                "screen": f'{pin["width"]}x{pin["height"]}',
                "dpr": pin["dpr"], "touch": 5, "coarse": True,
                "hover_none": True,
                "device_pin": dict(pin["device"]),
                "enrollment_candidate": None})
        cdp_ok = {"result": {"status": "ok", "clicked": False},
                  "holder": {k: holder.get(k)
                             for k in sb._HOLDER_CDP_KEYS},
                  "click_attempted": False}
        for rel_ok, mau_cas in ((True, True), (False, False)):
            with mock.patch.object(sb, "create_session",
                                   return_value=dict(session)), \
                    mock.patch.object(
                        sb, "_release_session_status",
                        return_value=(rel_ok, None,
                                      200 if rel_ok else 500)), \
                    mock.patch.object(sb, "_run_cdp_subprocess",
                                      return_value=copy.deepcopy(
                                          cdp_ok)):
                hasil = sb._jalankan(
                    "key", account, settings,
                    "https://www.instagram.com/akun_satu/",
                    aksi=None)
            self.assertIs(hasil["profile_requires_engine_cas"],
                          mau_cas)
            self.assertIs(hasil["release_ok"], rel_ok)
            if not rel_ok:
                self.assertTrue(hasil["orphan_possible"])
                self.assertTrue(hasil["release_unknown"])
                self.assertGreaterEqual(hasil["cost_usd"],
                                        sb._ORPHAN_COST_USD)
                self.assertTrue(
                    hasil["profile_returned_audit_only"])


class FakeProc:
    """Proses mock dengan pipe OS asli (stdin/stdout nonblocking
    parent benar-benar teruji tanpa spawn proses/network)."""

    def __init__(self, pid=424242, returncode=None, output=b""):
        self.pid = pid
        self.returncode = returncode
        stdin_r, stdin_w = os.pipe()
        stdout_r, stdout_w = os.pipe()
        self.stdin_read = os.fdopen(stdin_r, "rb")
        self.stdin = os.fdopen(stdin_w, "wb")
        self.stdout = os.fdopen(stdout_r, "rb")
        self.stdout_write = os.fdopen(stdout_w, "wb")
        if output:
            self.stdout_write.write(output)
            self.stdout_write.flush()
        if returncode is not None:
            self.stdout_write.close()

    def poll(self):
        return self.returncode

    def wait(self, timeout=None):
        if self.returncode is None:
            raise TimeoutError("masih jalan")
        return self.returncode

    def kill(self):
        self.returncode = -9

    def tutup_sisi_child(self):
        for f in (self.stdin_read, self.stdout_write):
            try:
                f.close()
            except Exception:
                pass


class SubprocessCdpTest(unittest.TestCase):
    def test_runner_timeout_kill_grup_payload_stdin_saja(self):
        payload = {"account": {"sessionid": "secret-session"},
                   "settings": {"proxy_pass": "secret-pass"}}
        proc = FakeProc()
        terbunuh = []

        def killpg(pid, sig):
            terbunuh.append((pid, sig))
            if sig == 0:
                if proc.returncode is not None:
                    raise ProcessLookupError
                return
            proc.returncode = -9
            proc.stdout_write.close()

        with mock.patch.dict(os.environ,
                             {"STEEL_API_KEY": "secret-env",
                              "PROXY_PASS": "secret-env2"}), \
                mock.patch.object(sb.subprocess, "Popen",
                                  return_value=proc) as popen, \
                mock.patch.object(sb.os, "killpg",
                                  side_effect=killpg):
            hasil = sb._run_cdp_subprocess(
                payload, time.time() + 0.2,
                stop_account={"_stop_check": lambda: True},
                snapshot_check=lambda: "")
        self.assertTrue(hasil["killed"])
        self.assertTrue(hasil["kill_confirmed"])
        self.assertIn("deadline", hasil["kill_reason"])
        self.assertEqual(terbunuh[0][0], 424242)
        self.assertIn(sb.signal.SIGKILL,
                      [sig for _pid, sig in terbunuh])
        argv = popen.call_args[0][0]
        kwargs = popen.call_args.kwargs
        self.assertNotIn("secret-session", " ".join(argv))
        self.assertNotIn("secret-pass", str(kwargs.get("env")))
        self.assertNotIn("secret-env", str(kwargs.get("env")))
        self.assertLessEqual(
            set(kwargs["env"]),
            {"PATH", "LANG", "LC_ALL", "TZ", "TMPDIR",
             "SSL_CERT_FILE", "SSL_CERT_DIR", "HOME", "PYTHONPATH",
             "PYTHONDONTWRITEBYTECODE", "PYTHONNOUSERSITE",
             sb._STOP_FD_ENV})
        self.assertEqual(len(kwargs["pass_fds"]), 1)
        self.assertEqual(int(kwargs["env"][sb._STOP_FD_ENV]),
                         kwargs["pass_fds"][0])
        self.assertIs(kwargs["stderr"], sb.subprocess.DEVNULL)
        self.assertTrue(kwargs["start_new_session"])
        self.assertNotIn("text", kwargs)
        # Secret hanya di stdin pipe.
        os.set_blocking(proc.stdin_read.fileno(), False)
        self.assertIn(b"secret-session", proc.stdin_read.read())
        proc.tutup_sisi_child()

    def test_runner_stop_dan_spawn_gagal_fail_closed(self):
        hasil = sb._run_cdp_subprocess(
            {}, time.time() + 60,
            stop_account={"_stop_check": lambda: False})
        self.assertIn("pre_start_error", hasil)
        with mock.patch.object(sb.subprocess, "Popen",
                               side_effect=OSError("x")):
            hasil = sb._run_cdp_subprocess({}, time.time() + 60)
        self.assertIn("pre_start_error", hasil)

    def test_runner_output_rusak_crash(self):
        proc = FakeProc(pid=424243, returncode=3,
                        output=b"bukan json\n")
        with mock.patch.object(sb.subprocess, "Popen",
                               return_value=proc):
            hasil = sb._run_cdp_subprocess({}, time.time() + 60)
        self.assertIn("crash_error", hasil)
        proc.tutup_sisi_child()

    def test_worker_json_stdin_stdout_tanpa_log(self):
        payload = {
            "session": {"id": "session123",
                        "websocketUrl":
                            "wss://api.steel.dev/sessions/session123"},
            "account": {"sessionid": "secret-session"},
            "settings": {}, "url": "https://www.instagram.com/x/",
            "aksi": None, "deadline": time.time() + 60,
            "holder": {}, "pin": None, "device": None}
        keluar = io.StringIO()
        with mock.patch.object(sb.sys, "stdin",
                               io.StringIO(json.dumps(payload))), \
                mock.patch.object(sb.sys, "stdout", keluar), \
                mock.patch.object(
                    sb, "_fase_cdp",
                    return_value={"result": {"status": "macet"},
                                  "holder": {},
                                  "click_attempted": False}):
            self.assertEqual(sb._cdp_worker_main(), 0)
        hasil = json.loads(keluar.getvalue())
        self.assertEqual(hasil["result"]["status"], "macet")
        self.assertNotIn("secret-session", keluar.getvalue())

    def test_jalankan_kill_uncertain_orphan_cost_maks_release(self):
        account, settings = buat_account()
        session = {"id": "session123", "profileId": "newprofile123",
                   "websocketUrl":
                       "wss://api.steel.dev/sessions/session123"}
        with mock.patch.object(sb, "create_session",
                               return_value=session), \
                mock.patch.object(sb, "_release_session_status",
                                  return_value=(True, None, 200)) as rel, \
                mock.patch.object(
                    sb, "_run_cdp_subprocess",
                    return_value={"killed": True,
                                  "kill_reason": "deadline hard CDP"}):
            hasil = sb._jalankan(
                "key", account, settings,
                "https://www.instagram.com/akun_satu/", aksi="like")
        rel.assert_called_once()
        self.assertEqual(rel.call_args.kwargs["timeout"],
                         sb._RELEASE_BUDGET_S)
        self.assertEqual(hasil["status"], "uncertain")
        self.assertTrue(hasil["uncertain"])
        self.assertTrue(hasil["orphan_possible"])
        self.assertTrue(hasil["release_unknown"])
        self.assertFalse(hasil["steel_create_failed"])
        self.assertGreaterEqual(hasil["cost_usd"],
                                sb._ORPHAN_COST_USD)
        self.assertFalse(hasil["profile_requires_engine_cas"])
        self.assertTrue(hasil["profile_returned_audit_only"])


class FingerprintCandidateTest(unittest.TestCase):
    def _readback(self, account, settings, pin, data):
        page = FakePage(evaluate_result=data)
        return sb._ua_readback(page, account, settings,
                               device=pin["device"],
                               fingerprint_pin=pin,
                               deadline=time.time() + 60)

    def test_kandidat_hanya_model_pv_katalog_lain_lolos(self):
        account, settings = buat_account()
        pin = sb._fingerprint_pin(account, settings, "profile123")
        helper = FingerprintTest()
        lain = next(e for e in sb._FINGERPRINT_CATALOG
                    if e["model"] != pin["model"])
        data = helper._readback_data(
            account, settings, pin, model=lain["model"],
            platformVersion=lain["platform_version"])
        hasil = self._readback(account, settings, pin, data)
        self.assertFalse(hasil["ua_match"])
        kandidat = hasil["fingerprint_enrollment_candidate"]
        self.assertIsNotNone(kandidat)
        self.assertEqual(kandidat["model"], lain["model"])
        self.assertEqual(kandidat["platform_version"],
                         lain["platform_version"])
        self.assertEqual(kandidat["device"]["width"], lain["width"])
        self.assertFalse(kandidat["auto_trust"])
        self.assertTrue(kandidat["requires_engine_cas"])

    def test_bukan_kandidat_model_non_katalog_atau_lain_gagal(self):
        account, settings = buat_account()
        pin = sb._fingerprint_pin(account, settings, "profile123")
        helper = FingerprintTest()
        lain = next(e for e in sb._FINGERPRINT_CATALOG
                    if e["model"] != pin["model"])
        data = helper._readback_data(account, settings, pin,
                                     model="ModelAsing")
        hasil = self._readback(account, settings, pin, data)
        self.assertIsNone(hasil["fingerprint_enrollment_candidate"])
        # Model katalog tapi verifikasi lain (touch/vendor) gagal.
        for ubah in ({"touch": 0}, {"vendor": "Lain"},
                     {"coarse": False}):
            data = helper._readback_data(
                account, settings, pin, model=lain["model"],
                platformVersion=lain["platform_version"])
            data.update(ubah)
            hasil = self._readback(account, settings, pin, data)
            self.assertFalse(hasil["ua_match"])
            self.assertIsNone(
                hasil["fingerprint_enrollment_candidate"], ubah)

    def test_bukan_kandidat_pin_tersimpan(self):
        account, settings = buat_account(fingerprint_profiles={
            "profile123": {"model": "Pixel 8",
                           "platform_version": "14.0.0",
                           "width": 412, "height": 915,
                           "dpr": 2.625, "architecture": "arm",
                           "bitness": "64"}})
        pin = sb._fingerprint_pin(account, settings, "profile123")
        self.assertEqual(pin["sumber"], "pin")
        data = FingerprintTest()._readback_data(
            account, settings, pin, model="Pixel 7",
            platformVersion="13.0.0")
        hasil = self._readback(account, settings, pin, data)
        self.assertFalse(hasil["ua_match"])
        self.assertIsNone(hasil["fingerprint_enrollment_candidate"])

    def test_kandidat_device_katalog_saja(self):
        account, settings = buat_account()
        pin = sb._fingerprint_pin(account, settings, "profile123")
        lain = next(e for e in sb._FINGERPRINT_CATALOG
                    if (e["width"], e["height"]) !=
                    (pin["width"], pin["height"]))
        data = FingerprintTest()._readback_data(
            account, settings, pin)
        data.update({"w": lain["width"], "h": lain["height"],
                     "screen_w": lain["width"],
                     "screen_h": lain["height"],
                     "avail_w": lain["width"],
                     "avail_h": lain["height"],
                     "dpr": lain["dpr"]})
        hasil = self._readback(account, settings, pin, data)
        self.assertFalse(hasil["ua_match"])
        kandidat = hasil["fingerprint_enrollment_candidate"]
        self.assertIsNotNone(kandidat)
        self.assertEqual(kandidat["device"]["width"], lain["width"])
        self.assertEqual(kandidat["model"], pin["model"])


class HttpTransportTest(unittest.TestCase):
    def _session_resp(self):
        return FakeResponse(200, data={
            "id": "session123", "profileId": "profile123",
            "websocketUrl": "wss://api.steel.dev/sessions/session123"})

    def test_create_no_redirect_stream_timeout_dan_payload_cap(self):
        account, settings = buat_account()
        with mock.patch.dict(os.environ,
                             {"STEEL_API_KEY": "secret-env"}), \
                patch_transport(
                    return_value=self._session_resp()) as post:
            hasil = sb.create_session("key", account, settings,
                                      timeout=30)
        self.assertEqual(hasil["id"], "session123")
        panggilan = post.calls[0]
        self.assertEqual(panggilan["url"],
                         "https://api.steel.dev/v1/sessions")
        self.assertEqual(panggilan["headers"]["Steel-Api-Key"], "key")
        self.assertLessEqual(panggilan["budget_s"], 30)
        self.assertGreater(panggilan["payload"]["timeout"], 0)
        self.assertLessEqual(panggilan["payload"]["timeout"],
                             sb._STEEL_TIMEOUT_MS_MAKS)
        argv, kwargs = post.popen_calls[0]
        self.assertIn("--steel-transport-worker", argv)
        self.assertNotIn("key", " ".join(argv))
        self.assertNotIn("secret-env", str(kwargs.get("env")))
        self.assertNotIn("secret-pass", str(kwargs.get("env")))
        self.assertLessEqual(
            set(kwargs["env"]),
            {"PATH", "LANG", "LC_ALL", "TZ", "TMPDIR",
             "SSL_CERT_FILE", "SSL_CERT_DIR", "HOME", "PYTHONPATH",
             "PYTHONDONTWRITEBYTECODE", "PYTHONNOUSERSITE"})
        self.assertIs(kwargs["stderr"], sb.subprocess.DEVNULL)
        self.assertTrue(kwargs["start_new_session"])
        # Direct worker: no-redirect + stream + timeout total.
        resp = self._session_resp()
        with mock.patch.object(sb.requests, "post",
                               return_value=resp) as direct:
            status, body, terlalu_besar = \
                sb._post_steel_json_direct(
                    "https://api.steel.dev/v1/sessions",
                    {"Steel-Api-Key": "key",
                     "Content-Type": "application/json"},
                    {"persistProfile": True}, 30)
        self.assertEqual(status, 200)
        self.assertFalse(terlalu_besar)
        self.assertIn(b"session123", body)
        self.assertFalse(direct.call_args.kwargs["allow_redirects"])
        self.assertTrue(direct.call_args.kwargs["stream"])
        self.assertLessEqual(
            sum(direct.call_args.kwargs["timeout"]), 30)
        # Budget kecil tidak dibulatkan naik melewati budget.
        self.assertLessEqual(sum(sb._timeout_total(0.3, 60)), 0.3)

    def test_create_redirect_dan_body_cap_orphan_tanpa_retry(self):
        account, settings = buat_account()
        for resp in (
                FakeResponse(302, data={"id": "session123"}),
                FakeResponse(200, chunks=[b"x" * (sb._HTTP_BODY_CAP + 1)]),
                FakeResponse(200, chunks=[b"{}"],
                             headers={"Content-Length":
                                      str(sb._HTTP_BODY_CAP + 1)})):
            with patch_transport(return_value=resp) as post:
                with self.assertRaises(sb.SteelError) as cm:
                    sb.create_session("key", account, settings)
            post.assert_called_once()
            self.assertTrue(cm.exception.orphan_possible)
            self.assertTrue(resp.closed)

    def test_create_slow_drip_deadline_monotonic(self):
        # Direct worker: chunk <1024 sesudah batas monotonic.
        resp = FakeResponse(200, chunks=[b"{", b"}"])
        with mock.patch.object(sb.requests, "post",
                               return_value=resp), \
                mock.patch.object(sb.time, "monotonic",
                                  side_effect=[0.0, 0.0, 0.0, 2.0]):
            with self.assertRaises(TimeoutError):
                sb._post_steel_json_direct(
                    "https://api.steel.dev/v1/sessions",
                    {"Steel-Api-Key": "key"}, {}, 1)
        self.assertTrue(resp.closed)
        # Parent subprocess: header slow-drip (worker tidak pernah
        # output) dan body <1024 (output parsial tanpa EOF) sama-
        # sama dibunuh grupnya tepat di hard deadline.
        for output in (b"", b"{"):
            proc = FakeProc(output=output)
            terbunuh = []

            def killpg(pid, sig, proc=proc, terbunuh=terbunuh):
                terbunuh.append(sig)
                if sig == 0:
                    if proc.returncode is not None:
                        raise ProcessLookupError
                    return
                proc.returncode = -9
                proc.stdout_write.close()

            mulai = time.monotonic()
            with mock.patch.object(sb.subprocess, "Popen",
                                   return_value=proc), \
                    mock.patch.object(sb.os, "killpg",
                                      side_effect=killpg):
                with self.assertRaises(TimeoutError):
                    sb._post_steel_json(
                        "https://api.steel.dev/v1/sessions",
                        {"Steel-Api-Key": "key"}, {}, 0.2)
            self.assertLess(time.monotonic() - mulai, 1.0)
            self.assertIn(sb.signal.SIGKILL, terbunuh)
            proc.tutup_sisi_child()

    def test_budget_dan_timeout_payload_tidak_valid_pra_post(self):
        account, settings = buat_account()
        for budget in (0, -1, float("nan"), float("inf"), True, "x"):
            with patch_transport() as post:
                with self.assertRaises(sb.SteelError) as cm:
                    sb.create_session("key", account, settings,
                                      timeout=budget)
            post.assert_not_called()
            self.assertFalse(cm.exception.orphan_possible)
        payload_asli = sb.steel_payload(account, settings)
        for timeout_payload in (0, -5, True, 1.5, "9000", None):
            payload = dict(payload_asli, timeout=timeout_payload)
            with mock.patch.object(sb, "steel_payload",
                                   return_value=payload), \
                    patch_transport() as post:
                with self.assertRaises(sb.SteelError) as cm:
                    sb.create_session("key", account, settings)
            post.assert_not_called()
            self.assertFalse(cm.exception.orphan_possible)

    def test_websocket_allowlist_host_skema(self):
        for ws in ("wss://api.steel.dev/sessions/session123",
                   "wss://connect.steel.dev/sessions/session123",
                   "wss://connect.steel.dev/?sessionId=session123",
                   "wss://api.steel.dev/ws?session_id=session123"):
            ok, sid = sb._websocket_valid(ws)
            self.assertTrue(ok, ws)
            self.assertEqual(sid, "session123")
        for ws in ("ws://api.steel.dev/sessions/session123",
                   # Host persis saja: apex/subdomain lain ditolak.
                   "wss://steel.dev/ws?sessionId=session123",
                   "wss://foo.steel.dev/sessions/session123",
                   "wss://api.steel.dev.evil.com/sessions/session123",
                   "wss://evilsteel.dev/sessions/session123",
                   "wss://steel.dev.evil.com/sessions/session123",
                   "wss://user@api.steel.dev/sessions/session123",
                   "wss://api.steel.dev:8443/sessions/session123",
                   "wss://api.steel.dev/sessions/session123#x",
                   "wss://localhost/sessions/session123",
                   "wss://127.0.0.1/sessions/session123",
                   "wss://api.steel.dev/sessions/!!",
                   # ws_session_id wajib ada + semua sama.
                   "wss://api.steel.dev/ws",
                   "wss://connect.steel.dev/",
                   "wss://api.steel.dev/ws?sessionId=session123"
                   "&session_id=session999",
                   "wss://api.steel.dev/sessions/session123"
                   "?sessionId=session999"):
            self.assertFalse(sb._websocket_valid(ws)[0], ws)

    def test_proxy_url_valid_terikat_snapshot(self):
        account, settings = buat_account()
        payload = sb.steel_payload(account, settings)
        self.assertTrue(sb._proxy_url_valid(
            payload["proxyUrl"], account, settings))
        self.assertTrue(payload["proxyUrl"].startswith("http://"))
        # Sticky user akun/salt lain, skema lain, user polos, dan
        # encoding alternatif semua ditolak persis.
        akun_lain, _ = buat_account(nama="akun_lain")
        url_lain = sb.steel_payload(akun_lain, settings)["proxyUrl"]
        akun_salt, _ = buat_account(
            _proxy_salt_snapshot=4, proxy_salt=4, proxy_ip_salt=4)
        akun_salt["_egress_proof"] = dict(
            akun_salt["_egress_proof"], salt=4)
        url_salt_lain = sb.steel_payload(
            akun_salt, settings)["proxyUrl"]
        for proxy_url in (
                url_lain, url_salt_lain,
                payload["proxyUrl"].replace("http://", "https://", 1),
                payload["proxyUrl"].replace("http://", "socks5://", 1),
                "http://user1:secret-pass@proxy.example:823",
                "http://user1:secret-pass@evil.example:823",
                "http://user1:password-lain@proxy.example:823",
                "http://user1:secret-pass@proxy.example:9999",
                "ftp://user1:secret-pass@proxy.example:823",
                "http://proxy.example:823",
                "http://user1:secret-pass@proxy.example:823/path",
                "http://user1:secret-pass@proxy.example:823?x=1",
                "bukan-url"):
            payload_buruk = dict(payload, proxyUrl=proxy_url)
            with mock.patch.object(sb, "steel_payload",
                                   return_value=payload_buruk), \
                    patch_transport() as post:
                with self.assertRaises(sb.SteelError) as cm:
                    sb.create_session("key", account, settings)
            post.assert_not_called()
            self.assertFalse(cm.exception.orphan_possible)
        # Salt bukan int persis (string/float/bool) ditolak.
        for salt in ("3", 3.0, True, -1, None):
            akun_buruk = dict(account, _proxy_salt_snapshot=salt)
            self.assertFalse(sb._proxy_url_valid(
                payload["proxyUrl"], akun_buruk, settings), salt)
            self.assertIn("int persis", sb._snapshot_error(
                akun_buruk, settings))
        # Payload allowlist: field ekstra/profileId tanpa expected
        # ditolak pra-POST.
        for payload_buruk in (
                dict(payload, extraConfig={"x": 1}),
                dict(payload, profileId="profile123"),
                {k: v for k, v in payload.items()
                 if k != "proxyUrl"}):
            with mock.patch.object(sb, "steel_payload",
                                   return_value=payload_buruk), \
                    patch_transport() as post:
                with self.assertRaises(sb.SteelError) as cm:
                    sb.create_session("key", account, settings)
            post.assert_not_called()
            self.assertFalse(cm.exception.orphan_possible)

    def test_release_bukti_persistence_status(self):
        kasus_ok = [
            FakeResponse(204),
            FakeResponse(200, data={}),
            FakeResponse(200, data={
                "id": "session123", "profileId": "profile123",
                "status": "released", "success": True,
                "creditsUsed": 0.01}),
        ]
        for resp in kasus_ok:
            with patch_transport(
                                   return_value=resp) as post:
                ok, _credits, status = sb._release_session_status(
                    "key", "session123", timeout=5,
                    expected_profile_id="profile123")
            self.assertTrue(ok, resp._data)
            self.assertEqual(
                post.calls[0]["url"],
                "https://api.steel.dev/v1/sessions/session123/release")
        kasus_gagal = [
            FakeResponse(302, data={"status": "released"}),
            FakeResponse(200, data={"status": "live"}),
            FakeResponse(200, data={"success": False}),
            FakeResponse(200, data={"error": "gagal"}),
            FakeResponse(200, data={"id": "session999",
                                    "status": "released"}),
            FakeResponse(200, data={"profileId": "profile999",
                                    "status": "released"}),
            FakeResponse(200, raw=b"halaman error"),
            FakeResponse(401, data={"message": "unauthorized"}),
            # Kontradiksi nested rekursif di mana pun.
            FakeResponse(200, data={
                "status": "released",
                "result": {"success": False}}),
            FakeResponse(200, data={
                "session": {"details": {"status": "live"}}}),
            FakeResponse(200, data={
                "data": [{"released": True},
                         {"error": "gagal"}]}),
            FakeResponse(200, data={
                "billing": {"sessionId": "session999"}}),
            FakeResponse(200, data={
                "profile": {"id": "profile999"},
                "status": "released"}),
            FakeResponse(200, data={
                "a": {"b": {"c": {"persisted": False}}}}),
        ]
        for resp in kasus_gagal:
            with patch_transport(
                    side_effect=[resp, resp]) as post:
                ok, _credits, _status = sb._release_session_status(
                    "key", "session123", timeout=1,
                    expected_profile_id="profile123")
            self.assertFalse(ok, resp._data)
            if resp.status_code in (302, 401):
                post.assert_called_once()
        # Retry 5xx sekali di dalam budget yang sama lalu ok.
        with patch_transport(
                side_effect=[FakeResponse(500, data={}),
                             FakeResponse(200, data={
                                 "status": "released"})]) as post:
            ok, _credits, _status = sb._release_session_status(
                "key", "session123", timeout=5)
        self.assertTrue(ok)
        self.assertEqual(post.call_count, 2)
        for budget in (0, -1, float("nan"), True):
            with patch_transport() as post:
                self.assertFalse(sb._release_session_status(
                    "key", "session123", timeout=budget)[0])
            post.assert_not_called()


class SubprocessHardeningTest(unittest.TestCase):
    def test_payload_cap_pra_spawn_dan_stdout_cap_kill(self):
        with mock.patch.object(sb, "_CDP_PAYLOAD_CAP", 8), \
                mock.patch.object(sb.subprocess, "Popen") as popen:
            hasil = sb._run_cdp_subprocess(
                {"x": "y" * 100}, time.time() + 60)
        popen.assert_not_called()
        self.assertIn("pre_start_error", hasil)

        proc = FakeProc(output=b"x" * 64)
        def killpg(pid, sig):
            if sig == 0:
                if proc.returncode is not None:
                    raise ProcessLookupError
                return
            proc.returncode = -9
            proc.stdout_write.close()
        with mock.patch.object(sb, "_CDP_STDOUT_CAP", 16), \
                mock.patch.object(sb.subprocess, "Popen",
                                  return_value=proc), \
                mock.patch.object(sb.os, "killpg",
                                  side_effect=killpg):
            hasil = sb._run_cdp_subprocess({}, time.time() + 60)
        self.assertIn("melebihi cap", hasil["crash_error"])
        self.assertTrue(hasil["kill_confirmed"])
        proc.tutup_sisi_child()

    def test_callback_hang_tidak_memblokir_deadline(self):
        proc = FakeProc()
        panggilan = []
        def snapshot_check():
            panggilan.append(1)
            if len(panggilan) > 1:
                time.sleep(2)
            return ""
        def killpg(pid, sig):
            if sig == 0:
                if proc.returncode is not None:
                    raise ProcessLookupError
                return
            proc.returncode = -9
            proc.stdout_write.close()
        mulai = time.monotonic()
        with mock.patch.object(sb.subprocess, "Popen",
                               return_value=proc), \
                mock.patch.object(sb.os, "killpg",
                                  side_effect=killpg):
            hasil = sb._run_cdp_subprocess(
                {}, time.time() + 0.25,
                stop_account={"_stop_check": lambda: True},
                snapshot_check=snapshot_check)
        self.assertLess(time.monotonic() - mulai, 1.0)
        self.assertTrue(hasil["killed"])
        self.assertIn("deadline", hasil["kill_reason"])
        proc.tutup_sisi_child()

    def test_stop_child_dan_stdin_besar_nonblocking(self):
        proc = FakeProc()
        cek = []
        def stop_check():
            cek.append(1)
            return len(cek) <= 1
        def killpg(pid, sig):
            if sig == 0:
                if proc.returncode is not None:
                    raise ProcessLookupError
                return
            proc.returncode = -9
            proc.stdout_write.close()
        mulai = time.monotonic()
        with mock.patch.object(sb.subprocess, "Popen",
                               return_value=proc), \
                mock.patch.object(sb.os, "killpg",
                                  side_effect=killpg):
            hasil = sb._run_cdp_subprocess(
                {"x": "a" * 200000}, time.time() + 60,
                stop_account={"_stop_check": stop_check})
        self.assertLess(time.monotonic() - mulai, 1.0)
        self.assertEqual(hasil["kill_reason"], "stop")
        self.assertTrue(hasil["kill_confirmed"])
        self.assertTrue(proc.stdin.closed)
        proc.tutup_sisi_child()

    def test_kill_tidak_terkonfirmasi_dilaporkan(self):
        proc = FakeProc()
        with mock.patch.object(sb.os, "killpg",
                               return_value=None):
            self.assertFalse(sb._kill_process_group(
                proc, timeout_s=0.05))
        proc.returncode = -9
        proc.stdin.close()
        proc.stdout.close()
        proc.tutup_sisi_child()


class LikeRecheckTest(unittest.TestCase):
    def test_scope_js_host_nested_suggested_seen(self):
        page = FakePage(evaluate_result=2)
        self.assertIsNone(sb._scope(page, "article", "ABC123",
                                    deadline=time.time() + 60))
        js = page.evaluate_calls[0][0]
        for penanda in ("hostPostLink", "inNestedArticle",
                        "inSuggested", "seen(a)"):
            self.assertIn(penanda, js)
        self.assertNotIn("vis(a) && inv(a)", js)

    def test_recheck_gagal_tidak_klik_dan_state_gagal(self):
        page = FakePage()
        page.locator = mock.Mock()
        scope = mock.Mock()
        like_loc, unlike_loc = FakeLoc(1), FakeLoc(0)
        like_loc.candidates[0].evaluate.side_effect = lambda script, arg=None: {
            "ok": False, "token": ""}
        bar = (like_loc, unlike_loc, {"like": 1, "unlike": 0})
        with mock.patch.object(sb, "_scope", return_value=scope), \
                mock.patch.object(sb, "_like_action_bar",
                                  return_value=bar) as bar_mock, \
                mock.patch.object(sb, "_loc_seen",
                                  return_value=True), \
                mock.patch.object(sb, "_classify_scoped",
                                  return_value="ok"):
            self.assertIsNone(sb._klik_like(
                page, {}, "ABC123", deadline=time.time() + 60))
        bar_mock.assert_called_once_with(
            scope, deadline=mock.ANY, target="ABC123")
        page.locator.assert_not_called()

        unlike_loc = FakeLoc(1)
        unlike_loc.candidates[0].evaluate.side_effect = lambda script, arg=None: {
            "ok": False, "token": ""}
        bar = (FakeLoc(0), unlike_loc, {"like": 0, "unlike": 1})
        with mock.patch.object(sb, "_scope", return_value=scope), \
                mock.patch.object(sb, "_like_action_bar",
                                  return_value=bar), \
                mock.patch.object(sb, "_loc_seen",
                                  return_value=True):
            self.assertFalse(sb._state_sesudah(
                page, "like", "ABC123",
                deadline=time.time() + 60))


class FingerprintHardeningTest(unittest.TestCase):
    def test_architecture_arm_arm64_aarch64_kanonis(self):
        for arch in ("arm", "arm64", "aarch64"):
            account, settings = buat_account(
                fingerprint_profiles={"profile123": {
                    "model": "Pixel 8",
                    "platform_version": "14.0.0",
                    "width": 412, "height": 915, "dpr": 2.625,
                    "architecture": arch, "bitness": "64"}})
            pin = sb._fingerprint_pin(account, settings,
                                      "profile123")
            self.assertEqual(pin["architecture"], "arm64")
            for arch_rb in ("arm", "arm64", "aarch64"):
                data = FingerprintTest()._readback_data(
                    account, settings, pin, architecture=arch_rb)
                hasil = sb._ua_readback(
                    FakePage(evaluate_result=data), account,
                    settings, device=pin["device"],
                    fingerprint_pin=pin,
                    deadline=time.time() + 60)
                self.assertTrue(hasil["ua_match"],
                                (arch, arch_rb,
                                 hasil["ua_mismatch"]))

    def test_seed_terikat_ua_profile_key_dan_kunci_konsisten(self):
        account, settings = buat_account()
        pin = sb._fingerprint_pin(account, settings, "profile123")
        account_key2 = dict(account, _steel_key_id="key2")
        self.assertNotEqual(
            pin["seed_sha256"],
            sb._fingerprint_pin(account_key2, settings,
                                "profile123")["seed_sha256"])
        self.assertNotEqual(
            pin["seed_sha256"],
            sb._fingerprint_pin(account, settings,
                                "profile999")["seed_sha256"])
        ua_lain = pin["ua_pin"].replace("Chrome/137", "Chrome/138")
        account_ua = dict(account, _ua_snapshot=ua_lain)
        self.assertNotEqual(
            pin["seed_sha256"],
            sb._fingerprint_pin(account_ua, settings,
                                "profile123")["seed_sha256"])
        # Profile diketahui: pin kunci key tidak dipakai untuk
        # profile itu; konflik global/profile dan pin tidak
        # lengkap = None.
        pin_tersimpan = {
            "model": "Pixel 8", "platform_version": "14.0.0",
            "width": 412, "height": 915, "dpr": 2.625,
            "architecture": "arm64", "bitness": "64"}
        account2, settings2 = buat_account(
            fingerprint_profiles={"key1": pin_tersimpan})
        self.assertNotEqual(
            sb._fingerprint_pin(account2, settings2,
                                "profile123")["sumber"], "pin")
        account3, settings3 = buat_account(
            fingerprint_profiles={"profile123": pin_tersimpan},
            fingerprint_pin=dict(pin_tersimpan, model="Pixel 7",
                                 platform_version="13.0.0"))
        self.assertIsNone(sb._fingerprint_pin(
            account3, settings3, "profile123"))
        tanpa_arch = {k: v for k, v in pin_tersimpan.items()
                      if k != "architecture"}
        account4, settings4 = buat_account(
            fingerprint_profiles={"profile123": tanpa_arch})
        self.assertIsNone(sb._fingerprint_pin(
            account4, settings4, "profile123"))

    def test_kandidat_audit_only_terikat_pin(self):
        account, settings = buat_account()
        pin = sb._fingerprint_pin(account, settings, "profile123")
        lain = next(e for e in sb._FINGERPRINT_CATALOG
                    if e["model"] != pin["model"])
        data = FingerprintTest()._readback_data(
            account, settings, pin, model=lain["model"],
            platformVersion=lain["platform_version"],
            architecture="aarch64")
        hasil = sb._ua_readback(
            FakePage(evaluate_result=data), account, settings,
            device=pin["device"], fingerprint_pin=pin,
            deadline=time.time() + 60)
        kandidat = hasil["fingerprint_enrollment_candidate"]
        self.assertFalse(hasil["ua_match"])
        self.assertIsNotNone(kandidat)
        self.assertTrue(kandidat["audit_only"])
        self.assertFalse(kandidat["auto_trust"])
        self.assertEqual(kandidat["profile_id"], "profile123")
        self.assertEqual(kandidat["steel_key_id"], "key1")
        self.assertEqual(kandidat["ua_sha256"], pin["ua_sha256"])
        self.assertEqual(kandidat["seed_sha256"],
                         pin["seed_sha256"])
        self.assertEqual(kandidat["architecture"], "arm64")


class GateCasHardeningTest(unittest.TestCase):
    def test_gate_hanya_status_ok_tanpa_uncertain_stopped(self):
        for hasil_awal in (
                {"status": "macet", "clicked": False},
                {"status": "feedback", "clicked": False},
                {"status": "uncertain", "clicked": True},
                {"status": "ok", "clicked": False,
                 "uncertain": True},
                {"status": "ok", "clicked": False,
                 "stopped": True}):
            hasil = sb._finalize_contract(
                hasil_awal, holder_terverifikasi(), aksi=None)
            self.assertFalse(hasil["profile_requires_engine_cas"],
                             hasil_awal)
            self.assertFalse(hasil["profile_bind_allowed"])
            self.assertTrue(hasil["profile_returned_audit_only"])
            if hasil_awal.get("uncertain") or \
                    hasil_awal.get("stopped"):
                self.assertNotEqual(hasil["status"], "ok")

    def test_fingerprint_verified_ketat_satu_field_beda_gagal(self):
        for ubah_fp in (
                {"model": "Pixel 7"},
                {"platform_version": "13.0.0"},
                {"architecture": "x86"},
                {"viewport": "360x800"},
                {"ua_effective": "UA-lain"},
                {"touch": 0},
                {"coarse": False}):
            holder = holder_terverifikasi()
            holder["fingerprint"] = dict(holder["fingerprint"],
                                         **ubah_fp)
            hasil = sb._finalize_contract(
                {"status": "ok", "clicked": False}, holder,
                aksi=None)
            self.assertFalse(hasil["fingerprint_verified"],
                             ubah_fp)
            self.assertFalse(hasil["profile_requires_engine_cas"])

    def test_child_tidak_bisa_ganti_pin_parent(self):
        account, settings = buat_account()
        pin = sb._fingerprint_pin(account, settings, "profile123")
        device = {"width": pin["width"], "height": pin["height"],
                  "dpr": pin["dpr"], "sumber": pin["sumber"]}
        holder = {"ua_pin": pin["ua_pin"],
                  "fingerprint_pin": pin,
                  "device_pin": {k: device[k] for k in
                                 ("width", "height", "dpr")}}
        session = {"id": "session123", "profileId": "profile123",
                   "websocketUrl":
                       "wss://api.steel.dev/sessions/session123"}
        for kunci, nilai in (
                ("fingerprint_pin", dict(pin, model="Pixel 7")),
                ("device_pin", {"width": 360, "height": 800,
                                "dpr": 3.0}),
                ("ua_pin", "UA-lain")):
            holder_child = {kunci: nilai}
            with mock.patch.object(
                    sb, "_run_cdp_subprocess",
                    return_value={
                        "result": {"status": "ok"},
                        "holder": holder_child,
                        "exception": {},
                        "click_attempted": False}):
                hasil = sb._run_cdp_isolated(
                    session, account, settings,
                    "https://www.instagram.com/akun_satu/", None,
                    time.time() + 60, holder, pin, device,
                    account, lambda: "")
            self.assertIn("crash_error", hasil, kunci)
            self.assertIs(holder["fingerprint_pin"], pin)


class PatchOurs4Test(unittest.TestCase):
    """Regresi 6 perbaikan merge 09:11 (mock/static saja)."""

    def test_like_hostname_header_overlay_scope_unik_atomik(self):
        # seg/postCode hanya hostname IG persis https.
        self.assertIn("igHost(location.hostname)", sb._JS_VIS)
        self.assertIn("'www.instagram.com'", sb._JS_VIS)
        self.assertIn("u.username || u.password", sb._JS_VIS)
        # Scope header/article: overlay/header ancestor ditolak,
        # matched unik tetap wajib.
        page = FakePage(evaluate_result=2)
        self.assertIsNone(sb._scope(page, "header", "target",
                                    deadline=time.time() + 60))
        js_scope = page.evaluate_calls[0][0]
        for penanda in ("igHost(location.hostname)", "inOverlay(el)",
                        "el.closest('article,aside,nav,footer')",
                        "el.closest('header,aside,nav,footer')",
                        "matched.length !== 1"):
            self.assertIn(penanda, js_scope)
        # Action-bar: scope article unik persis satu + host link.
        scope = mock.Mock()
        scope.page = None
        scope.evaluate.return_value = {"like": 1, "unlike": 0}
        scope.locator.side_effect = [FakeLoc(1), FakeLoc(0)]
        sb._like_action_bar(scope, deadline=time.time() + 60,
                            target="ABC123")
        js_bar = scope.evaluate.call_args[0][0]
        for penanda in ("scopes.length !== 1", "scopes[0] !== e",
                        "hostPostLink(a, e, target)",
                        "e.closest('header,aside,nav,footer')",
                        "inOverlay(e)"):
            self.assertIn(penanda, js_bar)
        # Klik atomik: validasi likeIconOk + click satu evaluate.
        ikon = mock.Mock()
        ikon.page = None
        ikon.evaluate.return_value = {
            "ok": True, "clicked": True,
            "token": "0123456789abcdef-like-0"}
        self.assertTrue(sb._klik_like_atomik(
            ikon, "ABC123", deadline=time.time() + 60))
        js_klik = ikon.evaluate.call_args[0][0]
        self.assertIn("likeIconOk(e, arg[0], 'like')", js_klik)
        self.assertIn("klik.click()", js_klik)
        self.assertIn("scopes.length !== 1", js_klik)
        ikon.evaluate.return_value = {
            "ok": False, "clicked": False, "token": ""}
        self.assertFalse(sb._klik_like_atomik(
            ikon, "ABC123", deadline=time.time() + 60))

    def test_stop_control_channel_kooperatif_dan_snapshot_final(self):
        hasil_stopped = {
            "result": {"status": "macet", "stopped": True,
                       "clicked": False, "info": "stop"},
            "holder": {}, "exception": {}, "click_attempted": False}
        proc = FakeProc(output=json.dumps(hasil_stopped).encode()
                        + b"\n")
        cek = []
        stop_dup = []

        def popen(argv, **kwargs):
            # Pegang salinan read-end control channel untuk
            # membuktikan parent benar-benar menulis STOP.
            stop_dup.append(os.dup(kwargs["pass_fds"][0]))
            return proc

        def stop_check():
            cek.append(1)
            if len(cek) > 1:
                proc.returncode = 0
                try:
                    proc.stdout_write.close()
                except Exception:
                    pass
                return False
            return True

        with mock.patch.object(sb.subprocess, "Popen",
                               side_effect=popen):
            hasil = sb._run_cdp_subprocess(
                {}, time.time() + 60,
                stop_account={"_stop_check": stop_check},
                snapshot_check=lambda: "")
        self.assertNotIn("killed", hasil)
        self.assertEqual(hasil["control_stop_reason"], "stop")
        self.assertTrue(hasil["result"]["stopped"])
        os.set_blocking(stop_dup[0], False)
        self.assertIn(b"STOP", os.read(stop_dup[0], 64))
        os.close(stop_dup[0])
        proc.tutup_sisi_child()

        # Snapshot berubah sesudah output normal: hasil ditolak.
        proc = FakeProc(
            returncode=0,
            output=json.dumps({
                "result": {"status": "ok", "clicked": False},
                "holder": {}, "exception": {},
                "click_attempted": False}).encode() + b"\n")
        panggilan = []

        def snapshot_check():
            panggilan.append(1)
            return "" if len(panggilan) == 1 else "berubah"

        def killpg(pid, sig):
            if sig == 0:
                raise ProcessLookupError

        with mock.patch.object(sb.subprocess, "Popen",
                               return_value=proc), \
                mock.patch.object(sb.os, "killpg",
                                  side_effect=killpg):
            hasil = sb._run_cdp_subprocess(
                {}, time.time() + 60,
                snapshot_check=snapshot_check)
        self.assertTrue(hasil["killed"])
        self.assertIn("snapshot", hasil["kill_reason"])
        self.assertTrue(hasil["kill_confirmed"])
        proc.tutup_sisi_child()

    def test_kill_grup_cucu_dan_snapshot_live_identitas(self):
        # Leader mati tapi grup masih ada (cucu hidup): SIGKILL
        # grup wajib dikirim dan grup kosong dikonfirmasi.
        proc = FakeProc(returncode=-9)
        sinyal = []

        def killpg(pid, sig):
            sinyal.append(sig)
            if sig == 0 and sb.signal.SIGKILL in sinyal:
                raise ProcessLookupError

        with mock.patch.object(sb.os, "killpg", side_effect=killpg):
            self.assertTrue(sb._kill_process_group(
                proc, timeout_s=1.0))
        self.assertIn(sb.signal.SIGKILL, sinyal)
        proc.tutup_sisi_child()

        account, settings = buat_account()
        beku = sb._snapshot_allowlist(
            account, sb._SNAPSHOT_ACCOUNT_KEYS)
        for kunci, nilai in (("nama", "akun_lain"),
                             ("sessionid", "999%3Alain"),
                             ("proxy_salt", 99),
                             ("proxy_ip", "203.0.113.99")):
            live = dict(account, **{kunci: nilai})
            self.assertIn(kunci, sb._snapshot_error(
                beku, settings, live, settings))

    def test_finalize_holder_otoritatif_downgrade_uncertain_or(self):
        # Downgrade dulu + uncertain OR + gate terakhir.
        hasil = sb._finalize_contract(
            {"status": "ok", "clicked": False, "uncertain": True},
            holder_terverifikasi(), aksi=None)
        self.assertEqual(hasil["status"], "uncertain")
        self.assertTrue(hasil["uncertain"])
        self.assertFalse(hasil["profile_requires_engine_cas"])
        self.assertTrue(hasil["profile_returned_audit_only"])

        hasil = sb._finalize_contract(
            {"status": "ok", "clicked": True, "uncertain": True},
            holder_terverifikasi(), aksi="like")
        self.assertEqual(hasil["status"], "uncertain")
        self.assertTrue(hasil["uncertain"])
        self.assertFalse(hasil["profile_requires_engine_cas"])

        # d tidak bisa mengisi holder kosong (session/profile/
        # login/egress/UA/release/fingerprint dari d diabaikan).
        holder_kosong = holder_terverifikasi(
            session_id="", returned_profile_id="",
            login_verified=False, egress_verified=False,
            ua_match=False, release_ok=False, fingerprint={})
        hasil = sb._finalize_contract(
            {"status": "ok", "clicked": False,
             "session_id": "session123",
             "returned_profile_id": "newprofile123",
             "login_verified": True, "egress_verified": True,
             "egress_ip": "203.0.113.10", "egress_country": "ID",
             "ua_match": True, "ua_effective": "UA",
             "release_ok": True,
             "profile_requires_engine_cas": True},
            holder_kosong, aksi=None)
        self.assertEqual(hasil["status"], "macet")
        self.assertEqual(hasil["session_id"], "")
        self.assertEqual(hasil["returned_profile_id"], "")
        self.assertFalse(hasil["login_verified"])
        self.assertFalse(hasil["egress_verified"])
        self.assertFalse(hasil["ua_match"])
        self.assertFalse(hasil["release_ok"])
        self.assertFalse(hasil["profile_requires_engine_cas"])

        # Kandidat holder mendowngrade + menutup gate; kandidat
        # hanya di d tidak menimpa holder.
        hasil = sb._finalize_contract(
            {"status": "ok", "clicked": False},
            holder_terverifikasi(
                fingerprint_enrollment_candidate={"model": "X"}),
            aksi=None)
        self.assertEqual(hasil["status"], "macet")
        self.assertFalse(hasil["profile_requires_engine_cas"])
        hasil = sb._finalize_contract(
            {"status": "ok", "clicked": False,
             "fingerprint_enrollment_candidate": {"model": "X"}},
            holder_terverifikasi(), aksi=None)
        self.assertEqual(hasil["status"], "ok")
        self.assertIsNone(hasil["fingerprint_enrollment_candidate"])
        self.assertTrue(hasil["profile_requires_engine_cas"])

    def test_transport_spawn_gagal_bukan_orphan(self):
        account, settings = buat_account()
        with mock.patch.object(sb.subprocess, "Popen",
                               side_effect=OSError("spawn gagal")):
            with self.assertRaises(sb.SteelError) as cm:
                sb.create_session("key", account, settings)
        self.assertFalse(cm.exception.orphan_possible)
        self.assertFalse(cm.exception.release_unknown)
        self.assertFalse(cm.exception.steel_create_failed)
        with mock.patch.object(sb.subprocess, "Popen",
                               side_effect=OSError("spawn gagal")):
            ok, _credits, _status = sb._release_session_status(
                "key", "session123", timeout=5)
        self.assertFalse(ok)


class TransplantEgi0847Test(unittest.TestCase):
    """Transplantasi semantik 3 perubahan steel Egi 08:47."""

    def test_regex_proxy_socks_underscore(self):
        for teks in (
                "net::ERR_PROXY_CONNECTION_FAILED",
                "net::ERR_TUNNEL_CONNECTION_FAILED",
                "net::ERR_SOCKS_CONNECTION_FAILED",
                "The proxy server refused connection",
                "407 Proxy Authentication Required",
                "proxy connection timed out",
                "proxy_connection_failed",
                "socks handshake_failed",
                "socks5 connection failed"):
            self.assertTrue(sb._is_proxy_teks(teks), teks)
        for teks in (
                "net::ERR_NAME_NOT_RESOLVED",
                "net::ERR_CONNECTION_RESET",
                "net::ERR_TIMED_OUT",
                "caption soal proxy server favoritku",
                "proxy socks tunnel favoritku",
                "chrome-error://chromewebdata/"):
            self.assertFalse(sb._is_proxy_teks(teks), teks)

    def _page(self, state):
        class PageMain:
            def evaluate(self, _js):
                if isinstance(state, Exception):
                    raise state
                return state
        return PageMain()

    def test_blank_tri_state_ketat(self):
        # Evaluate gagal/bentuk rusak/main tak seen = None,
        # bukan blank (login wall tanpa main tidak retry).
        for state in (
                RuntimeError("evaluate gagal"), "bukan dict",
                {"main_vis": False, "teks": 0, "media": 0,
                 "tombol": 0, "spinner": False},
                {"main_vis": "false", "teks": 0, "media": 0,
                 "tombol": 0, "spinner": False},
                {"main_vis": True, "teks": "rusak", "media": 0,
                 "tombol": 0, "spinner": False},
                {"main_vis": True, "teks": -1, "media": 0,
                 "tombol": 0, "spinner": False},
                {"main_vis": True, "teks": 0.5, "media": 0,
                 "tombol": 0, "spinner": False},
                {"main_vis": True, "teks": True, "media": 0,
                 "tombol": 0, "spinner": False},
                {"main_vis": True, "teks": 0, "media": 0,
                 "tombol": 0, "spinner": "false"},
                {"main_vis": True, "teks": 0, "media": 0,
                 "tombol": 0}):
            self.assertIsNone(sb._is_blank(self._page(state)), state)
        self.assertTrue(sb._is_blank(self._page(
            {"main_vis": True, "teks": 0, "media": 0, "tombol": 0,
             "spinner": True})))
        self.assertTrue(sb._is_blank(self._page(
            {"main_vis": True, "teks": 5, "media": 0, "tombol": 0,
             "spinner": False})))
        self.assertFalse(sb._is_blank(self._page(
            {"main_vis": True, "teks": 100, "media": 0, "tombol": 0,
             "spinner": False})))
        self.assertFalse(sb._is_blank(self._page(
            {"main_vis": True, "teks": 0, "media": 1, "tombol": 0,
             "spinner": False})))

    def test_readback_kedua_sesudah_egress_sebelum_inject(self):
        import pathlib
        sumber = pathlib.Path(sb.__file__).read_text()
        fase = sumber[sumber.index("def _fase_cdp"):]
        egress = fase.index("_egress_dalam_session(")
        kedua = fase.index("ua_info2 = _ua_readback(")
        viewport2 = fase.index("_viewport_bukti_independen(",
                               kedua)
        snapshot2 = fase.index("err_snap = snapshot_berubah()",
                               viewport2)
        inject = fase.index("inject_ok = _inject_cookies(")
        self.assertLess(egress, kedua)
        self.assertLess(kedua, viewport2)
        self.assertLess(viewport2, snapshot2)
        self.assertLess(snapshot2, inject)
        # Blank None di semua callsite jadi evaluate_error,
        # bukan blank_render/proxy retry.
        self.assertIn("_blank_awal is None", fase)
        self.assertIn("_blank_dismiss is None", fase)
        self.assertIn("_blank_akhir is None", fase)


if __name__ == "__main__":
    unittest.main()

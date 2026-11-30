import importlib.util
import io
import json
import os
import struct
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

MODULE_PATH = Path(__file__).resolve().parents[1] / "sentry-viewer.py"
SPEC = importlib.util.spec_from_file_location("sentry_viewer_security", MODULE_PATH)
viewer = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(viewer)


class OtaManifestTrustTests(unittest.TestCase):
    def test_newer_manifest_requires_signature(self):
        raw = json.dumps({"version": "9.9.9", "notes": ["evil"]}).encode()
        ok, why = viewer._ota_manifest_trust(raw)
        self.assertFalse(ok)
        self.assertIn("签名", why)

    def test_old_unsigned_manifest_allowed_for_display(self):
        raw = json.dumps({"version": "0.0.1", "notes": []}).encode()
        ok, why = viewer._ota_manifest_trust(raw)
        self.assertTrue(ok, why)

    def test_repo_manifest_signature_verifies(self):
        # 发布前脚本会签名 version.json; 这个断言防止忘了签名/签名规则不一致
        raw = (Path(__file__).resolve().parents[1] / "version.json").read_bytes()
        ok, why = viewer._ota_manifest_trust(raw)
        self.assertTrue(ok, why)

    def test_other_series_manifest_rejected(self):
        # 3A 与 SY910 分仓后, 镜像里残留的另一机型清单必须被拦掉
        raw = (Path(__file__).resolve().parents[1] / "version.json").read_bytes()
        j = json.loads(raw)
        j["series"] = "sy910"
        with patch.object(viewer, "_ota_verify_sig", return_value=True):
            ok, why = viewer._ota_manifest_trust(json.dumps(j, ensure_ascii=False).encode())
        self.assertFalse(ok)
        self.assertIn("其它机型", why)

    def test_missing_series_not_update_source(self):
        # 分仓前的老清单没有 series, 不能再当作"最新版"来源
        raw = json.dumps({"version": "9.9.9", "notes": ["legacy"]}).encode()
        with patch.object(viewer, "_ota_verify_sig", return_value=True):
            ok, why = viewer._ota_manifest_trust(
                json.dumps({"version": "9.9.9", "sig": "x" * 88}).encode())
        self.assertFalse(ok)
        self.assertIn("机型标识", why)

    def test_tampered_signed_manifest_rejected(self):
        raw = (Path(__file__).resolve().parents[1] / "version.json").read_bytes()
        j = json.loads(raw)
        j["notes"] = ["tampered"]
        raw2 = json.dumps(j, ensure_ascii=False).encode()
        ok, _why = viewer._ota_manifest_trust(raw2)
        self.assertFalse(ok)


class CustomDirPathTests(unittest.TestCase):
    def test_settings_and_auth_share_runtime_dir(self):
        # 默认安装/自定义安装都必须让 auth.conf 与 settings.json 同目录;
        # 否则 --dir 安装会静默关掉认证或读不到设置。
        self.assertEqual(os.path.dirname(viewer.SETTINGS_FILE), os.path.dirname(viewer.AUTH_FILE))
        self.assertEqual(os.path.dirname(viewer.NOTIFY_CONF), os.path.dirname(viewer.AUTH_FILE))
        self.assertEqual(os.path.dirname(viewer.OTA_BACKUP), os.path.dirname(viewer.AUTH_FILE))

    def test_custom_dir_import_uses_tsf_dir(self):
        # 真实 --dir 场景: 用子进程设 TSF_DIR 后导入, 所有状态路径必须落在该目录
        with tempfile.TemporaryDirectory() as td:
            env = os.environ.copy()
            env["TSF_DIR"] = td
            for k in ("TSF_SETTINGS", "TSF_AUTH_FILE", "TSF_NOTIFY_CONF", "TSF_OTA_BACKUP"):
                env.pop(k, None)
            code = ("import importlib.util,json,sys;"
                    "s=importlib.util.spec_from_file_location('v', %r);"
                    "m=importlib.util.module_from_spec(s);s.loader.exec_module(m);"
                    "print(json.dumps({'settings':m.SETTINGS_FILE,'auth':m.AUTH_FILE,"
                    "'notify':m.NOTIFY_CONF,'ota':m.OTA_BACKUP}))"
                    % str(MODULE_PATH))
            r = subprocess.run([sys.executable, "-c", code], env=env,
                               capture_output=True, text=True, timeout=60)
            self.assertEqual(r.returncode, 0, r.stderr[-300:])
            d = json.loads(r.stdout.strip().splitlines()[-1])
            self.assertEqual(os.path.dirname(d["settings"]), td)
            self.assertEqual(os.path.dirname(d["auth"]), td)
            self.assertEqual(os.path.dirname(d["notify"]), td)
            self.assertEqual(os.path.dirname(d["ota"]), td)


class SidecarRollbackTests(unittest.TestCase):
    def test_rollback_restores_script_and_removes_state(self):
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            (td / "tesla-gadget.sh").write_text("NEW")
            bk = td / "backup-sidecar-3.2.44"
            bk.mkdir()
            (bk / "tesla-gadget.sh").write_text("OLD")
            state = td / "ota-sidecar-state.json"
            state.write_text(json.dumps({"version": "3.2.44", "dir": str(bk),
                                         "files": ["tesla-gadget.sh"]}))
            with patch.object(viewer, "RUNTIME_DIR", str(td)), \
                    patch.object(viewer, "OTA_SIDECAR_STATE", str(state)):
                restored = viewer._ota_sidecar_rollback()
            self.assertEqual(restored, ["tesla-gadget.sh"])
            self.assertEqual((td / "tesla-gadget.sh").read_text(), "OLD")
            self.assertFalse(state.exists())


class ArchiveWatermarkFallbackTests(unittest.TestCase):
    def test_separate_disk_uses_physical_capacity_and_deletes(self):
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            base = td / "SentryClips" / "2026-11-20_10-00-00"
            base.mkdir(parents=True)
            (base / "clip.mp4").write_bytes(b"x")
            old = time.time() - 7200
            os.utime(base / "clip.mp4", (old, old))
            os.utime(base, (old, old))
            with patch.object(viewer, "ARCHIVE", str(td)), \
                    patch.object(viewer, "_archive_capacity", return_value=(1000, 950, True)), \
                    patch.object(viewer, "archive_low_water_pct", return_value=10), \
                    patch.object(viewer, "_archive_quota", return_value=0), \
                    patch.object(viewer, "_invalidate_storage_caches"), \
                    patch.object(viewer, "preview_cleanup"), \
                    patch.object(viewer, "thumb_cleanup"):
                n = viewer.roll_archive_capacity()
            self.assertGreaterEqual(n, 1)
            self.assertFalse(base.exists())


class FeishuTokenResetTests(unittest.TestCase):
    def test_saving_new_app_credentials_drops_cached_token(self):
        with tempfile.TemporaryDirectory() as td:
            conf = Path(td) / "notify.json"
            conf.write_text(json.dumps({"app_id": "old", "app_secret": "oldsecret"}))
            with patch.object(viewer, "NOTIFY_CONF", str(conf)):
                viewer._TOK.update({"v": "cached", "exp": time.time() + 9999, "app": "old\0oldsecret"})
                viewer.notify_save({"app_id": "new", "app_secret": "newsecret"})
                self.assertEqual(viewer._TOK["v"], "")
                self.assertEqual(viewer._TOK["exp"], 0)


class LoginNextTests(unittest.TestCase):
    def test_crlf_and_protocol_relative_rejected(self):
        self.assertEqual(viewer.Handler._safe_next(None, "/ok\r\nSet-Cookie: x"), "/")
        self.assertEqual(viewer.Handler._safe_next(None, "//evil"), "/")
        self.assertEqual(viewer.Handler._safe_next(None, "https://evil"), "/")
        self.assertEqual(viewer.Handler._safe_next(None, "/a?b=1"), "/a?b=1")


class LoginNoticeTests(unittest.TestCase):
    def _conf(self, td, **kw):
        path = Path(td) / "notify.json"
        base = {"enabled": True, "app_enabled": True, "app_token": "tok",
                "app_id": "cli_test", "app_secret": "secret", "receive_id": "ou_test",
                "login_notify": True, "public_url": "https://example.test"}
        base.update(kw)
        path.write_text(json.dumps(base, ensure_ascii=False))
        return str(path)

    def test_default_is_enabled(self):
        with patch.object(viewer, "NOTIFY_CONF", "/nonexistent/notify.json"):
            self.assertTrue(viewer.notify_conf()["login_notify"])

    def test_login_writes_app_queue_and_feishu_card(self):
        with tempfile.TemporaryDirectory() as td:
            conf = self._conf(td)
            q = Path(td) / "app-notifications.json"
            with patch.object(viewer, "NOTIFY_CONF", conf), \
                    patch.object(viewer, "APP_QUEUE_FILE", str(q)), \
                    patch.object(viewer, "_feishu_send_dm", return_value=True) as dm:
                self.assertTrue(viewer._login_notice_send("1.2.3.4", "Mozilla/5.0 (iPhone)"))
                dm.assert_called_once()
            events = json.loads(q.read_text())["events"]
            self.assertEqual(events[0]["kind"], "login")
            self.assertEqual(events[0]["title"], "🔐 TSL哨兵云登录提醒")
            self.assertIn("1.2.3.4", events[0]["body"])

    def test_disabled_skips_both_channels(self):
        with tempfile.TemporaryDirectory() as td:
            conf = self._conf(td, login_notify=False)
            q = Path(td) / "app-notifications.json"
            with patch.object(viewer, "NOTIFY_CONF", conf), \
                    patch.object(viewer, "APP_QUEUE_FILE", str(q)), \
                    patch.object(viewer, "_feishu_send_dm", return_value=True) as dm:
                self.assertFalse(viewer._login_notice_send("1.2.3.4", "Mozilla/5.0 (iPhone)"))
                dm.assert_not_called()
            self.assertFalse(q.exists())


class ExportJobIdTests(unittest.TestCase):
    def test_traversal_chars_removed(self):
        jid = viewer._job_component("../../etc/passwd")
        self.assertNotIn("/", jid)
        self.assertNotIn("\\", jid)
        self.assertNotIn("..", jid)
        self.assertEqual(viewer._job_component("a/b"), "a_b")


class LoginFailureMapTests(unittest.TestCase):
    def setUp(self):
        viewer.FAILS.clear()

    def tearDown(self):
        viewer.FAILS.clear()

    def test_read_check_does_not_insert(self):
        self.assertFalse(viewer.fail_check("1.2.3.4", False))
        self.assertNotIn("1.2.3.4", viewer.FAILS)

    def test_eight_failures_lock_without_unbounded_entries(self):
        ip = "5.6.7.8"
        for i in range(7):
            self.assertFalse(viewer.fail_check(ip, True), i)
        self.assertTrue(viewer.fail_check(ip, True))
        self.assertTrue(viewer.fail_check(ip, False))
        self.assertEqual(len(viewer.FAILS), 1)

    def test_many_ips_do_not_grow_table_past_cap(self):
        with patch.object(viewer, "FAIL_MAX", 8):
            for i in range(40):
                viewer.fail_check("10.0.0.%d" % i, True)
        self.assertLessEqual(len(viewer.FAILS), 8)


class ReclaimJournalTests(unittest.TestCase):
    def test_recover_restores_original_bytes(self):
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            img = td / "teslacam.img"
            img.write_bytes(b"NEW0" + b"unchanged")
            journal = td / "teslacam.img.reclaim-journal"
            writes = [(0, b"ORIG", b"NEW0")]
            with patch.object(viewer, "IMG", str(img)), \
                    patch.object(viewer, "RECLAIM_JOURNAL", str(journal)):
                viewer._reclaim_journal_write(writes)
                self.assertTrue(journal.exists())
                self.assertTrue(viewer._reclaim_recover())
            self.assertEqual(img.read_bytes()[:4], b"ORIG")
            self.assertFalse(journal.exists())

    def test_truncated_journal_is_not_applied(self):
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            img = td / "teslacam.img"
            img.write_bytes(b"NEW0")
            journal = td / "teslacam.img.reclaim-journal"
            journal.write_bytes(b"TSRJ" + struct.pack("<I", 100))  # 头不完整
            with patch.object(viewer, "IMG", str(img)), \
                    patch.object(viewer, "RECLAIM_JOURNAL", str(journal)):
                self.assertFalse(viewer._reclaim_recover())
            self.assertEqual(img.read_bytes(), b"NEW0")


class UpdateWindowGateTests(unittest.TestCase):
    def test_usb_sync_blocks_auto_update(self):
        with patch.object(viewer, "MEDIA_ACTIVE", [0]), \
                patch.object(viewer, "car_active_for_background", return_value=False), \
                patch.object(viewer, "usb_sync_busy", return_value=True), \
                patch.object(viewer, "STITCH_JOBS", {}):
            self.assertFalse(viewer._update_window_ok())

    def test_pending_network_rollback_blocks_auto_update(self):
        with patch.object(viewer, "MEDIA_ACTIVE", [0]), \
                patch.object(viewer, "car_active_for_background", return_value=False), \
                patch.object(viewer, "usb_sync_busy", return_value=False), \
                patch.object(viewer, "_net_roll_read", return_value={"config": "network: {}\n"}), \
                patch.object(viewer, "STITCH_JOBS", {}):
            self.assertFalse(viewer._update_window_ok())


class NetRollStateTests(unittest.TestCase):
    def test_state_roundtrip_and_clear(self):
        with tempfile.TemporaryDirectory() as td:
            state = Path(td) / "net-rollback.json"
            with patch.object(viewer, "NET_ROLL_STATE", str(state)):
                viewer._net_roll_save("network: {}\n", time.time() + 90)
                st = viewer._net_roll_read()
                self.assertEqual(st["config"], "network: {}\n")
                viewer._net_roll_clear()
                self.assertIsNone(viewer._net_roll_read())


class UploadCapTests(unittest.TestCase):
    def test_small_route_rejects_big_body_before_read(self):
        h = object.__new__(viewer.Handler)
        h.headers = {"Content-Type": "multipart/form-data; boundary=x",
                     "Content-Length": str(4 * 1024 * 1024)}
        h.rfile = None                       # 超限时不应读 body
        self.assertEqual(h._read_upload(3 * 1024 * 1024)[0], "TOOBIG")


class AppNotificationQueueTests(unittest.TestCase):
    def test_queue_dedup_poll_and_ack(self):
        with tempfile.TemporaryDirectory() as td:
            qf = Path(td) / "app-notifications.json"
            with patch.object(viewer, "APP_QUEUE_FILE", str(qf)), \
                    patch.object(viewer, "notify_conf",
                                 return_value={"app_enabled": True, "app_token": "tok"}):
                self.assertTrue(viewer.app_enqueue_test())
                self.assertTrue(viewer.app_enqueue_test())   # 同一秒同一 key 去重
                out = viewer.app_notifications(0)
                self.assertEqual(len(out["events"]), 1)
                eid = out["events"][0]["id"]
                self.assertEqual(viewer.app_ack([eid]), 1)
                self.assertEqual(viewer.app_notifications(0)["pending"], 0)

    def test_enable_generates_token(self):
        with tempfile.TemporaryDirectory() as td:
            conf = Path(td) / "notify.json"
            with patch.object(viewer, "NOTIFY_CONF", str(conf)):
                viewer.notify_save({"app_enabled": True})
                j = json.loads(conf.read_text(encoding="utf-8"))
                self.assertTrue(j["app_token"])
                self.assertGreaterEqual(len(j["app_token"]), 20)

    def test_scan_enqueues_recent_sentry_event(self):
        with tempfile.TemporaryDirectory() as td:
            archive = Path(td) / "archive"
            ev = archive / "SentryClips" / time.strftime("%Y-%m-%d_%H-%M-%S")
            ev.mkdir(parents=True)
            (ev / "event.json").write_text(json.dumps({
                "reason": "sentry_aware_object_detection", "camera": "0",
                "timestamp": time.strftime("%Y-%m-%dT%H:%M:%S"),
                "city": "示例市", "street": "示例路"}), encoding="utf-8")
            (ev / "front.mp4").write_bytes(b"x")
            old = time.time() - 30
            os.utime(ev / "front.mp4", (old, old))
            os.utime(ev / "event.json", (old, old))
            state = Path(td) / "app-state.json"
            state.write_text(json.dumps({"init": 1, "seen": {}}), encoding="utf-8")
            with patch.object(viewer, "ARCHIVE", str(archive)), \
                 patch.object(viewer, "APP_QUEUE_FILE", str(Path(td) / "q.json")), \
                 patch.object(viewer, "APP_STATE_FILE", str(state)), \
                 patch.object(viewer, "_archive_event_pending", return_value=False), \
                 patch.object(viewer, "notify_conf",
                              return_value={"app_enabled": True, "app_token": "tok",
                                            "delay": 20, "saved": False}):
                self.assertEqual(viewer.app_scan(), 1)
                out = viewer.app_notifications(0)
                self.assertEqual(len(out["events"]), 1)
                self.assertIn("哨兵", out["events"][0]["title"])
                self.assertIn("示例市", out["events"][0]["body"])

    def test_webtoapp_poll_returns_bare_array_and_dequeues(self):
        with tempfile.TemporaryDirectory() as td:
            qf = Path(td) / "app-notifications.json"
            qf.write_text(json.dumps({"next_id": 7, "events": [
                {"id": 1, "ts": int(time.time()), "title": "A", "body": "a", "url": "/?ev=A"},
                {"id": 2, "ts": int(time.time()), "title": "B", "body": "b", "url": "/?ev=B"},
                {"id": 3, "ts": int(time.time()), "title": "C", "body": "c", "url": "/?ev=C"},
                {"id": 4, "ts": int(time.time()), "title": "D", "body": "d", "url": "/?ev=D"},
                {"id": 5, "ts": int(time.time()), "title": "E", "body": "e", "url": "/?ev=E"},
                {"id": 6, "ts": int(time.time()), "title": "F", "body": "f", "url": "/?ev=F"},
            ]}, ensure_ascii=False), encoding="utf-8")
            with patch.object(viewer, "APP_QUEUE_FILE", str(qf)):
                items, latest, pending = viewer.app_poll_webtoapp()
                self.assertEqual(len(items), 5)
                self.assertEqual([i["title"] for i in items], ["A", "B", "C", "D", "E"])
                self.assertEqual(pending, 1)
                self.assertEqual(latest, 6)
                self.assertIn("url", items[0])
                # 第二次只剩 F
                items2, _, pending2 = viewer.app_poll_webtoapp()
                self.assertEqual([i["title"] for i in items2], ["F"])
                self.assertEqual(pending2, 0)
                # peek 不取走
                with patch.object(viewer, "APP_QUEUE_FILE", str(qf)):
                    qf.write_text(json.dumps({"next_id": 2, "events": [
                        {"id": 1, "ts": int(time.time()), "title": "P", "body": "p", "url": ""}]}), encoding="utf-8")
                    items3, _, pending3 = viewer.app_poll_webtoapp(peek=True)
                    self.assertEqual([i["title"] for i in items3], ["P"])
                    self.assertEqual(pending3, 1)

    def test_token_compare_rejects_wrong_value(self):
        h = object.__new__(viewer.Handler)
        with patch.object(viewer, "notify_conf",
                          return_value={"app_enabled": True, "app_token": "secret-token"}):
            self.assertTrue(h._app_token_ok("secret-token"))
            self.assertFalse(h._app_token_ok("wrong"))
            self.assertFalse(h._app_token_ok(""))


class PwaManifestTests(unittest.TestCase):
    def test_manifest_has_install_icons_and_name(self):
        m = viewer.pwa_manifest()
        self.assertEqual(m["name"], "TSL哨兵云")
        self.assertEqual(m["short_name"], "哨兵云")
        self.assertEqual(m["start_url"], "/")
        self.assertEqual(m["display"], "standalone")
        self.assertIn("theme_color", m)
        sizes = {i["sizes"] for i in m["icons"]}
        self.assertTrue({"192x192", "512x512"}.issubset(sizes))
        for icon in m["icons"]:
            self.assertTrue(icon["src"].startswith("/icon-"))
            self.assertEqual(icon["type"], "image/png")

    def test_icon_is_png_with_requested_dimensions(self):
        for size in (192, 512):
            data, ctype = viewer.pwa_icon_bytes(size)
            self.assertEqual(ctype, "image/png")
            self.assertTrue(data.startswith(b"\x89PNG\r\n\x1a\n"))
            # PNG IHDR: width/height at bytes 16..24
            width, height = struct.unpack(">II", data[16:24])
            self.assertEqual((width, height), (size, size))

    def test_login_and_main_pages_declare_pwa(self):
        for page in (viewer.LOGIN_HTML, viewer.HTML):
            for token in ('rel="manifest" href="/manifest.webmanifest"',
                          'rel="apple-touch-icon"', 'name="theme-color"',
                          "navigator.serviceWorker.register('/sw.js')"):
                self.assertIn(token, page)
        self.assertIn("application/manifest+json", Path(__file__).resolve().parents[1].joinpath("sentry-viewer.py").read_text())


class AppWebSocketTests(unittest.TestCase):
    def test_tokenless_private_client_accepts_tailscale_cgnat(self):
        self.assertTrue(viewer._app_ws_private_client("100.64.0.10"))
        self.assertTrue(viewer._app_ws_private_client("100.127.255.1"))
        self.assertTrue(viewer._app_ws_private_client("192.168.1.10"))
        self.assertTrue(viewer._app_ws_private_client("127.0.0.1"))
        self.assertFalse(viewer._app_ws_private_client("8.8.8.8"))

    def test_server_frame_and_masked_client_roundtrip(self):
        payload = b"hello"
        frame = viewer._ws_frame(0x1, payload)
        self.assertEqual(frame[:2], b"\x81\x05")
        # 模拟客户端掩码帧: FIN=1, opcode=1, mask=1, len=5
        mask = b"abcd"
        masked = bytes([0x81, 0x80 | len(payload)]) + mask + bytes(
            v ^ mask[i & 3] for i, v in enumerate(payload))
        opcode, got = viewer._ws_read_frame(io.BytesIO(masked))
        self.assertEqual((opcode, got), (0x1, payload))

    def test_extended_lengths(self):
        self.assertEqual(viewer._ws_frame(0x1, b"x" * 126)[:4],
                         b"\x81\x7e\x00\x7e")
        self.assertEqual(viewer._ws_frame(0x1, b"x" * 70000)[1:2], b"\x7f")

    def test_live_websocket_delivery_dequeues(self):
        class FakeClient:
            def __init__(self):
                self.items = []
            def send_json(self, item):
                self.items.append(item)
                return True
        c = FakeClient()
        with tempfile.TemporaryDirectory() as td:
            qf = Path(td) / "app-notifications.json"
            with patch.object(viewer, "APP_QUEUE_FILE", str(qf)), \
                    patch.object(viewer, "notify_conf",
                                 return_value={"app_enabled": True, "app_token": "tok"}), \
                    patch.object(viewer, "_APP_WS_CLIENTS", {c}):
                self.assertTrue(viewer.app_enqueue_test())
                self.assertEqual(len(c.items), 1)
                self.assertEqual(viewer._appq_stats()["pending"], 0)


class OtaCheckStaleTests(unittest.TestCase):
    def test_older_mirror_version_is_not_shown_as_latest(self):
        remote = {"version": "3.2.43", "date": "2026-11-27",
                  "notes": ["old mirror"], "_base": "https://gcore.jsdelivr.net"}
        local = {"version": "3.2.46", "date": "2026-11-28", "notes": ["本机已安装 v3.2.46 的更新说明"]}
        with patch.object(viewer, "APP_VERSION", "3.2.46"), \
                patch.object(viewer, "ota_latest", return_value=remote), \
                patch.object(viewer, "_local_manifest", return_value=local), \
                patch.object(viewer, "load_settings", return_value={"auto_update": True}), \
                patch.object(viewer, "_ota_channel", return_value="beta"):
            out = viewer.ota_check(True)
        self.assertEqual(out["latest"], "3.2.46")
        self.assertEqual(out["remote_latest"], "3.2.43")
        self.assertEqual(out["has_update"], False)
        self.assertEqual(out["notes"], local["notes"])
        self.assertEqual(out["notes_source"], "local")

    def test_stable_channel_does_not_call_beta_build_stable_latest(self):
        remote = {"version": "3.2.17", "date": "2026-11-27",
                  "notes": ["stable"], "_base": "https://gcore.jsdelivr.net"}
        local = {"version": "3.2.48", "date": "2026-11-28", "notes": ["beta build"]}
        with patch.object(viewer, "APP_VERSION", "3.2.48"), \
                patch.object(viewer, "ota_latest", return_value=remote), \
                patch.object(viewer, "_local_manifest", return_value=local), \
                patch.object(viewer, "load_settings", return_value={"auto_update": True}), \
                patch.object(viewer, "_ota_channel", return_value="stable"):
            out = viewer.ota_check(True)
        self.assertEqual(out["latest"], "3.2.17")
        self.assertEqual(out["remote_latest"], "3.2.17")
        self.assertEqual(out["has_update"], False)
        self.assertEqual(out["channel_mismatch"], True)
        self.assertIn("测试版构建", out["notes"][0])


if __name__ == "__main__":
    unittest.main()

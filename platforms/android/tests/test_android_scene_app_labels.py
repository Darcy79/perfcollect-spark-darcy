import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from platforms.android.android_web_services import attach_android_services


WECHAT = "com.tencent.mm"
SCAN = ["pm", "list", "packages", "-3", "-f"]


class AndroidSceneAppLabelsTests(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.cache = Path(folder.name) / "labels.json"
        self.adb = Mock(serial="fixture:5555")
        self.server = Mock()
        self.services = attach_android_services(self.server, self.adb)
        self.services.apps.cache_path = str(self.cache)
        self.list_apps = self.server.attach_device_services.call_args.kwargs["applications"]

    def set_packages(self, *packages):
        self.adb.shell.return_value = "\n".join(
            f"package:/data/app/{package}/base.apk={package}" for package in packages)

    def write_cache(self, labels):
        content = json.dumps({self.adb.serial: labels}, indent=2).encode("utf-8")
        self.cache.write_bytes(content)
        return content

    def assert_wechat_label(self, result):
        [wechat] = [app for app in result["apps"] if app["pkg"] == WECHAT]
        self.assertEqual(wechat, {
            "pkg": WECHAT, "label": "微信", "label_source": "application_scene"})

    def test_installed_wechat_uses_scene_label_without_a_cache_or_background_query(self):
        self.set_packages(WECHAT)
        result = self.list_apps()
        self.assert_wechat_label(result)
        self.assertFalse(result["resolving"])
        self.adb.shell.assert_called_once_with(SCAN)
        self.assertFalse(self.cache.exists())

    def test_expired_negative_wechat_cache_cannot_queue_even_an_explicit_retry(self):
        self.set_packages("aaa.example", WECHAT)
        original = self.write_cache({
            WECHAT: {"fail": True, "ts": 0, "reason": "base_apk_label_unavailable"},
            "aaa.example": "First app",
        })
        result = self.list_apps(force=True, retry_failed=True)
        self.assert_wechat_label(result)
        self.assertEqual(result["failed_label_retry"], {
            "accepted": False, "count": 0, "reason": "no_failed_labels"})
        self.assertEqual(result["apps"][0], {"pkg": "aaa.example", "label": "First app"})
        self.assertFalse(result["resolving"])
        self.assertEqual(self.cache.read_bytes(), original)
        self.adb.shell.assert_called_once_with(SCAN)

    def test_scene_label_overrides_english_cache_without_changing_scan_order(self):
        self.set_packages("aaa.example", "zzz.example", WECHAT)
        original = self.write_cache({
            WECHAT: {"label": "WeChat", "source": "aapt"},
            "aaa.example": "First app",
            "zzz.example": "Last app",
        })
        result = self.list_apps()
        self.assert_wechat_label(result)
        self.assertEqual([app["pkg"] for app in result["apps"]], ["aaa.example", WECHAT, "zzz.example"])
        self.assertEqual(self.cache.read_bytes(), original)
        self.adb.shell.assert_called_once_with(SCAN)

    def test_absent_wechat_is_not_injected_and_lookalike_uses_regular_cache(self):
        clone = WECHAT + ".clone"
        self.set_packages("aaa.example", clone)
        original = self.write_cache({
            WECHAT: "WeChat",
            "aaa.example": "First app",
            clone: "Clone",
        })
        self.assertEqual(self.list_apps()["apps"], [
            {"pkg": "aaa.example", "label": "First app"},
            {"pkg": clone, "label": "Clone"},
        ])
        self.assertEqual(self.cache.read_bytes(), original)

    def test_other_labels_are_still_queued_with_their_normal_retry_behavior(self):
        self.set_packages(WECHAT, "aaa.example", "zzz.example")
        original = self.write_cache({
            WECHAT: {"fail": True, "ts": 0},
            "aaa.example": {"fail": True, "ts": 0},
        })
        with patch("platforms.android.android_applications.threading.Thread") as thread:
            result = self.list_apps(retry_failed=True)
        self.assert_wechat_label(result)
        self.assertEqual(result["failed_label_retry"], {
            "accepted": True, "count": 1, "reason": "started"})
        args = thread.call_args.kwargs["args"]
        self.assertEqual(args[1], [
            ("aaa.example", "/data/app/aaa.example/base.apk"),
            ("zzz.example", "/data/app/zzz.example/base.apk"),
        ])
        self.assertEqual(args[-1], frozenset({"aaa.example"}))
        self.assertEqual(self.cache.read_bytes(), original)

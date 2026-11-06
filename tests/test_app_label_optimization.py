"""Label encoding/localization regressions, isolated from production cache."""
import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "collector"))
from android_applications import AndroidApplications
from android_queries import AndroidQueries


class TestAppLabelOptimization(unittest.TestCase):
    def test_chinese_is_preferred_even_after_generic(self):
        adb = Mock()
        adb.shell.return_value = ("application-label:'Game'\napplication-label-zh:'游戏'\n"
                                  "application-label-zh-CN:'简体游戏'\n")
        self.assertEqual(AndroidQueries().aapt_label(adb, "aapt", "base.apk"), "简体游戏")
        self.assertEqual(adb.shell.call_count, 1)

    def test_generic_and_application_fallback(self):
        for text, expected in (("application-label:'Game'", "Game"),
                               ("application: label='Legacy' icon='x'", "Legacy"),
                               ("application-label-zh-CN:''\napplication-label:'Game'", "Game"),
                               ("application-label-fr:'Jeu'", None),
                               ("application-label-zh_Hans:'中文'", "中文")):
            adb = Mock()
            adb.shell.return_value = text
            self.assertEqual(AndroidQueries().aapt_label(adb, "aapt", "base.apk"), expected)

    def test_badging_error_still_falls_back(self):
        adb = Mock()
        adb.shell.side_effect = RuntimeError("offline")
        self.assertIsNone(AndroidQueries().aapt_label(adb, "aapt", "base.apk"))

    def test_compact_encoding_preserves_old_devices_negative_cache_and_unicode(self):
        with tempfile.TemporaryDirectory() as td:
            path = os.path.join(td, "labels.json")
            original = {"other": {"a": "旧格式名称"}, "device": {"bad": {"fail": True, "ts": 1}}}
            with open(path, "w", encoding="utf-8") as f:
                json.dump(original, f)
            service = AndroidApplications(lambda: None, lambda: None, path)
            service._save_app_label("device", "中文包", {"label": "游戏🎮", "ts": 2})
            with open(path, encoding="utf-8") as f:
                result = json.load(f)
            self.assertEqual(result["other"], original["other"])
            self.assertEqual(result["device"]["bad"], original["device"]["bad"])
            self.assertEqual(service._load_app_labels("device")["中文包"]["label"], "游戏🎮")

    def test_atomic_replace_failure_preserves_old_file(self):
        with tempfile.TemporaryDirectory() as td:
            path = os.path.join(td, "labels.json")
            original = b'{"device":{"old":"previous"}}'
            with open(path, "wb") as f:
                f.write(original)
            service = AndroidApplications(lambda: None, lambda: None, path)
            with patch("android_applications.os.replace", side_effect=OSError("locked")), contextlib.redirect_stdout(io.StringIO()):
                service._save_app_label("device", "new", {"label": "new"})
            with open(path, "rb") as f:
                self.assertEqual(f.read(), original)


if __name__ == "__main__":
    unittest.main()

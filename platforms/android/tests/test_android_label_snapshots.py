import builtins
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from platforms.android import android_applications


class AndroidLabelSnapshotsTests(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "labels.json"
        self.adb = SimpleNamespace(serial="device")
        self.queries = Mock()
        self.apps = android_applications.AndroidApplications(
            lambda: self.adb, lambda: self.queries, self.path)

    def write(self, path, name):
        path.write_text(json.dumps({"device": {"game": name}}), encoding="utf-8")

    def label(self, service=None):
        service = service or self.apps
        return service._load_app_labels("device").get("game", {}).get("label")

    def test_hot_polling_reuses_the_decode_and_worker_also_uses_the_snapshot(self):
        self.write(self.path, "Old")
        self.queries.find_aapt.return_value = None
        self.queries.scan_apps.return_value = ([{"pkg": "game", "apk": "/game.apk"}], None)
        with patch.object(android_applications, "open", wraps=builtins.open, create=True) as opened:
            for _ in range(20):
                self.assertEqual(self.apps.list_device_apps()["apps"][0]["label"], "Old")
            self.apps._resolve_labels_async("device", [("game", "/game.apk")])
        self.assertEqual(opened.call_count, 1)
        self.queries.apk_label.assert_not_called()

    def test_in_place_and_same_size_same_mtime_replacement_are_visible(self):
        self.write(self.path, "AAA")
        self.assertEqual(self.label(), "AAA")
        original = self.path.stat()
        self.write(self.path, "BBB")
        os.utime(self.path, ns=(original.st_atime_ns, original.st_mtime_ns + 1_000_000_000))
        self.assertEqual(self.label(), "BBB")
        edited = self.path.stat()
        replacement = self.path.with_suffix(".new")
        self.write(replacement, "CCC")
        os.utime(replacement, ns=(edited.st_atime_ns, edited.st_mtime_ns))
        os.replace(replacement, self.path)
        self.assertEqual(self.path.stat().st_size, edited.st_size)
        self.assertEqual(self.path.stat().st_mtime_ns, edited.st_mtime_ns)
        self.assertEqual(self.label(), "CCC")

    def test_same_metadata_has_a_bounded_revalidation_interval(self):
        self.write(self.path, "Before")
        with patch.object(android_applications, "_file_version", return_value=("same",)), \
                patch.object(android_applications.time, "monotonic", return_value=0) as clock:
            self.assertEqual(self.label(), "Before")
            self.write(self.path, "After!")
            clock.return_value = 14
            self.assertEqual(self.label(), "Before")
            clock.return_value = 15
            self.assertEqual(self.label(), "After!")

    def test_path_switch_during_a_busy_writer_uses_no_other_path_snapshot(self):
        self.write(self.path, "Old path")
        self.assertEqual(self.label(), "Old path")
        other = self.path.with_name("other.json")
        self.write(other, "New path")
        old_path = str(self.path)
        self.apps.cache_path = other
        with self.apps._labels_file_lock:
            self.assertIsNone(self.label())
        self.assertEqual(self.label(), "New path")
        self.apps._resolve_labels_async("device", [("other.app", "/other.apk")], cache_path=old_path)
        self.queries.find_aapt.assert_not_called()
        self.assertEqual(self.label(), "New path")

    def test_writer_reloads_and_merges_another_service_before_publishing(self):
        self.write(self.path, "Old")
        self.assertEqual(self.label(), "Old")
        other = android_applications.AndroidApplications(lambda: self.adb, lambda: self.queries, self.path)
        other._save_app_label("device", "confirmed", {"label": "Other writer"})
        with patch.object(android_applications, "open", wraps=builtins.open, create=True) as opened:
            self.apps._save_app_label("device", "game", {"label": "Updated"})
            self.assertEqual(opened.call_count, 2)
            result = self.apps._load_app_labels("device")
            # Some filesystems change ctime during rename, which requires one re-read.
            self.assertLessEqual(opened.call_count, 3)
        self.assertEqual(result["game"]["label"], "Updated")
        self.assertEqual(result["confirmed"]["label"], "Other writer")
        self.assertEqual(self.label(other), "Updated")

    def test_broken_read_falls_back_and_next_poll_retries(self):
        self.write(self.path, "Old")
        self.assertEqual(self.label(), "Old")
        self.path.write_text("{bad", encoding="utf-8")
        self.assertIsNone(self.label())
        self.write(self.path, "New")
        self.assertEqual(self.label(), "New")

    def test_atomic_replacement_during_decode_is_not_published_with_wrong_version(self):
        self.write(self.path, "Old")
        original_load = json.load
        loaded = 0

        def replace_after_decode(stream):
            nonlocal loaded
            result = original_load(stream)
            loaded += 1
            return result

        stat = os.stat
        inspected = 0

        def replace_before_followup_stat(path, *args, **kwargs):
            nonlocal inspected
            if os.fspath(path) == str(self.path):
                inspected += 1
                if loaded == 1 and inspected == 2:
                    replacement = self.path.with_suffix(".new")
                    self.write(replacement, "New")
                    os.replace(replacement, self.path)
            return stat(path, *args, **kwargs)

        with patch.object(android_applications.json, "load", side_effect=replace_after_decode), \
                patch.object(android_applications.os, "stat", side_effect=replace_before_followup_stat):
            self.assertEqual(self.label(), "New")
        self.assertEqual(loaded, 2)
        self.assertEqual(self.label(), "New")

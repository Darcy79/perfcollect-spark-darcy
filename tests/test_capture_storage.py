import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "collector"))
from capture_storage import capture_paths


class TestCaptureStorage(unittest.TestCase):
    def test_platforms_have_distinct_paths_without_creating_files(self):
        with tempfile.TemporaryDirectory() as root:
            paths = [capture_paths(root, p, "20261014_120000")
                     for p in ("android", "ios", "harmonyos")]
            self.assertEqual(len({p.jsonl for p in paths}), 3)
            self.assertEqual(os.listdir(root), [])
            for p in paths:
                self.assertEqual(os.path.relpath(p.jsonl, os.path.realpath(root)).replace("\\", "/"),
                                 p.report_name)

    def test_invalid_platform_and_run_id_cannot_escape_root(self):
        with tempfile.TemporaryDirectory() as root:
            for platform in ("../outside", "Android", "", "E:/outside"):
                with self.subTest(platform=platform), self.assertRaises(ValueError):
                    capture_paths(root, platform, "20261014_120000")
            for run_id in ("../outside", "20261014_120000/child", "", None):
                with self.subTest(run_id=run_id), self.assertRaises(ValueError):
                    capture_paths(root, "android", run_id)

    def test_same_timestamp_locks_are_isolated_and_legacy_remains_supported(self):
        from run_lock import CaptureRunLock, is_run_active
        with tempfile.TemporaryDirectory() as root:
            run_id = "20261014_120000"
            locks = []
            try:
                for platform in (None, "android", "ios", "harmonyos"):
                    self.assertFalse(is_run_active(root, run_id, platform))
                    locks.append(CaptureRunLock(root, run_id, platform).acquire())
                    self.assertTrue(is_run_active(root, run_id, platform))
                for lock in locks:
                    lock.release()
                for platform in (None, "android", "ios", "harmonyos"):
                    self.assertFalse(is_run_active(root, run_id, platform))
            finally:
                for lock in locks:
                    lock.release()

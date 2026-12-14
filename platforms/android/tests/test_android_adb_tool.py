import json
import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from platforms.android.android_discovery import AndroidDiscovery
from platforms.android.connection.adb import Adb, AdbError, AdbToolMissing, _find_adb
from platforms.android.connection.wireless import WirelessAdb


class AdbToolDiscoveryTests(unittest.TestCase):
    def test_existing_candidate_precedes_managed_adb(self):
        existing = r"C:\platform-tools\adb.exe"
        with patch("platforms.android.connection.adb.os.path.isfile", side_effect=lambda path: path == existing), \
                patch("platforms.android.connection.adb.subprocess.run", return_value=SimpleNamespace(returncode=0)) as run, \
                patch("platforms.android.connection.adb._managed_adb_path") as managed:
            self.assertEqual(_find_adb(), existing)
        self.assertEqual(run.call_args.args[0], [existing, "version"])
        managed.assert_not_called()

    @unittest.skipUnless(os.name == "nt", "managed ADB is a Windows distribution")
    def test_only_the_manifest_hash_may_be_used_for_managed_adb(self):
        with TemporaryDirectory() as tmp, patch.dict(os.environ, {"LOCALAPPDATA": tmp, "ANDROID_HOME": ""}), \
                patch("platforms.android.connection.adb.os.path.expanduser", return_value="unavailable"), patch("platforms.android.connection.adb.shutil.which", return_value=None):
            manifest = Path(tmp) / "manifest.json"
            root = Path(tmp) / "PerfCollect" / "device-tools" / "android"
            stale = root / ("b" * 64) / "adb.exe"
            pinned = root / ("a" * 64) / "adb.exe"
            stale.parent.mkdir(parents=True)
            stale.touch()
            manifest.write_text(json.dumps({"sha256": "a" * 64}), encoding="utf-8")
            is_file = os.path.isfile
            with patch("platforms.android.connection.adb._WINDOWS_TOOL_MANIFEST", manifest), \
                    patch("platforms.android.connection.adb.os.path.isfile", side_effect=lambda path: Path(path).is_relative_to(root) and is_file(Path(path))), \
                    patch("platforms.android.connection.adb.subprocess.run", return_value=SimpleNamespace(returncode=0)) as run:
                self.assertIsNone(_find_adb())
                run.assert_not_called()
                pinned.parent.mkdir()
                pinned.touch()
                self.assertEqual(_find_adb(), str(pinned))
                self.assertEqual(run.call_args.args[0], [str(pinned), "version"])
                manifest.write_text(json.dumps({"sha256": "../" + "a" * 61}), encoding="utf-8")
                self.assertIsNone(_find_adb())
                manifest.unlink()
                self.assertIsNone(_find_adb())
                run.assert_called_once()

    def test_unusable_existing_adb_allows_the_managed_candidate(self):
        installed, managed = "installed.exe", "managed.exe"
        with patch("platforms.android.connection.adb._adb_candidates", return_value=[installed, managed]), \
                patch("platforms.android.connection.adb.os.path.isfile", return_value=True), \
                patch("platforms.android.connection.adb.subprocess.run", side_effect=[
                    OSError("DLL missing"), SimpleNamespace(returncode=0),
                ]) as run:
            self.assertEqual(_find_adb(), managed)
        self.assertEqual([call.args[0] for call in run.call_args_list], [
            [installed, "version"], [managed, "version"],
        ])

    def test_missing_tool_action_reaches_both_entries_and_device_discovery(self):
        with patch("platforms.android.connection.adb._find_adb", return_value=None), patch("platforms.android.connection.wireless._find_adb", return_value=None):
            for action in (Adb, WirelessAdb, AndroidDiscovery().devices):
                with self.subTest(action=action), self.assertRaises(AdbToolMissing) as caught:
                    action()
                self.assertEqual(caught.exception.preparation_action, "prepare_android")

    def test_tool_found_device_failures_do_not_request_preparation(self):
        with patch("platforms.android.connection.adb._find_adb", return_value="installed.exe"), \
                patch.object(Adb, "_run", return_value="List of devices attached\n"):
            with self.assertRaises(AdbError) as caught:
                Adb()
        self.assertIsNone(getattr(caught.exception, "preparation_action", None))
        with patch("platforms.android.connection.wireless._find_adb") as find, \
                patch("platforms.android.connection.wireless.subprocess.run", side_effect=subprocess.TimeoutExpired("adb", 15)):
            client = WirelessAdb("explicit.exe")
            find.assert_not_called()
            with self.assertRaises(AdbError) as caught:
                client.devices()
        self.assertIsNone(getattr(caught.exception, "preparation_action", None))

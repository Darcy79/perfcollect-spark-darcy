"""Offline replay of local developer evidence, plus portable checks of both report formats."""
import base64
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
import zipfile
from unittest.mock import patch

import desktop_runtime
from tools.checks import ios_history_replay as history
from tools.checks.dev_environment import find_jdk_bin


class LocalDeveloperTests(unittest.TestCase):
    def run_tests(self, python, paths, *args):
        env = dict(os.environ, PYTHONUTF8="1", PYTHONDONTWRITEBYTECODE="1",
                   PYTHONPATH=os.pathsep.join(str(history.ROOT / p) for p in paths))
        result = subprocess.run([python, "-B", "-m", *args], cwd=history.ROOT, env=env,
                                capture_output=True, encoding="utf-8", errors="replace", timeout=180)
        self.assertEqual(result.returncode, 0, result.stderr[-1800:])
        if args[0] == "unittest":
            self.assertNotIn("skipped=", result.stderr, result.stderr[-800:])
            self.assertNotIn("Ran 0 tests", result.stderr)
        return result.stdout

    def test_android_ram_java_when_jdk_available(self):
        if not find_jdk_bin():
            self.skipTest("No local JDK")
        self.run_tests(sys.executable, ["collector", "platforms/android/tests"],
                       "unittest", "test_android_advertised_ram_java")

    def run_ios(self, *args):
        python = desktop_runtime._capture_interpreter(history.ROOT, dict(os.environ))
        return self.run_tests(python, ["collector", "platforms/ios/src", "platforms/ios/tests"], *args)

    def test_local_ios_fixtures(self):
        ios = history.ROOT / "platforms/ios"
        tests = []
        if ("PERFCOLLECT_IOS_LOCAL_SYSMON_FIXTURE" in os.environ
                or any((ios / "fixtures" / name).exists() for name in
                       ("sysmon-three-snapshot-large-20261106.json", "sysmon-stop-tail-20261106.json"))):
            tests.append("test_sysmon_compact.NativeSysmonTests.test_optional_local_original_data_matches_sdk")
        if (history.ROOT / "docs-local/ios-activity-real-20261030/evidence/payloads.bin").exists():
            tests.append("test_activity_frame_probe.ActivityOverflowTests")
        if not tests:
            self.skipTest("No private iOS test fixtures")
        self.run_ios("unittest", *tests)

    def test_local_ios_history_matches_sdk(self):
        if not any(history.REPORTS.glob(history.MANIFEST_GLOB)):
            self.skipTest("No local continuous iOS reports")
        info = json.loads(self.run_ios("tools.checks.ios_history_replay"))
        if not info.get("packets"):
            self.skipTest("No retained Sysmon DATA in closed reports: " + str(info))
        self.assertEqual(info["packets"], sum(info.get(key, 0) for key in
                         ("process", "system", "unbound_system_only", "target_absent")))
        print("Local iOS Sysmon:", json.dumps(info, sort_keys=True))


class HistoryReplayTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.reports = Path(tmp.name)
        self.folder = self.reports / "20261214_000000/ios-continuous/source/continuous"
        self.folder.mkdir(parents=True)
        self.manifest = self.folder / "manifest.json"
        self.manifest.write_bytes(b'{"run_id":"run","status":"completed"}')
        self.projection = {"run_id": "run", "source": "sysmon", "source_seq": 1,
                           "sample": {"target": {"process_id": 42}}}

    def compact(self, **changes):
        wire = b"abc"
        (self.folder / "raw-window.bin").write_bytes(wire)
        entry = dict(source="sysmon", kind="data", source_seq=1, offset=0, length=len(wire),
                     sha256=hashlib.sha256(wire).hexdigest())
        entry.update(changes)
        index = dict(format="ios-raw-window-v2", capacity_bytes=4096, physical_bytes=len(wire),
                     entries=[entry])
        (self.folder / history.INDEX).write_bytes(json.dumps(index).encode())
        with zipfile.ZipFile(self.folder / "segments.zip", "w") as archive:
            archive.writestr("sysmon/000000/projections.jsonl", json.dumps(self.projection))

    def test_compact_uses_exact_target_without_extracting(self):
        self.compact()
        self.assertEqual(history.replay(self.folder, lambda raw, pid: (raw, pid)), {(b"abc", 42): 1})
        self.assertFalse((self.folder / "segments").exists())
        self.compact(source_seq=2)
        self.assertEqual(history.replay(self.folder, lambda raw, pid: pid), {None: 1})

    def test_invalid_range_digest_or_duplicate_never_reaches_decoder(self):
        for changes in ({"offset": -1}, {"length": 4}, {"sha256": "invalid"}, {"source_seq": True}, {}):
            with self.subTest(changes=changes):
                self.compact(**changes)
                if not changes:
                    path = self.folder / history.INDEX
                    index = json.loads(path.read_bytes())
                    index["entries"] *= 2
                    path.write_bytes(json.dumps(index).encode())
                with self.assertRaises(history.ReplayError):
                    history.replay(self.folder, lambda *_: self.fail("Unexpected decode"))

    def test_foreign_projection_rejected(self):
        self.projection["run_id"] = "other"
        self.compact()
        with self.assertRaisesRegex(history.ReplayError, "Foreign"):
            history.replay(self.folder, lambda *_: self.fail("Unexpected decode"))

    def test_legacy_separates_decoded_fields_from_original_bytes(self):
        segment = self.folder / "segments/sysmon/000000"
        segment.mkdir(parents=True)
        (segment / "projections.jsonl").write_bytes(json.dumps(self.projection).encode())
        native = segment / "native-packets.jsonl"
        with native.open("wb") as stream, (segment / "payloads.jsonl").open("wb") as index:
            for seq, payload in enumerate([{"$type": "bytes", "base64": base64.b64encode(b"xyz").decode()},
                                           {"Processes": {}}], 1):
                packet = json.dumps({"decoded_payload": payload}).encode()
                ref = dict(run_id="run", source="sysmon", source_seq=seq, file=native.name, segment_id=0,
                           offset=stream.tell(), length=len(packet), sha256=hashlib.sha256(packet).hexdigest())
                stream.write(packet + b"\n")
                index.write(json.dumps(dict(source_seq=seq, kind="data", native_ref=ref)).encode() + b"\n")
        self.assertEqual(history.replay(self.folder, lambda raw, pid: (raw, pid)),
                         {(b"xyz", 42): 1, "decoded_only": 1})

    def test_do_not_read_active_or_unfinished_recordings(self):
        with patch.object(history, "REPORTS", self.reports), patch.object(history, "replay") as decode, \
                patch("perfcollect.storage.run_lock.is_run_active", side_effect=[True, False]), \
                patch("builtins.print") as output:
            history.main()
            self.manifest.write_bytes(b'{"run_id":"run","status":"running"}')
            history.main()
            decode.assert_not_called()
            for call in output.call_args_list:
                self.assertEqual(json.loads(call.args[0]), {"active_or_unfinished": 1})

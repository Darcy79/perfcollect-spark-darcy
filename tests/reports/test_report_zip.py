import gzip
import io
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import zipfile

from fixtures.owned_evidence_fixture import write_owned_report
from platform_capture import read_events
from perfcollect.history.history_chart_cache import projection_digest, report_key
import perfcollect.reports.report_zip as report_zip


class ReportZipTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.report, _ = write_owned_report(Path(directory.name) / "run")
        self.report.with_suffix(".html").write_bytes(b"saved html")
        self.report.with_suffix(".csv").write_bytes(b"saved csv")
        self.cache = patch.object(report_zip, "_PROJECTIONS", report_zip.OrderedDict())
        self.cache.start()
        self.addCleanup(self.cache.stop)

    def test_history_reuses_exact_public_bytes_and_revalidates_sidecars(self):
        key = report_key(self.report)
        digest = projection_digest()
        list(report_zip.remember_history_evidence(read_events(self.report, digest=digest), key, digest))
        target = io.BytesIO()
        with patch("perfcollect.reports.report_zip.read_events", side_effect=AssertionError("decoded twice")):
            self.assertIsNone(report_zip.build_report_zip(self.report, target))
            self.assertEqual(target.tell(), len(target.getvalue()))
            sidecar = self.report.parent / "owned-raw/raw.bin"
            before = sidecar.stat()
            sidecar.write_bytes(b"x" * before.st_size)
            os.utime(sidecar, ns=(before.st_atime_ns, before.st_mtime_ns))
            with self.assertRaisesRegex(ValueError, "hash mismatch"):
                report_zip.build_report_zip(self.report, io.BytesIO())
        with zipfile.ZipFile(target) as archive:
            info = archive.getinfo("run/capture.jsonl")
            baseline = io.BytesIO()
            with zipfile.ZipFile(baseline, "w") as original:
                original.write(self.report, info.filename)
            with zipfile.ZipFile(baseline) as original:
                expected = original.getinfo(info.filename)
                self.assertEqual((info.date_time, info.external_attr), (expected.date_time, expected.external_attr))
            self.assertEqual(archive.read(info), self.report.read_bytes())
            self.assertEqual(archive.read("run/capture.html"), b"saved html")

    def test_same_size_changed_public_reference_cannot_reuse_old_verification(self):
        report_zip.build_report_zip(self.report, io.BytesIO())
        before = self.report.stat()
        contents = self.report.read_bytes()
        self.assertIn(b'"through_segment": {"segment_id": 0', contents)
        self.report.write_bytes(contents.replace(b'"through_segment": {"segment_id": 0',
                                                 b'"through_segment": {"segment_id": 1', 1))
        os.utime(self.report, ns=(before.st_atime_ns, before.st_mtime_ns))
        with self.assertRaisesRegex(ValueError, "reference mismatch"):
            report_zip.build_report_zip(self.report, io.BytesIO())

    def test_worker_failure_restarts_strict_decoder_and_respects_cache_budget(self):
        from concurrent.futures.process import BrokenProcessPool
        with patch("perfcollect.reports.report_zip._PARALLEL_MIN", 1), patch("perfcollect.reports.report_zip._can_spawn", return_value=True), patch(
                "perfcollect.reports.report_zip._parallel_rows", side_effect=BrokenProcessPool("worker lost")), patch(
                "perfcollect.reports.report_zip._ENTRY_BYTES", 16):
            report_zip.build_report_zip(self.report, io.BytesIO())
            self.assertFalse(report_zip._PROJECTIONS)
            with self.report.open("ab") as stream:
                stream.write(b'{"event":')
            with self.assertRaisesRegex(ValueError, "incomplete"):
                report_zip.build_report_zip(self.report, io.BytesIO())

    def test_compressed_evidence_remains_original_stored_member(self):
        raw = self.report.parent / "owned-raw/raw.bin"
        packed = raw.with_suffix(".bin.gz")
        packed.write_bytes(gzip.compress(raw.read_bytes()))
        raw.unlink()
        target = io.BytesIO()
        report_zip.build_report_zip(self.report, target)
        with zipfile.ZipFile(target) as archive:
            member = archive.getinfo("run/owned-raw/raw.bin.gz")
            self.assertEqual(member.compress_type, zipfile.ZIP_STORED)
            self.assertEqual(archive.read(member), packed.read_bytes())

    def test_replaced_report_during_pack_cannot_use_previous_projection(self):
        verify = report_zip.verified_archive
        def replace_after_validation(path, rows):
            result = verify(path, rows)
            path.write_bytes(path.read_bytes().replace(b"owned-test", b"owned-edit"))
            return result
        with patch("perfcollect.reports.report_zip.verified_archive", side_effect=replace_after_validation):
            with self.assertRaisesRegex(ValueError, "打包期间发生变化"):
                report_zip.build_report_zip(self.report, io.BytesIO())

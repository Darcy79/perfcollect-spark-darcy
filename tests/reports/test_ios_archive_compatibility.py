"""Retained iOS worker bounds and archive compatibility."""
import io
from pathlib import Path
import tempfile
import unittest



class IOSArchiveCompatibilityTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root=Path(self.temp.name)

    def test_old_report_capacity_is_still_readable(self):
        from platform_capture import event_capacity
        for profile in ('ios_app_frames_180s','ios_app_frames_receive_25s'):
            self.assertEqual(event_capacity('ios',profile),1024**2)
            with self.assertRaises(ValueError):
                event_capacity('android',profile)

    def test_verbose_stderr_drains_and_preserves_error_after_limit(self):
        from perfcollect.adapters.ios.ios_backend import _drain_diagnostics
        raw=io.BytesIO(b'x'*32765+b'unprocessed message'+b'z'*65536)
        out=io.BytesIO()
        _drain_diagnostics(raw,out,1024)
        self.assertEqual(raw.tell(),len(raw.getvalue()))
        self.assertLessEqual(len(out.getvalue()),1024)
        self.assertIn(b'unprocessed message',out.getvalue())
        self.assertIn(b'bytes omitted',out.getvalue())

    def test_selection_timing_is_bounded_and_anchored(self):
        from perfcollect.adapters.ios.ios_continuous_evidence import seal_archive
        from perfcollect.adapters.ios.ios_continuous_backend import request_for
        import uuid
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory).resolve();folder=root/'ios-continuous'
            (folder/'source').mkdir(parents=True)
            timing=folder/'source'/'selection-timing.json';timing.write_bytes(b'{}')
            live=folder/'source'/'liveness-timing.json';live.write_bytes(b'[]')
            sid=str(uuid.uuid4());request=request_for(sid,60)
            seal=seal_archive(root/'sample.jsonl',sid,folder,request)
            self.assertIn('source/selection-timing.json',[item['file'] for item in seal['anchors']])
            self.assertIn('source/liveness-timing.json',[item['file'] for item in seal['anchors']])
            timing.write_bytes(b'x'*(65536+1))
            with self.assertRaises(ValueError):seal_archive(root/'sample.jsonl',sid,folder,request)

    def test_compact_archive_excludes_diagnostic_payloads_and_enforces_ring_budget(self):
        from perfcollect.adapters.ios.ios_continuous_evidence import seal_archive
        from perfcollect.adapters.ios.ios_continuous_backend import request_for
        root=self.root.resolve();folder=root/'ios-continuous'
        native=folder/'source/continuous';source=native/'segments/app_frames/000000'
        source.mkdir(parents=True)
        request=request_for('compact',60,raw_retention_bytes=16<<20)
        path=source/'payloads.bin';path.write_bytes(b'forbidden')
        with self.assertRaisesRegex(ValueError,'unlisted'):seal_archive(root/'report', 'compact',folder,request)
        path.unlink();(source/'observations.jsonl').touch()
        window=native/'raw-window.bin'
        with window.open('wb') as stream:stream.truncate((16<<20)+1)
        with self.assertRaisesRegex(ValueError,'retention budget'):seal_archive(root/'report','compact',folder,request)
        window.write_bytes(b'retained')
        seal=seal_archive(root/'report','compact',folder,request)
        self.assertEqual(seal['format'],'ios-continuous-archive-v2')
        # Interruption immediately after ZIP publication leaves both copies.
        # The original segment tree must still yield the exact same receipt.
        (native/'segments.zip').write_bytes(b'incomplete alternate representation')
        (native/'.segments-interrupted.zip.tmp').write_bytes(b'private staging file')
        self.assertEqual(seal_archive(root/'report','compact',folder,request),seal)
        with self.assertRaisesRegex(ValueError,'unlisted'):
            seal_archive(root/'report','compact',folder,request_for('compact',60))


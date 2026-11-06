"""Output ownership must survive initialization, cleanup and export failures."""
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', 'collector'))
from capture_output_scope import CaptureOutputScope
from run_lock import is_run_active


class CaptureOutputScopeTests(unittest.TestCase):
    run_id = '20261016_120000'

    def test_lock_covers_export_then_releases_for_every_platform(self):
        for platform in ('android', 'ios', 'harmonyos'):
            with self.subTest(platform=platform), tempfile.TemporaryDirectory() as root:
                with CaptureOutputScope(root, platform, self.run_id) as output:
                    self.assertTrue(Path(output.paths.run_dir).is_dir())
                    self.assertTrue(is_run_active(root, self.run_id, platform))
                    # Export is caller-supplied and runs while the scope holds the lock.
                    Path(output.paths.jsonl).write_text('evidence', encoding='utf-8')
                self.assertFalse(is_run_active(root, self.run_id, platform))

    def test_existing_directory_is_preserved_and_lock_is_released(self):
        with tempfile.TemporaryDirectory() as root:
            with CaptureOutputScope(root, 'android', self.run_id) as output:
                evidence = Path(output.paths.jsonl)
                evidence.write_text('original', encoding='utf-8')
            with self.assertRaises(FileExistsError):
                with CaptureOutputScope(root, 'android', self.run_id):
                    self.fail('must not overwrite')
            self.assertEqual(evidence.read_text(encoding='utf-8'), 'original')
            self.assertFalse(is_run_active(root, self.run_id, 'android'))

    def test_partial_initialization_closes_registered_resources(self):
        close = Mock()
        with tempfile.TemporaryDirectory() as root:
            with self.assertRaisesRegex(OSError, 'open failed'):
                with CaptureOutputScope(root, 'android', self.run_id) as output:
                    output.own(close)
                    raise OSError('open failed')
            close.assert_called_once()
            self.assertFalse(is_run_active(root, self.run_id, 'android'))

    def test_all_cleanup_runs_without_masking_primary_failure(self):
        trace = []
        def broken_close():
            trace.append('second')
            raise OSError('close failed')
        primary = ValueError('export failed')
        with tempfile.TemporaryDirectory() as root:
            with self.assertRaises(ValueError) as caught:
                with CaptureOutputScope(root, 'android', self.run_id) as output:
                    output.own(lambda: trace.append('first'))
                    output.own(broken_close)
                    raise primary
            self.assertIs(caught.exception, primary)
            self.assertIn('close failed', primary.__notes__[0])
            self.assertEqual(trace, ['second', 'first'])
            self.assertFalse(is_run_active(root, self.run_id, 'android'))

    def test_explicit_close_is_not_repeated_and_cleanup_failure_surfaces(self):
        closed = Mock()
        with tempfile.TemporaryDirectory() as root:
            with self.assertRaisesRegex(OSError, 'flush failed'):
                with CaptureOutputScope(root, 'android', self.run_id) as output:
                    close = output.own(closed)
                    close()
                    output.own(Mock(side_effect=OSError('flush failed')))
            closed.assert_called_once()
            self.assertFalse(is_run_active(root, self.run_id, 'android'))

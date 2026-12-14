"""Base-only APK lookup command/timeout/size budgets with fake processes."""
import subprocess
import unittest
from unittest.mock import Mock, patch

import platforms.android.discovery.apk_label as apk_label


class ImmediateThread:
    def __init__(self, target, **kwargs):
        self.target = target
    def start(self):
        self.target()


class GeneratedOutput:
    def __init__(self, size):
        self.remaining, self.read_bytes, self.closed = size, 0, False
    def read(self, n):
        count = min(n, self.remaining)
        self.remaining -= count
        self.read_bytes += count
        return b'x' * count
    def close(self):
        self.closed = True


class Process:
    def __init__(self, size, timeout=False):
        self.stdout = GeneratedOutput(size)
        self.timeout, self.killed = timeout, False
    def wait(self, timeout=None):
        if self.timeout:
            self.timeout = False
            raise subprocess.TimeoutExpired('fixture', timeout)
        return 0
    def kill(self):
        self.killed = True


class ApkLookupBoundsTests(unittest.TestCase):
    def setUp(self):
        self.adb = Mock(_base=['never-executed-fixture-adb'])

    def test_literal_label_only_extracts_manifest_with_original_limit(self):
        diagnostic = {}
        with patch('platforms.android.discovery.apk_label._extract', return_value=b'fixture manifest') as extract, \
                patch('platforms.android.discovery.apk_label.parse_axml_label', return_value=('中文', None)):
            self.assertEqual(apk_label.get_apk_label(self.adb, 'game', '/base.apk', diagnostics=diagnostic), '中文')
        self.assertEqual(extract.call_count, 1)
        self.assertEqual(extract.call_args.args, (self.adb, '/base.apk', 'AndroidManifest.xml'))
        self.assertEqual(extract.call_args.kwargs['timeout'], 8)
        self.assertEqual(extract.call_args.kwargs['max_size'], 10 * 1024 * 1024)
        self.assertEqual(diagnostic, {'stage': 'manifest', 'reason': 'found'})

    def test_reference_adds_only_one_bounded_base_resources_extraction(self):
        diagnostic = {}
        with patch('platforms.android.discovery.apk_label._extract', return_value=b'fixture payload') as extract, \
                patch('platforms.android.discovery.apk_label.parse_axml_label', return_value=(None, 0x7f010001)), \
                patch('platforms.android.discovery.apk_label.parse_arsc_label', return_value=None):
            self.assertIsNone(apk_label.get_apk_label(self.adb, 'game', '/base.apk', diagnostics=diagnostic))
        self.assertEqual(extract.call_count, 2)
        self.assertEqual(extract.call_args.args, (self.adb, '/base.apk', 'resources.arsc'))
        self.assertEqual(extract.call_args.kwargs['timeout'], 12)
        self.assertEqual(extract.call_args.kwargs['max_size'], 100 * 1024 * 1024)
        self.assertEqual(diagnostic['reason'], 'base_resource_unresolved_or_unsupported')

    def test_cancel_before_lookup_has_zero_extracts(self):
        diagnostic = {}
        with patch('platforms.android.discovery.apk_label._extract') as extract:
            self.assertIsNone(apk_label.get_apk_label(self.adb, 'game', '/base.apk', diagnostics=diagnostic,
                                                    cancelled=lambda: True))
        extract.assert_not_called()
        self.assertEqual(diagnostic['reason'], 'cancelled')

    def test_cancel_after_manifest_has_no_resources_command(self):
        cancelled = [False]
        def manifest(*args, **kwargs):
            cancelled[0] = True
            return b'fixture manifest'
        diagnostic = {}
        with patch('platforms.android.discovery.apk_label._extract', side_effect=manifest) as extract, \
                patch('platforms.android.discovery.apk_label.parse_axml_label', return_value=(None, 0x7f010001)):
            self.assertIsNone(apk_label.get_apk_label(self.adb, 'game', '/base.apk', diagnostics=diagnostic,
                                                    cancelled=lambda: cancelled[0]))
        self.assertEqual(extract.call_count, 1)
        self.assertEqual(diagnostic['reason'], 'cancelled')

    def test_size_limit_kills_without_reading_whole_entry(self):
        proc, diagnostic = Process(10 * 1024 * 1024), {}
        with patch('platforms.android.discovery.apk_label.subprocess.Popen', return_value=proc) as spawn, \
                patch('platforms.android.discovery.apk_label.threading.Thread', ImmediateThread):
            self.assertIsNone(apk_label._extract(self.adb, '/base.apk', 'resources.arsc',
                                               max_size=128 * 1024, diagnostics=diagnostic))
        self.assertTrue(proc.killed)
        self.assertEqual(proc.stdout.read_bytes, 192 * 1024)
        self.assertTrue(proc.stdout.closed)
        self.assertEqual(diagnostic['reason'], 'extract_size_limit')
        self.assertEqual(spawn.call_args.args[0],
                         ['never-executed-fixture-adb', 'exec-out', 'unzip', '-p', '/base.apk', 'resources.arsc'])

    def test_timeout_rejects_partial_bytes(self):
        proc, diagnostic = Process(32, timeout=True), {}
        with patch('platforms.android.discovery.apk_label.subprocess.Popen', return_value=proc), \
                patch('platforms.android.discovery.apk_label.threading.Thread', ImmediateThread):
            self.assertIsNone(apk_label._extract(self.adb, '/base.apk', 'AndroidManifest.xml', diagnostics=diagnostic))
        self.assertTrue(proc.killed)
        self.assertEqual(diagnostic['reason'], 'extract_timeout')

    def test_spawn_failure_is_diagnostic_without_raw_error_text(self):
        diagnostic = {}
        with patch('platforms.android.discovery.apk_label.subprocess.Popen', side_effect=PermissionError('private fixture text')):
            self.assertIsNone(apk_label.get_apk_label(self.adb, 'game', '/base.apk', diagnostics=diagnostic))
        self.assertEqual(diagnostic['reason'], 'apk_lookup_exception')
        self.assertEqual(diagnostic['exception_type'], 'PermissionError')
        self.assertNotIn('private', str(diagnostic))


if __name__ == '__main__':
    unittest.main()

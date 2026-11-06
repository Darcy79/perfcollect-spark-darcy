"""AAPT-to-base-APK fallback and explicit negative-cache retry; no device."""
import json
import os
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import ANY, Mock, patch

sys.path.insert(0, str(Path(__file__).parents[1] / 'collector'))
from android_applications import AndroidApplications
from android_queries import AndroidQueries


class DeferredThread:
    jobs = []
    def __init__(self, target, args, **kwargs):
        self.job = lambda: target(*args)
    def start(self):
        self.jobs.append(self.job)


class LabelFallbackRetryTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = str(Path(folder.name) / 'labels.json')
        self.adb = Mock(serial='fixture')
        self.queries = Mock()
        self.queries.find_aapt.return_value = '/system/bin/aapt'
        self.queries.aapt_label.return_value = None
        self.queries.apk_label.return_value = 'Base name'
        self.queries.scan_apps.return_value = ([{'pkg': 'game', 'apk': '/base.apk'}], None)
        self.apps = AndroidApplications(lambda: self.adb, lambda: self.queries, self.path)
        DeferredThread.jobs = []

    def run_worker(self):
        self.apps._resolve_labels_async('fixture', [('game', '/base.apk')], self.adb)

    def seed_failure(self):
        self.apps._save_app_label('fixture', 'game', {'fail': True, 'ts': time.time()})

    def test_missing_aapt_label_uses_one_base_fallback(self):
        self.run_worker()
        self.queries.aapt_label.assert_called_once_with(self.adb, '/system/bin/aapt', '/base.apk', diagnostics=ANY)
        self.queries.apk_label.assert_called_once_with(self.adb, 'game', '/base.apk', diagnostics=ANY, cancelled=ANY)
        entry = self.apps._load_app_labels('fixture')['game']
        self.assertEqual(entry['label'], 'Base name')
        self.assertEqual(entry['source'], 'apk_base')
        self.assertEqual([a['reason'] for a in entry['attempts']], ['empty_or_unreadable', 'found'])

    def test_aapt_exception_does_not_skip_base_fallback(self):
        self.queries.aapt_label.side_effect = TimeoutError('fixture')
        self.run_worker()
        entry = self.apps._load_app_labels('fixture')['game']
        self.assertEqual(entry['label'], 'Base name')
        self.assertEqual(entry['attempts'][0]['exception_type'], 'TimeoutError')
        self.assertNotIn('fixture', json.dumps(entry['attempts']))

    def test_aapt_success_has_no_apk_fallback(self):
        self.queries.aapt_label.return_value = '中文'
        self.run_worker()
        self.queries.apk_label.assert_not_called()
        self.assertEqual(self.apps._load_app_labels('fixture')['game']['source'], 'aapt')

    def test_absent_aapt_only_tries_base(self):
        self.queries.find_aapt.return_value = None
        self.run_worker()
        self.queries.aapt_label.assert_not_called()
        self.queries.apk_label.assert_called_once()

    def test_both_failures_are_cached_and_polling_does_not_retry(self):
        self.queries.apk_label.return_value = None
        self.run_worker()
        entry = self.apps._load_app_labels('fixture')['game']
        self.assertTrue(entry['fail'])
        self.assertEqual(entry['reason'], 'base_apk_label_unavailable')
        self.assertEqual(len(entry['attempts']), 2)
        with patch('android_applications.threading.Thread', DeferredThread):
            for _ in range(20):
                result = self.apps.list_device_apps()
                self.assertEqual(result['apps'][0]['label'], 'game')
                self.assertEqual(result['apps'][0]['label_failure']['reason'], entry['reason'])
        self.assertEqual(DeferredThread.jobs, [])
        self.assertEqual(self.queries.apk_label.call_count, 1)
        self.assertEqual(self.queries.aapt_label.call_count, 1)

    def test_cancel_between_aapt_and_fallback_has_no_extra_lookup(self):
        self.queries.aapt_label.side_effect = lambda *args, **kwargs: self.apps.abort()
        self.run_worker()
        self.queries.apk_label.assert_not_called()
        self.assertFalse(Path(self.path).exists())

    def test_device_change_between_aapt_and_fallback_has_no_extra_lookup(self):
        def change(*args, **kwargs):
            self.adb = Mock(serial='new')
        self.queries.aapt_label.side_effect = change
        self.run_worker()
        self.queries.apk_label.assert_not_called()
        self.assertFalse(Path(self.path).exists())

    def test_force_refresh_is_not_a_failed_name_retry(self):
        self.seed_failure()
        with patch('android_applications.threading.Thread', DeferredThread):
            response = self.apps.list_device_apps(force=True)
        self.assertEqual(response['apps'][0]['label_failure']['reason'], 'cached_failure_reason_unknown')
        self.queries.scan_apps.assert_called_once_with(self.adb, force=True)
        self.assertEqual(DeferredThread.jobs, [])

    def test_explicit_retry_runs_once_then_ordinary_polling_stays_idle(self):
        self.seed_failure()
        self.queries.apk_label.return_value = None
        with patch('android_applications.threading.Thread', DeferredThread):
            result = self.apps.list_device_apps(retry_failed=True)
            self.assertEqual(result['failed_label_retry'], {'accepted': True, 'count': 1, 'reason': 'started'})
            DeferredThread.jobs.pop()()
            for _ in range(20):
                self.apps.list_device_apps()
        self.assertEqual(DeferredThread.jobs, [])
        self.assertEqual(self.queries.apk_label.call_count, 1)

    def test_retry_while_busy_is_rejected_without_queuing(self):
        self.seed_failure()
        self.apps._resolving = True
        with patch('android_applications.threading.Thread', DeferredThread):
            result = self.apps.list_device_apps(retry_failed=True)
        self.assertEqual(result['failed_label_retry'], {'accepted': False, 'count': 0, 'reason': 'busy'})
        self.assertEqual(DeferredThread.jobs, [])

    def test_explicit_retry_preserves_already_successful_names(self):
        self.apps._save_app_label('fixture', 'game', {'label': 'Known'})
        with patch('android_applications.threading.Thread', DeferredThread):
            result = self.apps.list_device_apps(retry_failed=True)
        self.assertEqual(result['failed_label_retry']['reason'], 'no_failed_labels')
        self.assertEqual(DeferredThread.jobs, [])

    def test_retry_does_not_overwrite_intervening_success(self):
        self.seed_failure()
        with patch('android_applications.threading.Thread', DeferredThread):
            self.apps.list_device_apps(retry_failed=True)
            self.apps._save_app_label('fixture', 'game', {'label': 'Other worker success'})
            DeferredThread.jobs.pop()()
        self.queries.aapt_label.assert_not_called()
        self.queries.apk_label.assert_not_called()

    def test_real_query_read_failure_still_reaches_apk(self):
        self.queries = AndroidQueries()
        self.adb.shell.side_effect = ['/system/bin/aapt', TimeoutError('timeout')]
        with patch('android_queries.get_apk_label', return_value='Fallback') as apk:
            self.run_worker()
        apk.assert_called_once_with(self.adb, 'game', '/base.apk', diagnostics=ANY, cancelled=ANY)
        entry = self.apps._load_app_labels('fixture')['game']
        self.assertEqual(entry['attempts'][0]['reason'], 'read_failed')
        self.assertEqual(entry['attempts'][0]['exception_type'], 'TimeoutError')
        self.assertEqual(self.apps._load_app_labels('fixture')['game']['label'], 'Fallback')

    def test_invalid_retry_parameter_is_rejected_before_queries(self):
        with self.assertRaises(ValueError):
            self.apps.list_device_apps(retry_failed='1')
        self.assertEqual(self.queries.mock_calls, [])


if __name__ == '__main__':
    unittest.main()

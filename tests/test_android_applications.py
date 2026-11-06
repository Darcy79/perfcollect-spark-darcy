import json
import os
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import ANY, Mock, patch

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', 'collector'))
from android_applications import AndroidApplications


class ApplicationServiceTests(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.path = str(Path(self.folder.name) / 'labels.json')
        self.adb = Mock(serial='device')
        self.queries = Mock()
        self.apps = AndroidApplications(lambda: self.adb, lambda: self.queries, self.path)

    def test_cache_preserves_other_devices_and_legacy_labels(self):
        Path(self.path).write_text(json.dumps({'other': {'pkg': 'Legacy'}}), encoding='utf-8')
        self.apps._save_app_label('device', 'game', {'label': 'Game', 'ts': 1})
        self.assertEqual(self.apps._load_app_labels('other'), {'pkg': {'label': 'Legacy'}})
        self.assertEqual(self.apps._load_app_labels('device')['game']['label'], 'Game')
        self.assertFalse(Path(self.path + '.tmp').exists())

    def test_failure_retry_window_and_success_cache(self):
        self.apps._label_retry_jitter = 0
        with patch('android_applications.time.time', return_value=86400):
            self.assertTrue(self.apps._need_resolve({'fail': True, 'ts': 0}))
            self.assertFalse(self.apps._need_resolve({'fail': True, 'ts': 1}))
            self.assertFalse(self.apps._need_resolve('Game'))

    def test_cancelled_old_task_cannot_write_or_clear_new_task(self):
        abort = self.apps._abort_label
        self.queries.find_aapt.return_value = None
        def label(*args, **kwargs):
            self.apps.reset()
            self.apps._resolving = True
            return 'Old label'
        self.queries.apk_label.side_effect = label
        self.apps._resolve_labels_async('device', [('game', '/game.apk')], self.adb, abort)
        self.assertTrue(abort.is_set())
        self.assertFalse(Path(self.path).exists())
        self.assertTrue(self.apps._resolving)

    def test_list_uses_label_cache_without_web_and_does_not_mutate_scan(self):
        self.apps._save_app_label('device', 'game', {'label': 'Game'})
        scanned = [{'pkg': 'game', 'apk': '/game.apk'}]
        self.queries.scan_apps.return_value = (scanned, None)
        result = self.apps.list_device_apps(force=True)
        self.assertEqual(result, {'ok': True, 'apps': [{'pkg': 'game', 'label': 'Game'}], 'resolving': False})
        self.assertEqual(scanned[0]['apk'], '/game.apk')
        self.queries.scan_apps.assert_called_once_with(self.adb, force=True)

    def test_cancel_before_worker_start_issues_no_queries(self):
        self.apps.abort()
        self.apps._resolving = True
        self.apps._resolve_labels_async('device', [('game', '/game.apk')], self.adb)
        self.assertEqual(self.queries.mock_calls, [])
        self.assertFalse(self.apps._resolving)

    def test_aapt_discovery_exception_releases_single_flight(self):
        self.apps._resolving = True
        self.queries.find_aapt.side_effect = RuntimeError('provider unavailable')
        with patch('traceback.print_exc') as log:
            self.apps._resolve_labels_async('device', [('game', '/game.apk')], self.adb)
        log.assert_called_once()
        self.assertFalse(self.apps._resolving)
        self.assertFalse(Path(self.path).exists())

    def test_non_object_cache_is_ignored(self):
        for value in ([], None, 12, 'invalid'):
            Path(self.path).write_text(json.dumps(value), encoding='utf-8')
            self.assertEqual(self.apps._load_app_labels('device'), {})

    def test_device_change_during_query_discards_old_result(self):
        old_adb = self.adb
        self.queries.find_aapt.return_value = None
        def change_device(*args, **kwargs):
            self.adb = Mock(serial='other')
            return 'Old device label'
        self.queries.apk_label.side_effect = change_device
        self.apps._resolve_labels_async('device', [('game', '/game.apk'), ('next', '/next.apk')], old_adb)
        self.queries.apk_label.assert_called_once_with(old_adb, 'game', '/game.apk',
                                                       diagnostics=ANY, cancelled=ANY)
        self.assertFalse(Path(self.path).exists())

    def test_polling_during_resolution_does_not_start_another_worker(self):
        entered, release = threading.Event(), threading.Event()
        self.queries.scan_apps.return_value = ([{'pkg': 'game', 'apk': '/game.apk'}], None)
        self.queries.find_aapt.return_value = None
        def blocked(*args, **kwargs):
            entered.set()
            if not release.wait(3):
                raise RuntimeError('test worker not released')
            self.apps.abort()
            return 'Cancelled label'
        self.queries.apk_label.side_effect = blocked
        workers = []
        real_thread = threading.Thread
        def capture_thread(*args, **kwargs):
            worker = real_thread(*args, **kwargs)
            workers.append(worker)
            return worker
        try:
            with patch('android_applications.threading.Thread', side_effect=capture_thread):
                self.assertTrue(self.apps.list_device_apps()['resolving'])
                self.assertTrue(entered.wait(2))
                for _ in range(20):
                    response = self.apps.list_device_apps()
                    self.assertTrue(response['resolving'])
                    self.assertEqual(response['apps'][0]['label'], 'game')
                self.assertEqual(len(workers), 1)
                self.assertEqual(self.queries.apk_label.call_count, 1)
        finally:
            release.set()
            for worker in workers:
                worker.join(3)
                self.assertFalse(worker.is_alive())

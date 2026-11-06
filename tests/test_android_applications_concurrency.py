"""Deterministic cancellation/cache commit races; temporary files only."""
import builtins
import json
import os
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', 'collector'))
from android_applications import AndroidApplications


class ApplicationCommitTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = str(Path(folder.name) / 'labels.json')
        self.initial = {'kept': {'pkg': 'Legacy'}, 'old-device': {'known': 'Known name'}}
        Path(self.path).write_text(json.dumps(self.initial), encoding='utf-8')
        self.adb = Mock(serial='old-device')
        self.queries = Mock()
        self.queries.find_aapt.return_value = None
        self.queries.apk_label.return_value = 'Late name'
        self.apps = AndroidApplications(lambda: self.adb, lambda: self.queries, self.path)
        self.workers = []

    def start(self, target):
        worker = threading.Thread(target=target, daemon=True)
        self.workers.append(worker)
        worker.start()
        return worker

    def join_all(self):
        for worker in self.workers:
            worker.join(3)
            self.assertFalse(worker.is_alive())

    def resolve(self):
        self.apps._resolve_labels_async('old-device', [('game', '/game.apk')],
                                        self.adb, self.apps._abort_label)

    def block_temp_write(self, entered, release, only_first=False):
        real_open = builtins.open
        test = self
        count_lock = threading.Lock()
        count = [0]
        class BlockedFile:
            def __init__(self, f):
                self.f = f
            def __enter__(self):
                self.f.__enter__()
                return self
            def __exit__(self, *args):
                return self.f.__exit__(*args)
            def write(self, data):
                result = self.f.write(data)
                with count_lock:
                    count[0] += 1
                    block = not only_first or count[0] == 1
                if not block:
                    return result
                entered.set()
                if not release.wait(5):
                    raise RuntimeError('test did not release disk write')
                return result
        def opener(path, mode='r', *args, **kwargs):
            f = real_open(path, mode, *args, **kwargs)
            return BlockedFile(f) if str(path) == test.path + '.tmp' and mode == 'w' else f
        return patch('builtins.open', side_effect=opener)

    def test_abort_after_last_worker_check_before_save_discards_result(self):
        entered, release = threading.Event(), threading.Event()
        save = self.apps._save_app_label
        def paused_save(*args, **kwargs):
            entered.set()
            if not release.wait(5):
                raise RuntimeError('test did not release save')
            return save(*args, **kwargs)
        try:
            with patch.object(self.apps, '_save_app_label', side_effect=paused_save):
                self.start(self.resolve)
                self.assertTrue(entered.wait(2))
                self.apps.abort()
                release.set()
                self.join_all()
        finally:
            release.set()
            self.join_all()
        self.assertEqual(json.loads(Path(self.path).read_text(encoding='utf-8')), self.initial)

    def test_abort_and_list_complete_while_disk_write_is_blocked(self):
        entered, release, stopped, listed = (threading.Event() for _ in range(4))
        result = []
        self.queries.scan_apps.return_value = ([{'pkg': 'game', 'apk': '/game.apk'},
                                                {'pkg': 'known', 'apk': '/known.apk'}], None)
        try:
            with self.block_temp_write(entered, release) as opened:
                self.start(self.resolve)
                self.assertTrue(entered.wait(2))
                self.start(lambda: (self.apps.abort(), stopped.set()))
                self.assertTrue(stopped.wait(1), 'abort must not wait for cache writing')
                opens_before = opened.call_count
                self.start(lambda: (result.append(self.apps.list_device_apps()), listed.set()))
                self.assertTrue(listed.wait(1), 'list must read the last atomic snapshot')
                self.assertEqual(opened.call_count, opens_before,
                                 'Windows readers must not open the replace destination during writing')
                release.set()
                self.join_all()
        finally:
            release.set()
            self.join_all()
        self.assertEqual(result[0]['apps'][0]['label'], 'game')
        self.assertEqual(result[0]['apps'][1]['label'], 'Known name')
        self.assertEqual(json.loads(Path(self.path).read_text(encoding='utf-8')), self.initial)

    def test_replacement_service_commits_without_old_writer_overwrite(self):
        entered, release, attempting = (threading.Event() for _ in range(3))
        new_adb = Mock(serial='new-device')
        new = AndroidApplications(lambda: new_adb, lambda: self.queries, self.path)
        def commit_new():
            attempting.set()
            new._save_app_label('new-device', 'new', {'label': 'New name'},
                                adb=new_adb, abort=new._abort_label)
        try:
            with self.block_temp_write(entered, release, only_first=True):
                self.start(self.resolve)
                self.assertTrue(entered.wait(2))
                self.apps.abort()
                self.start(commit_new)
                self.assertTrue(attempting.wait(1))
                release.set()
                self.join_all()
        finally:
            release.set()
            self.join_all()
        expected = {**self.initial, 'new-device': {'new': {'label': 'New name'}}}
        self.assertEqual(json.loads(Path(self.path).read_text(encoding='utf-8')), expected)
        self.assertFalse(Path(self.path + '.tmp').exists())

    def test_same_serial_replacement_wins_over_cancelled_old_generation(self):
        entered, release = threading.Event(), threading.Event()
        new = AndroidApplications(lambda: self.adb, lambda: self.queries, self.path)
        try:
            with self.block_temp_write(entered, release, only_first=True):
                self.start(self.resolve)
                self.assertTrue(entered.wait(2))
                self.apps.abort()
                self.start(lambda: new._save_app_label('old-device', 'game', {'label': 'Fresh name'},
                                                       adb=self.adb, abort=new._abort_label))
                release.set()
                self.join_all()
        finally:
            release.set()
            self.join_all()
        self.assertEqual(new._load_app_labels('old-device')['game']['label'], 'Fresh name')
        self.assertEqual(new._load_app_labels('old-device')['known']['label'], 'Known name')
        self.assertFalse(Path(self.path + '.tmp').exists())

    def test_reset_during_write_preserves_new_task_state(self):
        entered, release, reset = (threading.Event() for _ in range(3))
        old_abort = self.apps._abort_label
        def change_generation():
            self.apps.reset()
            with self.apps._lock:
                self.apps._resolving = True
            reset.set()
        try:
            with self.block_temp_write(entered, release):
                self.start(self.resolve)
                self.assertTrue(entered.wait(2))
                self.start(change_generation)
                self.assertTrue(reset.wait(1), 'reset must not wait for disk writing')
                release.set()
                self.join_all()
        finally:
            release.set()
            self.join_all()
        self.assertTrue(old_abort.is_set())
        self.assertTrue(self.apps._resolving)
        self.assertEqual(json.loads(Path(self.path).read_text(encoding='utf-8')), self.initial)

    def test_device_change_during_write_discards_result(self):
        entered, release = threading.Event(), threading.Event()
        try:
            with self.block_temp_write(entered, release):
                self.start(self.resolve)
                self.assertTrue(entered.wait(2))
                self.adb = Mock(serial='new-device')
                release.set()
                self.join_all()
        finally:
            release.set()
            self.join_all()
        self.assertEqual(json.loads(Path(self.path).read_text(encoding='utf-8')), self.initial)


if __name__ == '__main__':
    unittest.main()

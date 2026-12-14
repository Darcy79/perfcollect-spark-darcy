"""Exercise the real history handler with temporary files and controlled reader delays."""
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'collector'))
from platform_capture import read_report_rows
from web import WebServer


class HistoryReportConcurrencyTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.handler = WebServer(port=0, output_dir=folder.name)._make_handler()
        self.pool = ThreadPoolExecutor(max_workers=6)
        self.addCleanup(self.pool.shutdown)
        self.release = threading.Event()
        self.addCleanup(self.release.set)

    def write(self, name, rows):
        (self.root / name).write_text(''.join(json.dumps(r) + '\n' for r in rows), encoding='utf-8')

    def load(self, name, view=False):
        handler = self.handler.__new__(self.handler)
        result = handler._load_report(name, chart_view=view)
        return json.loads(result) if isinstance(result, bytes) else result

    def test_slow_report_does_not_block_hot_or_unrelated_cold_request(self):
        entered = threading.Event()
        names = ('slow.jsonl', 'hot.jsonl', 'cold.jsonl')
        for name in names:
            self.write(name, [{'id': name}])
        self.assertEqual(self.load(names[1]), [{'id': names[1]}])

        def read(path, **kwargs):
            if Path(path).name == names[0]:
                entered.set()
                self.assertTrue(self.release.wait(12))
            return read_report_rows(path, **kwargs)

        with patch('platform_capture.read_report_rows', side_effect=read) as reader:
            slow = self.pool.submit(self.load, names[0])
            self.assertTrue(entered.wait(3))
            hot, cold = [self.pool.submit(self.load, name) for name in names[1:]]
            self.assertEqual(hot.result(timeout=3), [{'id': names[1]}])
            self.assertEqual(cold.result(timeout=3), [{'id': names[2]}])
            self.release.set()
            self.assertEqual(slow.result(timeout=3), [{'id': names[0]}])
            self.assertEqual(reader.call_count, 2)

    def test_same_version_is_read_once_and_waiters_do_not_occupy_reader_slots(self):
        entered = threading.Event()
        rows = [{'t_ms': 100}]
        self.write('shared.jsonl', rows)
        self.write('other.jsonl', [{'t_ms': 200}])

        def read(path, **kwargs):
            if Path(path).name == 'shared.jsonl':
                entered.set()
                self.assertTrue(self.release.wait(12))
            return read_report_rows(path, **kwargs)

        participants = threading.Barrier(4, timeout=3)

        def request():
            participants.wait()
            return self.load('shared.jsonl')

        with patch('platform_capture.read_report_rows', side_effect=read) as reader:
            pending = [self.pool.submit(request) for _ in range(4)]
            self.assertTrue(entered.wait(3))
            other = self.pool.submit(self.load, 'other.jsonl')
            self.assertEqual(other.result(timeout=3), [{'t_ms': 200}])
            self.release.set()
            self.assertEqual([f.result(timeout=3) for f in pending], [rows] * 4)
            self.assertEqual(reader.call_count, 2)

    def test_failed_read_is_retryable_without_changing_the_file(self):
        name = 'retry.jsonl'
        rows = [{'t_ms': 1}]
        self.write(name, rows)
        with patch('platform_capture.read_report_rows', side_effect=OSError('temporary failure')):
            self.assertIn('temporary failure', self.load(name)['error'])
        with patch('platform_capture.read_report_rows', wraps=read_report_rows) as reader:
            self.assertEqual(self.pool.submit(self.load, name).result(timeout=3), rows)
            self.assertEqual(self.load(name), rows)
            self.assertEqual(reader.call_count, 1)

    def test_late_completion_cannot_replace_newer_cached_version(self):
        entered = threading.Event()
        name = 'changing.jsonl'
        original = [{'t_ms': 0}]
        updated = original + [{'t_ms': 500}]
        self.write(name, original)

        def read(path, **kwargs):
            rows = read_report_rows(path, **kwargs)
            if rows == original:
                entered.set()
                self.assertTrue(self.release.wait(12))
            return rows

        with patch('platform_capture.read_report_rows', side_effect=read) as reader:
            slow = self.pool.submit(self.load, name)
            self.assertTrue(entered.wait(3))
            self.write(name, updated)
            fresh = self.pool.submit(self.load, name)
            self.assertEqual(fresh.result(timeout=3), updated)
            self.release.set()
            self.assertIn(slow.result(timeout=3), (original, updated))
            reads = reader.call_count
            self.assertEqual(self.load(name), updated)
            self.assertEqual(reader.call_count, reads, 'late result evicted the fresh entry')

    def test_version_can_change_between_final_stat_and_cache_publication(self):
        name = 'stat-race.jsonl'
        original = [{'t_ms': 0}]
        updated = original + [{'t_ms': 500}]
        self.write(name, original)
        stamped = threading.Event()
        worker = threading.local()
        real_stat = os.stat

        def read(path, **kwargs):
            rows = read_report_rows(path, **kwargs)
            if rows == original:
                worker.old_path = path
            return rows

        def stat(path, *args, **kwargs):
            snapshot = real_stat(path, *args, **kwargs)
            if path == getattr(worker, 'old_path', None):
                del worker.old_path
                stamped.set()
                self.assertTrue(self.release.wait(12))
            return snapshot

        with patch('platform_capture.read_report_rows', side_effect=read) as reader, patch('os.stat', stat):
            slow = self.pool.submit(self.load, name)
            self.assertTrue(stamped.wait(3))
            self.write(name, updated)
            fresh = self.pool.submit(self.load, name)
            self.assertEqual(fresh.result(timeout=3), updated)
            self.release.set()
            self.assertIn(slow.result(timeout=3), (original, updated))
            reads = reader.call_count
            self.assertEqual(self.load(name), updated)
            self.assertEqual(reader.call_count, reads, 'stale stat replaced the new cache entry')

    def test_at_most_two_distinct_reports_are_decoded_at_once(self):
        active = peak = 0
        lock = threading.Lock()
        two = threading.Event()
        excess = threading.Event()
        participants = threading.Barrier(5, timeout=3)

        def read(path, **kwargs):
            nonlocal active, peak
            with lock:
                active += 1
                peak = max(peak, active)
                if active == 2:
                    two.set()
                if active > 2:
                    excess.set()
            try:
                self.assertTrue(self.release.wait(12))
                return read_report_rows(path, **kwargs)
            finally:
                with lock:
                    active -= 1

        def request(name):
            participants.wait()
            return self.load(name)

        with patch('platform_capture.read_report_rows', side_effect=read):
            names = [f'{i}.jsonl' for i in range(5)]
            for name in names:
                self.write(name, [{'id': name}])
            pending = [self.pool.submit(request, n) for n in names]
            self.assertTrue(two.wait(3), 'unrelated loads were serialized')
            self.assertFalse(excess.wait(.2), 'a third decoder started while two were blocked')
            self.release.set()
            for name, future in zip(names, pending):
                self.assertEqual(future.result(timeout=3), [{'id': name}])
            self.assertEqual(peak, 2)

    def test_android_raw_and_chart_views_remain_distinct(self):
        name = 'android.jsonl'
        meta = {'event': 'meta', 'platform': 'android', 'schema_version': 3,
                'frame_interval_mode': 'surfaceflinger_observed'}
        samples = [{'t_ms': i * 1000, 'net': {'rx_kbps': 2, 'tx_kbps': 1},
                    'metric_meta': {'net': {'seq': i, 'sampled_at_ms': i * 1000}}}
                   for i in range(2)]
        raw = [meta, *samples]
        chart = [{**meta, 'android_network_totals': {'up': 1024, 'down': 2048}}, *samples]
        self.write(name, raw)
        participants = threading.Barrier(4, timeout=3)

        def request(view):
            participants.wait()
            return self.load(name, view)

        with patch('history_chart_cache.MIN_REPORT', 1):
            jobs = [self.pool.submit(request, v) for v in (False, 'compact', 'compact', False)]
            self.assertEqual([f.result(timeout=3) for f in jobs], [raw, chart, chart, raw])
            self.assertEqual(self.load(name), raw)
            self.assertEqual(self.load(name, 'compact'), chart)

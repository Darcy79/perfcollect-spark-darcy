from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'src'))
from perfcollectharmony import catalog


def make_capture(root, run_id='20261008_120000'):
    folder = root / run_id
    folder.mkdir()
    path = folder / 'capture.jsonl'
    path.write_text(json.dumps({'event':'meta','schema_version':1,'capture_mode':'session','package':'app'}) + '\n' + json.dumps({'event':'sample'}) + '\n', encoding='utf-8')
    return path


class CatalogCacheTests(unittest.TestCase):
    def test_hits_snapshots_and_capture_report_invalidation(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            path = make_capture(root)
            cache = catalog.RunCatalog(root)
            with patch.object(catalog, '_read_run', wraps=catalog._read_run) as read:
                first = cache.list()
                first[0]['report_result']['status'] = 'corrupted by caller'
                self.assertEqual(catalog.list_runs(root), cache.list())
                self.assertEqual(2, read.call_count)  # one cached miss, one uncached API read
                with path.open('a', encoding='utf-8') as handle:
                    handle.write(json.dumps({'event':'sample'}) + '\n')
                self.assertEqual(2, cache.list()[0]['sample_count'])
                path.with_name('report_error.json').write_text(json.dumps({'status':'failed','reason':'test'}), encoding='utf-8')
                self.assertEqual('failed', cache.list()[0]['report_result']['status'])
                path.with_suffix('.html').write_text('report', encoding='utf-8')
                self.assertTrue(cache.list()[0]['has_report'])
                self.assertEqual('complete', cache.list()[0]['report_result']['status'])
                path.with_suffix('.html').unlink()
                self.assertEqual('failed', cache.list()[0]['report_result']['status'])
                self.assertEqual(6, read.call_count)
                self.assertEqual(catalog.list_runs(root), cache.list())

    def test_capacity_preserves_newest_hits_and_prunes_removed_runs(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            paths = [make_capture(root, f'20261008_12000{i}') for i in range(3)]
            cache = catalog.RunCatalog(root, capacity=2)
            with patch.object(catalog, '_read_run', wraps=catalog._read_run) as read:
                self.assertEqual(3, len(cache.list()))
                self.assertEqual(3, len(cache.list()))
                self.assertEqual(4, read.call_count)  # only oldest overflow run reread
                self.assertEqual(2, len(cache._entries))
                paths[2].unlink()
                paths[2].parent.rmdir()
                self.assertEqual(2, len(cache.list()))
                self.assertNotIn(paths[2], cache._entries)

    def test_concurrent_requests_parse_unchanged_run_once(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            make_capture(root)
            cache = catalog.RunCatalog(root)
            barrier = threading.Barrier(4)
            def fetch():
                barrier.wait(2)
                return cache.list()
            with patch.object(catalog, '_read_run', wraps=catalog._read_run) as read, ThreadPoolExecutor(max_workers=4) as pool:
                results = list(pool.map(lambda _: fetch(), range(4)))
                self.assertTrue(all(result == results[0] for result in results))
                self.assertEqual(1, read.call_count)

    def test_file_changing_during_scan_is_not_cached(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            path = make_capture(root)
            cache = catalog.RunCatalog(root)
            original = catalog._read_run
            def changing(candidate):
                info = original(candidate)
                with candidate.open('a', encoding='utf-8') as handle:
                    handle.write('\n')
                return info
            with patch.object(catalog, '_read_run', side_effect=changing):
                cache.list()
            self.assertEqual({}, cache._entries)
            cache.list()
            self.assertEqual(1, len(cache._entries))


    def test_active_controller_progress_skips_scan_then_final_state_is_read(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp);path = make_capture(root);cache = catalog.RunCatalog(root)
            active = {'phase': 'running', 'run_id': path.parent.name,
                      'package': 'com.example.app', 'sample_count': 123}
            with patch.object(catalog, '_read_run', wraps=catalog._read_run) as read:
                rows = cache.list(active=active)
                self.assertEqual(123, rows[0]['sample_count'])
                self.assertEqual('incomplete', rows[0]['status'])
                read.assert_not_called();self.assertFalse(cache._entries)
                with path.open('a', encoding='utf-8') as handle:
                    handle.write(json.dumps({'event': 'end', 'status': 'complete'}) + '\n')
                active['phase'] = 'complete'
                self.assertEqual('complete', cache.list(active=active)[0]['status'])
                self.assertEqual(1, read.call_count)
                self.assertEqual(1, cache.list()[0]['sample_count'])
                self.assertEqual(1, read.call_count)

    def test_active_shortcut_never_creates_missing_run_or_hides_other_records(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp);path = make_capture(root);cache = catalog.RunCatalog(root)
            active = {'phase': 'running', 'run_id': '20261008_120001',
                      'package': 'com.example.app', 'sample_count': 999}
            self.assertEqual(catalog.list_runs(root), cache.list(active=active))
            for values in ({'phase': 'failed'}, {'sample_count': True}, {'run_id': '../bad'}):
                invalid = {**active, 'run_id': path.parent.name, **values}
                self.assertEqual(catalog.list_runs(root), cache.list(active=invalid))

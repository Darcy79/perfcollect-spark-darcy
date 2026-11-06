from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from test_report import fixture_rows
from perfcollectharmony.page_index import PageIndexCache
from perfcollectharmony.report import ReportError, load_capture, load_view_page


class PageIndexTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / 'capture.jsonl'
        self.meta, self.samples = fixture_rows()

    def write(self, path=None):
        path = path or self.path
        rows = [self.meta, {'event': 'raw_chunk', 'stdout': '中文原文'}, *self.samples]
        path.write_bytes(('\r\n\r\n'.join(json.dumps(row, ensure_ascii=False) for row in rows) + '\r\n').encode('utf-8'))
        return path

    def test_pages_match_streaming_with_unicode_blank_lines_and_crlf(self):
        self.write()
        cache = PageIndexCache(stride=2)
        for offset, limit in ((0, 2), (1, 2), (2, 1), (3, 2), (100, 1)):
            self.assertEqual(load_view_page(self.path, offset=offset, limit=limit),
                             cache.load(self.path, offset=offset, limit=limit))
        self.assertEqual([2], [p['round'] for p in cache.load(self.path, offset=2)['points']])

    def test_repeated_and_concurrent_requests_validate_once(self):
        self.write()
        cache = PageIndexCache(stride=2)
        with patch('perfcollectharmony.page_index.load_capture', wraps=load_capture) as scan:
            with ThreadPoolExecutor(max_workers=4) as pool:
                results = list(pool.map(lambda _: cache.load(self.path, offset=1, limit=1), range(8)))
            self.assertEqual(1, scan.call_count)
        self.assertTrue(all(result == results[0] for result in results))
        results[0]['meta']['device']['model'] = 'edited'
        self.assertEqual('MODEL', cache.load(self.path)['meta']['device']['model'])

    def test_appended_malformed_data_invalidates_and_is_not_hidden(self):
        self.write()
        cache = PageIndexCache()
        cache.load(self.path, limit=1)
        with self.path.open('ab') as handle:
            handle.write(b'{broken}\n')
        with self.assertRaises(ReportError):
            cache.load(self.path, limit=1)
        self.assertFalse(cache._entries)

    def test_changed_omitted_metric_is_revalidated(self):
        self.write()
        cache = PageIndexCache()
        cache.load(self.path, limit=1)
        self.samples[-1]['metrics']['fps']['value'] = 'bad'
        self.write()
        with self.assertRaises(ReportError):
            cache.load(self.path, limit=1)

    def test_capacity_and_total_checkpoint_budget_evict_oldest(self):
        cache = PageIndexCache(capacity=2, checkpoint_budget=3, stride=2)
        paths = [self.write(Path(self.temp.name) / f'{n}.jsonl') for n in range(3)]
        for path in paths:
            cache.load(path)
        self.assertEqual([paths[-1].resolve()], list(cache._entries))
        self.assertLessEqual(sum(len(e['checkpoints']) for e in cache._entries.values()), 3)
        cache = PageIndexCache(capacity=1)
        for path in paths:
            cache.load(path)
        self.assertEqual([paths[-1].resolve()], list(cache._entries))

    def test_oversized_index_falls_back_without_cache(self):
        self.write()
        cache = PageIndexCache(checkpoint_budget=1, stride=1)
        self.assertEqual(load_view_page(self.path, offset=1), cache.load(self.path, offset=1))
        self.assertFalse(cache._entries)
        def mutate(*args, **kwargs):
            page = load_view_page(*args, **kwargs)
            with self.path.open('ab') as handle:
                handle.write(b'\n')
            return page
        with patch('perfcollectharmony.page_index.load_view_page', side_effect=mutate):
            with self.assertRaisesRegex(ReportError, '发生变化'):
                cache.load(self.path)

    def test_report_artifact_refreshes_without_rebuilding_capture(self):
        self.meta.pop('rounds')
        self.meta['capture_mode'] = 'session'
        self.write()
        cache = PageIndexCache()
        self.assertEqual('missing', cache.load(self.path)['meta']['report_result']['status'])
        self.path.with_suffix('.html').write_text('report', encoding='utf-8')
        with patch('perfcollectharmony.page_index.load_capture', wraps=load_capture) as scan:
            self.assertEqual('complete', cache.load(self.path)['meta']['report_result']['status'])
            scan.assert_not_called()

    def test_mutation_during_validation_is_rejected(self):
        self.write()
        cache = PageIndexCache()
        def mutate(*args, **kwargs):
            result = load_capture(*args, **kwargs)
            with self.path.open('ab') as handle:
                handle.write(b'\n')
            return result
        with patch('perfcollectharmony.page_index.load_capture', side_effect=mutate):
            with self.assertRaisesRegex(ReportError, '发生变化'):
                cache.load(self.path)
        self.assertFalse(cache._entries)

    def test_invalid_bounds_and_utf8_are_explicit_errors(self):
        self.write()
        for kwargs in ({'offset': -1}, {'offset': True}, {'limit': 0}, {'limit': 1001}):
            with self.assertRaises(ValueError):
                PageIndexCache().load(self.path, **kwargs)
        with self.path.open('ab') as handle:
            handle.write(b'\xff\n')
        with self.assertRaisesRegex(ReportError, 'UTF-8'):
            PageIndexCache().load(self.path)

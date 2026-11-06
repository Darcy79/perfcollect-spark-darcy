from private_recordings import LocalRecording, fixture_pid, fixture_pid_text
import hashlib
import json
from pathlib import Path
import sys
import unittest
from copy import deepcopy

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'src'))
from perfcollectharmony.testing_stream import TestingLogParser, TestingPreviewSession, TestingStreamError, frame_identity, frame_quality

FIXTURE = LocalRecording('real_testing_first2_20261021.json')
def raw():
    return FIXTURE['text'].encode()


class TestingStreamTests(unittest.TestCase):
    def test_real_filtered_log_sparse_orders_conversions_missing_and_identity(self):
        self.assertEqual(FIXTURE['text_sha256'], hashlib.sha256(raw()).hexdigest())
        parser = TestingLogParser(); frames = parser.feed(raw())
        self.assertEqual([1, 2], [f['frame_id'] for f in frames])
        first = frames[0]
        self.assertEqual(fixture_pid_text('<other>'), first['fields']['ProcId'])
        self.assertNotIn('ProcAppName', first['fields'])
        self.assertEqual(('61554', '60.11', 'unverified'), tuple(first['values']['pss'][key]
            for key in ('reported_text', 'converted_text', 'conversion_unit')))
        self.assertTrue(first['values']['ashmem']['missing'])
        self.assertEqual('SEVERE', first['line_levels']['ashmem'])
        self.assertEqual('pid_matches_name_unverified', frame_identity(first, fixture_pid('other'))['status'])
        self.assertEqual('mismatch', frame_identity(first, fixture_pid('host'))['status'])
        self.assertFalse(parser.close(require_complete=True)['capture_completed'])

    def test_all_byte_boundaries_match_whole_snapshot_without_early_partial_frame(self):
        expected = TestingLogParser().feed(raw())
        for size in (1, 7, 1024):
            parser = TestingLogParser(); frames = []
            for offset in range(0, len(raw()), size): frames.extend(parser.feed(raw()[offset:offset+size]))
            self.assertEqual(expected, frames); parser.close(require_complete=True)
        parser = TestingLogParser()
        self.assertEqual([], parser.feed(raw()[:raw().index(b' END=====')]))
        self.assertTrue(parser.close()['incomplete_tail'])

    def test_wrong_end_and_regressed_order_or_duplicate_key_are_rejected(self):
        for data in (raw().replace(b'OUTPUT 1 END', b'OUTPUT 9 END', 1),
                     raw().replace(b'order:7 ProcCpuUsage', b'order:5 ProcCpuUsage', 1),
                     raw().replace(b'order:7 ProcCpuUsage', b'order:7 ProcCpuLoad', 1),
                     raw().replace(b'lastTime 1792546780413', b'lastTime 1', 1)):
            with self.assertRaises(TestingStreamError): TestingLogParser().feed(data)

    def test_time_regression_invalid_utf8_and_missing_end_never_complete(self):
        for data in (raw().replace(b'at 1792546780413', b'at 1', 1),
                     raw().replace(b'ProcCpuLoad', b'Proc\xffCpuLoad', 1)):
            with self.assertRaises(TestingStreamError): TestingLogParser().feed(data)
        parser = TestingLogParser(); parser.feed(raw()[:20])
        with self.assertRaises(TestingStreamError): parser.close(require_complete=True)
        rollback = raw().replace(b'timestamp=1792546783392', b'timestamp=1792546780413').replace(b'at 1792546783392', b'at 1792546780413')
        with self.assertRaisesRegex(TestingStreamError, 'source time not increasing'):
            TestingLogParser().feed(rollback)

    def test_suspect_memory_is_flagged_without_correction_exclusion_or_sample_publication(self):
        frame = TestingLogParser().feed(raw())[0]
        self.assertEqual([], frame['quality_observations'])
        frame['fields']['pss'] = '61630000(60185.55)'
        frame['values']['pss'] = {'logged_text': '61630000(60185.55)', 'reported_text': '61630000', 'converted_text': '60185.55'}
        before = deepcopy(frame)
        quality = frame_quality(frame)
        self.assertEqual(before, frame)
        self.assertEqual('suspect', quality[0]['status'])
        self.assertFalse(quality[0]['correction_applied']); self.assertFalse(quality[0]['statistical_exclusion_applied'])
        self.assertEqual('61630000(60185.55)', frame['fields']['pss'])
        self.assertEqual(0, frame['production_sample_count'])

    def test_total_line_frame_and_frame_count_budgets_fail_closed(self):
        for budget in ({'max_bytes': 8}, {'max_line_bytes': 8}, {'max_frame_bytes': 20}, {'max_frames': 1}):
            with self.assertRaises(TestingStreamError): TestingLogParser(**budget).feed(raw())

    def test_raw_precedes_preview_and_even_pid_match_has_zero_production_samples(self):
        saved = []; frames = []
        def preview(frame):
            self.assertEqual(raw(), b''.join(saved)); frames.append(frame)
        session = TestingPreviewSession(fixture_pid('other'), raw_sink=saved.append, on_frame=preview, start_ns=0)
        result = session.step(raw(), now_ns=1)
        self.assertEqual('preview_only', result['status']); self.assertEqual(2, len(frames))
        self.assertTrue(all(f['production_sample_count'] == 0 and f['mini_program_attribution'] == 'unknown' for f in frames))

    def test_selected_pid_mismatch_preserves_raw_but_never_calls_preview(self):
        saved = []; frames = []
        session = TestingPreviewSession(fixture_pid('host'), raw_sink=saved.append, on_frame=frames.append, start_ns=0)
        result = session.step(raw(), now_ns=1)
        self.assertEqual(('failed', 'target_mismatch', 0), (result['status'], result['reason'], result['production_sample_count']))
        self.assertEqual(raw(), b''.join(saved)); self.assertEqual([], frames)
        with self.assertRaises(TestingStreamError): session.step(b'', now_ns=2)

    def test_stop_and_idle_wall_timeout_discard_partial_without_claiming_remote_stop(self):
        for kind in ('stop', 'idle', 'wall'):
            session = TestingPreviewSession(fixture_pid('other'), raw_sink=lambda b: None, on_frame=lambda f: self.fail('partial published'),
                start_ns=0, idle_timeout_ns=10, wall_timeout_ns=20)
            session.step(raw()[:20], now_ns=1)
            result = session.step(b'', now_ns=2 if kind == 'stop' else 11 if kind == 'idle' else 20, stop=kind == 'stop')
            self.assertEqual({'stop': 'caller_stop', 'idle': 'idle_timeout', 'wall': 'wall_timeout'}[kind], result['reason'])
            self.assertTrue(result['incomplete_tail']); self.assertFalse(result['capture_completed'])
            self.assertEqual(0, result['production_sample_count'])

    def test_sink_callback_failure_budget_and_clock_failures_end_preview(self):
        for name in ('raw', 'callback', 'budget', 'clock'):
            saved = []
            session = TestingPreviewSession(fixture_pid('other'), raw_sink=(lambda b: False) if name == 'raw' else saved.append,
                on_frame=(lambda f: False) if name == 'callback' else (lambda f: None), start_ns=0,
                **({'max_bytes': 8} if name == 'budget' else {}))
            if name == 'budget':
                result = session.step(raw(), now_ns=1)
                self.assertEqual(len(raw()), result['unretained_input_bytes']); self.assertEqual([], saved)
            elif name == 'clock':
                session.step(b'', now_ns=1)
                with self.assertRaises(TestingStreamError): session.step(raw(), now_ns=0)
            else:
                with self.assertRaises(TestingStreamError): session.step(raw(), now_ns=1)
            self.assertEqual('failed', session.outcome['status']); self.assertTrue(session.parser.closed)

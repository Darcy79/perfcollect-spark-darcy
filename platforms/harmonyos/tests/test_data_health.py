from private_recordings import local_recording
from pathlib import Path
import json
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from perfcollectharmony.data_health import summarize, summarize_capture  # noqa: E402


class DataHealthTests(unittest.TestCase):
    def test_real_excerpt_intervals_gap_and_missing_reasons(self):
        rows = [json.loads(line) for line in
                (local_recording('real_capture_excerpt.jsonl')).read_text(
                    encoding="utf-8").splitlines()]
        before = json.dumps(rows, sort_keys=True)
        samples = [rows[index + 1] for index in (0, 1, 10, 11)]
        result = summarize(samples, rows[0])
        self.assertEqual(before, json.dumps(rows, sort_keys=True))
        self.assertEqual(4, result["sample_count"])
        self.assertEqual(11014, result["span_ms"])
        self.assertEqual((990, 1396, 8628),
                         (result["interval_min_ms"], result["interval_median_ms"],
                          result["interval_max_ms"]))
        self.assertEqual([10], result["interval_outlier_rounds"])
        self.assertEqual([[1, 10]], result["gap_rounds"])
        self.assertEqual([], result["target_changed_rounds"])
        self.assertEqual({"valid_count": 0, "missing_count": 4,
                          "reason_code": {"not_applicable": 4}},
                         result["metrics"]["child_pss"])
        self.assertEqual(4, result["metrics"]["mem_ttf_kb"]["valid_count"])

    def test_empty_missing_and_changed_target(self):
        empty = summarize([], {"pid": 1, "package": "a"})
        self.assertEqual(0, empty["sample_count"])
        self.assertIsNone(empty["interval_median_ms"])
        rows = [
            {"event": "sample", "round": 0, "ts": 1000,
             "proc": {"pid": 1, "name": "a"},
             "metrics": {"fps": {"value": None, "reason_code": "unknown_na"}}},
            {"event": "sample", "round": 1, "ts": 2000,
             "proc": {"pid": 2, "name": "a"}, "metrics": {}},
        ]
        result = summarize(rows, {"pid": 1, "package": "a"})
        self.assertEqual([1], result["target_changed_rounds"])
        self.assertEqual({"unknown_na": 1, "missing_field": 1},
                         result["metrics"]["fps"]["reason_code"])


class StreamingHealthTests(unittest.TestCase):
    def test_disk_summary_matches_fixture_and_late_metric_missing_counts(self):
        fixture = local_recording('real_capture_excerpt.jsonl')
        rows = [json.loads(line) for line in fixture.read_text(encoding='utf-8').splitlines()]
        self.assertEqual(summarize(rows, rows[0]), summarize_capture(fixture, rows[0]))
        rows = [{'event': 'sample', 'round': i, 'ts': t, 'metrics': m}
                for i, (t, m) in enumerate([(1000, {}), (2000, {'fps': {'value': 60}}),
                                            (5000, {}), (6000, {'fps': {'value': None}}),
                                            (7000, {})])]
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / 'capture.jsonl'
            path.write_text('\n'.join(json.dumps(row) for row in rows), encoding='utf-8')
            result = summarize_capture(path, {})
        self.assertEqual(1000.0, result['interval_median_ms'])
        self.assertEqual([[1, 2]], result['gap_rounds'])
        self.assertEqual({'valid_count': 1, 'missing_count': 4,
                          'reason_code': {'missing_field': 4}}, result['metrics']['fps'])


if __name__ == "__main__":
    unittest.main()

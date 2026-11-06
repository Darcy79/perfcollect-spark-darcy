from private_recordings import local_recording
from pathlib import Path
import json
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from perfcollectharmony.report import (  # noqa: E402
    ReportError, build_view_model, export_html, load_capture, load_view_model, load_view_page, render_html,
)


def fixture_rows():
    meta = {"event": "meta", "schema_version": 1, "rounds": 3,
            "package": "com.example.app", "device": {"model": "MODEL", "os": "OS"},
            "raw_stdout": "complete raw evidence"}
    samples = []
    for index in range(3):
        fps_value = None if index == 1 else 60 + index
        samples.append({
            "event": "sample", "round": index, "ts": 1000 + index * 1000,
            "metrics": {
                "fps": {"value": fps_value, "unit": "fps", "source": "SP_daemon.fps",
                        "source_version": "unknown", "scope": "process",
                        "reason_code": "not_applicable" if fps_value is None else None},
                "mem_pss_kb": {"value": 120000 + index, "unit": "kB",
                               "source": "SP_daemon.pss", "source_version": "unknown",
                               "scope": "process", "reason_code": None},
            },
        })
    return meta, samples


class ReportTests(unittest.TestCase):
    def test_real_capture_excerpt_renders(self):
        path = local_recording('real_capture_excerpt.jsonl')
        meta, samples = load_capture(path)
        self.assertEqual(12, len(samples))
        self.assertEqual(list(range(12)), [row["round"] for row in samples])
        html = render_html(build_view_model(meta, samples))
        self.assertIn("12 个采样点", html)
        self.assertIn("SP_daemon.pss", html)
        self.assertEqual(1538930, samples[0]["metrics"]["mem_pss_kb"]["value"])
        self.assertNotIn("command exec finished!", html)

    def test_sample_event_is_retained_and_missing_breaks_curve(self):
        meta, samples = fixture_rows()
        model = build_view_model(meta, samples)
        self.assertEqual([0, 1000, 2000], [point["t_ms"] for point in model["points"]])
        self.assertEqual("not_applicable", model["points"][1]["metrics"]["fps"]["reason_code"])
        self.assertEqual("SP_daemon.fps", model["points"][0]["metrics"]["fps"]["source"])
        html = render_html(model)
        self.assertIn("有效 2/3", html)
        self.assertIn("not_applicable", html)
        self.assertIn("120000", str(model))  # PSS stays in kB; no Android MB conversion.
        self.assertNotIn("complete raw evidence", html)
        self.assertNotIn("网络速率</h2>", html)

    def test_jsonl_load_and_exclusive_export(self):
        meta, samples = fixture_rows()
        with tempfile.TemporaryDirectory() as temp:
            capture = Path(temp) / "capture.jsonl"
            capture.write_text("\n".join(json.dumps(row) for row in [meta, *samples]),
                               encoding="utf-8")
            loaded_meta, loaded_samples = load_capture(capture)
            self.assertEqual(3, len(loaded_samples))
            self.assertEqual("complete raw evidence", loaded_meta["raw_stdout"])
            output = export_html(capture)
            self.assertEqual(capture.with_suffix(".html"), output)
            self.assertIn("3 个采样点", output.read_text(encoding="utf-8"))
            with self.assertRaises(FileExistsError):
                export_html(capture)

    def test_compact_view_matches_full_projection_and_excludes_raw_fields(self):
        meta, samples = fixture_rows()
        samples[0]['raw_fields'] = {'payload': 'x' * 10000}
        samples[0]['metrics']['unshown'] = {'value': 42}
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / 'capture.jsonl'
            path.write_text('\n'.join(json.dumps(row) for row in [meta, *samples]), encoding='utf-8')
            compact_meta, compact_samples = load_capture(path, compact=True)
            self.assertNotIn('raw_stdout', compact_meta)
            self.assertNotIn('raw_fields', compact_samples[0])
            self.assertNotIn('unshown', compact_samples[0]['metrics'])
            self.assertEqual(build_view_model(meta, samples), load_view_model(path))

    def test_pages_preserve_global_time_and_all_points(self):
        meta, samples = fixture_rows()
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / 'capture.jsonl'
            path.write_text('\n'.join(json.dumps(row) for row in [meta, *samples]), encoding='utf-8')
            first = load_view_page(path, limit=2)
            last = load_view_page(path, offset=2, limit=2)
            self.assertEqual(load_view_model(path)['points'], first['points'] + last['points'])
            self.assertEqual(2000, last['points'][0]['t_ms'])
            self.assertEqual({'offset': 2, 'limit': 2, 'total': 3, 'has_next': False}, last['page'])
            self.assertEqual([], load_view_page(path, offset=100)['points'])
            for offset, limit in [(-1, 2), (0, 0), (0, 1001)]:
                with self.assertRaises(ValueError):
                    load_view_page(path, offset=offset, limit=limit)

    def test_page_does_not_hide_invalid_omitted_metric(self):
        meta, samples = fixture_rows()
        samples[-1]['metrics']['fps']['value'] = 'invalid'
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / 'capture.jsonl'
            path.write_text('\n'.join(json.dumps(row) for row in [meta, *samples]), encoding='utf-8')
            with self.assertRaises(ReportError):
                load_view_page(path, limit=1)

    def test_bad_structure_is_rejected(self):
        meta, samples = fixture_rows()
        with tempfile.TemporaryDirectory() as temp:
            capture = Path(temp) / "capture.jsonl"
            capture.write_text("\n".join(json.dumps(row) for row in [*samples, meta]),
                               encoding="utf-8")
            with self.assertRaisesRegex(ReportError, "缺少 meta"):
                load_capture(capture)
            meta["rounds"] = 4
            capture.write_text("\n".join(json.dumps(row) for row in [meta, *samples]),
                               encoding="utf-8")
            with self.assertRaisesRegex(ReportError, "数量不符"):
                load_capture(capture)

    def test_unit_mismatch_and_html_escaping(self):
        meta, samples = fixture_rows()
        meta["package"] = '<script>alert("x")</script>'
        html = render_html(build_view_model(meta, samples))
        self.assertNotIn("<script>", html)
        self.assertIn("&lt;script&gt;", html)
        samples[0]["metrics"]["fps"]["unit"] = "ms"
        with self.assertRaisesRegex(ReportError, "单位"):
            build_view_model(meta, samples)

    def test_invalid_number_does_not_silently_disappear(self):
        meta, samples = fixture_rows()
        samples[0]["metrics"]["fps"]["value"] = "60"
        with self.assertRaisesRegex(ReportError, "有效数字"):
            build_view_model(meta, samples)


class TimingGapTests(unittest.TestCase):
    def test_gap_breaks_line_without_dropping_points(self):
        from perfcollectharmony.report import _chart, timing_summary
        points = [{'t_ms': t, 'metrics': {'fps': {'value': 60}}}
                  for t in [0, 1000, 2000, 5000, 6000]]
        self.assertEqual({'threshold_ms': 2000.0, 'gap_count': 1,
                          'max_interval_ms': 3000}, timing_summary(points))
        chart = _chart(points, 'fps', 'fps')
        self.assertEqual(2, chart.count('<polyline'))
        self.assertEqual(5, chart.count('<circle'))

    def test_single_point_has_no_interval(self):
        from perfcollectharmony.report import timing_summary
        self.assertIsNone(timing_summary([{'t_ms': 0}])['max_interval_ms'])


if __name__ == "__main__":
    unittest.main()

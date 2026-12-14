import gzip
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from platforms.android.android_aggregation import SampleAggregator
from platforms.android.android_frame_history import restore_android_frame_intervals
from platforms.android.android_sampling import android_record_sink, project_android_recording
from perfcollect.storage.capture_storage import report_detail_path
from platform_capture import read_report_rows
from perfcollect.capture.sampling import MetricMailbox


def frames(stamps, gaps, *, layer="SurfaceView[test]#1", generation=1, flags=()):
    return {"available": True, "source": "surfaceflinger_latency",
            "clock_domain": "device_surfaceflinger", "layer": layer,
            "layer_generation": generation, "coverage_flags": list(flags),
            "timestamps_ns": [str(stamp) for stamp in stamps],
            "intervals_ns": [str(gap) if gap is not None else None for gap in gaps]}


class ReportIntervalsTests(unittest.TestCase):
    def setUp(self):
        self.mailbox = MetricMailbox({"fps": 2})
        self.aggregator = SampleAggregator(100)

    def publish(self, batch=None, *, source=None):
        value = {"fps": 60, "layer": batch["layer"]} if batch else {"fps": None}
        if source:
            value["source"] = source
        if batch:
            value["_raw_frames"] = batch
        recording = {}
        project_android_recording("fps", value, recording)
        self.mailbox.publish("fps", value, 100.1)
        return value, recording

    def row(self, generation=0):
        return self.aggregator.build(
            100.2, "test.package", *self.mailbox.snapshot(["fps"], ["fps"]),
            target_generation=generation)

    def test_pending_windows_are_flattened_in_order_once(self):
        self.publish(frames([100, 110, 120], [None, 10, 10], flags=["initial_buffer"]))
        value, recording = self.publish(frames([130, 600_000_130], [10, 600_000_000]))
        row = self.row()
        self.assertEqual(row["frame_intervals_ns"], [10, 10, 10, 600_000_000])
        self.assertEqual(row["fps"], row["fps_windows"][-1]["data"])
        self.assertEqual(row["fps"], {"fps": 60, "layer": "SurfaceView[test]#1"})
        recorded = []
        android_record_sink(lambda *args: recorded.append(args))("fps", value, None, recording)
        self.assertEqual(recorded[0][1], row["fps"])
        self.assertEqual(recorded[0][3]["frames"]["timestamps_ns"], ["130", "600000130"])
        self.assertNotIn("frame_intervals_ns", self.row())

    def test_empty_buffer_and_non_sf_break_coverage(self):
        self.publish(frames([100, 110], [None, 10]))
        self.row()
        self.publish(frames([], [], flags=["empty_buffer"]))
        self.assertNotIn("frame_intervals_ns", self.row())
        self.publish(frames([130, 150], [20, 20]))
        self.assertEqual(self.row()["frame_intervals_ns"], [20])
        self.publish(frames([155, 158], [5, 3]), source="gfxinfo")
        self.assertNotIn("frame_intervals_ns", self.row())
        self.publish(frames([110, 150, 160, 172], [None, 40, 10, 12], generation=2))
        self.assertEqual(self.row()["frame_intervals_ns"], [12])

    def test_layer_target_regression_and_sequence_changes_break_coverage(self):
        self.publish(frames([10, 20], [None, 10]))
        self.row()
        self.publish(frames([30, 42], [10, 12], layer="SurfaceView[test]#2"))
        self.assertEqual(self.row()["frame_intervals_ns"], [12])
        self.publish(frames([15, 24], [None, 9], layer="SurfaceView[test]#2",
                            flags=["timestamp_regression"]))
        self.assertEqual(self.row()["frame_intervals_ns"], [9])
        self.publish(frames([30, 35], [6, 5], layer="SurfaceView[test]#2"))
        self.assertEqual(self.row(generation=1)["frame_intervals_ns"], [5])
        self.publish(frames([40], [5], layer="SurfaceView[test]#2"))
        self.publish(frames([45, 55], [5, 10], layer="SurfaceView[test]#2"))
        self.publish(frames([65], [10], layer="SurfaceView[test]#2"))
        self.assertEqual(self.row(generation=1)["frame_intervals_ns"], [10, 10])

    def test_replayed_buffer_cannot_restore_coverage_before_a_fresh_frame(self):
        self.publish(frames([100, 110], [None, 10]))
        self.row()
        self.publish()
        self.row()
        self.publish(frames([100, 110], [None, 10], generation=2, flags=["initial_buffer"]))
        self.assertNotIn("frame_intervals_ns", self.row())
        self.publish(frames([130, 145], [20, 15], generation=2))
        self.assertEqual(self.row()["frame_intervals_ns"], [15])


class HistoryIntervalsTests(unittest.TestCase):
    def setUp(self):
        self.folder = TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.report = Path(self.folder.name) / "capture.jsonl"
        self.sidecar = self.report.with_suffix(".samples.jsonl")
        self.data = {"fps": 60, "layer": "SurfaceView[test]#1"}
        self.rows = [
            {"event": "meta", "schema_version": 3, "ts": 99.5, "platform": "android",
             "fps_window_mode": "preserved", "metric_freshness_mode": "sampled_at"},
            {"t_ms": 500.0, "ts": 100.5, "target": "test.package",
             "fps_windows": [{"seq": 2, "sampled_t_ms": 490.0, "data": self.data}]}]
        self.samples = [
            {"event": "meta", "schema_version": 1, "recording": "per_sample",
             "frame_interval_semantics": "observed_present_interval"},
            self.sample(1, 100.05, frames([100, 120], [None, 20])),
            {"event": "metric_sample", "seq": 2, "metric": "cpu"},
            self.sample(3, 100.49, frames([150, 190], [30, 40])),
            {"event": "capture_end", "samples": 3}]

    def sample(self, seq, completed_at, batch):
        return {"event": "metric_sample", "seq": seq, "metric": "fps",
                "data": self.data, "timing": {"host_completed_at": completed_at},
                "target": "test.package", "target_generation": 0, "frames": batch}

    def restore(self):
        original = "".join(json.dumps(row) + "\n" for row in self.samples)
        self.sidecar.write_text(original, encoding="utf-8")
        restore_android_frame_intervals(self.report, self.rows)
        self.assertEqual(self.sidecar.read_text(encoding="utf-8"), original)
        return self.rows[1]

    def test_complete_sidecar_matches_the_fps_ordinal_and_window_time(self):
        self.assertEqual(self.restore()["frame_intervals_ns"], [30, 40])

    def test_mismatched_completion_is_not_used(self):
        self.samples[3]["timing"]["host_completed_at"] = 100.48
        self.assertNotIn("frame_intervals_ns", self.restore())

    def test_truncated_and_missing_sidecars_leave_fields_absent(self):
        restore_android_frame_intervals(self.report, self.rows)
        self.assertNotIn("frame_intervals_ns", self.rows[1])
        self.samples.pop()
        self.assertNotIn("frame_intervals_ns", self.restore())

    def test_interrupted_sidecar_does_not_supply_a_cross_read_interval(self):
        self.samples[1].update(frames={"available": False})
        self.assertEqual(self.restore()["frame_intervals_ns"], [40])

    def test_dropped_report_window_blocks_the_first_cross_read_interval(self):
        self.rows[1]["fps_windows_dropped"] = 1
        self.assertEqual(self.restore()["frame_intervals_ns"], [40])

    def test_public_chart_reader_enriches_rows_without_mutating_the_report(self):
        original = "".join(json.dumps(row) + "\n" for row in self.rows)
        self.report.write_text(original, encoding="utf-8")
        self.sidecar.write_text("".join(json.dumps(row) + "\n" for row in self.samples),
                                encoding="utf-8")
        rows = read_report_rows(self.report, verify_evidence=False)
        self.assertEqual(rows[1]["frame_intervals_ns"], [30, 40])
        self.assertEqual(self.report.read_text(encoding="utf-8"), original)

    def test_public_chart_reader_restores_nested_gzip_sidecar_and_prefers_plain_when_present(self):
        original = "".join(json.dumps(row) + "\n" for row in self.rows)
        self.report.write_text(original, encoding="utf-8")
        sidecar = Path(report_detail_path(self.report, ".samples.jsonl.gz", create_directory=True))
        content = "".join(json.dumps(row) + "\n" for row in self.samples).encode("utf-8")
        sidecar.write_bytes(gzip.compress(content))
        self.assertEqual(read_report_rows(self.report, verify_evidence=False)[1]["frame_intervals_ns"], [30, 40])
        self.sidecar.write_bytes(b"{}\n")
        self.assertNotIn("frame_intervals_ns", read_report_rows(self.report, verify_evidence=False)[1])
        self.assertEqual(self.report.read_text(encoding="utf-8"), original)

    def test_truncated_gzip_never_projects_already_read_samples(self):
        sidecar = self.sidecar.with_suffix(".jsonl.gz")
        content = "".join(json.dumps(row) + "\n" for row in self.samples).encode("utf-8")
        sidecar.write_bytes(gzip.compress(content)[:-6])
        restore_android_frame_intervals(self.report, self.rows)
        self.assertNotIn("frame_intervals_ns", self.rows[1])

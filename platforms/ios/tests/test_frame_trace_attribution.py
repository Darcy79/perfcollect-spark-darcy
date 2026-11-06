from pathlib import Path
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from perfcollectios.frame_trace_attribution import FrameAttributor as NativeFrameAttributor, SyntheticRuleMetrics, AttributionLimits
from perfcollectios.frame_trace_domains import DomainPolicy
from perfcollectios.frame_trace_decode import KdebugV2Decoder, TRACE_LOST_EVENTS
from test_frame_trace_decode import codes, make_trace, record


TARGET = {"app_id": "com.example.app", "pid": 42, "process_instance": "instance-a"}


class FrameAttributor(NativeFrameAttributor):
    """Existing synthetic fixtures explicitly define CPU0; never a device default."""
    def __init__(self,*args,**kwargs):
        kwargs.setdefault('source_domains',DomainPolicy.synthetic())
        kwargs.setdefault('execution','synthetic')
        super().__init__(*args,**kwargs)


def process(pid, name, app_id=None, instance="instance-a", system=False, threads=None):
    return {"pid": pid, "name": name, "app_id": app_id, "process_instance": instance,
            "process_kind": "system_service" if system else "app",
            "threads": threads}


def mapping(snapshots):
    return {"schema": "frame-trace-process-map-v1", "snapshots": [
        {"host_monotonic_ns": host, "processes": processes} for host, processes in snapshots]}


def decoded(specs):
    threads = ((7, 42, "ExampleApp"), (8, 99, "OtherApp"), (9, 1, "backboardd"))
    entries = [(0x03100000, "CA_Render"), (0x08000000, "DisplayPresent"),
               (TRACE_LOST_EVENTS, "TRACE_LOST_EVENTS")]
    raw = make_trace([record(debugid, ticks, tid=tid, args=args) for debugid, ticks, tid, args in specs],
                     threads=threads)
    decoder = KdebugV2Decoder(trace_codes=codes(entries), time_config={"numer": 125, "denom": 3})
    events = decoder.feed(raw)
    decoder.finish()
    for event in events:
        event["host_received_monotonic_ns"] = 10
    return events


class AttributionTests(unittest.TestCase):
    def test_missing_native_instance_cannot_be_direct_process(self):
        target={**TARGET,'process_instance':None}
        event=decoded([(0x03100000,100,7,(0,0,0,0))])[0]
        rows=mapping([(0,[process(42,'ExampleApp',TARGET['app_id'],instance=None,threads=[{'tid':7}])])])
        evaluator=FrameAttributor(rows,target)
        self.assertEqual(evaluator.evaluate(event)['reason'],'target_native_instance_unknown')
        self.assertFalse(evaluator.finish()['app_metrics_eligible'])

    def test_unavailable_threads_do_not_establish_direct_attribution(self):
        event=decoded([(0x03100000,100,7,(0,0,0,0))])[0]
        evaluator=FrameAttributor(mapping([(0,[process(42,'ExampleApp',TARGET['app_id'],threads=None)])]),TARGET)
        self.assertEqual(evaluator.evaluate(event)['reason'],'target_thread_mapping_unavailable')
        self.assertEqual(evaluator.finish()['attribution_counts']['direct_process'],0)

    def test_thread_mapped_to_other_owner_cannot_satisfy_target_mapping(self):
        event=decoded([(0x03100000,100,7,(0,0,0,0))])[0]
        rows=[process(42,'ExampleApp',TARGET['app_id'],threads=[]),process(99,'Other','other.app',threads=[{'tid':7}])]
        evaluator=FrameAttributor(mapping([(0,rows)]),TARGET)
        self.assertEqual(evaluator.evaluate(event)['category'],'unknown')

    def test_duplicate_budget_exhaustion_and_incomplete_lifecycle_are_explicit(self):
        evaluator=FrameAttributor(mapping([(0,[process(42,'ExampleApp',TARGET['app_id'],threads=[{'tid':7}])])]),
                                   TARGET,limits=AttributionLimits(duplicate_signatures=1))
        for event in decoded([(0x03100000,100,7,(0,0,0,0)),(0x03100000,101,7,(0,0,0,0))]):evaluator.evaluate(event)
        issues=evaluator.finish()['quality']['issue_counts']
        self.assertEqual(issues['duplicate_tracking_budget_exhausted'],1)
        self.assertEqual(issues['lifecycle_coverage_unknown'],1)

    def test_target_non_target_system_display_and_render_are_distinct(self):
        events = decoded([(0x03100000, 100, 7, (1, 0, 0, 0)),
                          (0x03100000, 101, 8, (2, 0, 0, 0)),
                          (0x08000000, 102, 9, (3, 0, 0, 0)),
                          (0x03100000, 103, 9, (4, 0, 0, 0))])
        processes = [process(42, "ExampleApp", TARGET["app_id"], threads=[{"tid": 7}]),
                     process(99, "OtherApp", "com.example.other", threads=[{"tid": 8}]),
                     process(1, "backboardd", system=True, threads=[{"tid": 9}])]
        attributor = FrameAttributor(mapping([(0, processes)]), TARGET, event_loss={"status": "known"})
        categories = [attributor.evaluate(event)["category"] for event in events]
        self.assertEqual(categories, ["direct_process", "unknown", "display_only", "unknown"])
        self.assertEqual(events[-1]["attribution"]["reason"], "system_render_event_requires_object_correlation")
        report = attributor.finish()
        self.assertFalse(report["app_metrics_eligible"])
        self.assertEqual(report["app_fps"]["status"], "not_proven")

    def test_verified_object_and_time_bounds_are_required_for_correlation(self):
        event = decoded([(0x03100000, 100, 9, (77, 0, 0, 0))])[0]
        processes = [process(42, "ExampleApp", TARGET["app_id"], threads=[{"tid": 7}]),
                     process(1, "backboardd", system=True, threads=[{"tid": 9}])]
        attributor = FrameAttributor(mapping([(0, processes)]), TARGET, event_loss={"status": "known"})
        self.assertEqual(attributor.evaluate(event)["category"], "unknown")
        event["render_correlation"] = {"status": "verified", "transaction_id": 77,
                                       "target_pid": 42, "target_process_instance": "instance-a",
                                       "start_native_ticks": 90, "end_native_ticks": 110}
        # A separate evaluator avoids treating the reused exact record as a duplicate-only test.
        attributor = FrameAttributor(mapping([(0, processes)]), TARGET, event_loss={"status": "known"})
        self.assertEqual(attributor.evaluate(event)["category"], "correlated_render_object")
        event["render_correlation"]["end_native_ticks"] = 99
        attributor = FrameAttributor(mapping([(0, processes)]), TARGET, event_loss={"status": "known"})
        self.assertEqual(attributor.evaluate(event)["category"], "unknown")

    def test_pid_tid_reuse_and_target_instance_change_fail_closed(self):
        event = decoded([(0x03100000, 100, 8, (0, 0, 0, 0))])[0]
        snapshots = mapping([(0, [process(99, "OtherApp", "com.example.other", threads=[{"tid": 8}])]),
                             (20, [process(100, "Reused", "com.example.reused", threads=[{"tid": 8}])])])
        # The decoder says pid99; a later snapshot maps the same tid to pid100.
        attributor = FrameAttributor(snapshots, TARGET, event_loss={"status": "known"})
        self.assertEqual(attributor.evaluate(event)["category"], "unknown")
        self.assertEqual(attributor.finish()["quality"]["issue_counts"]["tid_reuse"], 1)

        target = decoded([(0x03100000, 100, 7, (0, 0, 0, 0))])[0]
        snapshots = mapping([(0, [process(42, "ExampleApp", TARGET["app_id"], "instance-a")]),
                             (20, [process(42, "ExampleApp", TARGET["app_id"], "instance-b")])])
        attributor = FrameAttributor(snapshots, TARGET, event_loss={"status": "known"})
        self.assertEqual(attributor.evaluate(target)["category"], "unknown")
        self.assertEqual(target["attribution"]["reason"], "target_process_instance_changed")

    def test_snapshot_instance_must_match_the_requested_native_instance(self):
        target = decoded([(0x03100000, 100, 7, (0, 0, 0, 0))])[0]
        snapshots = mapping([(0, [process(42, "ExampleApp", TARGET["app_id"], "instance-b")])])
        attributor = FrameAttributor(snapshots, TARGET, event_loss={"status": "known"})
        self.assertEqual(attributor.evaluate(target)["reason"], "target_process_instance_mismatch")

    def test_missing_snapshot_mapping_and_target_tid_are_unknown(self):
        events = decoded([(0x03100000, 100, 7, (0, 0, 0, 0))])
        attributor = FrameAttributor(mapping([]), TARGET, event_loss={"status": "known"})
        self.assertEqual(attributor.evaluate(events[0])["reason"], "no_host_time_lifecycle_snapshot")
        processes = [process(42, "ExampleApp", TARGET["app_id"], threads=[{"tid": 70}])]
        attributor = FrameAttributor(mapping([(0, processes)]), TARGET, event_loss={"status": "known"})
        self.assertEqual(attributor.evaluate(events[0])["reason"], "target_tid_missing_from_lifecycle_snapshot")

    def test_duplicate_loss_non_monotonic_and_unknown_loss_quality(self):
        events = decoded([(0x03100000, 100, 7, (1, 0, 0, 0)),
                          (0x03100000, 100, 7, (1, 0, 0, 0)),
                          (TRACE_LOST_EVENTS, 90, 7, (0, 0, 0, 0))])
        processes = [process(42, "ExampleApp", TARGET["app_id"], threads=[{"tid": 7}])]
        attributor = FrameAttributor(mapping([(0, processes)]), TARGET, event_loss={"status": "unknown"})
        for event in events:
            attributor.evaluate(event)
        report = attributor.finish()
        counts = report["quality"]["issue_counts"]
        self.assertEqual(counts["duplicate_records"], 1)
        self.assertEqual(counts["non_monotonic_native_clock"], 1)
        self.assertEqual(counts["lost_notifications"], 1)
        self.assertEqual(counts["unknown_loss_state"], 1)
        self.assertEqual([event["record_seq"] for event in events], [0, 1, 2])
        self.assertFalse(report["app_metrics_eligible"])


class SyntheticCadenceTests(unittest.TestCase):
    def rule(self, debugid, stage="present", expected=None, functions=None):
        result = {"debugid_hex": f"0x{debugid:08x}", "stage": stage, "verified": True}
        if expected is not None:
            result["expected_interval_ticks"] = expected
        if functions is not None:
            result["function_qualifiers"] = functions
        return result

    def event(self, debugid, ticks, function=0):
        return {"debugid": debugid, "native_ticks": ticks, "function_qualifier": function}

    def test_known_30_60_120hz_rates_are_exact_fixture_event_rates(self):
        rules = [self.rule(0x30, expected=4), self.rule(0x60, expected=2), self.rule(0x120, expected=1)]
        metrics = SyntheticRuleMetrics(rules, (1_000_000_000, 120), execution="synthetic")
        for debugid, interval in ((0x30, 4), (0x60, 2), (0x120, 1)):
            for index in range(121):
                metrics.observe(self.event(debugid, index * interval))
        rows = metrics.finish()
        self.assertEqual([row["event_rate_hz"]["value"] for row in rows], [30, 60, 120])
        self.assertTrue(all(row["metric_name"] == "present_event_rate_hz" for row in rows))
        self.assertTrue(all(row["display_fps"] == "not_proven" for row in rows))

    def test_duplicate_missing_and_single_pause_use_actual_tick_intervals(self):
        rules = [self.rule(0x60, expected=2), self.rule(0x30, expected=4), self.rule(0x120, expected=1)]
        metrics = SyntheticRuleMetrics(rules, (1_000_000_000, 120), execution="synthetic")
        for ticks in (0, 2, 2, 4):
            metrics.observe(self.event(0x60, ticks))
        for ticks in (0, 4, 12):
            metrics.observe(self.event(0x30, ticks))
        for ticks in (0, 1, 2, 8):
            metrics.observe(self.event(0x120, ticks))
        rows = metrics.finish()
        self.assertEqual(rows[0]["duplicate_intervals"], 1)
        self.assertEqual(rows[1]["missing_intervals_using_1_5x_expected"], 1)
        self.assertEqual(rows[2]["interval_ticks"]["maximum"], 6)
        self.assertEqual(rows[2]["missing_intervals_using_1_5x_expected"], 1)

    def test_start_end_rule_counts_only_explicit_endpoint(self):
        metrics = SyntheticRuleMetrics([self.rule(0x31, stage="submit", functions=[2])],
                                       (125, 3), execution="synthetic")
        for function in (1, 2, 1, 2):
            metrics.observe(self.event(0x31, function * 100, function))
        row = metrics.finish()[0]
        self.assertEqual(row["event_count"], 2)
        self.assertEqual(row["metric_name"], "submit_event_rate_hz")
        self.assertEqual(row["scope"], "synthetic_event_stream_not_app_or_display")

    def test_device_capture_cannot_use_synthetic_verified_shortcut(self):
        with self.assertRaises(ValueError):
            SyntheticRuleMetrics([self.rule(0x31)], (125, 3), execution="device_capture")


if __name__ == "__main__":
    unittest.main()

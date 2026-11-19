import importlib.metadata
import json
import os
from pathlib import Path
import subprocess
import sys
import unittest

ROOT=Path(__file__).resolve().parents[1]
try: AVAILABLE=importlib.metadata.version("pymobiledevice3")=="11.32.0"
except importlib.metadata.PackageNotFoundError: AVAILABLE=False

@unittest.skipUnless(AVAILABLE,"Pinned SDK unavailable")
class ActualReaderFairnessTests(unittest.TestCase):
    def test_coreprofile_serial_reader_drains_burst_and_bounds_stalled_consumer(self):
        burst=self.fixture("frame_burst")
        self.assertTrue(burst["ordered_exact"])
        self.assertEqual(burst["code"],"complete")
        resumed=self.fixture("frame_pause")
        self.assertTrue(resumed["ordered_exact"])
        waits=resumed["dtx"]["frame_channel_backpressure"]
        self.assertGreater(waits["waits"],0)
        self.assertEqual(waits["waits"],waits["completed"])
        blocked=self.fixture("frame_stalled")
        self.assertEqual(blocked["code"],"budget_exceeded")
        self.assertEqual(blocked["dtx"]["budget_rejection"]["limit"],8)
        self.assertEqual(blocked["dtx"]["budget_rejection"]["wait_cap_s"],1.0)
        cancelled=self.fixture("frame_cancel")
        self.assertEqual(cancelled["code"],"cancelled")
        self.assertIsNone(cancelled["dtx"]["budget_error"])

    def fixture(self,mode):
        child=subprocess.run([sys.executable,"-B",str(ROOT/"tests/dtx_fairness_worker.py"),mode],
                             cwd=ROOT,capture_output=True,text=True,encoding="utf-8",timeout=30,
                             env={**os.environ,"PYTHONIOENCODING":"utf-8"})
        self.assertEqual(child.returncode,0,child.stderr[:8000])
        result=json.loads(child.stdout)
        self.assertFalse(result["device_commands"])
        self.assertEqual(result["blocked_io_attempts"],[])
        self.assertTrue(result["fixture_tasks_finished"])
        return result

    def test_same_coalesced_frames_fail_without_yield_and_pass_with_fairness(self):
        before,after=self.fixture("baseline"),self.fixture("fair")
        self.assertEqual(before["code"],"budget_exceeded")
        self.assertEqual(before["received"],[])
        detail=before["dtx"]["budget_rejection"]
        self.assertEqual(detail["queue_layer"],"dtx_channel")
        self.assertEqual(detail["qsize"],8)
        self.assertEqual(detail["channel_code"],4)
        self.assertTrue(detail["dispatcher"]["present"])
        self.assertEqual(after["code"],"complete")
        self.assertTrue(after["ordered_exact"])
        self.assertEqual(len(after["received"]),32)
        self.assertEqual(after["dtx"]["dispatch_yields"],32)
        self.assertIsNone(after["dtx"]["budget_error"])

    def test_slow_consumer_and_slow_handlers_still_fail_at_finite_limits(self):
        for mode,layer in (("slow_consumer","tap_messages"),("slow_handler","channel_handlers")):
            with self.subTest(mode=mode):
                result=self.fixture(mode)
                self.assertEqual(result["code"],"budget_exceeded")
                rejection=result["dtx"]["budget_rejection"]
                if mode=="slow_consumer":
                    self.assertIn(rejection["queue_layer"],("tap_messages","channel_handlers"))
                else:
                    self.assertEqual(rejection["queue_layer"],layer)
                self.assertEqual(rejection["limit"],8)
                self.assertLessEqual(rejection["qsize"],8)
                self.assertEqual(rejection["channel_code"],4)
                self.assertLessEqual(rejection["active_handlers"],8)

    def test_idle_cancellation_and_wire_budget_remain_effective(self):
        self.assertEqual(self.fixture("cancel")["code"],"cancelled")
        busy=self.fixture("cancel_burst")
        self.assertEqual(busy["code"],"cancelled")
        self.assertLess(len(busy["received"]),32)
        self.assertIsNone(busy["dtx"]["budget_error"])
        result=self.fixture("wire_budget")
        self.assertEqual(result["code"],"budget_exceeded")
        self.assertEqual(result["received"],[])

    def test_real_tap_decode_packet_evidence_and_guarded_consumer_handle_control_burst(self):
        result=self.fixture("packet_controls")
        self.assertEqual(result["code"],"complete")
        self.assertEqual(result["received"],[1048576])
        self.assertTrue(result["ordered_exact"])
        self.assertEqual(result["dtx"]["dispatch_yields"],14)
        self.assertIsNone(result["dtx"]["budget_error"])
        records=result["native_packets"]["records"]
        self.assertEqual(sum(r["kind"]=="sdk_packet" for r in records),2)
        self.assertEqual(result["native_packets"]["heartbeat_summary"]["count"],12)
        self.assertTrue(all(r["complete"] for r in records))

    def test_real_sdk_mutable_arrays_retain_full_system_and_process_contents(self):
        result=self.fixture("packet_mutable")
        self.assertEqual(result["code"],"complete")
        self.assertEqual(result["received"],[1048576])
        self.assertIsNone(result["dtx"]["budget_error"])
        records=result["native_packets"]["records"]
        self.assertTrue(all(r["complete"] for r in records))
        text=json.dumps(records)
        self.assertIn("pymobiledevice3.dtx.ns_types.NSMutableArray",text)
        self.assertIn("list_subclass",text)
        self.assertNotIn('"unsupported"',text)

    def test_system_row_handoff_then_notice_and_control_burst_stays_bounded(self):
        result=self.fixture("packet_system_first")
        self.assertEqual(result["code"],"complete")
        self.assertEqual(result["received"],[1048576])
        self.assertIsNone(result["dtx"]["budget_error"])
        self.assertGreater(result["dtx"]["tap_backpressure"]["waits"],0)
        self.assertEqual(result["dtx"]["tap_backpressure"]["waits"],result["dtx"]["tap_backpressure"]["completed"])

    def test_capture09_complete_packets_then_synthetic_process_fit_original_evidence_limit(self):
        result=self.fixture("packet_capture09")
        self.assertEqual(result["code"],"complete")
        self.assertEqual(result["received"],[1048576])
        records=result["native_packets"]["records"]
        self.assertEqual(sum(r["kind"]=="sdk_packet" for r in records),4)
        self.assertEqual(sum("classification" in r for r in records),1)
        self.assertEqual(result["native_packets"]["heartbeat_summary"]["count"],30)
        self.assertLessEqual(len(records),64)
        self.assertTrue(all(r["complete"] for r in records))
        self.assertIsNone(result["dtx"]["budget_error"])

    def test_real_sdk_hundred_heartbeat_burst_then_synthetic_row_passes_both_limits(self):
        result=self.fixture("packet_heartbeat_burst")
        self.assertEqual(result["code"],"complete")
        self.assertEqual(result["received"],[1048576])
        native=result["native_packets"]
        self.assertEqual(native["sdk_packets_seen"],102)
        self.assertEqual(native["heartbeat_summary"]["count"],100)
        self.assertEqual(len(native["records"]),3)
        self.assertTrue(result["fixture_tasks_finished"])
        self.assertIsNone(result["dtx"]["budget_error"])

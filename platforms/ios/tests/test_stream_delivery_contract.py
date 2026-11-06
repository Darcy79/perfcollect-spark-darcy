"""Explicit acceptance: each durable point unlocks the next source packet."""
import json
from pathlib import Path
import tempfile
import unittest
from types import SimpleNamespace

ROOT=Path(__file__).resolve().parents[1]
BUNDLE=ROOT.parents[1]/'collector/output/ios/20261023_145107'

@unittest.skipUnless(BUNDLE.is_dir(),"Saved complete device bundle unavailable")
class StreamDeliveryContractTests(unittest.TestCase):
    def run_scenario(self,scenario):
        import sys
        sys.path.insert(0,str(ROOT/"tools"))
        from measure_stream_host import collector
        with tempfile.TemporaryDirectory(dir=ROOT/"docs-local") as directory:
            args=SimpleNamespace(output=Path(directory),bundle=BUNDLE,all_fields=True,scenario=scenario)
            self.assertEqual(collector(args),0)
            profile=json.loads((args.output/"collector-profile.json").read_text(encoding="utf-8"))
            worker=json.loads((args.output/"worker-profile.json").read_text(encoding="utf-8"))
            calls=worker["sdk_calls"]
            self.assertEqual(calls.count("dvt_connect"),1)
            self.assertEqual(calls.count("owned_rsd_open"),1)
            self.assertEqual(calls.count("tap_start"),1)
            self.assertEqual(calls.count("tap_stop"),1)
            self.assertEqual(sum(isinstance(c,list) and c[0]=="lockdown_connect" for c in calls),1)
            frames=[e for e in worker["events"] if e["name"]=="frame_ready" and e["frame_type"]=="point"]
            released=[e for e in worker["events"] if e["name"]=="source_packet_released"]
            durable=[e for e in profile["events"] if e["name"]=="point_durable"]
            for second in released[1:]:
                previous=second["point_seq"]-1
                self.assertLessEqual(frames[previous]["at_ns"],durable[previous]["at_ns"])
                self.assertLessEqual(durable[previous]["at_ns"],second["at_ns"])
            return profile,worker

    def test_same_connection_every_point_delivered_before_next_source_is_released(self):
        profile,worker=self.run_scenario("normal")
        self.assertEqual(profile["summary"]["sample_count"],3)
        self.assertEqual(len([e for e in worker["events"] if e["name"]=="source_packet_released"]),3)

    def test_stop_preserves_first_durable_ack_and_does_not_read_next_packet(self):
        profile,worker=self.run_scenario("stop")
        self.assertEqual(profile["summary"]["sample_count"],1)
        self.assertEqual(profile["summary"]["stream_terminal"]["worker_acknowledged_points"],1)
        self.assertEqual(len([e for e in worker["events"] if e["name"]=="source_packet_released"]),1)

    def test_slow_consumer_fails_with_saved_point_and_bounded_source_progress(self):
        profile,worker=self.run_scenario("slow")
        self.assertEqual(profile["summary"]["status"],"failed")
        self.assertEqual(profile["summary"]["sample_count"],1)
        self.assertEqual(profile["summary"]["stream_terminal"]["worker_acknowledged_points"],0)
        self.assertEqual(len([e for e in worker["events"] if e["name"]=="source_packet_released"]),1)
        self.assertLess(profile["wall_ns"],10_000_000_000)

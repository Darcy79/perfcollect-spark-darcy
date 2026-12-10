"""Synthetic mailbox fixtures, not Android device frequency support claims."""
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "collector"))
from sampling import MetricMailbox, describe_metric_item
from sampling_config import DEFAULT_INTERVALS, MIN_INTERVALS


class TestAndroidCadenceFixture(unittest.TestCase):
    def test_defaults_keep_cpu_probe_separate_from_query_fallback(self):
        self.assertEqual(DEFAULT_INTERVALS, {"fps": .5, "cpu": 1., "mem": 2., "net": 1., "therm": 2., "gpu": 1.})
        self.assertEqual(MIN_INTERVALS["cpu"], .5)
        self.assertEqual(MIN_INTERVALS["fps"], .5)
        # The 0.5s native CPU producer is independent from the 1s query fallback.

    def test_mixed_fast_slow_producers_do_not_lose_samples_in_report_latest(self):
        m = MetricMailbox(pending_limits={"cpu": 100, "fps": 100, "mem": 100})
        for i in range(8):
            t = i * .25
            m.publish("cpu", {"synthetic": True}, t)
            if i % 2 == 0:
                m.publish("fps", {"synthetic": True}, t)
            if i == 0:
                m.publish("mem", {"synthetic": True}, t)
        latest, pending, dropped = m.snapshot(("cpu", "fps", "mem"), ("cpu", "fps", "mem"))
        self.assertEqual([len(pending[k]) for k in ("cpu", "fps", "mem")], [8, 4, 1])
        self.assertEqual(dropped, {"cpu": 0, "fps": 0, "mem": 0})
        d = describe_metric_item(latest["mem"], 2., 0., previous_seq=1)
        self.assertTrue(d["is_reused"])
        self.assertEqual(d["age_ms"], 2000)

    def test_1_4_10hz_and_60hz_public_stress_are_not_interpolated(self):
        for hz in (1, 4, 10, 60):
            m = MetricMailbox(pending_limits={"synthetic": 100})
            for i in range(hz):
                m.publish("synthetic", {"synthetic": True}, i / hz)
            _, rows, drops = m.snapshot(("synthetic",), ("synthetic",))
            self.assertEqual(len(rows["synthetic"]), hz)
            self.assertEqual(drops["synthetic"], 0)
            self.assertEqual([r["seq"] for r in rows["synthetic"]], list(range(1, hz + 1)))

    def test_ten_point_burst_and_overflow_gap_are_visible(self):
        m = MetricMailbox(pending_limits={"cpu": 8})
        for i in range(10):
            m.publish("cpu", {"synthetic": True}, 1 + i / 10)
        _, rows, drops = m.snapshot(("cpu",), ("cpu",))
        self.assertEqual(drops["cpu"], 2)
        self.assertEqual([r["seq"] for r in rows["cpu"]], list(range(3, 11)))

    def test_disconnect_clear_does_not_reuse_old_latest_or_reset_sequence(self):
        m = MetricMailbox(pending_limits={"cpu": 10})
        m.publish("cpu", {"synthetic": True}, 1)
        m.clear()
        latest, rows, _ = m.snapshot(("cpu",), ("cpu",))
        self.assertEqual(latest, {})
        self.assertEqual(rows["cpu"], [])
        self.assertEqual(m.publish("cpu", {"synthetic": True}, 4), 2)


if __name__ == "__main__":
    unittest.main()

from collections import deque
from types import SimpleNamespace
import unittest

from platforms.android import android_backend
from platforms.android.metrics.fps import FpsCollector


LAYER = "SurfaceView[com.tencent.mm/com.tencent.mm.plugin.appbrand.ui.AppBrandUI1](BLAST)#42"
STEP = 16666666


def latency(*stamps):
    return "16666666\n" + "".join(f"{stamp}\t{stamp}\t{stamp}\n" for stamp in stamps)


class AdbFixture:
    def __init__(self, replies, transport="oneshot"):
        self.replies = deque(replies)
        self.layer = LAYER
        self.fps_query_mode = "probe" if transport == "native_fps_probe" else transport
        self.fps_query_transport = transport
        self.fps_probe_recording = None
        self.gfx = ""
        self.calls = []
        self.probe_closes = 0

    def close_fps_probe(self):
        self.probe_closes += 1

    def fps_shell(self, args):
        return self.shell(args)

    def shell(self, args):
        self.calls.append(args)
        if args == ["dumpsys", "SurfaceFlinger", "--list"]:
            return self.layer or "StatusBar#1"
        if args[:2] == ["dumpsys", "gfxinfo"]:
            return self.gfx
        if args[:3] != ["dumpsys", "SurfaceFlinger", "--latency"]:
            raise AssertionError(args)
        reply = self.replies.popleft()
        if isinstance(reply, Exception):
            raise reply
        if isinstance(reply, tuple):
            reply, token, seq, time_ns = reply
            self.fps_probe_recording = {
                "probe": {"token": token, "seq": seq}, "device_completed_ns": str(time_ns),
            }
        return reply


class AndroidVerifiedZeroTests(unittest.TestCase):
    def create(self, replies, transport="oneshot"):
        self.adb = AdbFixture(replies, transport)
        self.resolver = SimpleNamespace(pid=123, proc_name="com.tencent.mm:appbrand1")
        return android_backend.create_process_collectors(
            self.adb, "com.tencent.mm", "appbrand1", self.resolver,
        )["fps"]

    def test_single_frame_confirms_zero_on_next_full_id_observation(self):
        one = latency(1_000_000_000)
        for mode in ("oneshot", "persistent", "native_fps_probe"):
            with self.subTest(mode=mode):
                fps = self.create([one, one, one], mode)
                self.assertIsNone(fps.sample(1.0)["fps"])
                row = fps.sample(1.5)
                self.assertEqual((row["fps"], row["stale"]), (0.0, True))
                raw = row["_raw_frames"]
                self.assertEqual(raw["layer"], LAYER)
                self.assertEqual(raw["window_duration_ns"], 500_000_000)
                self.assertEqual(raw["timestamps_ns"], [])
                self.assertIsNone(fps.sample(1.5)["fps"])

    def test_regression_and_bad_reads_break_continuity(self):
        positive = latency(*(2_000_000_000 + i * STEP for i in range(8)))
        earlier = latency(1_000_000_000)
        fps = self.create([positive, positive, earlier, earlier, earlier,
                           "", "not parsable", earlier, earlier])
        self.assertEqual(fps.sample(1)["fps"], 60)
        self.assertEqual(fps.sample(2)["fps"], 0)
        row = fps.sample(3)
        self.assertIsNone(row["fps"])
        self.assertNotIn("stale", row)
        self.assertIn("timestamp_regression", row["_raw_frames"]["coverage_flags"])
        self.assertIsNone(fps.sample(4)["fps"])
        self.assertEqual(fps.sample(5)["fps"], 0)
        for time in (6, 7, 8):
            self.assertIsNone(fps.sample(time)["fps"])
        self.assertEqual(fps.sample(9)["fps"], 0)

    def test_pid_and_layer_id_must_keep_the_same_identity(self):
        one = latency(1_000_000_000)
        fps = self.create([one] * 6)
        self.assertIsNone(fps.sample(1)["fps"])
        self.assertEqual(fps.sample(2)["fps"], 0)
        self.resolver.pid = 456
        self.assertIsNone(fps.sample(3)["fps"])
        self.assertEqual(fps.sample(4)["fps"], 0)
        fps._set_layer(LAYER[:-2] + "43")
        self.assertIsNone(fps.sample(5)["fps"])
        self.assertEqual(fps.sample(6)["fps"], 0)

    def test_malformed_or_anonymous_buffer_cannot_prove_zero(self):
        for reply, layer in ((latency(1_000_000_000) + "bad\n", LAYER),
                             (latency(1_000_000_000), LAYER[:-3])):
            with self.subTest(layer=layer):
                fps = self.create([reply, reply])
                self.adb.layer = layer
                self.assertIsNone(fps.sample(1)["fps"])
                self.assertIsNone(fps.sample(2)["fps"])

    def test_native_probe_uses_observation_time_and_new_stream_restarts_proof(self):
        one = latency(1_000_000_000)
        fps = self.create([(one, "first", 1, 4_000_000_000),
                           (one, "first", 2, 4_480_000_000),
                           (one, "second", 1, 5_000_000_000),
                           (one, "second", 2, 5_490_000_000)], "native_fps_probe")
        self.assertIsNone(fps.sample(1)["fps"])
        raw = fps.sample(2)["_raw_frames"]
        self.assertEqual((raw["window_duration_ns"], raw["window_clock_domain"]),
                         (480_000_000, "device_probe"))
        self.assertIsNone(fps.sample(3)["fps"])
        self.assertEqual(fps.sample(4)["fps"], 0)

    def test_ordinary_view_empty_surface_reply_is_a_gap(self):
        adb = AdbFixture(["", "broken", latency(1_000_000_000)])
        adb.layer = "com.example.app/.Activity#42"
        fps = FpsCollector(adb, "com.example.app", "")
        for ts in (1, 2, 3):
            self.assertIsNone(fps.sample(ts)["fps"])


    def test_disappearing_layer_and_read_failure_break_zero_window(self):
        one = latency(1_000_000_000)
        fps = self.create([one, one, OSError("read failure"), one, one])
        self.assertIsNone(fps.sample(1)["fps"])
        self.assertEqual(fps.sample(2)["fps"], 0)
        self.adb.layer = None
        failed = fps.sample(6)
        self.assertEqual((failed["fps"], failed["error"]), (None, "layer_read_fail"))
        self.assertEqual(fps.sample(7)["error"], "no_layer")
        self.adb.layer = LAYER
        self.assertIsNone(fps.sample(12)["fps"])
        self.assertEqual(fps.sample(13)["fps"], 0)

    def test_same_last_timestamp_with_changed_buffer_is_not_zero(self):
        pair = latency(1_000_000_000, 1_000_000_000 + STEP)
        tail = latency(1_000_000_000 + STEP)
        fps = self.create([pair, tail, tail])
        self.assertEqual(fps.sample(1)["fps"], 60)
        self.assertIsNone(fps.sample(2)["fps"])
        self.assertEqual(fps.sample(3)["fps"], 0)

    def test_missing_pid_blocks_residual_surface_and_stops_native_probe_once(self):
        one = latency(1_000_000_000)
        fps = self.create([one] * 7, "native_fps_probe")
        self.assertIsNone(fps.sample(1)["fps"])
        self.assertEqual(fps.sample(2)["fps"], 0)
        calls, closes = len(self.adb.calls), self.adb.probe_closes
        self.resolver.pid = self.resolver.proc_name = None
        for ts in (3, 4, 5):
            row = fps.sample(ts)
            self.assertEqual((row["fps"], row["error"]), (None, "no_pid"))
            self.assertNotIn("stale", row)
        self.assertEqual(len(self.adb.calls), calls)
        self.assertEqual(self.adb.probe_closes, closes + 1)
        self.resolver.pid, self.resolver.proc_name = 456, "com.tencent.mm:appbrand1"
        first = fps.sample(6)
        self.assertIsNone(first["fps"])
        self.assertIn("initial_buffer", first["_raw_frames"]["coverage_flags"])
        self.assertEqual(fps.sample(7)["fps"], 0)

    def test_missing_pid_blocks_gfxinfo_counters_until_fresh_baseline(self):
        adb = AdbFixture([])
        adb.layer = None
        adb.gfx = "Total frames rendered: 120\nJanky frames: 4\n"
        resolver = SimpleNamespace(pid=123, proc_name="com.example.app")
        fps = android_backend.create_process_collectors(adb, "com.example.app", "", resolver)["fps"]
        self.assertIsNone(fps.sample(1)["fps"])
        self.assertEqual(fps.sample(2)["fps"], 0)
        calls = len(adb.calls)
        resolver.pid = resolver.proc_name = None
        for ts in (3, 4, 5):
            row = fps.sample(ts)
            self.assertEqual((row["fps"], row["error"]), (None, "no_pid"))
        self.assertEqual(len(adb.calls), calls)
        resolver.pid, resolver.proc_name = 456, "com.example.app"
        self.assertIsNone(fps.sample(6)["fps"])
        self.assertEqual(fps.sample(7)["fps"], 0)

    def test_surface_zero_requires_two_new_reads_after_gfxinfo_blind_interval(self):
        one = latency(1_000_000_000)
        adb = AdbFixture([one, one, one])
        adb.layer = "com.example.app/.Activity#42"
        adb.gfx = "Total frames rendered: 7\nJanky frames: 0\n"
        resolver = SimpleNamespace(pid=123, proc_name="com.example.app")
        fps = android_backend.create_process_collectors(adb, "com.example.app", "", resolver)["fps"]
        self.assertIsNone(fps.sample(1)["fps"])
        first_gfx_reads = [cmd for cmd in adb.calls if cmd == ["dumpsys", "gfxinfo", "com.example.app"]]
        self.assertEqual(len(first_gfx_reads), 2)  # capability check and initial baseline
        self.assertEqual(fps.sample(2)["fps"], 0)
        adb.gfx = ""
        self.assertEqual(fps.sample(4)["error"], "gfx_unavailable")
        self.assertIsNone(fps.sample(5)["fps"])
        row = fps.sample(6)
        self.assertEqual(row["fps"], 0)
        self.assertEqual(row["_raw_frames"]["window_duration_ns"], 1_000_000_000)

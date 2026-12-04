from types import SimpleNamespace
import unittest

from platforms.android.android_backend import create_target_collectors


LAYER = "SurfaceView[com.tencent.mm/.plugin.appbrand.ui.AppBrandUI1](BLAST)#12"
WINDOW = "com.tencent.mm/.plugin.appbrand.ui.AppBrandUI1#4"
OTHER = "com.other.app/MainActivity#5"


class FakeRenderAdb:
    def __init__(self, layers=OTHER, stamps=(), counts=()):
        self.layers = layers
        self.stamps = stamps
        self.stamps_by_layer = {}
        self.counts = iter(counts)
        self.calls = []

    def shell(self, args):
        self.calls.append(args)
        if args == ["getconf", "CLK_TCK"]:
            return "100"
        if args[-1] == "--list":
            return self.layers
        if "--latency" in args:
            stamps = self.stamps_by_layer.get(args[-1], self.stamps)
            return "16666667\n" + "\n".join(map(str, stamps))
        if args[-1] == "reset":
            return ""
        if "gfxinfo" in args:
            return f"Total frames rendered: {next(self.counts, 0)}\nJanky frames: 0"
        raise AssertionError(args)


def fps_collector(adb, package="com.tencent.mm", pattern="appbrand"):
    proc = package + ":appbrand1" if pattern else package
    collector = create_target_collectors(adb, package, pattern, SimpleNamespace(pid=12, proc_name=proc))["fps"]
    adb.calls.clear()
    return collector


class WeChatMissingFpsTests(unittest.TestCase):
    def test_no_layer_never_produces_zero_or_queries_gfxinfo(self):
        adb = FakeRenderAdb()
        fps = fps_collector(adb)
        samples = [fps.sample(index * 0.5) for index in range(216)]
        self.assertEqual({(sample["fps"], sample["error"]) for sample in samples}, {(None, "no_layer")})
        self.assertEqual(adb.calls, [["dumpsys", "SurfaceFlinger", "--list"]] * 22)

    def test_window_with_frames_uses_its_surfaceflinger_timestamps(self):
        adb = FakeRenderAdb(WINDOW, stamps=(100_000_000, 116_666_667, 133_333_334))
        sample = fps_collector(adb).sample(0)
        self.assertEqual((sample["layer"], sample["fps"], sample["jank_total"]), (WINDOW, 60.0, 2))
        self.assertEqual(sample["_raw_frames"]["intervals_ns"], [None, "16666667", "16666667"])
        self.assertEqual(adb.calls, [
            ["dumpsys", "SurfaceFlinger", "--list"],
            ["dumpsys", "SurfaceFlinger", "--latency", WINDOW],
        ])

    def test_empty_window_recovers_on_bounded_rescan_without_gfxinfo(self):
        adb = FakeRenderAdb(WINDOW)
        fps = fps_collector(adb)
        self.assertIsNone(fps.sample(0)["fps"])
        self.assertEqual(adb.calls, [
            ["dumpsys", "SurfaceFlinger", "--list"],
            ["dumpsys", "SurfaceFlinger", "--latency", WINDOW],
        ])
        adb.layers = WINDOW + "\n" + LAYER
        self.assertIsNone(fps.sample(4.5)["fps"])
        self.assertEqual(sum(call[-1] == "--list" for call in adb.calls), 1)
        adb.stamps_by_layer[LAYER] = (100_000_000, 116_666_667, 133_333_334)
        self.assertEqual(fps.sample(5)["fps"], 60.0)
        self.assertEqual(fps.sample(5.5)["fps"], 0.0)
        self.assertFalse(any("gfxinfo" in call for call in adb.calls))

    def test_empty_wechat_buffer_and_process_reset_remain_missing(self):
        adb = FakeRenderAdb(LAYER)
        fps = fps_collector(adb)
        self.assertIsNone(fps.sample(0)["fps"])
        adb.stamps = (100_000_000,)
        self.assertIsNone(fps.sample(1)["fps"])
        fps.notify_process_changed()
        adb.layers = OTHER
        self.assertEqual(fps.sample(1.5)["error"], "no_layer")
        self.assertEqual(sum(call[-1] == "--list" for call in adb.calls), 2)

    def test_reselecting_a_view_target_retains_proven_static_zero(self):
        adb = FakeRenderAdb(counts=(20, 0, 12, 12))
        self.assertIsNone(fps_collector(adb).sample(0)["fps"])
        # A different target uses a fresh collector and its own frame source.
        view = fps_collector(adb, package="example.view", pattern="")
        self.assertIsNone(view.sample(1)["fps"])
        self.assertEqual(view.sample(2)["fps"], 12.0)
        stale = view.sample(3)
        self.assertEqual((stale["fps"], stale["source"]), (0.0, "gfxinfo"))

    def test_zero_only_gfx_counters_do_not_prove_static_fps(self):
        view = fps_collector(FakeRenderAdb(), package="example.view", pattern="")
        self.assertIsNone(view.sample(0)["fps"])
        self.assertIsNone(view.sample(1)["fps"])
        self.assertEqual(view.sample(2)["error"], "gfx_unavailable")

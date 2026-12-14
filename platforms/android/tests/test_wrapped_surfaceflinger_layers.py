import shlex
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from platforms.android.android_backend import create_target_collectors
from platforms.android.android_queries import AndroidQueries
from platforms.android.android_runtime import AndroidRuntime
from platforms.android.android_targets import AndroidTargetQueries
from platforms.android.connection.adb import Adb
from platforms.android.connection.adb_fps import FpsShell
from platforms.android.runtime.fps_probe import FpsProbe
from platforms.android.target.probe import pick_game_layer
from platforms.android.target.sf_layers import parse_layer_name


PACKAGE = "com.tencent.mm"
ACTIVITY = PACKAGE + "/com.tencent.mm.plugin.appbrand.ui.AppBrandUI1"
LAYER = f"62ee868 SurfaceView[{ACTIVITY}](BLAST)#141466"
WRAPPED = f"RequestedLayerState{{{LAYER} parentId=141465}}"
LAYERS = "\n".join((
    f"RequestedLayerState{{Background for 62ee868 SurfaceView[{ACTIVITY}]#141467 parentId=141465 z=-1}}",
    f"RequestedLayerState{{4d06f56 ActivityRecordInputSink {ACTIVITY}#141461 parentId=141448}}",
    f"RequestedLayerState{{62ee868 SurfaceView[{ACTIVITY}]#141465 parentId=141464 relativeParentId=141454 z=-2}}",
    f"RequestedLayerState{{ba51abb {ACTIVITY}#141453 parentId=141448}}",
    WRAPPED,
))
ARGS = ["dumpsys", "SurfaceFlinger", "--latency", LAYER]
LATENCY = "16666667\n100000000\n116666667\n133333334\n"


class WrappedSurfaceFlingerTests(unittest.TestCase):
    def test_extracts_query_name_and_rejects_ineligible_layers(self):
        layer = parse_layer_name(WRAPPED)
        self.assertEqual(layer.query, LAYER)
        self.assertEqual(layer.bare, LAYER.split(" ", 1)[1])
        self.assertTrue(layer.is_surfaceview and layer.is_blast)
        self.assertIsNone(parse_layer_name(LAYERS.splitlines()[0]))
        self.assertIsNone(parse_layer_name(LAYERS.splitlines()[1]))
        spaced = "a0b1c2  SurfaceView[example/Main  view](BLAST)#17"
        self.assertEqual(parse_layer_name(f"RequestedLayerState{{{spaced}}}").query, spaced)
        plain = "SurfaceView[example/Main]#9(BLAST)"
        self.assertEqual(parse_layer_name(plain).query, plain)
        self.assertEqual(pick_game_layer(LAYERS), (LAYER, 1))
        foreign = WRAPPED.replace(f"[{PACKAGE}/", f"[{PACKAGE}.clone/")
        self.assertEqual(pick_game_layer(foreign, wechat_package=PACKAGE), (None, None))

    def test_prepare_and_collect_select_appbrand1_and_the_same_query_name(self):
        def shell(args):
            if args[:1] == ["ps"]:
                return "12 com.tencent.mm:appbrand1\n13 com.tencent.mm:appbrand0\n"
            if args[-1] == "--list":
                return LAYERS
            if args == ARGS:
                return LATENCY
            if args == ["getconf", "CLK_TCK"]:
                return "100"
            return ""

        adb = Mock(fps_query_mode="oneshot")
        adb.shell.side_effect = shell
        adb.fps_shell.side_effect = shell
        adb.fps_probe_recording = None
        with patch("time.sleep"):
            prepared = AndroidTargetQueries(AndroidQueries).probe((adb, "appbrand", PACKAGE))
        self.assertEqual((prepared["recommended_pid"], prepared["recommend_reason"]), (12, "layer_match"))
        self.assertEqual(prepared["layer"], {"name": LAYER, "appbrand_index": 1})
        collectors = create_target_collectors(
            adb, PACKAGE, "appbrand", SimpleNamespace(pid=12, proc_name=PACKAGE + ":appbrand1"))
        result = collectors["fps"].sample(0)
        adb.fps_shell.assert_called_once_with(ARGS)
        self.assertEqual((result["fps"], result["layer"], result["jank_total"]), (60, LAYER, 2))
        self.assertTrue(collectors["fps"].layer_is_surfaceview)

    def test_runtime_uses_clean_layer_for_mismatch_evidence(self):
        adb = Mock()
        adb.shell.return_value = LAYERS
        context = Mock()
        context.state.return_value = SimpleNamespace(
            package=PACKAGE, pid=13, proc_name=PACKAGE + ":appbrand0", generation=1)
        session = SimpleNamespace(is_stopping=False, wait=Mock(side_effect=[False, True]))
        writer = Mock()
        AndroidRuntime(adb, "fixture", session, context, None, {}, writer, Mock(),
                       clock=lambda: 1, log=Mock())._mismatch_watch()
        self.assertEqual(writer.write.call_args.args[0]["layer"], LAYER)
        self.assertEqual(writer.write.call_args.args[0]["layer_index"], 1)

    def test_oneshot_and_persistent_shell_quote_the_full_query_argument(self):
        adb = Adb.__new__(Adb)
        adb._run = Mock(return_value=LATENCY)
        self.assertEqual(adb.shell(ARGS), LATENCY)
        self.assertEqual(shlex.split(" ".join(adb._run.call_args.args[0][1:])), ARGS)
        process = Mock()
        with patch("platforms.android.connection.adb_fps.subprocess.Popen", return_value=process), patch("platforms.android.connection.adb_fps.threading.Thread"):
            channel = FpsShell(["adb"])
        marker = channel.token + "_1"
        lines = [(marker + "_begin\n").encode(), LATENCY.encode(), (marker + "_end:0\n").encode()]
        with patch.object(channel, "_line", side_effect=lines):
            self.assertEqual(channel.query(ARGS), LATENCY)
        command = process.stdin.write.call_args.args[0].decode().split("; ")[1]
        self.assertEqual(shlex.split(command), ["dumpsys", "-t", "2", *ARGS[1:]])

    def test_native_probe_hex_preserves_spaces_and_accepts_the_same_query(self):
        token = "a" * 32
        ready = {"v": 1, "kind": "ready", "token": token, "seq": 0,
                 "clock": "device_monotonic", "device_ns": "1"}
        frame = {"v": 1, "kind": "sample", "token": token, "seq": 1, "base_seq": 0,
                 "t0_ns": "2", "t1_ns": "3",
                 "parts": [line.hex() for line in LATENCY.encode().splitlines(keepends=True)]}
        with patch("platforms.android.runtime.fps_probe.probe_artifact_kind", return_value="native_c"), \
                patch("platforms.android.runtime.fps_probe.uuid.uuid4", return_value=SimpleNamespace(hex=token)), \
                patch("platforms.android.runtime.fps_probe.subprocess.Popen") as popen, patch("platforms.android.runtime.fps_probe.threading.Thread"), \
                patch.object(FpsProbe, "_receive", side_effect=[ready, frame]):
            probe = FpsProbe(Mock(_base=["adb"]), "probe.elf", LAYER)
            command = shlex.split(popen.call_args.args[0][-1])
            self.assertEqual(bytes.fromhex(command[3]).decode(), LAYER)
            probe.last_wire_bytes = 100
            self.assertEqual(probe.query(ARGS), LATENCY)
            self.assertEqual(probe.recording["probe"]["layer"], LAYER)

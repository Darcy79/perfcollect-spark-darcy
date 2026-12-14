from contextlib import redirect_stdout
import gzip
import io
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from platforms.android import android_capture
from platforms.android.android_preparation import AndroidPreparation
from platforms.android.android_sampling import project_android_recording
from platforms.android.android_stop import AndroidCaptureSession
from platforms.android.connection.adb import AdbError
from perfcollect.storage.capture_storage import compress_closed_file, existing_sample_detail, open_detail_text, report_detail_path
from platforms.android.metrics.fps import FpsCollector
from platforms.android.metrics.mem import MemCollector
from platforms.android.metrics.network import NetworkCollector
from platforms.android.metrics.thermal import ThermalCollector
from perfcollect.reports.report_outputs import ArtifactResult, ReportExportResult


class AndroidDataCorrectnessTests(unittest.TestCase):
    def test_short_window_includes_a_proven_boundary_once(self):
        layer = "SurfaceView[game/Main](BLAST)#4"
        frames = [[100, 117], [117, 220], [117, 220], [300, 317],
                  [], [317, 450], [450, 468]]

        def query(args):
            if args[-1] == "--list":
                return layer
            return "16666667\n" + "\n".join(str(ms * 1_000_000) for ms in frames.pop(0))

        fps = FpsCollector(SimpleNamespace(shell=query), "game", "", retry_interval=0)
        rows = [fps.sample(ts) for ts in range(7)]
        self.assertEqual([row["jank_total"] for row in rows], [1, 1, 0, 1, 0, 0, 1])
        self.assertEqual([row["jank_count"] for row in rows], [0, 1, 0, 0, 0, 0, 0])
        self.assertEqual(rows[1]["frame_max_ms"], 103)
        self.assertEqual(rows[1]["_raw_frames"]["intervals_ns"], ["103000000"])
        # A restarted renderer may leave the old exact layer visible briefly.
        fps.notify_process_changed()
        frames.append([468, 700])
        after_restart = fps.sample(8)
        self.assertEqual(after_restart["jank_total"], 0)
        self.assertEqual(after_restart["_raw_frames"]["intervals_ns"], [None])

    def test_layer_binding_respects_package_activity_and_proven_identity(self):
        first = "SurfaceView[com.tencent.mm/com.tencent.mm.plugin.appbrand.ui.AppBrandUI1](BLAST)#11"
        second = "SurfaceView[com.tencent.mm/com.tencent.mm.plugin.appbrand.ui.AppBrandUI2](BLAST)#12"
        other_package = first.replace("[com.tencent.mm/", "[com.tencent.mm.clone/")
        other_activity = first.replace("AppBrandUI1]", "AppBrandUI11Preview]")
        adb = Mock()
        adb.shell.return_value = "\n".join((other_package, other_activity, first, second))
        fps = FpsCollector(adb, "com.tencent.mm", "appbrand")
        self.assertEqual(fps.resolve_layer_ex(), (None, "ambiguous_layer"))
        self.assertEqual(fps.sample(1)["error"], "ambiguous_layer")
        self.assertTrue(all(call.args[0][-1] == "--list" for call in adb.shell.call_args_list))
        fps._set_layer(first)
        self.assertEqual(fps.resolve_layer_ex(), (first, None))
        fps.target_resolver = SimpleNamespace(proc_name="com.tencent.mm:appbrand2")
        self.assertEqual(fps.resolve_layer_ex(), (second, None))
        duplicate = second.replace("#12", "#22")
        adb.shell.return_value = "\n".join((duplicate, second, first))
        self.assertEqual(fps.resolve_layer_ex(), (None, "ambiguous_layer"))
        fps._set_layer(second)
        self.assertEqual(fps.resolve_layer_ex(), (second, None))

    def test_empty_network_reads_preserve_original_difference_baseline(self):
        adb = Mock()
        adb.shell.side_effect = [
            "wlan0: 4096 0 0 0 0 0 0 0 2048", "", "lo: 0 0 0 0 0 0 0 0 0",
            "wlan0: 10240 0 0 0 0 0 0 0 5120"]
        network = NetworkCollector(adb, SimpleNamespace(current_pid=lambda ts: 1))
        network.sample(1)
        self.assertEqual(network.sample(2)["error"], "read_fail")
        self.assertEqual(network.sample(3)["error"], "read_fail")
        recovered = network.sample(4)
        self.assertEqual((recovered["rx_kbps"], recovered["tx_kbps"]), (2.0, 1.0))

    def test_temperature_uses_only_the_successful_known_source(self):
        sys_temp = "605"

        def query(args):
            if args[0] == "cat" and args[-1].endswith("/battery/temp"):
                return sys_temp
            self.assertIn("dumpsys battery", args[-1])
            return "temperature: 430"

        adb = SimpleNamespace(shell=query)
        reading = ThermalCollector(adb).sample(0)
        self.assertEqual((reading["temp_c"], reading["temperature_source"]), (60.5, "battery_sysfs"))
        sys_temp = "3700"
        reading = ThermalCollector(adb).sample(0)
        self.assertEqual((reading["temp_c"], reading["temperature_source"]), (43.0, "dumpsys_battery"))
        rejected = ThermalCollector(SimpleNamespace(shell=lambda args: "temperature: 3700")).sample(0)
        self.assertIsNone(rejected["temp_c"])
        self.assertEqual(rejected["error"], "temperature_out_of_range")
        unknown = ThermalCollector(SimpleNamespace(shell=lambda args: "360"),
                                   base="/sys/vendor/unknown").sample(0)
        self.assertIsNone(unknown["temp_c"])

    def test_stop_drains_the_same_pre_cutoff_windows_to_live_main_and_sidecar(self):
        self._assert_capture_sidecar()

    def test_compression_exception_preserves_the_closed_plain_sidecar(self):
        self._assert_capture_sidecar(compression_error=True)

    def test_failed_export_preserves_the_closed_plain_sidecar(self):
        self._assert_capture_sidecar(export_error=True)

    def _assert_capture_sidecar(self, *, compression_error=False, export_error=False):
        adb = Mock(serial="USB")
        resolver = Mock(pid=7, proc_name="example.app")
        resolver.resolve.return_value = 7
        preparation = AndroidPreparation(
            adb_factory=Mock(return_value=adb),
            connection_reader=lambda adb: {"label": "USB", "network_note": None},
            cores_reader=lambda adb: 8, device_reader=lambda adb: {},
            resolver_factory=Mock(return_value=resolver), collectors_factory=Mock(return_value={}),
            thermal_factory=Mock())
        session = AndroidCaptureSession()
        runtime = Mock(scheduler=None, cpu_backend=None, monitor=None)
        ui = Mock(port=18880)
        accepted = []
        order = []
        original_detail = None

        def export(report, generate_csv):
            nonlocal original_detail
            order.append("export")
            detail = Path(report_detail_path(report, ".samples.jsonl"))
            original_detail = detail.read_bytes()
            self.assertEqual(json.loads(original_detail.splitlines()[-1])["event"], "capture_end")
            if export_error:
                return ReportExportResult((ArtifactResult("html", "failed", reason="fixture"),))
            html = Path(report).with_suffix(".html")
            html.write_text("<html></html>", encoding="utf-8")
            return ReportExportResult((ArtifactResult("html", "generated", path=str(html)),))

        def compress(path, *, expected_bytes):
            self.assertEqual(order, ["export"])
            order.append("compress")
            self.assertTrue(any(call.kwargs.get("phase") == "saving" for call in ui.set_status.call_args_list))
            self.assertFalse(any({"report_exports", "capture_outcome"} & call.kwargs.keys()
                                 for call in ui.set_status.call_args_list))
            self.assertEqual(Path(path).read_bytes(), original_detail)
            self.assertEqual(expected_bytes, len(original_detail))
            if compression_error:
                raise OSError("fixture compression failure")
            return compress_closed_file(path, expected_bytes=expected_bytes)

        def runtime_for(adb, serial, current_session, target_context, mailbox, *args, **kwargs):
            def publish(stamp, gaps, completed):
                layer = "SurfaceView[example.app/Main]#1"
                value = {"layer": layer, "fps": 60, "jank_count": 0,
                         "jank_total": sum(gap is not None for gap in gaps),
                         "_raw_frames": {
                             "available": True, "source": "surfaceflinger_latency",
                             "clock_domain": "device_surfaceflinger", "layer": layer,
                             "layer_generation": 1, "coverage_flags": [],
                             "timestamps_ns": [str(x) for x in stamp], "intervals_ns": gaps}}
                recording = {"timing": {"host_completed_monotonic_ns": str(completed)}}
                project_android_recording("fps", value, recording)
                accepted.append(target_context.publish_if_current(
                    mailbox, "fps", value, time.time(), 0, recording))

            def begin():
                completed = time.monotonic_ns()
                publish([100, 110], [None, "10"], completed)
                current_session.request_stop()
                # Simulate an already-completed query whose publication was delayed.
                publish([120], ["10"], current_session.stop_ns)
                publish([140], ["20"], current_session.stop_ns + 1)

            runtime.begin_reporting.side_effect = begin
            return runtime

        sampling = {"experimental_cpu_cadence": False, "cpu_probe": {"reason": "disabled"}}
        with TemporaryDirectory() as folder:
            args = SimpleNamespace(
                auto=True, config="", cpu_probe=None, duration=None, fps_probe="auto",
                fps_query_mode="oneshot", interval=0.5, no_browser=True, no_csv=True,
                output=folder, package="example.app", port=None, probe_interval=0.25,
                process_pattern="", sampling_config=None, serial="", show_foreground=False, web=True)
            with patch.object(android_capture, "AndroidPreparation", return_value=preparation), \
                    patch.object(android_capture, "CaptureSession", return_value=session), \
                    patch.object(android_capture, "AndroidRuntime", side_effect=runtime_for), \
                    patch.object(android_capture, "configure_sampling", return_value=(None, sampling, {})), \
                    patch.object(android_capture, "load_config", return_value={}), \
                    patch.object(android_capture, "finalize_capture_outputs", side_effect=export), \
                    patch.object(android_capture, "compress_closed_file", side_effect=compress), \
                    patch.object(android_capture.signal, "signal"), redirect_stdout(io.StringIO()):
                outcome = android_capture.run_android_capture(
                    args, self.fail, object(), "USB", ui_factory=Mock(return_value=ui))
            [report] = Path(folder).glob("android/*/*.jsonl")
            sidecar = existing_sample_detail(report)
            compressed = not (compression_error or export_error)
            self.assertEqual(str(sidecar).endswith(".gz"), compressed)
            if compressed:
                self.assertFalse(Path(report_detail_path(report, ".samples.jsonl")).exists())
                self.assertEqual(gzip.decompress(Path(sidecar).read_bytes()), original_detail)
            main_rows = [json.loads(line) for line in report.read_text(encoding="utf-8").splitlines()]
            with open_detail_text(sidecar) as stream:
                raw_rows = [json.loads(line) for line in stream]
            self.assertEqual(raw_rows, [json.loads(line) for line in original_detail.splitlines()])
        self.assertEqual(order, ["export"] if export_error else ["export", "compress"])
        self.assertEqual(accepted, [True, True, False])
        self.assertEqual(outcome.samples, 1)
        [row] = [row for row in main_rows if "event" not in row]
        self.assertEqual(row["frame_intervals_ns"], [10, 10])
        self.assertEqual(row["fps_window_summary"]["jank_total"], 2)
        self.assertEqual([window["seq"] for window in row["fps_windows"]], [1, 2])
        self.assertEqual([row["seq"] for row in raw_rows if row.get("metric") == "fps"], [1, 2])
        self.assertEqual(raw_rows[-1]["publication"]["stop_cutoff_host_monotonic_ns"],
                         str(session.stop_ns))
        ui.add_sample.assert_called_once_with(row)


class AndroidMemoryPermissionTests(unittest.TestCase):
    def test_disabled_smaps_is_retried_at_sixty_seconds_with_fresh_meminfo_each_round(self):
        elapsed = 0
        resolver = Mock()
        resolver.current_pid.return_value = 42
        adb = Mock()

        def shell(args):
            if args == ["cat", "/proc/42/smaps_rollup"]:
                if elapsed < 60:
                    raise AdbError("cat: /proc/42/smaps_rollup: Permission denied")
                return "Pss: 777 kB\nRss: 999 kB\n"
            self.assertEqual(args, ["dumpsys", "meminfo", "42"])
            return f"TOTAL PSS: {100 + elapsed}\nTOTAL RSS: {200 + elapsed}\n"

        adb.shell.side_effect = shell
        collector = MemCollector(adb, resolver, clock=lambda: elapsed)
        for elapsed in range(0, 60, 2):
            sample = collector.sample(1000 + elapsed)
            self.assertEqual((sample["pss_kb"], sample["vmrss_kb"]),
                             (100 + elapsed, 200 + elapsed))
        elapsed = 60
        self.assertEqual(collector.sample(1060)["pss_kb"], 777)
        commands = [call.args[0] for call in adb.shell.call_args_list]
        self.assertEqual(commands.count(["cat", "/proc/42/smaps_rollup"]), 2)
        self.assertEqual(commands.count(["dumpsys", "meminfo", "42"]), 30)
        self.assertEqual(resolver.current_pid.call_count, 31)

    def test_seen_pid_changes_and_new_collectors_do_not_share_permission_state(self):
        resolver = Mock()
        resolver.current_pid.side_effect = [42, 55, 42, 42]
        adb = Mock()
        adb.shell.side_effect = [
            "cat: /proc/42/smaps_rollup: Permission denied", "TOTAL PSS: 10\nTOTAL RSS: 20",
            "Pss: 31 kB\nRss: 32 kB", "Pss: 41 kB\nRss: 42 kB", "Pss: 51 kB\nRss: 52 kB"]
        collector = MemCollector(adb, resolver, min_interval=0, clock=lambda: 10)
        self.assertEqual([collector.sample(ts)["pss_kb"] for ts in range(3)], [10, 31, 41])
        new_target = MemCollector(adb, resolver, min_interval=0, clock=lambda: 10)
        self.assertEqual(new_target.sample(4)["pss_kb"], 51)
        commands = [call.args[0] for call in adb.shell.call_args_list]
        self.assertEqual(commands.count(["cat", "/proc/42/smaps_rollup"]), 3)
        self.assertEqual(commands.count(["cat", "/proc/55/smaps_rollup"]), 1)

    def test_transient_errors_and_empty_output_retry_on_the_next_sample(self):
        adb = Mock()
        adb.shell.side_effect = [
            AdbError("error: device offline"), "TOTAL PSS: 20\nTOTAL RSS: 30",
            "", "TOTAL PSS: 21\nTOTAL RSS: 31",
            AdbError("cat: /proc/42/smaps_rollup: No such file or directory"),
            AdbError("error: device offline"),
            "Pss: 44 kB\nRss: 50 kB"]
        resolver = SimpleNamespace(current_pid=lambda ts: 42)
        collector = MemCollector(adb, resolver, min_interval=0, clock=lambda: 10)
        self.assertEqual([collector.sample(ts)["pss_kb"] for ts in range(4)], [20, 21, None, 44])
        commands = [call.args[0] for call in adb.shell.call_args_list]
        self.assertEqual(commands.count(["cat", "/proc/42/smaps_rollup"]), 4)

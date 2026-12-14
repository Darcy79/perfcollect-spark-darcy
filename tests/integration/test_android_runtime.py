"""Android资源生命周期的离线回归，公共存储由调用方管理。"""
import contextlib
import io
import json
import sys
import tempfile
import threading
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch
from pathlib import Path

from android_runtime import AndroidRuntime
from perfcollect.capture.capture_session import CaptureSession
from perfcollect.capture.sampling import MetricMailbox
from perfcollect.capture.target_context import TargetContext


class RuntimeFixture:
    def __init__(self, cpu_path="cpu.elf", **overrides):
        self.trace = []
        self.session = CaptureSession()
        self.resolver = SimpleNamespace(pid=42, proc_name="game")
        self.fps = Mock()
        self.context = TargetContext("game", "", self.resolver, 42, {"fps": self.fps})
        self.mailbox = MetricMailbox()
        self.writer = Mock()
        self.monitor = Mock()
        self.monitor.start.side_effect = lambda: self.trace.append("log-start")
        self.monitor.stop.side_effect = lambda: self.trace.append("log-stop")
        self.monitor.get_events.return_value = [{"kind": "process_exit", "text": "tail"}]
        self.scheduler = Mock()
        self.scheduler.start.side_effect = lambda: self.trace.append("samplers-start")
        self.scheduler.snapshot.return_value = {"metrics": {"fps": {"samples": 1}}}
        self.cpu = Mock()
        self.cpu.start.side_effect = lambda: self.trace.append("cpu-start")
        self.cpu.snapshot.return_value = {"active": "device_cpu_probe"}
        self.monitor_factory = Mock(return_value=self.monitor)
        self.scheduler_factory = Mock(return_value=self.scheduler)
        self.cpu_factory = Mock(return_value=self.cpu)
        self.emitted = []
        self.log = []
        def emit(events):
            self.trace.append("emit")
            self.emitted.extend(events)
        kwargs = dict(cpu_path=cpu_path, scheduler_factory=self.scheduler_factory,
                      cpu_factory=self.cpu_factory, monitor_factory=self.monitor_factory,
                      log=self.log.append)
        kwargs.update(overrides)
        self.runtime = AndroidRuntime(Mock(serial="USB"), "USB", self.session,
            self.context, self.mailbox, {"fps": .5, "cpu": 1, "mem": 2, "net": 1, "therm": 2},
            self.writer, emit, **kwargs)


class TestAndroidRuntime(unittest.TestCase):
    def test_resource_start_and_close_order_with_cpu_probe(self):
        fixture = RuntimeFixture()
        runtime = fixture.runtime
        exited = threading.Event()
        def sampler():
            fixture.session.wait(2)
            fixture.trace.append("sampler-exit")
            exited.set()
        fixture.scheduler.start.side_effect = lambda: (
            fixture.trace.append("samplers-start"), fixture.session.start_worker(sampler, name="fixture-sampler"))
        runtime.start_events()
        runtime.start_workers()
        runtime.start_events()
        runtime.start_workers()
        self.assertEqual(fixture.trace[:3], ["log-start", "samplers-start", "cpu-start"])
        self.assertEqual(fixture.scheduler_factory.call_args.args[3], {"fps": .5, "mem": 2, "net": 1, "therm": 2})
        self.assertEqual(fixture.cpu_factory.call_args.args[4:7], ("cpu.elf", .5, 1))
        finalizers = fixture.scheduler_factory.call_args.kwargs["worker_finalizers"]
        self.assertEqual(set(finalizers), {"fps"})
        finalizers["fps"]()
        runtime.adb.close_fps_shell.assert_called_once()
        self.assertEqual(runtime.stop_workers(), [])
        self.assertTrue(exited.is_set())
        runtime.close_events()
        runtime.close_events()
        self.assertEqual(fixture.trace[-3:], ["sampler-exit", "log-stop", "emit"])
        self.assertEqual(fixture.emitted, [{"kind": "process_exit", "text": "tail"}])
        fixture.monitor.stop.assert_called_once()
        fixture.writer.close.assert_not_called()
        self.assertEqual(runtime.sampling_status(), fixture.scheduler.snapshot.return_value)
        self.assertEqual(runtime.cpu_status({}), {"active": "device_cpu_probe"})

    def test_query_backend_keeps_cpu_in_scheduler(self):
        fixture = RuntimeFixture(cpu_path=None)
        fixture.runtime.start_workers()
        fixture.cpu_factory.assert_not_called()
        self.assertEqual(fixture.scheduler_factory.call_args.args[3]["cpu"], 1)
        fallback = {"active": "adb_query", "reason": "unsupported"}
        self.assertEqual(fixture.runtime.cpu_status(fallback), fallback)
        fixture.runtime.stop_workers()
        fixture.runtime.close_events()

    def test_scheduler_constructor_failure_closes_started_monitor(self):
        fixture = RuntimeFixture()
        fixture.runtime.start_events()
        fixture.scheduler_factory.side_effect = ValueError("bad intervals")
        with self.assertRaisesRegex(ValueError, "bad intervals"):
            fixture.runtime.start_workers()
        self.assertTrue(fixture.session.is_stopping)
        self.assertEqual(fixture.trace, ["log-start", "log-stop", "emit"])
        fixture.writer.close.assert_not_called()
        self.assertEqual(fixture.runtime.sampling_status(), {})

    def test_partial_cpu_start_failure_stops_registered_workers_before_drain(self):
        fixture = RuntimeFixture()
        fixture.runtime.start_events()
        def start():
            fixture.session.start_worker(lambda: (fixture.session.wait(2), fixture.trace.append("cpu-exit")), name="partial-cpu")
            raise RuntimeError("cpu start failed")
        fixture.cpu.start.side_effect = start
        with self.assertRaisesRegex(RuntimeError, "cpu start failed"):
            fixture.runtime.start_workers()
        self.assertEqual(fixture.session.join_workers(timeout=0), [])
        self.assertLess(fixture.trace.index("cpu-exit"), fixture.trace.index("log-stop"))
        self.assertLess(fixture.trace.index("log-stop"), fixture.trace.index("emit"))
        fixture.runtime.close_events()
        fixture.monitor.stop.assert_called_once()

    def test_cleanup_failure_does_not_mask_initialization_error(self):
        fixture = RuntimeFixture()
        fixture.runtime.start_events()
        fixture.scheduler.start.side_effect = RuntimeError("primary")
        fixture.monitor.stop.side_effect = OSError("cleanup")
        with self.assertRaisesRegex(RuntimeError, "primary"):
            fixture.runtime.start_workers()
        self.assertTrue(any("cleanup" in line for line in fixture.log))
        self.assertTrue(fixture.session.is_stopping)

    def test_optional_logcat_start_failure_is_cleaned_and_sampling_continues(self):
        fixture = RuntimeFixture()
        fixture.monitor.start.side_effect = OSError("no logcat")
        fixture.runtime.start_events()
        self.assertIsNone(fixture.runtime.monitor)
        fixture.monitor.stop.assert_called_once()
        fixture.runtime.start_workers()
        fixture.scheduler.start.assert_called_once()
        fixture.runtime.stop_workers()
        fixture.runtime.close_events()

    def test_interrupt_during_logcat_start_cleans_source_and_propagates(self):
        fixture = RuntimeFixture()
        fixture.monitor.start.side_effect = KeyboardInterrupt()
        with self.assertRaises(KeyboardInterrupt):
            fixture.runtime.start_events()
        fixture.monitor.stop.assert_called_once()
        self.assertIsNone(fixture.runtime.monitor)

    def test_stop_before_start_does_not_create_device_producers(self):
        fixture = RuntimeFixture()
        fixture.session.request_stop()
        fixture.runtime.start_events()
        fixture.runtime.start_workers()
        fixture.monitor_factory.assert_not_called()
        fixture.cpu_factory.assert_not_called()
        self.assertEqual(fixture.runtime.stop_workers(), [])
        with self.assertRaisesRegex(RuntimeError, "已关闭"):
            fixture.runtime.start_workers()

    def test_repeated_sessions_keep_monitor_and_stop_state_isolated(self):
        old, new = RuntimeFixture(), RuntimeFixture()
        old.runtime.start_events()
        new.runtime.start_events()
        old.runtime.start_workers()
        new.runtime.start_workers()
        old.runtime.stop_workers()
        old.runtime.close_events()
        self.assertFalse(new.session.is_stopping)
        new.monitor.stop.assert_not_called()
        self.assertEqual(new.emitted, [])
        self.assertIs(old.monitor_factory.call_args.args[0], old.runtime.adb)
        self.assertIs(new.monitor_factory.call_args.args[0], new.runtime.adb)
        new.runtime.stop_workers()
        new.runtime.close_events()

    def test_bounded_stop_reports_unfinished_and_platform_can_seal_late_publish(self):
        fixture = RuntimeFixture()
        entered, release = threading.Event(), threading.Event()
        result = []
        def slow():
            entered.set()
            release.wait(2)
            result.append(fixture.context.publish_if_current(fixture.mailbox, "fps", {"fps": 60}, 1, 0))
        fixture.session.start_worker(slow, name="slow-query")
        self.assertTrue(entered.wait(1))
        try:
            self.assertEqual(fixture.runtime.stop_workers(timeout=0), ["slow-query"])
            fixture.context.seal_publication()
        finally:
            release.set()
            self.assertEqual(fixture.session.join_workers(1), [])
        self.assertEqual(result, [False])
        self.assertEqual(fixture.runtime.stop_workers(), [])
        fixture.writer.close.assert_not_called()

    def test_process_events_refresh_fps_and_keep_target_generation_behavior(self):
        fixture = RuntimeFixture()
        fixture.runtime.start_events()
        fixture.runtime.begin_reporting()
        fixture.resolver.pid = None
        fixture.runtime.observe_target(fixture.context.state(), 1000)
        fixture.runtime.observe_target(fixture.context.state(), 1500)
        self.assertEqual([event["kind"] for event in fixture.emitted], ["process_exit"])
        fixture.resolver.pid = 43
        fixture.runtime.observe_target(fixture.context.state(), 2000)
        self.assertEqual([event["kind"] for event in fixture.emitted], ["process_exit", "process_restart"])
        self.assertEqual(fixture.fps.notify_process_changed.call_count, 2)
        fixture.monitor.update_target.assert_called_with("game", 43, "game")
        fixture.runtime.stop_workers()
        fixture.runtime.close_events()

    def test_worker_failure_surfaces_and_event_drain_failure_propagates(self):
        fixture = RuntimeFixture()
        fixture.runtime.start_events()
        fixture.runtime.start_workers()
        fixture.cpu.raise_if_failed.side_effect = RuntimeError("probe failed")
        with self.assertRaisesRegex(RuntimeError, "probe failed"):
            fixture.runtime.raise_if_failed()
        fixture.runtime.stop_workers()
        fixture.runtime.emit_events = Mock(side_effect=OSError("disk full"))
        with self.assertRaisesRegex(OSError, "disk full"):
            fixture.runtime.close_events()
        fixture.monitor.stop.assert_called_once()

    def test_fixed_pid_watch_is_registered_and_woken_by_stop(self):
        fixture = RuntimeFixture(chosen_pid=42)
        fixture.runtime.start_workers()
        self.assertEqual([thread.name for thread in fixture.session._threads], ["mismatch-watch"])
        self.assertEqual(fixture.runtime.stop_workers(), [])
        fixture.runtime.adb.shell.assert_not_called()

    def test_mismatch_events_keep_fixed_clock_dedup_and_recovery(self):
        status = Mock()
        fixture = RuntimeFixture(set_status=status, clock=lambda: 123.4567)
        resolver = SimpleNamespace(pid=42, proc_name="com.tencent.mm:appbrand0")
        fixture.context.switch_target("com.tencent.mm", "appbrand", resolver, 42,
                                      {"fps": fixture.fps}, fixture.mailbox)
        fixture.runtime.adb.shell.side_effect = [
            "SurfaceView[com.tencent.mm/AppBrandUI1](BLAST)#8",
            "SurfaceView[com.tencent.mm/AppBrandUI1](BLAST)#8",
            "SurfaceView[com.tencent.mm/AppBrandUI0](BLAST)#9"]
        fixture.runtime.session = SimpleNamespace(is_stopping=False, wait=Mock(side_effect=[False, False, False, True]))
        fixture.runtime._mismatch_watch()
        fixture.writer.write.assert_called_once()
        event = fixture.writer.write.call_args.args[0]
        self.assertEqual((event["event"], event["pid_index"], event["layer_index"], event["ts"]),
                         ("target_mismatch", 0, 1, 123.457))
        self.assertEqual(status.call_count, 2)
        status.assert_called_with(mismatch=None)
        self.assertEqual(fixture.context.state().generation, 1)


class TestMainAndroidRuntimeCleanup(unittest.TestCase):
    def capture(self, folder, failure=False, cancelled=False, ui_failure=False, callback_ui=None,
                output_failure=None):
        import main
        from perfcollect.storage.jsonl_writer import JsonlWriter
        from perfcollect.storage.run_lock import is_run_active
        trace, runtimes, writers = [], [], []
        monitor = Mock()
        monitor.start.side_effect = lambda: trace.append("log-start")
        monitor.stop.side_effect = lambda: trace.append("log-stop")
        monitor.get_events.return_value = [{"kind": "process_exit", "text": "tail"}]
        monitor_factory = Mock(return_value=monitor)
        scheduler = Mock()
        scheduler.snapshot.return_value = {}
        if failure:
            scheduler.start.side_effect = RuntimeError("startup failure")
        scheduler_factory = Mock(return_value=scheduler)
        def runtime_factory(*args, **kw):
            if cancelled:
                args[2].request_stop()
            runtime = AndroidRuntime(*args, **kw, monitor_factory=monitor_factory,
                                     scheduler_factory=scheduler_factory)
            runtimes.append(runtime)
            return runtime
        def writer_factory(*args):
            writer = JsonlWriter(*args)
            writers.append(writer)
            if output_failure == 'meta':
                writer.write = Mock(side_effect=RuntimeError('meta failure'))
            return writer
        def export(*args, **kw):
            trace.append("export")
            self.assertFalse(writers[0]._thread.is_alive())
            self.assertTrue(is_run_active(folder, '20261014_190000', platform='android'))
            if output_failure == 'export':
                raise RuntimeError('export failure')
            from perfcollect.reports.report_outputs import ArtifactResult, ReportExportResult
            return ReportExportResult((ArtifactResult('html', 'failed', reason='test export failure'),))
        resolver = SimpleNamespace(pid=42, proc_name="game", resolve=lambda: 42)
        args = ["main.py", "--auto", "--no-cpu-probe", "--fps-query-mode", "oneshot",
                "--duration", "0.000001", "--output", folder, "--no-csv"]
        web = None
        if callback_ui is not None:
            args.extend(["--web", "--no-browser"])
            web = object()  # No WebServer fields: capture only uses the injected callbacks.
        if ui_failure:
            args.extend(["--web", "--no-browser"])
            web = Mock(port=18880)
            failed = [False]
            def status(**kw):
                trigger_phase = 'saving' if ui_failure == 'saving' else 'running'
                if kw.get("phase") == trigger_phase or (failed[0] and kw.get("running") is False):
                    failed[0] = True
                    raise RuntimeError("ui failure")
            web.set_status.side_effect = status
        info = {"experimental_cpu_cadence": False, "cpu_probe": {"reason": "disabled"}}
        with patch.object(sys, "argv", args), \
             patch("android_capture.load_config", return_value={"package": "game", "process_pattern": ""}), \
             patch("android_capture.AndroidPreparation") as preparation_factory, \
             patch("android_capture.configure_sampling", return_value=(None, info, {"active": "adb_query"})), \
             patch("android_capture.signal.signal"), \
             patch("android_capture.datetime") as date, \
             patch("android_capture.AndroidRuntime", side_effect=runtime_factory), \
             patch("android_capture.JsonlWriter", side_effect=writer_factory), \
             patch("android_capture.finalize_capture_outputs", side_effect=export) as finalize, \
             contextlib.redirect_stdout(io.StringIO()):
            preparation = preparation_factory.return_value
            preparation.connect.return_value = SimpleNamespace(
                adb=Mock(serial="USB"), info={"label":"USB", "network_note":None}, close=Mock())
            preparation.prepare_target.return_value = SimpleNamespace(resolver=resolver, pid=42,
                collectors={key:Mock() for key in ("fps","cpu","mem","net","therm","gpu")})
            if callback_ui is not None:
                def prepare_after_label_abort(*args, **kwargs):
                    callback_ui.abort_label_resolve.assert_called_once_with()
                    return preparation.prepare_target.return_value
                preparation.prepare_target.side_effect = prepare_after_label_abort
            preparation.probe_device.return_value = SimpleNamespace(cores=8, device_info={})
            date.now.return_value.strftime.return_value = "20261014_190000"
            if failure or ui_failure or output_failure:
                expected = f'{output_failure} failure' if output_failure else ('ui failure' if ui_failure else 'startup failure')
                with self.assertRaisesRegex(RuntimeError, expected):
                    main.main(web, "USB" if web else None)
            elif callback_ui is not None:
                import android_capture
                run_capture = android_capture.run_android_capture
                with patch('android_capture.run_android_capture',
                           side_effect=lambda *a: run_capture(*a, ui_factory=lambda *unused: callback_ui)), \
                     patch('web.WebServer', side_effect=AssertionError('must not construct WebServer')):
                    outcome = main.main(web, 'USB')
            else:
                outcome = main.main()
            if not (failure or ui_failure or output_failure):
                self.assertEqual(outcome.status, 'cancelled' if cancelled else 'complete')
                self.assertEqual(outcome.samples, 0)
                if not cancelled:
                    self.assertEqual(outcome.reason, 'duration_elapsed')
        preparation.connect.return_value.close.assert_called_once()
        self.assertFalse(is_run_active(folder, "20261014_190000", platform="android"))
        self.assertFalse(writers[0]._thread.is_alive())
        if output_failure == 'meta':
            self.assertFalse(list(Path(folder).glob('android/*/_details/*.samples.jsonl')))
            return trace, None, monitor, monitor_factory, scheduler_factory, finalize
        sidecar = next(Path(folder).glob("android/*/_details/*.samples.jsonl"))
        rows = [json.loads(line) for line in sidecar.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(rows[-1]["event"], "capture_end")
        return trace, runtimes[0], monitor, monitor_factory, scheduler_factory, finalize

    def test_main_initialization_failure_closes_files_and_releases_lock(self):
        with tempfile.TemporaryDirectory() as folder:
            trace, runtime, monitor, _, _, finalize = self.capture(folder, failure=True)
        self.assertTrue(runtime.session.is_stopping)
        monitor.stop.assert_called_once()
        finalize.assert_not_called()
        self.assertEqual(trace, ["log-start", "log-stop"])

    def test_main_cancel_before_workers_closes_meta_without_starting_producers(self):
        with tempfile.TemporaryDirectory() as folder:
            trace, runtime, monitor, factory, scheduler, finalize = self.capture(folder, cancelled=True)
        factory.assert_not_called()
        scheduler.assert_not_called()
        finalize.assert_not_called()
        self.assertEqual(trace, [])

    def test_main_normal_finish_drains_sources_before_export(self):
        with tempfile.TemporaryDirectory() as folder:
            trace, runtime, monitor, _, _, finalize = self.capture(folder)
        self.assertEqual(trace, ["log-start", "log-stop", "export"])
        monitor.stop.assert_called_once()
        finalize.assert_called_once()

    def test_main_ui_setup_and_status_cleanup_failure_still_closes_resources(self):
        with tempfile.TemporaryDirectory() as folder:
            trace, runtime, monitor, _, scheduler, finalize = self.capture(folder, ui_failure=True)
        self.assertEqual(trace, ["log-start", "log-stop"])
        scheduler.assert_not_called()
        finalize.assert_not_called()
        monitor.stop.assert_called_once()

    def test_capture_runs_with_only_explicit_ui_callbacks(self):
        from dataclasses import fields
        from perfcollect.capture.capture_ui import CaptureUI
        ui = CaptureUI(port=18880, **{f.name: Mock() for f in fields(CaptureUI) if f.name != 'port'})
        with tempfile.TemporaryDirectory() as folder:
            trace, _, monitor, _, _, finalize = self.capture(folder, callback_ui=ui)
        self.assertEqual(trace, ['log-start', 'log-stop', 'export'])
        finalize.assert_called_once()
        monitor.stop.assert_called_once()
        ui.set_stop_callback.assert_called_once()
        ui.set_shutdown_callback.assert_called_once()
        ui.stop.assert_not_called()  # Shared workspace survives a completed capture.
        self.assertTrue(any(call.kwargs.get('report_exports') == {'artifacts': [
            {'kind': 'html', 'status': 'failed', 'path': None, 'reason': 'test export failure'}]}
            for call in ui.set_status.call_args_list))

    def test_meta_write_failure_closes_writer_and_unlocks(self):
        with tempfile.TemporaryDirectory() as folder:
            _, _, _, factory, scheduler, finalize = self.capture(folder, output_failure='meta')
        factory.assert_not_called()
        scheduler.assert_not_called()
        finalize.assert_not_called()

    def test_export_failure_unlocks_after_producers_and_writers_close(self):
        with tempfile.TemporaryDirectory() as folder:
            trace, _, monitor, _, _, finalize = self.capture(folder, output_failure='export')
        self.assertEqual(trace, ['log-start', 'log-stop', 'export'])
        monitor.stop.assert_called_once()
        finalize.assert_called_once()

    def test_saving_status_failure_does_not_leave_output_locked(self):
        with tempfile.TemporaryDirectory() as folder:
            trace, _, monitor, _, _, finalize = self.capture(folder, ui_failure='saving')
        self.assertEqual(trace, ['log-start', 'log-stop'])
        monitor.stop.assert_called_once()
        finalize.assert_not_called()

    def test_cancel_before_workers_preserves_shared_workspace(self):
        from dataclasses import fields
        from perfcollect.capture.capture_ui import CaptureUI
        ui = CaptureUI(port=18880, **{f.name: Mock() for f in fields(CaptureUI) if f.name != 'port'})
        with tempfile.TemporaryDirectory() as folder:
            trace, _, _, factory, scheduler, finalize = self.capture(folder, cancelled=True, callback_ui=ui)
        self.assertEqual(trace, [])
        factory.assert_not_called()
        scheduler.assert_not_called()
        finalize.assert_not_called()
        ui.stop.assert_not_called()

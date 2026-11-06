"""Android准备接口离线回归；不调用真实ADB，不创建采集数据。"""
import os
import sys
import unittest
from types import SimpleNamespace
from unittest.mock import Mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "collector"))
from adb import AdbError
from android_preparation import AndroidPreparation, AndroidPreparationCancelled


class PreparationFixture:
    def __init__(self):
        self.trace = []
        self.cancelled = False
        self.adb = Mock(serial="USB")
        self.adb.close_fps_shell.side_effect = lambda: self.trace.append("close-own-channel")
        self.resolver = SimpleNamespace(pid=42, proc_name="game", resolve=Mock(side_effect=lambda: self.record("resolve", 42)))
        self.collectors = {"fps": object(), "cpu": object(), "mem": object(), "net": object()}
        self.thermal = object()
        self.adb_factory = Mock(side_effect=lambda serial: self.record("connect", self.adb))
        self.connection_reader = Mock(side_effect=lambda adb: self.record("describe", {"serial": "USB", "label": "USB", "network_note": None}))
        self.resolver_factory = Mock(side_effect=lambda *a, **k: self.record("resolver", self.resolver))
        self.collectors_factory = Mock(side_effect=lambda *a: self.record("collectors", self.collectors))
        self.thermal_factory = Mock(side_effect=lambda adb: self.record("thermal", self.thermal))
        self.cores_reader = Mock(side_effect=lambda adb: self.record("cores", 8))
        self.device_reader = Mock(side_effect=lambda adb: self.record("device", {"system_version": "Android 14"}))
        self.preparation = AndroidPreparation(
            adb_factory=self.adb_factory, connection_reader=self.connection_reader,
            resolver_factory=self.resolver_factory, collectors_factory=self.collectors_factory,
            thermal_factory=self.thermal_factory, cores_reader=self.cores_reader,
            device_reader=self.device_reader)

    def record(self, name, value):
        self.trace.append(name)
        return value

    def stopping(self):
        return self.cancelled


class TestAndroidPreparation(unittest.TestCase):
    def test_normal_sequence_keeps_public_context_gap_and_explicit_results(self):
        f = PreparationFixture()
        connection = f.preparation.connect("USB", fps_query_mode="probe", cancelled=f.stopping)
        target = f.preparation.prepare_target(connection, "game", "", cancelled=f.stopping,
            on_resolved=lambda resolver, pid: f.trace.append("resolution-notice"))
        f.trace.append("public-context")
        metadata = f.preparation.probe_device(connection, cancelled=f.stopping,
            on_cores=lambda cores: f.trace.append("cores-notice"))
        self.assertEqual(f.trace, ["connect", "describe", "resolver", "resolve", "resolution-notice",
                                   "collectors", "thermal", "public-context", "cores", "cores-notice", "device"])
        self.assertEqual((target.package, target.process_pattern, target.pid), ("game", "", 42))
        self.assertIs(target.resolver, f.resolver)
        self.assertIs(target.collectors["therm"], f.thermal)
        self.assertNotIn("therm", f.collectors)
        self.assertEqual(metadata.cores, 8)
        self.assertEqual(metadata.device_info["connection"], connection.info)
        self.assertIsNot(metadata.device_info["connection"], connection.info)
        self.assertEqual(connection.adb.fps_query_mode, "probe")
        f.adb.close_fps_shell.assert_not_called()
        connection.close()
        connection.close()
        f.adb.close_fps_shell.assert_called_once()

    def test_fixed_pid_missing_is_not_retried_or_replaced(self):
        f = PreparationFixture()
        f.resolver.resolve.side_effect = lambda: None
        connection = f.preparation.connect("USB")
        target = f.preparation.prepare_target(connection, "com.tencent.mm", "appbrand", fixed_pid=99, fixed_name="com.tencent.mm:appbrand0")
        self.assertIsNone(target.pid)
        f.resolver_factory.assert_called_once_with(f.adb, "com.tencent.mm", "appbrand", fixed_pid=99, fixed_name="com.tencent.mm:appbrand0")
        f.resolver.resolve.assert_called_once()
        self.assertIs(f.collectors_factory.call_args.args[3], f.resolver)

    def test_cancel_before_connect_has_no_device_access(self):
        f = PreparationFixture()
        f.cancelled = True
        with self.assertRaises(AndroidPreparationCancelled) as error:
            f.preparation.connect("USB", cancelled=f.stopping)
        self.assertEqual(error.exception.stage, "before_connect")
        self.assertEqual(f.trace, [])

    def test_cancel_after_connection_stops_before_description_and_closes_own_channel(self):
        f = PreparationFixture()
        def connect(serial):
            f.cancelled = True
            return f.adb
        f.adb_factory.side_effect = connect
        with self.assertRaises(AndroidPreparationCancelled) as error:
            f.preparation.connect("USB", cancelled=f.stopping)
        self.assertEqual(error.exception.stage, "after_connect")
        f.connection_reader.assert_not_called()
        f.adb.close_fps_shell.assert_called_once()

    def test_cancel_after_resolve_does_not_create_collectors(self):
        f = PreparationFixture()
        connection = f.preparation.connect("USB")
        def resolve():
            f.cancelled = True
            return 42
        f.resolver.resolve.side_effect = resolve
        with self.assertRaises(AndroidPreparationCancelled) as error:
            f.preparation.prepare_target(connection, "game", cancelled=f.stopping)
        self.assertEqual(error.exception.stage, "after_resolve")
        f.collectors_factory.assert_not_called()
        f.thermal_factory.assert_not_called()
        f.cores_reader.assert_not_called()
        self.assertTrue(connection.closed)

    def test_cancel_in_confirmation_notice_stops_before_collectors(self):
        f = PreparationFixture()
        connection = f.preparation.connect("USB")
        with self.assertRaises(AndroidPreparationCancelled) as error:
            f.preparation.prepare_target(connection, "game", cancelled=f.stopping,
                on_resolved=lambda *_: setattr(f, "cancelled", True))
        self.assertEqual(error.exception.stage, "before_collectors")
        f.collectors_factory.assert_not_called()

    def test_cancel_after_collectors_stops_before_thermal(self):
        f = PreparationFixture()
        connection = f.preparation.connect("USB")
        def collectors(*args):
            f.cancelled = True
            return f.collectors
        f.collectors_factory.side_effect = collectors
        with self.assertRaises(AndroidPreparationCancelled) as error:
            f.preparation.prepare_target(connection, "game", cancelled=f.stopping)
        self.assertEqual(error.exception.stage, "after_collectors")
        f.thermal_factory.assert_not_called()
        self.assertTrue(connection.closed)

    def test_metadata_cancellation_does_not_continue_after_slow_query(self):
        for stage in ("after_cores", "after_device_info"):
            with self.subTest(stage=stage):
                f = PreparationFixture()
                connection = f.preparation.connect("USB")
                def read(adb):
                    f.cancelled = True
                    return 8 if stage == "after_cores" else {"model": "fixture"}
                (f.cores_reader if stage == "after_cores" else f.device_reader).side_effect = read
                with self.assertRaises(AndroidPreparationCancelled) as error:
                    f.preparation.probe_device(connection, cancelled=f.stopping)
                self.assertEqual(error.exception.stage, stage)
                if stage == "after_cores":
                    f.device_reader.assert_not_called()
                self.assertTrue(connection.closed)

    def test_failures_preserve_primary_error_and_cleanup_diagnostics(self):
        for step in ("connection_reader", "collectors_factory", "thermal_factory", "device_reader"):
            with self.subTest(step=step):
                f = PreparationFixture()
                primary = OSError("preparation failed")
                if step != "connection_reader":
                    connection = f.preparation.connect("USB")
                getattr(f, step).side_effect = primary
                f.adb.close_fps_shell.side_effect = OSError("channel close failed")
                with self.assertRaises(OSError) as error:
                    if step == "connection_reader":
                        f.preparation.connect("USB")
                    elif step == "device_reader":
                        f.preparation.probe_device(connection)
                    else:
                        f.preparation.prepare_target(connection, "game")
                self.assertIs(error.exception, primary)
                self.assertEqual(error.exception.android_cleanup_errors, ("channel close failed",))
                f.adb.close_fps_shell.assert_called_once()

    def test_connection_failure_or_wrong_serial_never_selects_another_device(self):
        f = PreparationFixture()
        f.adb_factory.side_effect = AdbError("offline")
        with self.assertRaisesRegex(AdbError, "offline"):
            f.preparation.connect("USB")
        f.connection_reader.assert_not_called()
        f = PreparationFixture()
        with self.assertRaisesRegex(AdbError, "不一致"):
            f.preparation.connect("OTHER")
        f.connection_reader.assert_not_called()
        f.adb.close_fps_shell.assert_called_once()

    def test_invalid_fixed_pid_cannot_silently_enable_auto_mode(self):
        for pid in (0, -1, True, "42"):
            with self.subTest(pid=pid):
                f = PreparationFixture()
                connection = f.preparation.connect("USB")
                with self.assertRaisesRegex(ValueError, "正整数"):
                    f.preparation.prepare_target(connection, "game", fixed_pid=pid)
                f.resolver_factory.assert_not_called()
                self.assertTrue(connection.closed)

    def test_closed_connection_cannot_restart_initialization(self):
        f = PreparationFixture()
        connection = f.preparation.connect("USB")
        connection.close()
        with self.assertRaisesRegex(RuntimeError, "已关闭"):
            f.preparation.prepare_target(connection, "game")
        with self.assertRaisesRegex(RuntimeError, "已关闭"):
            f.preparation.probe_device(connection)
        f.resolver_factory.assert_not_called()
        f.cores_reader.assert_not_called()


class TestNativeTargetPreparation(unittest.TestCase):
    def test_existing_resolver_fixed_missing_and_automatic_modes(self):
        class AdbFixture:
            serial = "USB"
            def __init__(self, serial):
                self.calls = []
            def shell(self, args):
                self.calls.append(args)
                if args[0] == "ps":
                    return "PID ARGS\n99 com.tencent.mm:appbrand1\n"
                if args == ["getconf", "CLK_TCK"]:
                    return "100"
                raise AssertionError(args)
            def close_fps_shell(self):
                pass
        preparation = AndroidPreparation(adb_factory=AdbFixture,
            connection_reader=lambda adb: {"serial": adb.serial})
        fixed = preparation.connect("USB")
        target = preparation.prepare_target(fixed, "com.tencent.mm", "appbrand", fixed_pid=42, fixed_name="com.tencent.mm:appbrand0")
        self.assertIsNone(target.pid)
        self.assertEqual(target.collectors["mem"].sample(1)["error"], "no_pid")
        self.assertFalse(any(args[:2] == ["dumpsys", "meminfo"] for args in fixed.adb.calls))
        automatic = preparation.connect("USB")
        target = preparation.prepare_target(automatic, "com.tencent.mm", "appbrand")
        self.assertEqual((target.pid, target.resolver.proc_name), (99, "com.tencent.mm:appbrand1"))

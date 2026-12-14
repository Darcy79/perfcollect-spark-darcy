import json
import tempfile
from pathlib import Path
import unittest
from unittest.mock import Mock

from platforms.android.android_aggregation import SampleAggregator
from platforms.android.android_backend import create_process_collectors
from platforms.android.android_preparation import AndroidConnection, AndroidPreparation
from platforms.android.android_sampling import android_record_sink, sample_android_metric_once
from platforms.android.android_stop import AndroidCaptureSession, AndroidTargetContext
from perfcollect.storage.jsonl_writer import JsonlWriter
from platforms.android.metrics.network import DeviceNetworkCollector
from platforms.android.metrics.thermal import BATTERY_TEMP_COMMAND, DUMPSYS_TEMP_COMMAND, ThermalCollector
from perfcollect.storage.sample_recording import SampleRecording, finish_sample_recording
from perfcollect.capture.sampling import MetricMailbox
from perfcollect.capture.target_switcher import TargetSwitcher


def counters(**interfaces):
    return "\n".join(
        f"{name}: {rx} 0 0 0 0 0 0 0 {tx} 0 0 0 0 0 0 0"
        for name, (rx, tx) in {"lo": (99, 99), **interfaces}.items()
    )


class DeviceNetworkTests(unittest.TestCase):
    def test_interface_changes_and_counter_resets_do_not_create_false_zeros(self):
        adb = Mock()
        adb.shell.side_effect = [
            counters(wlan0=(8192, 4096)),
            counters(wlan0=(1024, 5120)),
            counters(wlan0=(1024, 5120)),
            counters(wlan0=(2048, 5120), rmnet0=(100000, 90000)),
            counters(wlan0=(3072, 6144), rmnet0=(101024, 91024)),
            counters(rmnet0=(102048, 91024)),
            counters(),
            counters(rmnet0=(110248, 91500)),
        ]
        net = DeviceNetworkCollector(adb)
        rows = [net.sample(ts) for ts in range(8)]
        self.assertNotIn("error", rows[0])
        self.assertIsNone(rows[0]["rx_kbps"])
        self.assertEqual((rows[1]["rx_kbps"], rows[1]["tx_kbps"], rows[1]["error"]),
                         (None, 1.0, "counter_reset"))
        self.assertEqual((rows[2]["rx_kbps"], rows[2]["tx_kbps"]), (0.0, 0.0))
        self.assertEqual(rows[3]["error"], "interface_changed")
        self.assertIsNone(rows[3]["rx_kbps"])
        self.assertEqual((rows[4]["rx_kbps"], rows[4]["tx_kbps"]), (2.0, 2.0))
        self.assertEqual(rows[5]["error"], "interface_changed")
        self.assertEqual(rows[6]["error"], "no_interfaces")
        self.assertEqual(rows[7]["error"], "interface_changed")
        self.assertTrue(all(call.args[0] == ["cat", "/proc/net/dev"] for call in adb.shell.call_args_list))

    def test_malformed_and_failed_reads_leave_existing_baseline(self):
        adb = Mock()
        adb.shell.side_effect = [
            counters(wlan0=(0, 0)), "",
            "wlan0: broken", OSError("offline"), counters(wlan0=(8192, 4096)),
        ]
        net = DeviceNetworkCollector(adb)
        net.sample(1)
        for ts in (2, 3, 4):
            self.assertEqual(net.sample(ts)["error"], "read_fail")
        self.assertEqual(net.sample(5), {"scope": "device", "rx_kbps": 2.0, "tx_kbps": 1.0})

    def test_preparation_and_hot_switch_keep_device_sampler_without_pid(self):
        adb = Mock()
        adb.shell.side_effect = lambda args: (
            counters(wlan0=(1024, 2048)) if adb.shell.call_count == 1
            else counters(wlan0=(3072, 3072))
        )
        resolver = Mock(pid=None, proc_name=None)
        resolver.resolve.return_value = None
        connection = AndroidConnection(adb, {})
        preparation = AndroidPreparation(
            resolver_factory=Mock(return_value=resolver), collectors_factory=Mock(return_value={}),
        )
        target = preparation.prepare_target(connection, "old.pkg")
        context = AndroidTargetContext("old.pkg", "", resolver, None, target.collectors, cutoff_ns=lambda: None)
        old_net, _ = context.capture_sampler("net")
        old_therm, _ = context.capture_sampler("therm")
        self.assertIsInstance(old_therm, ThermalCollector)
        self.assertIsNone(old_net.sample(10)["rx_kbps"])

        new_resolver = Mock(pid=44, proc_name="new.pkg")
        new_resolver.resolve.return_value = 44
        with tempfile.TemporaryDirectory() as folder:
            switcher = TargetSwitcher(
                adb, {}, Path(folder) / "config.json", context, MetricMailbox(), Mock(), Mock(),
                resolver_factory=Mock(return_value=new_resolver),
                collectors_factory=create_process_collectors, log=lambda _: None,
            )
            # CPU setup may query CLK_TCK. It does not sample network or PSS.
            adb.shell.side_effect = lambda args: (
                counters(wlan0=(3072, 3072)) if args == ["cat", "/proc/net/dev"] else "100"
            )
            self.assertTrue(switcher.apply("new.pkg")[0])
        new_net, _ = context.capture_sampler("net")
        self.assertIs(new_net, old_net)
        self.assertIs(context.capture_sampler("therm")[0], old_therm)
        self.assertEqual(new_net.sample(12)["rx_kbps"], 1.0)
        resolver.current_pid.assert_not_called()
        new_resolver.current_pid.assert_not_called()


class BatteryTemperatureTests(unittest.TestCase):
    def test_valid_sysfs_temperature_takes_one_temperature_only_query(self):
        adb = Mock()
        adb.shell.return_value = "345\n"
        self.assertEqual(ThermalCollector(adb).sample(1), {
            "temp_c": 34.5, "temperature_source": "battery_sysfs",
        })
        adb.shell.assert_called_once_with(list(BATTERY_TEMP_COMMAND))

    def test_out_of_range_uses_only_filtered_fallback_temperature(self):
        adb = Mock()
        adb.shell.side_effect = ["3700\n", "temperature: 360\n"]
        row = ThermalCollector(adb).sample(1)
        self.assertEqual(row, {"temp_c": 36.0, "temperature_source": "dumpsys_battery"})
        self.assertEqual([call.args[0] for call in adb.shell.call_args_list],
                         [list(BATTERY_TEMP_COMMAND), list(DUMPSYS_TEMP_COMMAND)])
        self.assertIn("temperature:", DUMPSYS_TEMP_COMMAND[-1])

    def test_no_sysfs_retries_after_cooldown(self):
        adb = Mock()
        adb.shell.side_effect = [
            OSError("transient"), "temperature: 370\n", "temperature: 380\n", "350\n",
        ]
        therm = ThermalCollector(adb)
        self.assertEqual(therm.sample(0)["temp_c"], 37.0)
        self.assertEqual(therm.sample(2)["temp_c"], 38.0)
        self.assertEqual(therm.sample(30), {"temp_c": 35.0, "temperature_source": "battery_sysfs"})
        self.assertEqual(adb.shell.call_args_list[2].args[0], list(DUMPSYS_TEMP_COMMAND))

    def test_temperature_only_samples_survive_real_report_write_and_reopen(self):
        now = 0
        network_reads = 0
        adb = Mock()

        def shell(args):
            nonlocal network_reads
            if args == list(BATTERY_TEMP_COMMAND):
                if now == 2:
                    raise OSError("temperature node unreadable")
                return "0" if now == 1 else "356"
            if args == list(DUMPSYS_TEMP_COMMAND):
                return "temperature: NaN\n"
            self.assertEqual(args, ["cat", "/proc/net/dev"])
            network_reads += 1
            return counters(wlan0=(network_reads * 1024, 2048))

        adb.shell.side_effect = shell
        resolver = Mock(pid=12, proc_name="example.app")
        resolver.resolve.return_value = 12
        prep = AndroidPreparation(
            resolver_factory=Mock(return_value=resolver), collectors_factory=Mock(return_value={}),
        )
        target = prep.prepare_target(AndroidConnection(adb, {}), "example.app")
        session = AndroidCaptureSession()
        context = AndroidTargetContext(
            target.package, "", resolver, target.pid, target.collectors, cutoff_ns=lambda: session.stop_ns,
        )
        mailbox = MetricMailbox()
        aggregator = SampleAggregator(0)
        with tempfile.TemporaryDirectory() as folder:
            report = Path(folder) / "report.jsonl"
            details = Path(folder) / "details.jsonl"
            recording = SampleRecording(details).start()
            context.set_record_sink(android_record_sink(recording.record))
            with JsonlWriter(report) as writer:
                try:
                    for now in (0, 1, 2, 32):
                        for key in ("therm", "net"):
                            self.assertTrue(sample_android_metric_once(context, mailbox, key, lambda: now)["published"])
                        latest, pending, dropped = mailbox.snapshot(("therm", "net"))
                        writer.write(aggregator.build(now, target.package, latest, pending, dropped))
                finally:
                    finish_sample_recording(session, context, recording)
            rows = [json.loads(line) for line in report.read_text(encoding="utf-8").splitlines()]
            evidence = [json.loads(line) for line in details.read_text(encoding="utf-8").splitlines()]
        expected = [
            {"temp_c": 35.6, "temperature_source": "battery_sysfs"},
            {"temp_c": 0.0, "temperature_source": "battery_sysfs"},
            {"temp_c": None, "error": "read_fail"},
            {"temp_c": 35.6, "temperature_source": "battery_sysfs"},
        ]
        self.assertEqual([row["therm"] for row in rows], expected)
        self.assertEqual([row["net"]["rx_kbps"] for row in rows], [None, 1.0, 1.0, 0.03])
        self.assertEqual([row["metric"] for row in evidence[1:-1]], ["therm", "net"] * 4)
        self.assertEqual([row["seq"] for row in evidence[1:-1]], list(range(1, 9)))
        self.assertEqual([row["data"] for row in evidence[1:-1] if row["metric"] == "therm"], expected)
        self.assertEqual((evidence[-1]["event"], evidence[-1]["samples"]), ("capture_end", 8))

import tempfile
from pathlib import Path
import unittest
from unittest.mock import Mock

from platforms.android.android_backend import create_process_collectors
from platforms.android.android_preparation import AndroidConnection, AndroidPreparation
from platforms.android.android_stop import AndroidTargetContext
from metrics.network import DeviceNetworkCollector
from metrics.thermal import BatchedThermalCollector, battery_sys_command
from sampling import MetricMailbox
from target_switcher import TargetSwitcher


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
        self.assertIsInstance(old_therm, BatchedThermalCollector)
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


class BatchedBatteryTests(unittest.TestCase):
    def test_all_battery_sysfs_fields_take_one_shell_call(self):
        adb = Mock()
        adb.shell.return_value = "temp=345\ncurrent_now=-500000\nvoltage_now=4000000\n"
        self.assertEqual(BatchedThermalCollector(adb).sample(1), {
            "temp_c": 34.5, "current_ma": 500.0, "voltage_v": 4.0, "power_w": 2.0,
            "temperature_source": "battery_sysfs",
        })
        adb.shell.assert_called_once_with(battery_sys_command())

    def test_partial_fields_use_one_fallback_without_replacing_valid_value(self):
        adb = Mock()
        adb.shell.side_effect = [
            "temp=900\ncurrent_now=NaN\nvoltage_now=\n",
            "temperature: 360\nvoltage: 4200\n",
        ]
        row = BatchedThermalCollector(adb).sample(1)
        self.assertEqual((row["temp_c"], row["voltage_v"], row["current_ma"]), (90.0, 4.2, None))
        self.assertEqual(row["temperature_source"], "battery_sysfs")
        self.assertEqual(adb.shell.call_count, 2)

    def test_voltage_only_node_reprobes_other_fields_without_backoff(self):
        adb = Mock()
        adb.shell.side_effect = [
            "temp=\ncurrent_now=\nvoltage_now=4000000\n",
            "temperature: 360\nvoltage: 4200",
            "temp=370\ncurrent_now=1000000\nvoltage_now=4000000\n",
        ]
        therm = BatchedThermalCollector(adb)
        self.assertEqual(therm.sample(1)["voltage_v"], 4.0)
        self.assertEqual(therm.sample(3)["power_w"], 4.0)
        self.assertEqual(adb.shell.call_count, 3)

    def test_no_sysfs_retries_after_cooldown(self):
        adb = Mock()
        adb.shell.side_effect = [
            OSError("transient"), "temperature: 370\nvoltage: 4100",
            "temperature: 380\nvoltage: 4200", "temp=350\ncurrent_now=500000\nvoltage_now=4000000",
        ]
        therm = BatchedThermalCollector(adb)
        self.assertEqual(therm.sample(0)["temp_c"], 37.0)
        self.assertEqual(therm.sample(2)["temp_c"], 38.0)
        self.assertEqual(therm.sample(30)["temperature_source"], "battery_sysfs")
        self.assertEqual(adb.shell.call_args_list[2].args[0], ["dumpsys", "battery"])

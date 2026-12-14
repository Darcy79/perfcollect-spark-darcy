import sys
import unittest
from pathlib import Path
from shlex import split
from subprocess import TimeoutExpired
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "collector"))

from platforms.android.discovery.device_info import parse_device_info, probe_device_info


def device_output(sdk_release="13", prop="", bootconfig="", cmdline="", *,
                  sdk="", framework="", hardware="", soc_model="", soc_manufacturer=""):
    return "\n__PDDEV__\n".join((
        "MODEL-A", "", "test", "", hardware, "", "", sdk_release,
        "MemTotal:       7791532 kB", prop, bootconfig, cmdline, sdk, framework,
        soc_model, soc_manufacturer,
    ))


class AndroidNominalRamTests(unittest.TestCase):
    def test_explicit_ddr_units_and_precedence(self):
        for raw in ("8GB", "8GiB", "8000MB", "8192MB", "8192MiB",
                    "8000000000B", "8589934592B", "8388608KiB"):
            with self.subTest(raw=raw):
                info = parse_device_info(device_output(
                    "14", prop=raw, bootconfig='androidboot.ddr_size = "12GB"',
                ))
                self.assertEqual(info["ram_nominal_gb"], 8)
                self.assertEqual(info["ram_nominal_source"], "getprop ro.boot.ddr_size")
                self.assertEqual(info["ram_total_bytes"], 7791532 * 1024)

    def test_explicit_boot_parameters_on_older_android(self):
        bootconfig = 'androidboot.ddr_size = "8 GB"'
        cmdline = ' androidboot.ddr_size=8192MiB'
        for boot, cmd, path in ((bootconfig, "", "/proc/bootconfig"),
                                ("", cmdline, "/proc/cmdline"),
                                (bootconfig, cmdline, "/proc/bootconfig")):
            with self.subTest(path=path, boot=boot, cmd=cmd):
                info = parse_device_info(device_output(bootconfig=boot, cmdline=cmd))
                self.assertEqual(info["ram_nominal_gb"], 8)
                self.assertEqual(info["ram_nominal_source"], f"{path}: androidboot.ddr_size")

    def test_unconfirmed_device_retains_only_memtotal(self):
        for prop, boot, cmd in (
            ("", "", ""),
            ("8192", "", ""),
            ("8+8GB", "", ""),
            ("128000MB", "", ""),
            ("", 'androidboot.ddr_size = "8GB"', "androidboot.ddr_size=12GB"),
            ("", 'androidboot.ddr_size = "8GB", "12GB"', ""),
            ("", "", "foo.androidboot.ddr_size=8GB"),
        ):
            with self.subTest(prop=prop, boot=boot, cmd=cmd):
                with patch("perfcollect.devices.device_specs._read", return_value={
                    "android:MODEL-A": {"ram_gb": 8, "source": "https://example.test/spec"}
                }) as catalog:
                    info = parse_device_info(device_output(prop=prop, bootconfig=boot, cmdline=cmd))
                catalog.assert_not_called()
                self.assertNotIn("ram_nominal_gb", info)
                self.assertNotIn("ram_nominal_source", info)
                self.assertEqual(info["ram_total_bytes"], 7791532 * 1024)

    def test_real_provider_uses_one_shell_round_trip(self):
        adb = Mock()
        adb.shell.return_value = device_output(cmdline="androidboot.ddr_size=8GB")
        self.assertEqual(probe_device_info(adb)["ram_nominal_gb"], 8)
        adb.shell.assert_called_once()
        shell, flag, command = adb.shell.call_args.args[0]
        self.assertEqual((shell, flag), ("sh", "-c"))
        self.assertIn("getprop ro.boot.ddr_size", command)
        self.assertIn('/proc/bootconfig', command)
        self.assertIn('/proc/cmdline', command)
        self.assertNotIn("/proc/mv", command)

    def test_firmware_declaration_takes_precedence_on_modern_android(self):
        adb = Mock()
        adb.shell.return_value = device_output("16", prop="16GB", sdk="36")
        info = probe_device_info(adb)
        self.assertEqual(info["ram_nominal_gb"], 16)
        self.assertEqual(info["ram_nominal_source"], "getprop ro.boot.ddr_size")
        adb._run.assert_not_called()

    def test_official_and_verified_vendor_sources_use_distinct_metadata(self):
        for sdk, framework, mode, raw, tier, source in (
            ("34", "", "system", 16000000000, 16, "ActivityManager.MemoryInfo.advertisedMem"),
            # HyperOS 1.0.7 (Android 13) exposes the compatibility property V816.
            ("33", "V816", "miui", 8589934592, 8, "miui.util.HardwareInfo.getTotalPhysicalMemory"),
            ("33", "FRAMEWORK", "miui", 8589934592, 8, "miui.util.HardwareInfo.getTotalPhysicalMemory"),
            ("34", "", "miui", 8589934592, 8, "miui.util.HardwareInfo.getTotalPhysicalMemory"),
        ):
            with self.subTest(mode=mode):
                adb = Mock()
                adb.shell.return_value = device_output(sdk=sdk, framework=framework)
                adb._run.return_value = f"PERFCOLLECT_RAM_V1 {mode} {raw}\n"
                info = probe_device_info(adb)
                self.assertEqual(info["ram_nominal_gb"], tier)
                self.assertEqual(info["ram_nominal_bytes"], raw)
                self.assertEqual(info["ram_nominal_source"], source)
                self.assertEqual(info["ram_total_bytes"], 7791532 * 1024)
                adb._run.assert_called_once()
                shell_args = adb._run.call_args.args[0]
                self.assertEqual(shell_args[:4], ["shell", "-T", "sh", "-c"])
                command, = split(shell_args[-1])
                self.assertTrue(command.endswith("app_process /system/bin PerfCollectAdvertisedRam"))
                self.assertIn("""trap 'rm -f "$dex"; rmdir "$dir"' EXIT""", command)
                self.assertIn("trap 'exit 1' HUP INT TERM", command)
                self.assertIn("chmod 400", command)
                self.assertEqual(adb._run.call_args.kwargs, {"timeout": 7})

    def test_missing_or_unreliable_runtime_source_preserves_metadata(self):
        for result in (
            "", "PERFCOLLECT_RAM_V1 unknown 8589934592", "PERFCOLLECT_RAM_V1 system 0",
            "PERFCOLLECT_RAM_V1 system 8000000000\nPERFCOLLECT_RAM_V1 miui 8589934592",
            TimeoutExpired("adb shell", 7),
        ):
            with self.subTest(result=result):
                adb = Mock()
                adb.shell.return_value = device_output("16", sdk="36")
                if isinstance(result, Exception):
                    adb._run.side_effect = result
                else:
                    adb._run.return_value = result
                info = probe_device_info(adb)
                self.assertNotIn("ram_nominal_gb", info)
                self.assertNotIn("ram_nominal_bytes", info)
                self.assertEqual(info["ram_total_bytes"], 7791532 * 1024)

    def test_system_advertised_bytes_are_recorded_without_rounding_to_a_tier(self):
        adb = Mock()
        adb.shell.return_value = device_output("16", sdk="36")
        adb._run.return_value = "PERFCOLLECT_RAM_V1 system 8300000001"
        info = probe_device_info(adb)
        self.assertNotIn("ram_nominal_gb", info)
        self.assertEqual(info["ram_nominal_bytes"], 8300000001)
        self.assertEqual(info["ram_nominal_source"], "ActivityManager.MemoryInfo.advertisedMem")

    def test_older_android_without_verified_vendor_skips_app_process(self):
        adb = Mock()
        adb.shell.return_value = device_output(sdk="33")
        info = probe_device_info(adb)
        self.assertNotIn("ram_nominal_gb", info)
        adb._run.assert_not_called()

    def test_missing_dex_leaves_ram_unconfirmed(self):
        adb = Mock()
        adb.shell.return_value = device_output(sdk="34")
        with patch("android_advertised_ram._PROBE", Path("missing-ram-probe-fixture.dex")):
            info = probe_device_info(adb)
        self.assertNotIn("ram_nominal_source", info)
        adb._run.assert_not_called()


class AndroidSocInfoTests(unittest.TestCase):
    def test_soc_property_takes_precedence_in_same_shell(self):
        adb = Mock()
        adb.shell.return_value = device_output(
            prop="8GB", sdk="34", hardware="Hardware: Qualcomm",
            soc_model="SM8350", soc_manufacturer="Qualcomm",
        )
        info = probe_device_info(adb)
        self.assertEqual(info["cpu_hardware"], "SM8350")
        self.assertEqual(info["cpu_hardware_source"], "ro.soc.model")
        self.assertEqual(info["soc_manufacturer"], "Qualcomm")
        self.assertEqual(info["ram_nominal_gb"], 8)
        adb.shell.assert_called_once()
        adb._run.assert_not_called()
        self.assertTrue(adb.shell.call_args.args[0][-1].endswith(
            "getprop ro.soc.model; echo __PDDEV__; getprop ro.soc.manufacturer; :",
        ))

    def test_placeholder_model_falls_back_to_complete_hardware_value(self):
        for placeholder in ("", " Unknown ", "N/A", "NOT  AVAILABLE", "null", "--"):
            with self.subTest(value=placeholder):
                info = parse_device_info(device_output(
                    hardware="Hardware\t: Qualcomm Technologies, Inc\tSM8250",
                    soc_model=placeholder, soc_manufacturer="Unavailable",
                ))
                self.assertEqual(info["cpu_hardware"], "Qualcomm Technologies, Inc SM8250")
                self.assertEqual(info["cpu_hardware_source"], "/proc/cpuinfo: Hardware")
                self.assertIsNone(info["soc_manufacturer"])

    def test_missing_model_does_not_promote_manufacturer_to_model(self):
        info = parse_device_info(device_output(
            hardware="Hardware: unknown", soc_model="none", soc_manufacturer="Qualcomm",
        ))
        self.assertIsNone(info["cpu_hardware"])
        self.assertIsNone(info["cpu_hardware_source"])
        self.assertEqual(info["soc_manufacturer"], "Qualcomm")

    def test_ram_probe_keeps_sdk_and_framework_segments_with_or_without_soc_properties(self):
        for sdk, framework, source in (("34", "", "system"), ("33", "FRAMEWORK", "miui")):
            for old_output in (False, True):
                with self.subTest(sdk=sdk, old_output=old_output):
                    adb = Mock()
                    shell_out = device_output(
                        hardware="Hardware: Qualcomm Technologies, Inc SM8250",
                        sdk=sdk, framework=framework, soc_model="SM8250", soc_manufacturer="Qualcomm",
                    )
                    adb.shell.return_value = shell_out.rsplit("__PDDEV__", 2)[0] if old_output else shell_out
                    adb._run.return_value = f"PERFCOLLECT_RAM_V1 {source} 8589934592"
                    info = probe_device_info(adb)
                    self.assertEqual(info["cpu_hardware"],
                                     "Qualcomm Technologies, Inc SM8250" if old_output else "SM8250")
                    self.assertEqual(info["ram_nominal_gb"], 8)
                    self.assertEqual(info["ram_total_bytes"], 7791532 * 1024)
                    adb.shell.assert_called_once()
                    adb._run.assert_called_once()

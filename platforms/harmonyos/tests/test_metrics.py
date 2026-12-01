from private_recordings import local_recording
from pathlib import Path
import argparse
import json
import sys
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT))

from perfcollectharmony.hdc import CommandResult, HdcClient
from perfcollectharmony.jsonl_writer import write_capture
from perfcollectharmony.metrics import map_round, reported_logical_cpu_count
from perfcollectharmony.sampling import SamplingError, build_command, capture_stdout
from tools.collect_harmony import collect


class MetricsTests(unittest.TestCase):
    def test_real_fixture_ttf_and_child_na(self):
        from perfcollectharmony.parser import parse_rounds
        text = (local_recording('real_sp_daemon_last2.txt')).read_text(encoding="utf-8")
        row = map_round(parse_rounds(text)[0], round_index=28,
                        package=next(line.split('=',1)[1] for line in text.splitlines() if ' ProcAppName=' in line))
        self.assertEqual(345, row["metrics"]["mem_ttf_kb"]["value"])
        self.assertEqual("345", row["metrics"]["mem_ttf_kb"]["raw"])
        self.assertEqual("not_applicable", row["metrics"]["child_pss"]["reason_code"])
        self.assertEqual("bytes/s", row["metrics"]["net_up_delta"]["unit"])

    def test_na_reasons_and_missing_fields(self):
        fields = {"fps": "NA", "fpsJitters": "NA", "childPss": "NA", "networkUp": "NA"}
        result = map_round(fields, round_index=0, package="com.example.app",
                           package_provided=False)
        metrics = result["metrics"]
        self.assertEqual("not_provided", metrics["fps"]["reason_code"])
        self.assertEqual("not_provided", metrics["frame_intervals_ns"]["reason_code"])
        self.assertEqual("not_applicable", metrics["child_pss"]["reason_code"])
        self.assertEqual("unknown_na", metrics["net_up_delta"]["reason_code"])
        self.assertEqual("missing_field", metrics["mem_pss_kb"]["reason_code"])
        for name in ("fps", "child_pss", "net_up_delta", "mem_pss_kb"):
            self.assertIsNone(metrics[name]["value"])
        self.assertIsNone(result["frame_intervals_ns"])

    def test_logical_cpu_count_rejects_incomplete_or_conflicting_core_sets(self):
        for fields in (
                {'cpu0Usage': '30'},
                {'cpu1Usage': '30', 'cpu1idleUsage': '70'},
                {'cpu0Usage': '30', 'cpu0idleUsage': '70', 'cpu2Frequency': '1000'},
                {'cpu0Usage': '30', 'cpu0idleUsage': '70', 'cpu00Usage': '30'},
                {'cpu0Usage': 'NA', 'cpu0idleUsage': '70'},
                {'cpu0Usage': '110', 'cpu0idleUsage': '0'}):
            with self.subTest(fields=fields):
                self.assertIsNone(reported_logical_cpu_count(fields, timestamp_ms=1))

    def test_jitters_cpu_cores_units_and_raw_precision(self):
        fields = {
            "timestamp": "1790211542443", "ProcId": "123", "ProcAppName": "com.example.app",
            "fps": "60", "fpsJitters": "16642031;;16644687", "cpu0Usage": "100.000000",
            "cpu0Frequency": "653000", "cpu0_curFrequency": "980000",
            "cpu2idleUsage": "NA", "networkDown": "311", "soc_thermal": "60.000000",
        }
        result = map_round(fields, round_index=0, package="com.example.app")
        metrics = result["metrics"]
        self.assertEqual([16642031, 16644687], result["frame_intervals_ns"])
        self.assertEqual([0, 2], [core["core"] for core in result["cpu_per_core"]])
        self.assertEqual(100, result["cpu_per_core"][0]["usage_pct"])
        self.assertEqual(980000, result["cpu_per_core"][0]["cur_freq"])
        self.assertIsNone(result["cpu_per_core"][1]["idle_pct"])
        self.assertEqual("unknown_na", metrics["cpu_2_idle_pct"]["reason_code"])
        self.assertEqual("unknown", metrics["cpu_0_cur_freq"]["unit"])
        self.assertEqual("bytes/s", metrics["net_down_delta"]["unit"])
        self.assertEqual("C", metrics["therm_soc_c"]["unit"])
        self.assertEqual("60.000000", metrics["therm_soc_c"]["raw"])
        self.assertEqual("SP_daemon.fps", metrics["fps"]["source"])
        self.assertEqual("unknown", metrics["fps"]["source_version"])

    def test_removed_temperatures_are_evidence_only_and_battery_na_is_preserved(self):
        for raw, value, reason in (('32', 32, None), ('NA', None, 'unknown_na')):
            fields = {'Battery': raw, 'cluster0': '40', 'gpu': '42', 'npu_thermal': '44',
                      'gpuLoad': '15', 'soc_thermal': '38'}
            sample = map_round(fields, round_index=0, package='org.example.test')
            m = sample['metrics']
            self.assertEqual((value, reason, 'C', 'device', 'SP_daemon.Battery'),
                             tuple(m['therm_battery_c'][k] for k in ('value','reason_code','unit','scope','source')))
            self.assertEqual(fields, sample['raw_fields'])
            self.assertTrue({'therm_npu_c', 'therm_gpu_c', 'therm_cluster0_c',
                             'raw_npu_thermal', 'raw_gpu', 'raw_cluster0'}.isdisjoint(m))
            self.assertEqual(15, m['gpu_load']['value'])
            self.assertEqual(38, m['therm_soc_c']['value'])
            self.assertNotIn('power_battery_pct', m)
            self.assertNotIn('cluster0', m)

    def test_unmapped_na_is_retained(self):
        result = map_round({"newField": "NA"}, round_index=0, package="com.example.app")
        item = result["metrics"]["raw_new_field"]
        self.assertIsNone(item["value"])
        self.assertEqual("unknown_na", item["reason_code"])
        self.assertEqual("NA", result["raw_fields"]["newField"])

    def test_present_but_empty_field_is_invalid_not_zero(self):
        result = map_round({"ttf": ""}, round_index=0, package="com.example.app")
        item = result["metrics"]["mem_ttf_kb"]
        self.assertIsNone(item["value"])
        self.assertEqual("invalid_value", item["reason_code"])
        self.assertEqual("", item["raw"])

    def test_writer_one_meta_plus_n_samples_without_bom(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            path = write_capture(
                Path(temp_dir), {"event": "meta", "raw_stdout": "order:0 fps=60\n"},
                [{"event": "sample", "round": 0}, {"event": "sample", "round": 1}],
                run_id="20260924_091500",
            )
            data = path.read_bytes()
            self.assertFalse(data.startswith(b"\xef\xbb\xbf"))
            rows = [json.loads(line) for line in data.decode("utf-8").splitlines()]
            self.assertEqual(3, len(rows))
            self.assertEqual("order:0 fps=60\n", rows[0]["raw_stdout"])
            with self.assertRaises(FileExistsError):
                write_capture(Path(temp_dir), {"event": "meta"}, [], run_id="20260924_091500")


class SamplingTests(unittest.TestCase):
    def test_command_and_timeout_are_bounded(self):
        self.assertEqual(
            "SP_daemon -N 30 -PKG com.example.app -f -c -r -t -net",
            build_command("com.example.app", 30),
        )
        def runner(argv, timeout_s):
            self.assertEqual(90, timeout_s)
            return CommandResult(tuple(argv), 0, "order:0 fps=60\ncommand exec finished!", "")
        client = HdcClient("hdc", runner=runner)
        command, stdout = capture_stdout(client, "PHONE", "com.example.app", 30)
        self.assertIn("-N 30", command)
        self.assertIn("order:0", stdout)

    def test_failure_and_partial_output_do_not_pass(self):
        def runner(argv, timeout_s):
            return CommandResult(tuple(argv), -1, "order:0 fps=60", "", timed_out=True)
        with self.assertRaisesRegex(SamplingError, "超时"):
            capture_stdout(HdcClient("hdc", runner=runner), "PHONE", "com.example.app", 1)
        with self.assertRaisesRegex(SamplingError, "包名格式无效"):
            build_command("com.example.app; rm -rf /", 1)

    def test_offline_end_to_end_capture_has_one_meta_and_30_samples(self):
        jitter = ";;".join("16666667" for _ in range(30))
        stdout = "\n\n".join(
            f"order:0 timestamp={1000 + index * 1000}\n"
            "order:1 ProcId=123\norder:2 ProcAppName=com.example.app\n"
            f"order:3 fps=60\norder:4 fpsJitters={jitter}"
            for index in range(30)
        ) + "\ncommand exec finished!\n"

        def runner(argv, timeout_s):
            command = argv[-1]
            if command == "-v":
                return CommandResult(tuple(argv), 0, "PHONE USB Connected Phone hdc", "")
            if command.startswith("SP_daemon"):
                return CommandResult(tuple(argv), 0, stdout, "")
            if command == "param get const.product.model":
                return CommandResult(tuple(argv), 0, "MODEL", "")
            if command == "param get const.ohos.fullname":
                return CommandResult(tuple(argv), 0, "OS", "")
            raise AssertionError(f"unexpected command: {command}")

        with tempfile.TemporaryDirectory() as temp_dir:
            args = argparse.Namespace(package="com.example.app", rounds=30,
                                      output=Path(temp_dir), connect_key=None, hdc=None)
            with (
                mock.patch("tools.collect_harmony.find_hdc", return_value="hdc"),
                mock.patch("tools.collect_harmony.HdcClient",
                           return_value=HdcClient("hdc", runner=runner)),
            ):
                path = collect(args)
            rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
            self.assertEqual(31, len(rows))
            self.assertEqual(30, rows[0]["rounds"])
            self.assertEqual(stdout, rows[0]["raw_stdout"])
            self.assertEqual("MODEL", rows[0]["device"]["model"])
            self.assertEqual(list(range(30)), [row["round"] for row in rows[1:]])
            self.assertEqual(30, len(rows[1]["frame_intervals_ns"]))
            self.assertTrue(all(row["metrics"]["fps"]["value"] == 60 for row in rows[1:]))

    def test_missing_package_pid_produces_no_capture_file(self):
        def runner(argv, timeout_s):
            command = argv[-1]
            if command == "-v":
                return CommandResult(tuple(argv), 0, "PHONE USB Connected Phone hdc", "")
            if command.startswith("SP_daemon"):
                return CommandResult(tuple(argv), 0,
                                     "order:0 timestamp=1000\norder:1 ProcId=NA\n"
                                     "order:2 fps=NA\ncommand exec finished!", "")
            return CommandResult(tuple(argv), 0, "DEVICE", "")

        with tempfile.TemporaryDirectory() as temp_dir:
            args = argparse.Namespace(package="com.example.missing", rounds=1,
                                      output=Path(temp_dir), connect_key=None, hdc=None)
            with (
                mock.patch("tools.collect_harmony.find_hdc", return_value="hdc"),
                mock.patch("tools.collect_harmony.HdcClient",
                           return_value=HdcClient("hdc", runner=runner)),
            ):
                with self.assertRaisesRegex(SamplingError, "未解析到进程 PID"):
                    collect(args)
            self.assertEqual([], list(Path(temp_dir).iterdir()))


if __name__ == "__main__":
    unittest.main()

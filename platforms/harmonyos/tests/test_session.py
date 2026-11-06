from pathlib import Path
import json
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from perfcollectharmony.hdc import CommandResult  # noqa: E402
from perfcollectharmony.sampling import SamplingError  # noqa: E402
from perfcollectharmony.session import run_session  # noqa: E402


def chunk(start: int, rounds: int, *, pid: str = "123") -> str:
    parts = []
    for index in range(rounds):
        parts.append(
            f"order:0 timestamp={start + index * 1000}\n"
            f"order:1 ProcId={pid}\n"
            "order:2 ProcAppName=com.example.app\n"
            "order:3 fps=60\n"
            "order:4 pss=100000"
        )
    return "\n\n".join(parts) + "\ncommand exec finished!\n"


class FakeClient:
    def __init__(self, responses, stop=None):
        self.responses = iter(responses)
        self.stop = stop
        self.chunk_calls = 0

    def shell(self, key, command, timeout_s=15):
        if command.startswith("param get"):
            return CommandResult(("hdc", command), 0, "DEVICE", "")
        self.chunk_calls += 1
        result = next(self.responses)
        if self.stop is not None and self.chunk_calls == 2:
            self.stop.set()
        return result


def ok_result(stdout):
    return CommandResult(("hdc", "shell", "SP_daemon"), 0, stdout, "")


class SessionTests(unittest.TestCase):
    def test_stop_during_device_preparation_does_not_start_chunk(self):
        stop = threading.Event()
        client = FakeClient([])
        def device(*args):
            stop.set()
            return {}
        with tempfile.TemporaryDirectory() as temp, patch('perfcollectharmony.session.read_device_info', side_effect=device):
            with self.assertRaisesRegex(SamplingError, '准备设备信息'):
                run_session(client, 'PHONE', 'com.example.app', Path(temp), stop_event=stop)
            self.assertEqual(0, client.chunk_calls)
            self.assertEqual([], list(Path(temp).iterdir()))

    def test_stop_waits_for_inflight_chunk_and_starts_no_more(self):
        entered, release, stop = threading.Event(), threading.Event(), threading.Event()
        class BlockingClient(FakeClient):
            def shell(self, key, command, timeout_s=15):
                if command.startswith('param get'):
                    return super().shell(key, command, timeout_s)
                entered.set()
                if not release.wait(2):
                    raise RuntimeError('test did not release chunk')
                return super().shell(key, command, timeout_s)
        client = BlockingClient([ok_result(chunk(1000, 2))])
        results, errors = [], []
        with tempfile.TemporaryDirectory() as temp:
            def run():
                try:
                    results.append(run_session(client, 'PHONE', 'com.example.app', Path(temp),
                                               duration_s=0, chunk_rounds=2, stop_event=stop))
                except Exception as exc:
                    errors.append(exc)
            thread = threading.Thread(target=run)
            thread.start()
            try:
                self.assertTrue(entered.wait(1))
                stop.set()
                self.assertTrue(thread.is_alive())
            finally:
                release.set()
                thread.join(3)
            self.assertFalse(thread.is_alive())
            self.assertEqual([], errors)
            self.assertEqual(('complete', 'user_stop', 2),
                             (results[0].status, results[0].reason, results[0].sample_count))
            self.assertEqual(1, client.chunk_calls)
            self.assertTrue(results[0].report.is_file())

    def test_first_chunk_timeout_leaves_no_run(self):
        failed = CommandResult(('hdc',), -1, 'partial', '', timed_out=True)
        with tempfile.TemporaryDirectory() as temp:
            with self.assertRaisesRegex(SamplingError, '超时'):
                run_session(FakeClient([failed]), 'PHONE', 'com.example.app', Path(temp))
            self.assertEqual([], list(Path(temp).iterdir()))

    def test_later_device_start_error_finalizes_prior_samples(self):
        class BrokenClient(FakeClient):
            def shell(self, key, command, timeout_s=15):
                if self.chunk_calls == 1 and not command.startswith('param get'):
                    raise OSError('simulated disconnect')
                return super().shell(key, command, timeout_s)
        with tempfile.TemporaryDirectory() as temp:
            result = run_session(BrokenClient([ok_result(chunk(1000, 2))]),
                                 'PHONE', 'com.example.app', Path(temp), duration_s=0, chunk_rounds=2)
            self.assertEqual('failed', result.status)
            self.assertEqual(2, result.sample_count)
            self.assertIn('disconnect', result.reason)
            self.assertTrue(result.report.is_file())

    def test_sample_write_failure_never_claims_completed_capture(self):
        from perfcollectharmony.jsonl_writer import SessionJsonlWriter
        from perfcollectharmony.catalog import list_runs
        write = SessionJsonlWriter.write
        def fail_sample(writer, row):
            if row.get('event') == 'sample' and row.get('round') == 2:
                raise OSError('simulated disk full')
            return write(writer, row)
        with tempfile.TemporaryDirectory() as temp, patch.object(SessionJsonlWriter, 'write', fail_sample):
            with self.assertRaisesRegex(OSError, 'disk full'):
                run_session(FakeClient([ok_result(chunk(1000, 2)), ok_result(chunk(3000, 2))]),
                            'PHONE', 'com.example.app', Path(temp), duration_s=0, chunk_rounds=2)
            runs = list_runs(Path(temp))
            self.assertEqual('incomplete', runs[0]['status'])
            self.assertEqual(2, runs[0]['sample_count'])
            path = Path(temp) / runs[0]['run_id'] / 'capture.jsonl'
            rows = [json.loads(line) for line in path.read_text(encoding='utf-8').splitlines()]
            self.assertEqual(2, sum(row['event'] == 'raw_chunk' for row in rows))
            self.assertFalse(any(row['event'] == 'end' for row in rows))


    def test_report_failure_is_separate_durable_and_reexport_can_recover(self):
        from perfcollectharmony.catalog import list_runs
        from perfcollectharmony.report import load_view_model, export_html
        client = FakeClient([ok_result(chunk(1000, 2))])
        times = iter([0.0, 3.0])
        with tempfile.TemporaryDirectory() as temp:
            with patch('perfcollectharmony.session.export_html', side_effect=OSError('disk full')):
                result = run_session(client, 'PHONE', 'com.example.app', Path(temp),
                                     duration_s=2, chunk_rounds=2, clock=lambda: next(times))
            original = result.capture.read_bytes()
            end = json.loads(original.splitlines()[-1])
            self.assertEqual('complete', result.status)
            self.assertEqual(result.status, end['status'])
            self.assertIn('disk full', result.report_error)
            self.assertEqual('failed', list_runs(Path(temp))[0]['report_result']['status'])
            self.assertEqual('failed', load_view_model(result.capture)['meta']['report_result']['status'])
            export_html(result.capture)
            self.assertEqual('complete', list_runs(Path(temp))[0]['report_result']['status'])
            self.assertEqual(original, result.capture.read_bytes())

    def test_unwritable_report_error_record_keeps_capture_result(self):
        original_open = Path.open
        def open_path(path, *args, **kwargs):
            if path.name == 'report_error.json':
                raise OSError('no space for error record')
            return original_open(path, *args, **kwargs)
        client = FakeClient([ok_result(chunk(1000, 2))])
        times = iter([0.0, 3.0])
        with tempfile.TemporaryDirectory() as temp:
            with patch('perfcollectharmony.session.export_html', side_effect=OSError('report disk full')), patch.object(Path, 'open', open_path):
                result = run_session(client, 'PHONE', 'com.example.app', Path(temp),
                                     duration_s=2, chunk_rounds=2, clock=lambda: next(times))
            self.assertEqual('complete', result.status)
            self.assertIn('报告错误记录无法保存', result.report_error)
            self.assertEqual('complete', json.loads(result.capture.read_text(encoding='utf-8').splitlines()[-1])['status'])

    def test_invalid_late_round_rejects_entire_chunk(self):
        raw = chunk(3000, 2)
        prefix, suffix = raw.rsplit('ProcId=123', 1)
        for bad in (raw.replace('timestamp=4000', 'timestamp=2000'),
                    prefix + 'ProcId=456' + suffix):
            with self.subTest(raw=bad), tempfile.TemporaryDirectory() as temp:
                progress = []
                result = run_session(FakeClient([ok_result(chunk(1000, 2)), ok_result(bad)]),
                                     'PHONE', 'com.example.app', Path(temp), duration_s=0,
                                     chunk_rounds=2, on_progress=lambda n, p, row: progress.append(n))
                rows = [json.loads(line) for line in result.capture.read_text(encoding='utf-8').splitlines()]
                self.assertEqual('failed', result.status)
                self.assertEqual(2, result.sample_count)
                self.assertEqual(bad, [row for row in rows if row['event'] == 'raw_chunk'][-1]['stdout'])
                self.assertEqual([0, 1, 2], progress)


    def test_end_contains_read_only_data_health(self):
        client = FakeClient([ok_result(chunk(1000, 2))])
        times = iter([0.0, 3.0])
        with tempfile.TemporaryDirectory() as temp:
            result = run_session(client, "PHONE", "com.example.app", Path(temp),
                                 duration_s=2, chunk_rounds=2, clock=lambda: next(times),
                                 run_id="20260924_120010")
            rows = [json.loads(line) for line in result.capture.read_text(
                encoding="utf-8").splitlines()]
            self.assertEqual(1, rows[0]["schema_version"])
            self.assertEqual(2, rows[-1]["data_health"]["sample_count"])
            self.assertEqual(1000, rows[-1]["data_health"]["interval_median_ms"])
            self.assertEqual([], rows[-1]["data_health"]["target_changed_rounds"])
            self.assertEqual([60, 60], [row["metrics"]["fps"]["value"]
                                        for row in rows if row["event"] == "sample"])

    def test_stop_preserves_points_and_generates_report(self):
        stop = threading.Event()
        client = FakeClient([ok_result(chunk(1000, 2)), ok_result(chunk(3000, 2))], stop)
        progress = []
        with tempfile.TemporaryDirectory() as temp:
            result = run_session(client, "PHONE", "com.example.app", Path(temp),
                                 duration_s=0, chunk_rounds=2, stop_event=stop,
                                 run_id="20260924_120000",
                                 on_progress=lambda count, path, sample: progress.append((count, path, sample)))
            self.assertEqual((4, "complete", "user_stop"),
                             (result.sample_count, result.status, result.reason))
            self.assertIsNotNone(result.report)
            self.assertTrue(result.report.is_file())
            rows = [json.loads(line) for line in result.capture.read_text(encoding="utf-8").splitlines()]
            self.assertEqual(["meta", "raw_chunk", "sample", "sample", "raw_chunk",
                              "sample", "sample", "end"], [row["event"] for row in rows])
            self.assertEqual(4, rows[-1]["sample_count"])
            self.assertEqual([0, 1, 2, 3], [row["round"] for row in rows if row["event"] == "sample"])
            self.assertEqual(chunk(1000, 2), rows[1]["stdout"])
            self.assertIn("4 个采样点", result.report.read_text(encoding="utf-8"))
            self.assertEqual([0, 1, 2, 3, 4], [count for count, _, _ in progress])
            self.assertIsNone(progress[0][2])
            self.assertEqual(60, progress[-1][2]["metrics"]["fps"]["value"])

    def test_failed_later_chunk_keeps_prior_data_and_raw_failure(self):
        failed = CommandResult(("hdc", "shell"), -1, "partial raw", "", timed_out=True)
        client = FakeClient([ok_result(chunk(1000, 2)), failed])
        with tempfile.TemporaryDirectory() as temp:
            result = run_session(client, "PHONE", "com.example.app", Path(temp),
                                 duration_s=0, chunk_rounds=2, run_id="20260924_120001")
            rows = [json.loads(line) for line in result.capture.read_text(encoding="utf-8").splitlines()]
            self.assertEqual((2, "failed"), (result.sample_count, result.status))
            self.assertEqual("partial raw", rows[-2]["stdout"])
            self.assertTrue(rows[-2]["timed_out"])
            self.assertEqual("end", rows[-1]["event"])
            self.assertTrue(result.report.is_file())
            self.assertIn("采集未正常完成", result.report.read_text(encoding="utf-8"))

    def test_missing_target_creates_no_run(self):
        client = FakeClient([ok_result(chunk(1000, 1, pid="NA"))])
        with tempfile.TemporaryDirectory() as temp:
            with self.assertRaisesRegex(SamplingError, "未解析到进程 PID"):
                run_session(client, "PHONE", "com.example.app", Path(temp),
                            chunk_rounds=1, duration_s=1)
            self.assertEqual([], list(Path(temp).iterdir()))

    def test_duration_stops_after_first_chunk(self):
        client = FakeClient([ok_result(chunk(1000, 2))])
        times = iter([0.0, 3.0])
        with tempfile.TemporaryDirectory() as temp:
            result = run_session(client, "PHONE", "com.example.app", Path(temp),
                                 duration_s=2, chunk_rounds=5, clock=lambda: next(times),
                                 run_id="20260924_120002")
            self.assertEqual(2, result.sample_count)
            self.assertEqual(1, client.chunk_calls)
            self.assertEqual("duration", result.reason)

    def test_pid_change_stops_before_mixing_targets(self):
        client = FakeClient([ok_result(chunk(1000, 2)), ok_result(chunk(3000, 2, pid="456"))])
        with tempfile.TemporaryDirectory() as temp:
            result = run_session(client, "PHONE", "com.example.app", Path(temp),
                                 duration_s=0, chunk_rounds=2, run_id="20260924_120003")
            self.assertEqual(2, result.sample_count)
            self.assertEqual("failed", result.status)
            self.assertIn("PID", result.reason)


if __name__ == "__main__":
    unittest.main()

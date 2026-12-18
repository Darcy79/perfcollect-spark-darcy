import json
from pathlib import Path
import queue
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch

from platforms.android.android_aggregation import SampleAggregator
from platforms.android.android_gpu import GpuCollector, GpuShell
from platforms.android.android_health import AndroidRuntimeHealthTracker
from platforms.android.android_preparation import AndroidConnection, AndroidPreparation
from platforms.android.android_runtime import AndroidRuntime
from platforms.android.android_sampling import android_record_sink, sample_android_metric_once
from platforms.android.android_stop import AndroidCaptureSession, AndroidTargetContext
from perfcollect.storage.jsonl_writer import JsonlWriter
from perfcollect.storage.sample_recording import SampleRecording, finish_sample_recording
from perfcollect.capture.sampling import MetricMailbox, SamplerScheduler


def prepare(adb, gpu):
    resolver = Mock(pid=1, proc_name="example.app")
    resolver.resolve.return_value = 1
    preparation = AndroidPreparation(
        resolver_factory=Mock(return_value=resolver),
        collectors_factory=Mock(return_value={}), gpu_factory=Mock(return_value=gpu),
    )
    return preparation.prepare_target(AndroidConnection(adb, {}), "example.app")


def context_for(target, session):
    return AndroidTargetContext(target.package, "", target.resolver, target.pid, target.collectors,
                                cutoff_ns=lambda: session.stop_ns)


class ShellProcess:
    def __init__(self):
        self.requests = queue.Queue()
        self.replies = queue.Queue()
        self.stdin = Mock()
        self.stdin.write.side_effect = self.requests.put
        self.stdin.close.side_effect = self.disconnect
        self.stdout = Mock()
        self.stdout.readline.side_effect = lambda limit: self.replies.get()
        self.wait = Mock()

    def disconnect(self):
        self.replies.put(b"")

    def reply(self, *lines):
        for line in lines:
            self.replies.put(line)


class AndroidGpuTests(unittest.TestCase):
    def test_load_source_selection_preserves_zero(self):
        channel = Mock()
        channel.query.side_effect = [
            {},
            {"kgsl_busy": "0 100"},
            {"kgsl_busy": "0 0"},
            {"kgsl_busy": "30 100"},
        ]
        factory = Mock(return_value=channel)
        gpu = GpuCollector(None, transport_factory=factory)
        results = [gpu.sample(t) for t in range(4)]
        self.assertEqual([row["load_pct"] for row in results], [None, 0, None, 30])
        self.assertEqual([c.args for c in channel.query.call_args_list],
                         [("kgsl_pct",)] + [("kgsl_busy",)] * 3)
        factory.assert_called_once()

    def test_mali_load_recovers_from_bad_values_on_the_same_connection(self):
        process = ShellProcess()
        replies = {
            1: ("kgsl_pct", None),
            2: ("kgsl_busy", None),
            3: ("mali_pct", "0"),
            4: ("mali_pct", "40 100"),
            5: ("mali_pct", "101%"),
            6: ("mali_pct", "37%"),
        }

        def respond(request):
            seq, key = request.decode("ascii").split()
            expected_key, value = replies[int(seq)]
            self.assertEqual(key, expected_key)
            if value is not None:
                process.reply(f"{key}={value}\n".encode("ascii"))
            process.reply(f"end:{seq}\n".encode("ascii"))

        process.stdin.write.side_effect = respond
        with patch("platforms.android.android_gpu.subprocess.Popen", return_value=process) as spawn:
            gpu = GpuCollector(Mock(_base=["adb"]))
            try:
                results = [gpu.sample(t) for t in range(6)]
                self.assertEqual([row["load_pct"] for row in results], [None, None, 0, None, None, 37])
                self.assertEqual([row.get("load_source") for row in results],
                                 [None, None, "mali_pct", None, None, "mali_pct"])
                self.assertEqual(results[3]["error"], "gpu_unavailable")
                self.assertEqual(results[4]["error"], "gpu_unavailable")
                launch = spawn.call_args.args[0]
                self.assertIn("mali_pct) read_gpu mali_pct /sys/class/misc/mali0/device/utilization", launch[-1])
                self.assertNotIn("getprop", launch[-1])
                spawn.assert_called_once()
                self.assertEqual(process.stdin.write.call_count, 6)
            finally:
                gpu.close()

    def test_unreadable_mali_keeps_missing_and_retries_at_existing_probe_cadence(self):
        now = 0
        channel = Mock()
        channel.query.side_effect = [{}, {}, {}, {}, {}, {"mali_pct": "22"}]
        gpu = GpuCollector(None, transport_factory=Mock(return_value=channel), clock=lambda: now)
        try:
            for now in range(9):
                self.assertEqual(gpu.sample(now),
                                 {"load_pct": None, "scope": "device", "error": "gpu_unavailable"})
            now = 9
            self.assertEqual(gpu.sample(now), {"load_pct": 22, "scope": "device", "load_source": "mali_pct"})
            self.assertEqual([call.args for call in channel.query.call_args_list],
                             [("kgsl_pct",), ("kgsl_busy",), ("mali_pct",)] * 2)
        finally:
            gpu.close()

    def test_formal_projection_write_reopen_reuse_timeout_and_recovery(self):
        now = 0
        first, recovered = Mock(), Mock()
        first.query.side_effect = [{"kgsl_pct": "0 %"}, TimeoutError("slow GPU")]
        recovered.query.return_value = {"kgsl_pct": "42 %"}
        factory = Mock(side_effect=[first, recovered])
        adb = Mock()
        network = 0

        def shell(args):
            nonlocal network
            self.assertEqual(args, ["cat", "/proc/net/dev"])
            network += 1024
            return f"wlan0: {network} 0 0 0 0 0 0 0 0\n"

        adb.shell.side_effect = shell
        gpu = GpuCollector(adb, transport_factory=factory, clock=lambda: now)
        target = prepare(adb, gpu)
        session = AndroidCaptureSession()
        context = context_for(target, session)
        mailbox = MetricMailbox()
        aggregator = SampleAggregator(0)
        health = AndroidRuntimeHealthTracker(("net", "gpu"))
        with tempfile.TemporaryDirectory() as temp:
            folder = Path(temp)
            report, details = folder / "report.jsonl", folder / "details.jsonl"
            recording = SampleRecording(details).start()
            context.set_record_sink(android_record_sink(recording.record))
            with JsonlWriter(report) as writer:
                try:
                    for now in (0, .5, 1, 2, 4):
                        if now != .5:
                            self.assertTrue(sample_android_metric_once(context, mailbox, "gpu", lambda: now)["published"])
                        self.assertTrue(sample_android_metric_once(context, mailbox, "net", lambda: now)["published"])
                        latest, pending, dropped, state = context.snapshot_mailbox(mailbox, ("gpu", "net"))
                        row = aggregator.build(now, state.package, latest, pending, dropped)
                        self.assertEqual(health.update(row)["fail_streak"], 0)
                        writer.write(row)
                finally:
                    finish_sample_recording(session, context, recording)
                    gpu.close()
            rows = [json.loads(line) for line in report.read_text(encoding="utf8").splitlines()]
            evidence = [json.loads(line) for line in details.read_text(encoding="utf8").splitlines()]
        self.assertEqual([row["gpu"]["load_pct"] for row in rows], [0, 0, None, None, 42])
        self.assertEqual(rows[-1]["gpu"], {"load_pct": 42, "scope": "device", "load_source": "kgsl_pct"})
        self.assertEqual([row["metric_meta"]["gpu"]["is_reused"] for row in rows], [False, True, False, False, False])
        self.assertEqual([row["gpu"].get("error") for row in rows], [None, None, "gpu_timeout", "gpu_reconnecting", None])
        self.assertTrue(all(row["net"]["rx_kbps"] is not None for row in rows[1:]))
        self.assertEqual((evidence[-1]["event"], evidence[-1]["samples"]), ("capture_end", 9))
        observed_gpu = [row for row in evidence if row.get("metric") == "gpu"]
        self.assertEqual([row["seq"] for row in observed_gpu], [1, 4, 6, 8])
        self.assertEqual([row["data"]["load_pct"] for row in observed_gpu], [0, None, None, 42])
        self.assertTrue(all(row["backend"] == "adb_gpu_shell" for row in observed_gpu))
        self.assertEqual(factory.call_count, 2)
        first.close.assert_called_once()
        recovered.close.assert_called_once()

    def test_stop_same_tick_rejects_inflight_gpu_cancellation_and_keeps_real_samples(self):
        session = AndroidCaptureSession()
        channel = Mock()
        adb = Mock()
        adb.shell.side_effect = [
            "wlan0: 1024 0 0 0 0 0 0 0 0\n",
            "wlan0: 2048 0 0 0 0 0 0 0 0\n",
        ]
        gpu = GpuCollector(adb, transport_factory=Mock(return_value=channel))
        gpu.set_stop_check(lambda: session.is_stopping)
        context = context_for(prepare(adb, gpu), session)
        mailbox = MetricMailbox()
        tick = 100_000_000

        def cancel_inflight(key, *, is_stopping):
            self.assertFalse(is_stopping())
            session.request_stop()
            self.assertTrue(is_stopping())
            raise InterruptedError("GPU capture stopped")

        channel.query.return_value = {"kgsl_pct": "0 %"}
        with tempfile.TemporaryDirectory() as temp:
            details = Path(temp) / "details.jsonl"
            recording = SampleRecording(details).start()
            context.set_record_sink(android_record_sink(recording.record))
            try:
                with patch("time.monotonic_ns", return_value=tick):
                    initial_net = sample_android_metric_once(context, mailbox, "net", lambda: 0)
                    zero = sample_android_metric_once(context, mailbox, "gpu", lambda: 0)
                    channel.query.side_effect = cancel_inflight
                    cancelled = sample_android_metric_once(context, mailbox, "gpu", lambda: 1)
                    at_cutoff = sample_android_metric_once(context, mailbox, "net", lambda: 1)
            finally:
                finish_sample_recording(session, context, recording)
                gpu.close()
            evidence = [json.loads(line) for line in details.read_text(encoding="utf8").splitlines()]

        self.assertEqual(session.stop_ns, tick)
        self.assertTrue(initial_net["published"])
        self.assertTrue(zero["published"])
        self.assertEqual(cancelled["value"]["error"], "gpu_stopped")
        self.assertFalse(cancelled["published"])
        self.assertTrue(at_cutoff["published"])
        self.assertGreater(at_cutoff["value"]["rx_kbps"], 0)
        latest, _, _, _ = context.snapshot_mailbox(mailbox, ("gpu", "net"))
        self.assertEqual(latest["gpu"]["value"]["load_pct"], 0)
        self.assertEqual(latest["net"]["value"], at_cutoff["value"])
        samples = [row for row in evidence if "metric" in row]
        self.assertEqual([row["metric"] for row in samples], ["net", "gpu", "net"])
        self.assertEqual(samples[1]["data"], zero["value"])
        self.assertEqual(samples[2]["data"], at_cutoff["value"])
        self.assertEqual((evidence[-1]["event"], evidence[-1]["samples"]), ("capture_end", 3))

    def test_shell_accepts_late_terminal_for_same_request_and_reuses_connection(self):
        process = ShellProcess()
        with patch("platforms.android.android_gpu.subprocess.Popen", return_value=process) as spawn:
            shell = GpuShell(Mock(_base=["adb", "-s", "fixture"]), timeout=.05, grace=.65)
            completions = queue.Queue()

            def sample():
                try:
                    completions.put(shell.query("kgsl_pct"))
                except Exception as error:
                    completions.put(error)

            worker = threading.Thread(target=sample)
            worker.start()
            try:
                self.assertEqual(process.requests.get(timeout=1), b"1 kgsl_pct\n")
                process.reply(b"kgsl_pct=15 %\n")
                with self.assertRaises(queue.Empty):
                    completions.get(timeout=.11)
                self.assertTrue(process.requests.empty())
                process.reply(b"end:1\n")
                self.assertEqual(completions.get(timeout=1), {"kgsl_pct": "15 %"})
                process.reply(b"kgsl_pct=18 %\n", b"end:2\n")
                self.assertEqual(shell.query("kgsl_pct"), {"kgsl_pct": "18 %"})
                self.assertEqual(process.requests.get_nowait(), b"2 kgsl_pct\n")
                spawn.assert_called_once()
            finally:
                worker.join(timeout=1)
                shell.close()

    def test_shell_hard_disconnect_and_wrong_terminal_close_without_waiting(self):
        for fault in ("disconnect", "wrong terminal"):
            with self.subTest(fault=fault):
                process = ShellProcess()

                def respond(request):
                    if fault == "disconnect":
                        process.disconnect()
                    else:
                        process.reply(b"kgsl_pct=20 %\n", b"end:9\n")

                process.stdin.write.side_effect = respond
                with patch("platforms.android.android_gpu.subprocess.Popen", return_value=process):
                    gpu = GpuCollector(Mock(_base=["adb"]))
                    started = time.monotonic()
                    self.assertEqual(gpu.sample(0)["error"], "gpu_read_fail")
                    self.assertLess(time.monotonic() - started, .9)
                    self.assertEqual(gpu.sample(0)["error"], "gpu_reconnecting")
                process.stdin.close.assert_called_once()

    def test_multiple_full_timeouts_back_off_and_late_reply_cannot_leak_into_recovery(self):
        processes = [ShellProcess() for _ in range(3)]
        now = 0
        with patch("platforms.android.android_gpu.subprocess.Popen", side_effect=processes) as spawn:
            gpu = GpuCollector(Mock(_base=["adb"]), clock=lambda: now,
                               transport_factory=lambda adb: GpuShell(adb, timeout=.04, grace=.05))
            try:
                for index in range(2):
                    self.assertEqual(gpu.sample(now)["error"], "gpu_timeout")
                    old = processes[index]
                    self.assertEqual(old.requests.get_nowait(), b"1 kgsl_pct\n")
                    self.assertTrue(old.requests.empty())
                    old.stdin.close.assert_called_once()
                    old.reply(b"kgsl_pct=99 %\n", b"end:1\n")
                    now += 2
                    self.assertEqual(gpu.sample(now)["error"], "gpu_reconnecting")
                    self.assertEqual(spawn.call_count, index + 1)
                    now += 1
                processes[-1].reply(b"kgsl_pct=27 %\n", b"end:1\n")
                self.assertEqual(gpu.sample(now)["load_pct"], 27)
                self.assertEqual(spawn.call_count, 3)
            finally:
                gpu.close()

    def test_runtime_keeps_network_active_while_gpu_read_blocks_and_closes_on_stop(self):
        network_sampled = threading.Event()
        network_reads = 0
        process = ShellProcess()
        adb = Mock(_base=["adb", "-s", "fixture"])

        def network_query(args):
            nonlocal network_reads
            network_reads += 1
            if network_reads >= 2:
                network_sampled.set()
            return f"wlan0: {1024 * network_reads} 0 0 0 0 0 0 0 0\n"

        adb.shell.side_effect = network_query
        # By the second network observation GPU is already in the grace period.
        collector = GpuCollector(adb, transport_factory=lambda adb: GpuShell(adb, timeout=.1, grace=1.3))
        target = prepare(adb, collector)
        session = AndroidCaptureSession()
        context = context_for(target, session)
        mailbox = MetricMailbox()
        runtime = AndroidRuntime(adb, "fixture", session, context, mailbox,
                                 {"gpu": 1, "net": .5}, Mock(), Mock())
        with patch("platforms.android.android_gpu.subprocess.Popen", return_value=process):
            runtime.start_workers()
            try:
                self.assertEqual(process.requests.get(timeout=1), b"1 kgsl_pct\n")
                self.assertTrue(network_sampled.wait(timeout=1))
            finally:
                started = time.monotonic()
                unfinished = runtime.stop_workers(timeout=.55)
            self.assertEqual(unfinished, [])
            self.assertLess(time.monotonic() - started, .55)
        process.stdin.close.assert_called_once()
        latest, pending, dropped, state = context.snapshot_mailbox(mailbox, ("gpu", "net"))
        self.assertIn("net", latest)
        self.assertNotIn("gpu", latest)

    def test_runtime_skips_unregistered_or_incompatible_optional_gpu(self):
        for variant in ("unregistered", "no_sample", "no_close"):
            with self.subTest(variant=variant):
                network_sampled = threading.Event()
                adb = Mock()

                def network_query(args):
                    network_sampled.set()
                    return "wlan0: 1024 0 0 0 0 0 0 0 0\n"

                adb.shell.side_effect = network_query
                target = prepare(adb, Mock())
                if variant == "unregistered":
                    target.collectors.pop("gpu")
                else:
                    collector = target.collectors["gpu"]
                    setattr(collector, variant.removeprefix("no_"), None)

                session = AndroidCaptureSession()
                scheduler_factory = Mock(side_effect=SamplerScheduler)
                runtime = AndroidRuntime(adb, "fixture", session, context_for(target, session),
                                         MetricMailbox(), {"gpu": 1, "net": 1}, Mock(), Mock(),
                                         scheduler_factory=scheduler_factory)
                try:
                    runtime.start_workers()
                    self.assertTrue(network_sampled.wait(timeout=2))
                    self.assertEqual(scheduler_factory.call_args.args[3], {"net": 1})
                    self.assertNotIn("gpu", scheduler_factory.call_args.kwargs["worker_finalizers"])
                finally:
                    session.request_stop()
                    unfinished = runtime.stop_workers()
                self.assertEqual(unfinished, [])

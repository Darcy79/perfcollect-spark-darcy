import json
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import Mock

from platforms.android.android_aggregation import SampleAggregator
from platforms.android.android_gpu import GpuCollector
from platforms.android.android_health import AndroidRuntimeHealthTracker
from platforms.android.android_preparation import AndroidConnection, AndroidPreparation
from platforms.android.android_runtime import AndroidRuntime
from platforms.android.android_sampling import android_record_sink, sample_android_metric_once
from platforms.android.android_stop import AndroidCaptureSession, AndroidTargetContext
from jsonl_writer import JsonlWriter
from sample_recording import SampleRecording, finish_sample_recording
from sampling import MetricMailbox, SamplerScheduler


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


class AndroidGpuTests(unittest.TestCase):
    def test_per_field_selection_zero_and_one_read_per_selected_node(self):
        channel = Mock()
        channel.query.side_effect = [
            {"kgsl_hz": "420000000"},
            {"kgsl_busy": "0 100", "kgsl_hz": "420000000"},
            {"kgsl_busy": "0 0", "kgsl_hz": "420000000"},
            {"kgsl_busy": "30 100", "kgsl_hz": "0"},
        ]
        factory = Mock(return_value=channel)
        gpu = GpuCollector(None, transport_factory=factory)
        results = [gpu.sample(t) for t in range(4)]
        self.assertEqual([row["load_pct"] for row in results], [None, 0, None, 30])
        self.assertEqual([row["freq_mhz"] for row in results], [420, 420, 420, 0])
        self.assertEqual([c.args for c in channel.query.call_args_list],
                         [("kgsl_pct", "kgsl_hz")] + [("kgsl_busy", "kgsl_hz")] * 3)
        factory.assert_called_once()

    def test_missing_and_pixel_fallback_validate_units(self):
        channel = Mock()
        channel.query.side_effect = [
            {"kgsl_pct": "101 %", "kgsl_hz": "420000"},
            {"kgsl_busy": "200 100", "kgsl_devfreq_hz": "bad"},
            {"pixel_pct": "37", "pixel_khz": "456789"},
        ]
        gpu = GpuCollector(None, transport_factory=Mock(return_value=channel))
        self.assertEqual(gpu.sample(0)["error"], "gpu_unavailable")
        self.assertEqual(gpu.sample(1)["error"], "gpu_unavailable")
        self.assertEqual(gpu.sample(2), {"load_pct": 37, "freq_mhz": 456.789, "scope": "device",
                                         "load_source": "pixel_pct", "freq_source": "pixel_khz"})

    def test_formal_projection_write_reopen_reuse_timeout_and_recovery(self):
        now = 0
        first, recovered = Mock(), Mock()
        first.query.side_effect = [{"kgsl_pct": "0 %", "kgsl_hz": "600000000"}, TimeoutError("slow GPU")]
        recovered.query.return_value = {"kgsl_pct": "42 %", "kgsl_hz": "650000000"}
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
        self.assertEqual([row["gpu"]["freq_mhz"] for row in rows], [600, 600, None, None, 650])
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

    def test_runtime_keeps_network_active_while_gpu_read_blocks_and_closes_on_stop(self):
        reading, release, network_sampled = threading.Event(), threading.Event(), threading.Event()
        channel = Mock()
        adb = Mock()

        def gpu_query(*args):
            reading.set()
            release.wait(timeout=3)
            return {"kgsl_pct": "10 %"}

        def network_query(args):
            if reading.wait(timeout=2):
                network_sampled.set()
            return "wlan0: 1024 0 0 0 0 0 0 0 0\n"

        adb.shell.side_effect = network_query
        channel.query.side_effect = gpu_query
        target = prepare(adb, GpuCollector(adb, transport_factory=Mock(return_value=channel)))
        session = AndroidCaptureSession()
        context = context_for(target, session)
        runtime = AndroidRuntime(adb, "fixture", session, context, MetricMailbox(),
                                 {"gpu": 1, "net": 1}, Mock(), Mock())
        runtime.start_workers()
        try:
            self.assertTrue(reading.wait(timeout=2))
            self.assertTrue(network_sampled.wait(timeout=2))
        finally:
            session.request_stop()
            release.set()
            unfinished = runtime.stop_workers()
        self.assertEqual(unfinished, [])
        channel.close.assert_called_once()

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

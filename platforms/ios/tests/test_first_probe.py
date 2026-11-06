import base64
import hashlib
import importlib.util
import json
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from perfcollectios.first_probe import execute_probe, plan, Journal
from perfcollectios.pmd_transport import BoundedWorkerRunner


class FirstProbeTests(unittest.TestCase):
    def run_probe(self, output, *, mode="normal", stage="all", environment=True, stop_event=None, marker=None, overall=180):
        def factory(sink):
            command=[sys.executable,str(ROOT / "tests/fake_workbench_worker.py"),mode]
            if marker: command.append(str(marker))
            return BoundedWorkerRunner(command=command,
                execution="synthetic", cooperative_cancel=True, cooperative_grace_s=4, evidence_sink=sink,
                request_options={"route_policy":"auto","target_policy":"sysmon_observe","interval_ms":100,
                                 "batch_size":1,"native_cpu_probe":mode=="cpu"})
        return execute_probe(output=output, stage=stage, device_id="SYNTHETIC-DVT", app_id="com.tencent.xin",
            runner_factory=factory, execution="synthetic", interval_ms=100, max_batches=1,
            native_cpu_probe=mode=="cpu", stop_event=stop_event, overall_timeout_s=overall,
            environment_provider=lambda **kwargs:{"ok":environment,"device_commands":False})

    def records(self, output):
        records = [json.loads(line) for line in (Path(output) / "evidence.jsonl").read_text(encoding="utf-8").splitlines()]
        previous = None
        for index, record in enumerate(records):
            digest = record.pop("sha256")
            self.assertEqual(record["seq"],index); self.assertEqual(record["previous_sha256"],previous)
            raw = json.dumps(record,ensure_ascii=False,allow_nan=False,sort_keys=True,separators=(",",":")).encode()
            self.assertEqual(hashlib.sha256(raw).hexdigest(),digest)
            record["sha256"] = digest; previous = digest
        return records

    def test_default_plan_and_checkonly_cannot_start_worker(self):
        spec=importlib.util.spec_from_file_location("probe_cli",ROOT / "tools/first_usb_probe.py")
        module=importlib.util.module_from_spec(spec); spec.loader.exec_module(module)
        with patch("subprocess.Popen",side_effect=AssertionError("No child allowed")), \
             patch.object(sys,"argv",["first_usb_probe.py"]), patch("builtins.print"):
            self.assertEqual(module.main(),0)
        with patch("subprocess.Popen",side_effect=AssertionError("No child allowed")), \
             patch.object(module,"diagnose_environment",return_value={"ok":True,"device_commands":False}), \
             patch.object(sys,"argv",["first_usb_probe.py","--check-only"]), patch("builtins.print"):
            self.assertEqual(module.main(),0)

    def test_actual_worker_full_path_stdio_hashchain_and_cpu_raw_only(self):
        with tempfile.TemporaryDirectory() as folder:
            output=Path(folder)/"probe"
            result=self.run_probe(output,mode="cpu")
            self.assertEqual(result["status"],"complete",result)
            records=self.records(output)
            self.assertEqual([r["body"]["stage"] for r in records if r["kind"]=="stage_start"],
                             ["environment","discover","trust","apps","services","target","capture"])
            for r in records:
                if r["kind"]=="worker_stdio":
                    raw=base64.b64decode(r["body"]["stdout_base64"])
                    self.assertEqual(hashlib.sha256(raw).hexdigest(),r["body"]["stdout_sha256"])
            sample_event=next(r["body"] for r in records if r["kind"]=="adapter_event" and r["body"]["event"]=="sample_batch")
            sample=sample_event["payload"]["samples"][0]
            self.assertEqual(list(sample["metrics"]),["memory.phys_footprint_bytes"])
            self.assertEqual(sample["target"]["attribution"]["mini_program_attribution"],"unsupported")
            normalized=json.loads(sample_event["payload"]["raw_evidence"]["text"])
            native=json.loads(normalized["native_envelope_text"])
            self.assertEqual(len(native["warmup_observations"]),1)
            self.assertEqual(native["observations"][0]["row"]["Processes"]["42"][-1],12.5)
            self.assertFalse(native["readiness"]["native_cpu_candidate"]["normalized_metric"])

    def test_stages_are_independent_and_environment_failure_does_no_worker_io(self):
        with tempfile.TemporaryDirectory() as folder:
            output=Path(folder)/"trust"
            result=self.run_probe(output,stage="trust")
            self.assertEqual(result["status"],"complete")
            records=self.records(output)
            self.assertEqual([r["body"]["operation"] for r in records if r["kind"]=="worker_stdio"],["trust_status"])
            blocked=Path(folder)/"blocked"
            with patch("subprocess.Popen",side_effect=AssertionError("Must not start worker")):
                result=self.run_probe(blocked,environment=False)
            self.assertEqual(result["stage"],"environment")
            self.assertEqual(result["status"],"failed")

    def test_unpaired_developer_mode_service_and_remote_denial_are_distinct(self):
        cases=[("unpaired","trust","unauthorized"),("developer_off","services","permission_denied"),
               ("rsd_missing","services","service_unavailable"),("denied","capture","permission_denied")]
        with tempfile.TemporaryDirectory() as folder:
            for mode,stage,code in cases:
                with self.subTest(mode=mode):
                    output=Path(folder)/mode
                    result=self.run_probe(output,mode=mode,stage=stage)
                    self.assertEqual(result["status"],"failed",result)
                    self.assertEqual(result["error"]["code"],code)
                    records=self.records(output)
                    self.assertTrue(any(r["kind"]=="worker_stdio" for r in records))
                    self.assertFalse(any(r["kind"]=="adapter_event" and r["body"]["event"]=="sample_batch" for r in records))

    def test_active_read_cancel_and_overall_timeout_leave_terminal_evidence(self):
        with tempfile.TemporaryDirectory() as folder:
            stop=threading.Event(); marker=Path(folder)/"tap-started"
            def cancel():
                deadline=time.monotonic()+5
                while not marker.exists() and time.monotonic()<deadline: time.sleep(.01)
                stop.set()
            waiter=threading.Thread(target=cancel);waiter.start()
            try:
                output=Path(folder)/"cancel"
                result=self.run_probe(output,mode="hang",stage="capture",stop_event=stop,marker=marker)
                self.assertEqual(result["status"],"cancelled",result)
                records=self.records(output)
                self.assertEqual(records[-1]["kind"],"probe_end")
                diagnostic=next(r["body"]["payload"] for r in records if r["kind"]=="adapter_event"
                                and r["body"]["event"]=="diagnostic" and r["body"]["payload"].get("transport_evidence"))
                cleanup=diagnostic["transport_evidence"]["worker_cleanup_report"]["cleanup"]
                self.assertIn("owned_rsd_close",[c["action"] for c in cleanup])
            finally: waiter.join(6)
            started=time.monotonic()
            result=self.run_probe(Path(folder)/"deadline",mode="hang",stage="capture",overall=1)
            self.assertEqual(result["error"]["code"],"timeout",result)
            self.assertLess(time.monotonic()-started,8)

    def test_missing_cpu_does_not_block_memory_and_evidence_write_failure_blocks_admission(self):
        with tempfile.TemporaryDirectory() as folder:
            output=Path(folder)/"memory"
            result=self.run_probe(output,stage="capture")
            self.assertEqual(result["status"],"complete",result)
            records=self.records(output)
            self.assertTrue(any(r["kind"]=="adapter_event" and r["body"]["event"]=="sample_batch" for r in records))
            # Even an explicitly requested CPU probe must tolerate no advertised CPU.
            def factory(sink):
                return BoundedWorkerRunner(command=[sys.executable,str(ROOT / "tests/fake_workbench_worker.py"),"normal"],
                    execution="synthetic", cooperative_cancel=True, evidence_sink=sink,
                    request_options={"route_policy":"auto","target_policy":"sysmon_observe","interval_ms":100,
                                     "batch_size":1,"native_cpu_probe":True})
            result=execute_probe(output=Path(folder)/"cpu-not-advertised",stage="capture",device_id="SYNTHETIC-DVT",
                app_id="com.tencent.xin",max_batches=1,interval_ms=100,native_cpu_probe=True,
                runner_factory=factory,execution="synthetic",environment_provider=lambda **k:{"ok":True})
            self.assertEqual(result["status"],"complete",result)
            original=Journal.write
            def fail_stdio(journal,kind,body):
                if kind=="worker_stdio": raise OSError("synthetic evidence disk failure")
                return original(journal,kind,body)
            with patch.object(Journal,"write",new=fail_stdio):
                blocked=Path(folder)/"disk-failure"
                result=self.run_probe(blocked,stage="capture")
            self.assertEqual(result["status"],"failed")
            self.assertEqual(result["error"]["code"],"internal_error")
            self.assertFalse(any(r["kind"]=="adapter_event" and r["body"]["event"]=="sample_batch"
                                 for r in self.records(blocked)))


if __name__ == "__main__": unittest.main()

"""SDK-standard schema comparison is explicit, bounded and never a fallback."""
import ast
import asyncio
import base64
import dataclasses
import hashlib
import importlib.metadata
import importlib.util
import json
from pathlib import Path
import sys
import tempfile
import threading
from types import SimpleNamespace
from typing import Any, AsyncGenerator
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from perfcollectios.dvt_api import perform_dvt_operation, PmdDvtSDK
from perfcollectios.first_probe import execute_probe
from perfcollectios.pmd_transport import BoundedWorkerRunner
from perfcollectios.production import VersionedDvtProviderFactory
from perfcollectios.sdk_contract import contract
from perfcollectios.sysmon_profiles import standard_tap_schema
from perfcollectios.transport import TransportError
from fake_dvt_sdk import FakeDvtSDK, SERIAL, APP


class StandardProfileTests(unittest.TestCase):
    def test_minimal_production_uses_corrected_rate_without_changing_schema(self):
        for interval in (100,1000):
            result=asyncio.run(perform_dvt_operation({"operation":"dvt_sample","device_id":SERIAL,"app_id":APP,
                "interval_ms":interval},FakeDvtSDK()))
            config=result["envelope"]["readiness"]["tap_config"]
            self.assertEqual(config["ur"],interval)
            self.assertEqual(config["sampleInterval"],interval*1000000)
            self.assertEqual(config["sysAttrs"],[])
            self.assertNotIn("cpuUsage",config["procAttrs"])

    def test_paced_profile_changes_only_update_rate_and_verifies_original_factory(self):
        request={"operation":"dvt_sample","device_id":SERIAL,"app_id":APP,"interval_ms":1000}
        configs=[]
        for profile in ("sdk_standard","sdk_standard_paced"):
            result=asyncio.run(perform_dvt_operation({**request,"sysmon_profile":profile},FakeDvtSDK()))
            configs.append(result["envelope"]["readiness"]["tap_config"])
        self.assertEqual(configs[0]["ur"],1)
        self.assertEqual(configs[1],{**configs[0],"ur":1000})
        class ChangedSDK(FakeDvtSDK):
            async def standard_sysmon(self,dvt,interval_ms):
                tap=await super().standard_sysmon(dvt,interval_ms)
                tap._config["ur"]=5
                return tap
        sdk=ChangedSDK()
        with self.assertRaises(TransportError):
            asyncio.run(perform_dvt_operation({**request,"sysmon_profile":"sdk_standard_paced"},sdk))
        self.assertNotIn("tap_start",sdk.calls)

    def test_paced_probe_worker_propagates_profile_and_preserves_memory_only_contract(self):
        with tempfile.TemporaryDirectory() as folder:
            def factory(sink):
                return BoundedWorkerRunner(command=[sys.executable,str(ROOT/"tests/fake_workbench_worker.py"),"standard"],
                    execution="synthetic",cooperative_cancel=True,evidence_sink=sink,
                    request_options={"route_policy":"auto","target_policy":"sysmon_observe","interval_ms":1000,
                                     "batch_size":1,"sysmon_profile":"sdk_standard_paced"})
            result=execute_probe(output=Path(folder)/"paced",stage="capture",device_id=SERIAL,app_id="com.tencent.xin",
                max_batches=1,sysmon_profile="sdk_standard_paced",execution="synthetic",runner_factory=factory,
                environment_provider=lambda **kw:{"ok":True})
            self.assertEqual(result["capture"]["sample_count"],1)
            records=[json.loads(s) for s in Path(result["journal_path"]).read_text(encoding="utf-8").splitlines()]
            event=next(r["body"] for r in records if r["kind"]=="adapter_event" and r["body"]["event"]=="sample_batch")
            self.assertEqual(list(event["payload"]["samples"][0]["metrics"]),["memory.phys_footprint_bytes"])
            raw=json.loads(json.loads(event["payload"]["raw_evidence"]["text"])["native_envelope_text"])
            self.assertEqual(raw["readiness"]["tap_config"]["ur"],1000)
            self.assertEqual(raw["readiness"]["sysmon_profile"],"sdk_standard_paced")

    def test_paced_invalid_batch_cpu_and_probe_stage_are_blocked_before_io(self):
        for options in ({"batch_size":2},{"native_cpu_probe":True}):
            sdk=FakeDvtSDK()
            with self.assertRaises(TransportError):
                asyncio.run(perform_dvt_operation({"operation":"dvt_sample","device_id":SERIAL,"app_id":APP,
                    "sysmon_profile":"sdk_standard_paced",**options},sdk))
            self.assertEqual(sdk.calls,[])
        with tempfile.TemporaryDirectory() as folder:
            for stage,batches in (("all",1),("capture",2)):
                output=Path(folder)/"blocked"
                with self.assertRaises(ValueError):
                    execute_probe(output=output,stage=stage,max_batches=batches,device_id=SERIAL,app_id=APP,
                                  sysmon_profile="sdk_standard_paced")
                self.assertFalse(output.exists())

    def test_cli_comparison_defaults_are_pure_and_invalid_execute_is_blocked(self):
        spec=importlib.util.spec_from_file_location("standard_probe_cli",ROOT/"tools/first_usb_probe.py")
        cli=importlib.util.module_from_spec(spec); spec.loader.exec_module(cli)
        with patch("subprocess.Popen",side_effect=AssertionError("no child")), \
             patch.object(sys,"argv",["probe","--sysmon-profile","sdk_standard","--stage","capture","--max-batches","1"]), \
             patch("builtins.print") as output:
            self.assertEqual(cli.main(),0)
            self.assertEqual(json.loads(output.call_args.args[0])["requested_sysmon_profile"],"sdk_standard")
        with patch("subprocess.Popen",side_effect=AssertionError("no child")), \
             patch.object(sys,"argv",["probe","--execute","--sysmon-profile","sdk_standard","--stage","capture",
                                       "--device-id",SERIAL,"--app-id",APP,"--max-batches","2"]), \
             patch.object(sys,"stderr"):
            with self.assertRaises(SystemExit) as ctx: cli.main()
            self.assertEqual(ctx.exception.code,2)

    def test_invalid_comparison_rejected_before_connect_or_journal(self):
        for options in ({"sysmon_profile":"unknown"}, {"sysmon_profile":"sdk_standard","batch_size":2},
                        {"sysmon_profile":"sdk_standard","native_cpu_probe":True}):
            sdk = FakeDvtSDK()
            with self.subTest(options=options), self.assertRaises(TransportError):
                asyncio.run(perform_dvt_operation({"operation":"dvt_sample", "device_id":SERIAL,"app_id":APP,**options},sdk))
            self.assertEqual(sdk.calls, [])
        with tempfile.TemporaryDirectory() as folder, patch("subprocess.Popen",side_effect=AssertionError("no I/O")):
            for options in ({"stage":"all","max_batches":1}, {"stage":"capture","max_batches":2}):
                output = Path(folder)/"must-not-exist"
                with self.assertRaises(ValueError):
                    execute_probe(output=output,device_id=SERIAL,app_id=APP,sysmon_profile="sdk_standard",**options)
                self.assertFalse(output.exists())

    def test_standard_config_schema_change_and_oversize_fail_before_start(self):
        class ChangedSDK(FakeDvtSDK):
            async def standard_sysmon(self,dvt,interval_ms):
                tap = await super().standard_sysmon(dvt,interval_ms)
                tap._config["procAttrs"] = ["physFootprint","pid","uniqueID"]
                return tap
        sdk = ChangedSDK()
        with self.assertRaises(TransportError) as ctx:
            asyncio.run(perform_dvt_operation({"operation":"dvt_sample","device_id":SERIAL,"app_id":APP,
                                              "sysmon_profile":"sdk_standard"},sdk))
        self.assertEqual(ctx.exception.code,"source_semantics_unknown")
        self.assertNotIn("tap_start",sdk.calls)
        self.assertEqual(sdk.calls[-1],"lockdown_close")
        tap = SimpleNamespace(_config={"procAttrs":["pid","physFootprint"],"sysAttrs":["x"]*257})
        with self.assertRaises(TransportError): standard_tap_schema(tap,["pid","physFootprint"],1000)

    def test_standard_failure_does_not_retry_minimal_and_factory_uses_phase_budget(self):
        sdk = FakeDvtSDK(fail="tap_permission")
        request = {"operation":"dvt_sample","device_id":SERIAL,"app_id":APP,"sysmon_profile":"sdk_standard"}
        with self.assertRaises(TransportError) as ctx: asyncio.run(perform_dvt_operation(request,sdk))
        self.assertEqual(ctx.exception.code,"permission_denied")
        self.assertEqual(sdk.calls.count("sdk_standard_factory"),1)
        self.assertEqual(sum(isinstance(c,tuple) and c[0]=="sysmon_config" for c in sdk.calls),1)
        class SlowSDK(FakeDvtSDK):
            async def standard_sysmon(self,dvt,interval_ms): await asyncio.Event().wait()
        sdk = SlowSDK()
        with self.assertRaises(TransportError) as ctx:
            asyncio.run(perform_dvt_operation({**request,"timeout_policy":{"tap_start":.03}},sdk))
        self.assertEqual(ctx.exception.code,"timeout")
        self.assertEqual(ctx.exception.evidence["phase"],"tap_start")
        self.assertEqual(sdk.calls[-1],"lockdown_close")

    def test_full_schema_worker_journal_and_memory_only_admission(self):
        with tempfile.TemporaryDirectory() as folder:
            def factory(sink):
                return BoundedWorkerRunner(command=[sys.executable,str(ROOT/"tests/fake_workbench_worker.py"),"standard"],
                    execution="synthetic",cooperative_cancel=True,evidence_sink=sink,
                    request_options={"route_policy":"auto","target_policy":"sysmon_observe","interval_ms":1000,
                                     "batch_size":1,"sysmon_profile":"sdk_standard","native_cpu_probe":False})
            result = execute_probe(output=Path(folder)/"comparison",stage="capture",device_id=SERIAL,app_id="com.tencent.xin",
                max_batches=1,sysmon_profile="sdk_standard",execution="synthetic",runner_factory=factory,
                environment_provider=lambda **kw:{"ok":True})
            self.assertEqual(result["status"],"complete",result)
            self.assertEqual(result["capture"]["sample_count"],1)
            records=[json.loads(s) for s in Path(result["journal_path"]).read_text(encoding="utf-8").splitlines()]
            event=next(r["body"] for r in records if r["kind"]=="adapter_event" and r["body"]["event"]=="sample_batch")
            sample=event["payload"]["samples"][0]
            self.assertEqual(list(sample["metrics"]),["memory.phys_footprint_bytes"])
            self.assertEqual(sample["metrics"]["memory.phys_footprint_bytes"]["value"],1048576)
            raw=json.loads(json.loads(event["payload"]["raw_evidence"]["text"])["native_envelope_text"])
            self.assertEqual(raw["process_attributes"][0],"physFootprint")
            self.assertIn("cpuUsage",raw["process_attributes"])
            self.assertEqual(raw["warmup_observations"],[])
            self.assertEqual(raw["readiness"]["system_attributes"],["vmUsed","cpuCount"])
            self.assertEqual(raw["observations"][0]["row"]["System"],[999999,6])
            worker=next(r["body"] for r in records if r["kind"]=="worker_stdio" and r["body"]["operation"]=="dvt_sample")
            self.assertEqual(json.loads(base64.b64decode(worker["stdin_base64"]))["sysmon_profile"],"sdk_standard")

    def test_profile_mismatch_is_rejected(self):
        runner=lambda:BoundedWorkerRunner(command=[sys.executable,str(ROOT/"tests/fake_workbench_worker.py"),"normal"],
            execution="synthetic",cooperative_cancel=True,request_options={"route_policy":"auto","target_policy":"sysmon_observe"})
        factory=VersionedDvtProviderFactory(runner_factory=runner,execution="synthetic",target_policy="sysmon_observe",
                                             sysmon_profile="sdk_standard")
        result=factory.preflight(SERIAL,"com.tencent.xin",threading.Event(),5)
        self.assertFalse(result["ok"])
        self.assertEqual(result["code"],"protocol_error")

    def test_pinned_sdk_factory_queries_both_schemas_without_manual_config_edits(self):
        try: dist=importlib.metadata.distribution("pymobiledevice3")
        except importlib.metadata.PackageNotFoundError: self.skipTest("Pinned SDK source unavailable")
        if dist.version!="11.32.0": self.skipTest("Pinned SDK source unavailable")
        raw=Path(dist.locate_file("pymobiledevice3/services/dvt/instruments/sysmontap.py")).read_bytes()
        self.assertEqual(hashlib.sha256(raw).hexdigest(),contract()["modules"]["pymobiledevice3.services.dvt.instruments.sysmontap"]["sha256"])
        tree=ast.parse(raw)
        cls=next(n for n in tree.body if isinstance(n,ast.ClassDef) and n.name=="Sysmontap")
        calls=[]
        attrs=["physFootprint","pid","cpuUsage","uniqueID"]
        class Info:
            def __init__(self,dvt): pass
            async def __aenter__(self): calls.append("info_enter"); return self
            async def __aexit__(self,*args): calls.append("info_close")
            async def sysmon_process_attributes(self): calls.append("process_schema"); return attrs
            async def sysmon_system_attributes(self): calls.append("system_schema"); return ["vmUsed"]
        class Tap:
            def __init__(self,dvt,identifier,config): self._config=config
        ns={"dataclasses":dataclasses,"AsyncGenerator":AsyncGenerator,"Any":Any,
            "DtxServiceProvider":object,"DeviceInfo":Info,"Tap":Tap}
        exec(compile(ast.fix_missing_locations(ast.Module(body=[cls],type_ignores=[])),"<pinned-sysmontap>","exec"),ns)
        sdk=SimpleNamespace(sysmon=ns["Sysmontap"])
        tap=asyncio.run(PmdDvtSDK.standard_sysmon(sdk,object(),1000))
        self.assertEqual(calls,["info_enter","process_schema","system_schema","info_close"])
        self.assertEqual(standard_tap_schema(tap,attrs,1000),(attrs,["vmUsed"]))
        self.assertEqual(tap._config["ur"],1)
        self.assertTrue(tap._config["cpuUsage"])

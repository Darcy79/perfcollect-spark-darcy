"""Production workflow with SDK fakes + hand-authored DTX headers, never a phone."""
import asyncio
from dataclasses import dataclass
import json
from pathlib import Path
import struct
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from contextlib import contextmanager
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from perfcollectios import IOSAdapter, CaptureRequest, CaptureFailure
from perfcollectios.dtx_budget import (BudgetState, bounded_fragment, install_dtx_budget,
                                      MAX_MESSAGE, MAX_TRANSACTION_BYTES, MAX_QUEUE)
from perfcollectios.dvt_api import perform_dvt_operation, host_gate, device_gate, owned_dvt_class
from perfcollectios.pmd_transport import BoundedWorkerRunner
from perfcollectios.production import Dvt16ProviderFactory, create_production_transport
from perfcollectios.sysmon_footprint import SysmonFootprintTransport
from perfcollectios.transport import TransportError
from fake_dvt_sdk import FakeDvtSDK, SERIAL, APP
from perfcollectios.sdk_contract import contract, verify_sources


def request(operation="dvt_sample", **options):
    return {"operation": operation, "device_id": SERIAL, "app_id": APP, "connection_type": "USB",
            "interval_ms": 100, "batch_size": 2, **options}


class ProductionAPITests(unittest.TestCase):
    def test_actual_sdk_delayed_writer_close_fits_owned_deadline(self):
        from pymobiledevice3.service_connection import ServiceConnection
        for hangs in (False,True):
            sdk=FakeDvtSDK(); calls=[]
            class Writer:
                transport=SimpleNamespace(abort=lambda:calls.append("abort"))
                def close(self): calls.append("writer_close")
                async def wait_closed(self):
                    if hangs: await asyncio.Event().wait()
                    else: await asyncio.sleep(.35)
            service=ServiceConnection.__new__(ServiceConnection)
            service.writer=Writer(); service.socket=SimpleNamespace(fileno=lambda:42,close=lambda:calls.append("socket_close"))
            service.mux_device=sdk.client.service.mux_device
            sdk.client.service=service; sdk.client.close=service.close
            with self.subTest(hangs=hangs):
                result=self.run_api(sdk)
                record=next(r for r in result["envelope"]["cleanup"] if r["action"]=="lockdown_close")
                self.assertEqual(record["status"],"local_call_returned")
                self.assertEqual(record["timeout_s"],1.25)
                self.assertEqual(calls,["writer_close"]+(["abort"] if hangs else [])+["socket_close"])
                self.assertIsNone(service.writer)

    def test_lockdown_outer_timeout_keeps_failure_and_aborts_captured_resources(self):
        sdk=FakeDvtSDK(); calls=[]
        sdk.client.service.writer=SimpleNamespace(transport=SimpleNamespace(abort=lambda:calls.append("abort")))
        sdk.client.service.socket=SimpleNamespace(close=lambda:calls.append("socket_close"))
        async def stuck():
            try: await asyncio.Event().wait()
            finally:
                sdk.client.service.writer=None; sdk.client.service.socket=None
        sdk.client.close=stuck
        with self.assertRaises(TransportError) as ctx: self.run_api(sdk)
        self.assertEqual(ctx.exception.code,"cleanup_failed")
        record=next(r for r in ctx.exception.evidence["cleanup"] if r["action"]=="lockdown_close")
        self.assertEqual(record["error_type"],"TimeoutError")
        self.assertEqual(calls,["abort","socket_close"])
        self.assertEqual(len(record["local_fallback"]),2)

    def test_owned_cleanup_wait_is_bounded_when_task_ignores_cancellation(self):
        from perfcollectios.dvt_api import bounded_cleanup
        async def exercise():
            release=asyncio.Event()
            async def action():
                while not release.is_set():
                    try: await release.wait()
                    except asyncio.CancelledError: pass
            started=time.monotonic()
            try:
                with self.assertRaises(TimeoutError): await bounded_cleanup(action,.02)
                self.assertLess(time.monotonic()-started,.5)
            finally:
                release.set(); await asyncio.sleep(.01)
        asyncio.run(exercise())

    def test_explicit_native_target_death_overrides_stale_same_pid_binding(self):
        sdk=FakeDvtSDK(rows=[{"Type":5,"DeadProcesses":[42],"Processes":{43:[43,123,"other"]}}])
        with self.assertRaises(TransportError) as ctx: self.run_api(sdk)
        self.assertEqual(ctx.exception.code,"target_disappeared")
        self.assertEqual(ctx.exception.evidence["lifecycle_status"],"source_reported_dead")
        self.assertEqual(ctx.exception.evidence["binding_recheck"],"same_pid")
        self.assertEqual(ctx.exception.evidence["termination_cause"],"unknown")
        self.assertEqual(sdk.calls.count("tap_start"),1)
        self.assertEqual(sdk.calls[-1],"lockdown_close")

    def test_native_lifecycle_does_not_turn_unrelated_or_unknown_missing_rows_into_exit(self):
        for row in ({"Type":5,"DeadProcesses":[43],"Processes":{}},
                    {"Type":6,"DeadProcesses":[42],"Processes":{}},
                    {"Type":5,"DeadProcesses":[],"Processes":{}}):
            with self.subTest(row=row),self.assertRaises(TransportError) as ctx: self.run_api(FakeDvtSDK(rows=[row]))
            self.assertEqual(ctx.exception.code,"source_semantics_unknown")
        for row in ({"Type":5,"DeadProcesses":[42],"Processes":{42:[42,123,"same"]}},
                    {"Type":5,"DeadProcesses":[True],"Processes":{}},
                    {"Type":5,"DeadProcesses":["42"],"Processes":{}}):
            with self.subTest(row=row),self.assertRaises(TransportError) as ctx: self.run_api(FakeDvtSDK(rows=[row]))
            self.assertEqual(ctx.exception.code,"protocol_error")

    def test_bound_target_absent_from_telemetry_is_not_reported_as_exit_or_denial(self):
        for processes in ({},{43:[43,123,"other"]}):
            with self.subTest(processes=processes), self.assertRaises(TransportError) as ctx:
                self.run_api(FakeDvtSDK(rows=[{"Processes":processes}]))
            self.assertEqual(ctx.exception.code,"source_semantics_unknown")
            self.assertEqual(ctx.exception.evidence["binding_recheck"],"same_pid")
            self.assertEqual(ctx.exception.evidence["authorization"],"unconfirmed")
        with self.assertRaises(TransportError) as ctx:
            self.run_api(FakeDvtSDK(rows=[{"Processes":{42:[42,123,"a"],"42":[42,456,"b"]}}]))
        self.assertEqual(ctx.exception.code,"protocol_error")

    def test_budget_failure_during_stop_prevents_successful_batch_return(self):
        sdk=FakeDvtSDK(fail="budget_on_stop")
        with self.assertRaises(TransportError) as ctx:
            self.run_api(sdk)
        self.assertEqual(ctx.exception.code,"budget_exceeded")
        self.assertTrue(ctx.exception.evidence["budget_observed_during_cleanup"])
        self.assertEqual(sdk.calls[-1],"lockdown_close")
    def run_api(self, sdk, **options):
        return asyncio.run(perform_dvt_operation(request(**options), sdk))

    def test_construct_and_describe_are_pure_and_default_remains_unavailable(self):
        with patch("subprocess.Popen", side_effect=AssertionError("no worker")), patch("importlib.metadata.version", side_effect=AssertionError("no SDK")):
            transport = create_production_transport()
            self.assertIsNotNone(transport.factory)
            self.assertEqual(transport.describe()["route"], "windows_usb_versioned")
            self.assertIn("iOS26", transport.describe()["primary_target"])
            self.assertFalse(transport.describe()["real_device_support"])
            self.assertEqual(IOSAdapter().discover()["code"], "tool_unavailable")

    def test_host_and_device_allowlists(self):
        host_gate("Windows", 19045)
        for system, build in (("Linux", 99999), ("Darwin", 99999), ("Windows", 19044), ("Windows", None)):
            with self.assertRaises(TransportError): host_gate(system, build)
        for version in ("15.7", "17.0", "18.2", "26.0", None, "16.7 beta"):
            with self.assertRaises(TransportError): device_gate({"DeviceClass": "iPhone", "ProductVersion": version})

    def test_preflight_target_binding_permissions_schema_and_cleanup(self):
        sdk = FakeDvtSDK()
        result = self.run_api(sdk, operation="dvt_preflight")
        self.assertEqual(result["readiness"]["process_id"], 42)
        self.assertEqual(result["readiness"]["device"]["os_version"], "16.7.10")
        self.assertNotIn("tap_start", sdk.calls)
        self.assertEqual(sdk.calls[-4:], ["control_close", "info_close", "dvt_close", "lockdown_close"])
        self.assertTrue(result["cleanup"])
        self.assertIn(("lockdown_connect", {"serial": SERIAL, "connection_type": "USB", "autopair": False, "pair_timeout": 0}), sdk.calls)

    def test_device_only_preflight_does_not_claim_target_ready(self):
        sdk = FakeDvtSDK()
        result = self.run_api(sdk, operation="dvt_preflight", app_id=None)
        self.assertEqual(result["readiness"]["target_preflight"], "pending_app_selection")
        self.assertIsNone(result["readiness"]["process_id"])

    def test_sample_keeps_native_raw_and_byte_value_checks_binding_each_row(self):
        sdk = FakeDvtSDK()
        result = self.run_api(sdk)["envelope"]
        self.assertEqual(result["provenance"], "synthetic")
        self.assertEqual(len(result["observations"]), 2)
        self.assertEqual(result["process_attributes"], ["pid", "physFootprint", "uniqueID"])
        self.assertEqual(result["observations"][0]["row"]["Processes"][42][1], 1048576)
        self.assertEqual(sum(isinstance(c, tuple) and c[0] == "bundle_to_pid" for c in sdk.calls), 4)
        self.assertLess(sdk.calls.index("tap_stop"), sdk.calls.index("dvt_close"))
        self.assertTrue(all(c["status"] == "local_call_returned" for c in result["cleanup"]))

    def test_failure_gates_and_no_sampling_on_denial(self):
        for options, code in (({"version": "17.0"}, "unsupported_version"), ({"paired": False}, "unauthorized"),
                              ({"mode": False}, "permission_denied"), ({"debuggable": False}, "permission_denied"),
                              ({"pids": [0]}, "target_disappeared"), ({"fail": "schema"}, "source_semantics_unknown")):
            sdk = FakeDvtSDK(**options)
            with self.subTest(options=options), self.assertRaises(TransportError) as ctx: self.run_api(sdk)
            self.assertEqual(ctx.exception.code, code)
            self.assertNotIn("tap_start", sdk.calls)
            self.assertEqual(sdk.calls[-1], "lockdown_close")

    def test_wrong_connection_and_pid_change_reject_whole_batch(self):
        sdk = FakeDvtSDK()
        sdk.client.service.mux_device.connection_type = "Network"
        with self.assertRaises(TransportError): self.run_api(sdk)
        sdk = FakeDvtSDK(pids=[42, 43])
        with self.assertRaises(TransportError) as ctx: self.run_api(sdk)
        self.assertEqual(ctx.exception.code, "target_disappeared")
        self.assertIn("tap_stop", sdk.calls)
        with self.assertRaises(TransportError): self.run_api(FakeDvtSDK(), connection_type="Network")

    def test_partial_enter_and_cleanup_failure_still_close_all_resources(self):
        sdk = FakeDvtSDK(fail="tap_start")
        with self.assertRaises(RuntimeError): self.run_api(sdk)
        self.assertIn("tap_stop", sdk.calls)
        self.assertEqual(sdk.calls[-1], "lockdown_close")
        sdk = FakeDvtSDK(fail="tap_stop")
        with self.assertRaises(TransportError) as ctx: self.run_api(sdk)
        self.assertEqual(ctx.exception.code, "cleanup_failed")
        self.assertEqual(sdk.calls[-1], "lockdown_close")

    def test_cancellation_while_waiting_native_row_runs_stop_then_close(self):
        sdk = FakeDvtSDK(hang=True)
        async def exercise():
            task = asyncio.create_task(perform_dvt_operation(request(), sdk))
            for _ in range(100):
                if "tap_start" in sdk.calls: break
                await asyncio.sleep(.001)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError): await task
        asyncio.run(exercise())
        self.assertIn("tap_stop", sdk.calls)
        self.assertEqual(sdk.calls[-1], "lockdown_close")

    def test_owned_service_is_closed_when_tls_fails_before_dtx_assignment(self):
        calls = []
        class Service:
            async def _ensure_started(self): calls.append("streams"); return "reader", "writer"
            async def ssl_start(self, path): calls.append("tls"); raise RuntimeError("synthetic TLS failure")
            async def close(self): calls.append("service_close")
        class Lockdown:
            async def get_service_connection_attributes(self, name, escrow): return {"Port": 1, "EnableServiceSSL": True}
            async def create_service_connection(self, port): return Service()
            @contextmanager
            def ssl_file(self): yield "synthetic-certificate-path"
        class Base:
            def __init__(self, lockdown): self.lockdown = lockdown
            async def close(self): calls.append("base_close")
        async def exercise():
            provider = owned_dvt_class(Base, lambda *args: None)(Lockdown())
            with self.assertRaises(RuntimeError): await provider._open_dtx_connection("synthetic-service")
            await provider.close(); await provider.close()
        asyncio.run(exercise())
        self.assertEqual(calls.count("service_close"), 1)
        self.assertIn("base_close", calls)

    def test_sample_failure_survives_stop_failure_without_accepting_batch(self):
        sdk = FakeDvtSDK(fail="queue_closed_stop")
        with self.assertRaises(TransportError) as ctx:
            self.run_api(sdk)
        self.assertEqual(ctx.exception.code, "service_unavailable")
        evidence = ctx.exception.evidence
        self.assertEqual(evidence["phase"], "first_sample")
        self.assertEqual(evidence["primary_error_type"], "QueueShutDown")
        self.assertEqual(evidence["primary_error"]["exception_type"], "QueueShutDown")
        self.assertTrue(evidence["cleanup_failed"])
        self.assertEqual(evidence["cleanup"][0]["error_type"], "RuntimeError")
        self.assertEqual(evidence["dtx"]["events"][0]["error"]["exception_type"], "IncompleteReadError")
        self.assertEqual(sdk.calls[-1], "lockdown_close")
        sdk = FakeDvtSDK(fail="sample_error_stop")
        with self.assertRaises(ValueError) as ctx:
            self.run_api(sdk)
        self.assertEqual(str(ctx.exception), "synthetic primary sample error")
        self.assertTrue(ctx.exception.dvt_evidence["cleanup_failed"])

    def test_sdk_source_contract_rejects_drift_before_hooks(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "changed.py"
            path.write_text("# synthetic source drift\n", encoding="utf-8")
            with self.assertRaises(TransportError) as ctx:
                verify_sources(lambda name: SimpleNamespace(__file__=str(path)))
            self.assertEqual(ctx.exception.code, "unsupported_version")
        self.assertEqual(contract()["sdk_version"], "11.32.0")
        self.assertEqual(len(contract()["modules"]), 17)


class Header:
    @staticmethod
    def parse(raw):
        magic, h, i, c, size, ident, conversation, channel, flags = struct.unpack("<IIHHIIIiI", raw)
        if magic != 0x1f3d5b79: raise ValueError("synthetic invalid magic")
        return SimpleNamespace(header_size=h, index=i, count=c, data_size=size, identifier=ident,
                               conversation_index=conversation, channel_code=channel, flags=flags)


class DTXBudgetTests(unittest.TestCase):
    def test_rejected_header_retains_declared_size_and_read_position_without_payload_read(self):
        for size,count,index,check in ((0,1,0,"zero_declared_size"),(0,2,0,"zero_declared_size"),
                                       (MAX_MESSAGE+1,1,0,"declared_size_above_limit"),
                                       (MAX_MESSAGE+1,2,0,"declared_size_above_limit")):
            stream=self.stream(size=size,count=count,index=index)
            state=BudgetState()
            with self.subTest(size=size,count=count), self.assertRaises(TransportError) as ctx:
                asyncio.run(bounded_fragment(stream,Header,lambda **kw:kw,int,state))
            evidence=state.snapshot()["budget_rejection"]
            self.assertEqual(evidence,ctx.exception.evidence)
            self.assertEqual(evidence["header"]["data_size"],size)
            self.assertEqual(evidence["header"]["count"],count)
            self.assertEqual(evidence["failed_check"],check)
            self.assertEqual(evidence["minimum_header_bytes_read"],32)
            self.assertEqual(len(evidence["raw_header_prefix_hex"]),64)
            self.assertFalse(evidence["payload_read"])
            self.assertFalse(evidence["header_extension_read"])
            self.assertEqual(stream.reads,[32])
            self.assertEqual(state.fragments,0)
            self.assertEqual(state.wire_bytes,0)
            self.assertEqual(evidence["size_semantics"],"declared_assembled_message" if count>1 else "fragment_body")

    def test_invalid_fragment_header_parse_keeps_fixed_prefix_without_payload(self):
        class Stream:
            reads=[]
            async def readexactly(self,n):
                self.reads.append(n)
                return bytes(32)
        state=BudgetState(); stream=Stream()
        with self.assertRaises(ValueError):
            asyncio.run(bounded_fragment(stream,Header,lambda **kw:kw,int,state))
        self.assertEqual(stream.reads,[32])
        self.assertEqual(state.snapshot()["events"][0]["raw_header_prefix_hex"],"00"*32)
        self.assertEqual(state.snapshot()["events"][0]["kind"],"fragment_header_parse_error")

    def test_queue_shutdown_does_not_mask_existing_budget_failure(self):
        async def exercise():
            state=BudgetState()
            class QueueShutDown(Exception): pass
            async def closed():
                state.reject("synthetic reader bound")
                raise QueueShutDown("synthetic closed queue")
            with self.assertRaises(TransportError) as ctx: await state.guard(closed())
            self.assertEqual(ctx.exception.code,"budget_exceeded")
            self.assertEqual(ctx.exception.evidence["operation_exception_also_observed"]["exception_type"],"QueueShutDown")
        asyncio.run(exercise())
    def test_full_tap_queue_backpressure_releases_slot_without_drop_and_cancels_cleanly(self):
        async def exercise():
            state,bindings=BudgetState(),self.bindings()
            install_dtx_budget(bindings,state)
            queue=bindings.tap.TapService(None).messages
            for i in range(MAX_QUEUE): await queue.put(("plist",i))
            waiting=asyncio.create_task(queue.put(("plist",8)))
            for _ in range(3): await asyncio.sleep(0)
            self.assertFalse(waiting.done())
            self.assertEqual(queue.qsize(),8)
            self.assertEqual(await queue.get(),("plist",0))
            await asyncio.wait_for(waiting,1)
            self.assertEqual([await queue.get() for _ in range(8)],[("plist",i) for i in range(1,9)])
            self.assertIsNone(state.error)
            for i in range(MAX_QUEUE): await queue.put(("plist",i))
            waiting=asyncio.create_task(queue.put(("plist",9)))
            for _ in range(3): await asyncio.sleep(0)
            waiting.cancel()
            with self.assertRaises(asyncio.CancelledError): await waiting
            self.assertEqual(queue.qsize(),8)
            self.assertEqual(len(queue._putters),0)
            self.assertIsNone(state.error)
        asyncio.run(exercise())
    def test_tap_queue_concurrent_writers_preserve_fifo_after_multiple_slots_freed(self):
        async def exercise():
            state,bindings=BudgetState(),self.bindings()
            install_dtx_budget(bindings,state)
            queue=bindings.tap.TapService(None).messages
            for i in range(8): await queue.put(("plist",i))
            first=asyncio.create_task(queue.put(("plist",8)))
            await asyncio.sleep(0)
            second=asyncio.create_task(queue.put(("plist",9)))
            await asyncio.sleep(0)
            self.assertEqual([await queue.get(),await queue.get()],[("plist",0),("plist",1)])
            async def drain(): return [await queue.get() for _ in range(9)]
            consumer=asyncio.create_task(drain())
            await queue.put(("plist",10))
            await asyncio.gather(first,second)
            self.assertEqual(await consumer,[("plist",i) for i in range(2,11)])
            self.assertEqual(queue.qsize(),0)
            self.assertFalse(queue._put_lock.locked())
            self.assertIsNone(state.error)
        asyncio.run(exercise())

    def test_decoding_exception_is_not_masked_by_coincident_budget_error(self):
        async def exercise():
            state=BudgetState()
            async def fail():
                state.reject("synthetic queued overflow")
                raise TransportError("protocol_error","synthetic decoding error")
            with self.assertRaises(TransportError) as ctx: await state.guard(fail())
            self.assertEqual(ctx.exception.code,"protocol_error")
            self.assertEqual(state.snapshot()["budget_error"],"budget_exceeded")
            self.assertEqual(state.snapshot()["events"][0]["kind"],"operation_error_and_budget")
            self.assertIn("unconfirmed",state.snapshot()["events"][0]["precedence"])
        asyncio.run(exercise())

    def test_successful_operation_is_not_admitted_after_budget_failure(self):
        async def exercise():
            state=BudgetState()
            async def result(): state.reject("synthetic queue bound"); return {"sample":1}
            with self.assertRaises(TransportError) as ctx: await state.guard(result())
            self.assertEqual(ctx.exception.code,"budget_exceeded")
        asyncio.run(exercise())
    def stream(self, *, size=16, header=32, count=1, index=0):
        data = struct.pack("<IIHHIIIiI", 0x1f3d5b79, header, index, count, size, 1, 0, 1, 0)
        class Stream:
            reads = []
            async def readexactly(self, n):
                self.reads.append(n)
                return data if len(self.reads) == 1 else b"x" * n
        return Stream()

    def test_oversize_header_fragment_and_count_rejected_before_payload(self):
        for config in ({"size": MAX_MESSAGE + 1}, {"header": 0xffffffff}, {"count": 65535}, {"size": 0}):
            stream = self.stream(**config)
            with self.assertRaises(TransportError):
                asyncio.run(bounded_fragment(stream, Header, lambda **kw: kw, int, BudgetState()))
            self.assertEqual(stream.reads, [32])

    def test_valid_fragment_first_fragment_and_transaction_budget(self):
        result = asyncio.run(bounded_fragment(self.stream(), Header, lambda **kw: kw, int, BudgetState()))
        self.assertEqual(len(result["payload"]), 16)
        stream = self.stream(count=2)
        result = asyncio.run(bounded_fragment(stream, Header, lambda **kw: kw, int, BudgetState()))
        self.assertEqual(len(result["payload"]), 0)
        self.assertEqual(stream.reads, [32])
        state = BudgetState()
        with self.assertRaises(TransportError): state.charge(MAX_TRANSACTION_BYTES + 1)

    def bindings(self):
        class Fragment:
            def __init__(self, **kwargs): self.__dict__.update(kwargs)
            @staticmethod
            async def read(stream): raise AssertionError("original read must not run")
        class Channel:
            def __init__(self): self._queue = asyncio.Queue()
            def _enqueue_message(self, message): self._queue.put_nowait(message)
            def _shutdown(self, reason=""): self._closed = True
        class TapService:
            def __init__(self, ctx): self.messages = asyncio.Queue()
        class Connection:
            async def _process_message(self, raw, fragment): return "original called"
            @staticmethod
            def _normalize_reader_exception(exc): return exc
        return SimpleNamespace(fragment=SimpleNamespace(DTXFragment=Fragment), channel=SimpleNamespace(DTXChannel=Channel),
            tap=SimpleNamespace(TapService=TapService), connection=SimpleNamespace(DTXConnection=Connection),
            reader=SimpleNamespace(), fragmenter=SimpleNamespace(), queue_cls=asyncio.Queue,
            structs=SimpleNamespace(DtxFragmentHeader=Header, DTXTransportFlags=int, FRAGMENT_HEADER_MIN_SIZE=32))

    def test_queue_overflow_fails_without_drop_and_wakes_waiter(self):
        async def exercise():
            state, bindings = BudgetState(), self.bindings()
            install_dtx_budget(bindings, state)
            service = bindings.tap.TapService(None)
            for i in range(MAX_QUEUE): await service.messages.put(("plist", [i]))
            with self.assertRaises(TransportError): await service.messages.put(("plist", [999]))
            self.assertEqual(service.messages.qsize(), MAX_QUEUE)
            with self.assertRaises(TransportError): await state.guard(asyncio.Event().wait())
        asyncio.run(exercise())

    def test_channel_and_decoded_object_budgets(self):
        async def exercise():
            state, bindings = BudgetState(), self.bindings()
            install_dtx_budget(bindings, state)
            channel = bindings.channel.DTXChannel()
            for i in range(MAX_QUEUE): channel._enqueue_message(i)
            with self.assertRaises(TransportError): channel._enqueue_message(999)
            self.assertEqual(channel._queue.qsize(), MAX_QUEUE)
            state, bindings = BudgetState(), self.bindings()
            install_dtx_budget(bindings, state)
            with self.assertRaises(TransportError): await bindings.tap.TapService(None).messages.put(("data", b"x" * (MAX_MESSAGE + 1)))
            self.assertEqual(bindings.reader.MAX_BUFFERED_COUNT, 4)
            self.assertEqual(bindings.reader.MAX_BUFFERED_SIZE, 512 * 1024)
        asyncio.run(exercise())

    def test_reader_exception_and_shutdown_evidence_are_bounded_and_do_not_change_sdk_result(self):
        state, bindings = BudgetState(), self.bindings()
        install_dtx_budget(bindings, state)
        exc = asyncio.IncompleteReadError(b"", 32)
        self.assertIs(bindings.connection.DTXConnection._normalize_reader_exception(exc), exc)
        channel = bindings.channel.DTXChannel()
        channel.code, channel.identifier = 4, "synthetic.sysmontap"
        channel._shutdown("channel cancelled by remote")
        channel._shutdown("second call")
        events = state.snapshot()["events"]
        self.assertEqual(events[0]["error"]["exception_type"], "IncompleteReadError")
        self.assertEqual(events[1]["reason"], "channel cancelled by remote")
        self.assertEqual(len(events), 2)
        for _ in range(25):
            bindings.connection.DTXConnection._normalize_reader_exception(RuntimeError("x" * 12000))
        evidence = state.snapshot()
        self.assertEqual(len(evidence["events"]), 16)
        self.assertGreater(evidence["events_omitted"], 0)
        self.assertLessEqual(len(evidence["events"][-1]["error"]["message"]), 1024)
        self.assertTrue(evidence["events"][-1]["error"]["message_omitted"])


class ProductionWorkerTests(unittest.TestCase):
    def runner(self, mode="normal", *, size=2, marker=None):
        command = [sys.executable, str(ROOT / "tests/fake_dvt_worker.py"), mode]
        if marker: command.append(str(marker))
        return BoundedWorkerRunner(command=command, execution="synthetic",
                                   request_options={"interval_ms": 100, "batch_size": size}, cooperative_cancel=True)

    def factory(self, mode="normal", size=2):
        return Dvt16ProviderFactory(interval_ms=100, batch_size=size, runner_factory=lambda: self.runner(mode, size=size), execution="synthetic")

    def test_worker_provider_decoder_core_and_repeat_calls(self):
        adapter = IOSAdapter(SysmonFootprintTransport(self.factory(), interval_ms=100, batch_size=2))
        for session in ("dvt-one", "dvt-two"):
            events = []
            summary = adapter.collect(CaptureRequest(session, SERIAL, APP, max_batches=2),
                                      lambda e: events.append(e) or {"accepted": True}, threading.Event())
            self.assertEqual(summary["sample_count"], 4)
            self.assertEqual(events[2]["payload"]["execution"], "synthetic")
            self.assertEqual(events[2]["payload"]["samples"][0]["metrics"]["memory.phys_footprint_bytes"]["value"], 1048576)

    def test_cooperative_stop_and_timeout_do_not_hang(self):
        with tempfile.TemporaryDirectory() as temp:
            stop, entered = threading.Event(), threading.Event()
            marker = Path(temp) / "synthetic-started"
            def after_start():
                deadline = time.monotonic() + 4
                while not marker.exists() and time.monotonic() < deadline: time.sleep(.01)
                if marker.exists(): entered.set()
                stop.set()
            thread = threading.Thread(target=after_start)
            thread.start()
            try:
                with self.assertRaises(TransportError) as ctx:
                    self.runner("hang", marker=marker).run("dvt_sample", SERIAL, APP, stop, 5)
                self.assertTrue(entered.is_set(), "synthetic tap did not enter before cancellation")
                self.assertEqual(ctx.exception.code, "cancelled")
                self.assertTrue(ctx.exception.evidence["worker_exited_during_grace"])
                cleanup = ctx.exception.evidence["worker_cleanup_report"]["cleanup"]
                self.assertIn("tap_stop", [entry["action"] for entry in cleanup])
                self.assertTrue(all(entry["status"] == "local_call_returned" for entry in cleanup))
            finally: thread.join(5)
        with self.assertRaises(TransportError) as ctx:
            self.runner("hang").run("dvt_sample", SERIAL, APP, threading.Event(), .3)
        self.assertEqual(ctx.exception.code, "timeout")

    def test_ios17_refused_and_batch_budget_fail_before_worker(self):
        self.assertEqual(self.factory("ios17").preflight(SERIAL, APP, threading.Event(), 2)["code"], "unsupported_version")
        factory = self.factory(size=10)
        handle = factory.create_capture(CaptureRequest("budget", SERIAL, APP), 100, 10)
        with self.assertRaises(TransportError): handle.read_batch(threading.Event(), .2)
        handle.close(); handle.close()

    def test_worker_retains_primary_and_secondary_cleanup_failures(self):
        for mode, code, primary in (("queue_closed_stop", "service_unavailable", "QueueShutDown"),
                                     ("sample_error_stop", "internal_error", "ValueError")):
            with self.subTest(mode=mode), self.assertRaises(TransportError) as ctx:
                self.runner(mode).run("dvt_sample", SERIAL, APP, threading.Event(), 5)
            self.assertEqual(ctx.exception.code, code)
            self.assertEqual(ctx.exception.evidence["primary_error_type"], primary)
            self.assertTrue(ctx.exception.evidence["cleanup_failed"])
            self.assertEqual(ctx.exception.evidence["cleanup"][0]["error_type"], "RuntimeError")

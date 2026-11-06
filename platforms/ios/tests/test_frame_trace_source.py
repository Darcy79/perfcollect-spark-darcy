import asyncio
import builtins
import hashlib
import importlib.util
import inspect
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT/'src'))
from perfcollectios.frame_trace_source import (
    FrameTraceSource, Limits, SDKRawTap, SDKMetadata, describe, parse_codes, tagged,
    validate_filters, verify_sdk_contract)
from perfcollectios.transport import TransportError

FILTERS = [{'class': 0x31, 'subclass': 0x80, 'reason': 'Synthetic-only contract test, not an approved real-device candidate'}]


class Metadata:
    def __init__(self, *, change=None, unknown=False, codes=None, clock=None, open_error=None):
        self.change, self.unknown, self.open_error = change, unknown, open_error
        self.code_text = '0x31800001 TEST_BEGIN\n31800002 TEST_END\n' if codes is None else codes
        self.clock = {'numer': 125, 'denom': 3, 'mach_absolute_time': 2**63+77} if clock is None else clock
        self.open_calls = self.close_calls = self.snapshot_calls = 0

    async def open(self):
        self.open_calls += 1
        if self.open_error:
            raise self.open_error

    async def codes(self):
        return self.code_text

    async def time_config(self):
        return self.clock

    async def snapshot(self):
        self.snapshot_calls += 1
        instance = None if self.unknown else {'native_field': 'uniqueID', 'value': 2**63+123}
        pid = 2358
        if self.snapshot_calls > 1 and self.change == 'instance':
            instance = {'native_field': 'uniqueID', 'value': 2**63+124}
        if self.snapshot_calls > 1 and self.change == 'missing':
            pid = 2359
        return {'bundle_pid': pid, 'processes': [{'pid': pid, 'app_id': 'example.app',
            'name': 'target', 'process_instance': instance, 'threads': None, 'threads_reason': 'unknown'}]}

    async def close(self):
        self.close_calls += 1


class Tap:
    def __init__(self, blocks=(), *, enter_error=None, close_error=None, hang=False):
        self.blocks = list(blocks)
        self.enter_error, self.close_error, self.hang = enter_error, close_error, hang
        self.starts = self.reads = self.closes = 0

    async def start(self):
        self.starts += 1
        if self.enter_error:
            raise self.enter_error

    async def read(self):
        self.reads += 1
        if self.blocks:
            return self.blocks.pop(0)
        if self.hang:
            await asyncio.Event().wait()
        raise EOFError('synthetic end')

    async def close(self):
        self.closes += 1
        if self.close_error:
            raise self.close_error


def source(output, metadata, tap, **options):
    args = {'app_id': 'example.app', 'pid': 2358, 'mode': 'capture', 'filters': FILTERS,
            'review': 'synthetic-only', 'execution': 'synthetic',
            'metadata_factory': lambda dvt, **kw: metadata,
            'tap_factory': lambda dvt, config, **kw: tap}
    args.update(options)
    return FrameTraceSource(object(), output, **args)


def verify(test, directory):
    directory = Path(directory)
    manifest = json.loads((directory/'manifest.json').read_text(encoding='utf-8'))
    for f in manifest['files']:
        data = (directory/f['file']).read_bytes()
        test.assertEqual(len(data), f['bytes'])
        test.assertEqual(hashlib.sha256(data).hexdigest(), f['sha256'])
    trace = (directory/'trace.bin').read_bytes()
    refs = [json.loads(line) for line in (directory/'chunks.jsonl').read_text(encoding='utf-8').splitlines()]
    offset = 0
    for seq, ref in enumerate(refs):
        test.assertEqual((seq, offset), (ref['seq'], ref['offset']))
        block = trace[offset:offset+ref['length']]
        test.assertEqual(hashlib.sha256(block).hexdigest(), ref['sha256'])
        offset += ref['length']
        test.assertIs(type(ref['host_received_monotonic_ns']), int)
    test.assertEqual(offset, len(trace))
    test.assertEqual((manifest['chunks'], manifest['bytes']), (len(refs), len(trace)))
    test.assertFalse(manifest['truncated'])
    test.assertEqual(manifest['event_loss']['status'], 'unknown')
    test.assertIsNone(manifest['event_loss']['count'])
    return manifest, refs


def probe_module():
    spec = importlib.util.spec_from_file_location('frame_probe', ROOT/'tools/probe_frame_trace.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class FrameTraceTests(unittest.TestCase):
    def test_default_describe_no_sdk_no_device_no_files(self):
        original = builtins.__import__
        def guarded(name, *args, **kwargs):
            if name.startswith('pymobiledevice3'):
                raise AssertionError('SDK imported by describe')
            return original(name, *args, **kwargs)
        with tempfile.TemporaryDirectory() as tmp, patch('builtins.__import__', side_effect=guarded):
            probe = probe_module()
            with patch.object(probe.subprocess, 'Popen') as popen:
                self.assertEqual(probe.main(['--mode', 'capture', '--output', str(Path(tmp)/'absent')]), 0)
                popen.assert_not_called()
            self.assertFalse((Path(tmp)/'absent').exists())
            self.assertFalse(describe()['sdk_imported'])

    def test_mapping_only_never_constructs_tap_and_preserves_clock_precision(self):
        async def run(output):
            metadata = Metadata()
            def forbidden(*a, **kw):
                raise AssertionError('mapping-only created a trace tap')
            s = source(output, metadata, None, mode='mapping_only', tap_factory=forbidden)
            result = await s.run(lambda ref: {'durable': True}, threading.Event())
            self.assertEqual(result['status'], 'complete')
            self.assertEqual((metadata.open_calls, metadata.close_calls), (1, 1))
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp)/'capture'
            asyncio.run(run(out))
            m, refs = verify(self, out)
            self.assertEqual(refs, [])
            clock = json.loads((out/'time-config.json').read_text())
            self.assertEqual(clock['mach_absolute_time'], 2**63+77)
            self.assertFalse(m['attribution_usable'])

    def test_each_chunk_fsync_then_emit_before_next_read_binary_exact_including_empty(self):
        blocks = [b'\x00HEADER\xff', b'', b'bplistACK', b'STACKSHOT\x00SYNC', bytes(range(256))]
        async def run(output):
            tap, metadata, calls = Tap(blocks), Metadata(), []
            def factory(dvt, config, **kw):
                calls.append(dvt)
                self.assertEqual(kw, {'filters': {0x31800000}, 'sample_callstacks': False})
                return tap
            def emit(ref):
                self.assertEqual(tap.reads, ref['seq']+1)
                self.assertEqual((output/'trace.bin').read_bytes(), b''.join(blocks[:ref['seq']+1]))
                self.assertEqual(len((output/'chunks.jsonl').read_text().splitlines()), ref['seq']+1)
                return {'durable': True}
            s = source(output, metadata, tap, tap_factory=factory)
            m = await s.run(emit, threading.Event())
            self.assertEqual(m['termination_reason'], 'source_eof')
            self.assertEqual((tap.starts, tap.closes, metadata.open_calls, metadata.close_calls, len(calls)), (1, 1, 1, 1, 1))
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp)/'capture'
            asyncio.run(run(out))
            m, refs = verify(self, out)
            self.assertEqual(m['consumer_acknowledged_chunks'], 5)
            self.assertEqual(refs[1]['length'], 0)
            self.assertEqual((out/'trace.bin').read_bytes(), b''.join(blocks))

    def test_active_stop_retains_confirmed_prefix_and_final_snapshot(self):
        async def run(output):
            stop = threading.Event()
            tap, metadata = Tap([b'one', b'two']), Metadata()
            def emit(ref):
                stop.set()
                return {'durable': True}
            m = await source(output, metadata, tap).run(emit, stop)
            self.assertEqual((m['status'], m['termination_reason'], m['consumer_acknowledged_chunks']), ('cancelled', 'stop_requested', 1))
            self.assertEqual((tap.reads, tap.closes, metadata.snapshot_calls), (1, 1, 2))
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp)/'capture'; asyncio.run(run(out)); verify(self, out)

        class PendingEnter(Metadata):
            async def open(self):
                self.open_calls += 1
                await asyncio.Event().wait()
        async def stop_in_stage(out, enter):
            stop=threading.Event()
            metadata=PendingEnter() if enter else Metadata()
            tap=Tap([b'persisted-before-stop'])
            s=source(out,metadata,tap)
            async def emit(_):
                await asyncio.Event().wait()
            async def stopper():
                while s.manifest is None or (not enter and s.manifest['chunks']!=1):
                    await asyncio.sleep(.001)
                await asyncio.sleep(.01)
                stop.set()
            task=asyncio.create_task(stopper())
            m=await s.run(emit,stop)
            await task
            self.assertEqual((m['status'],m['termination_reason']),('cancelled','stop_requested'))
            self.assertEqual(m['consumer_acknowledged_chunks'],0)
            self.assertEqual(metadata.close_calls,1)
        for enter in (True,False):
            with self.subTest(stop_during_enter=enter),tempfile.TemporaryDirectory() as tmp:
                out=Path(tmp)/'capture';asyncio.run(stop_in_stage(out,enter));verify(self,out)

    def test_preexisting_stop_does_not_create_services(self):
        async def run(output):
            stop = threading.Event(); stop.set()
            tap, metadata = Tap(), Metadata()
            m = await source(output, metadata, tap).run(lambda _: {'durable': True}, stop)
            self.assertEqual((metadata.open_calls, tap.starts, m['status']), (0, 0, 'cancelled'))
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp)/'capture'; asyncio.run(run(out)); verify(self, out)

    def test_unknown_instance_retained_as_unusable_no_fabricated_threads(self):
        async def run(output):
            m = await source(output, Metadata(unknown=True), Tap([b'raw'])).run(lambda _: {'durable': True}, threading.Event())
            self.assertIsNone(m['target']['process_instance'])
            self.assertFalse(m['target_identity_observed_stable'])
            self.assertFalse(m['attribution_usable'])
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp)/'capture'; asyncio.run(run(out)); verify(self, out)

    def test_target_instance_change_or_disappearance_preserves_prefix(self):
        for change, code in [('instance', 'target_instance_changed'), ('missing', 'target_disappeared')]:
            with self.subTest(change=change), tempfile.TemporaryDirectory() as tmp:
                out = Path(tmp)/'capture'
                stop = threading.Event()
                def emit(_):
                    stop.set(); return {'durable': True}
                m = asyncio.run(source(out, Metadata(change=change), Tap([b'raw'])).run(emit, stop))
                self.assertEqual(m['first_error']['code'], code)
                self.assertEqual(m['consumer_acknowledged_chunks'], 1)
                verify(self, out)

    def test_missing_clock_mapping_retained_capture_never_starts(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp)/'capture'; tap = Tap()
            m = asyncio.run(source(out, Metadata(clock={'mach_absolute_time': 999}), tap).run(lambda _: {'durable': True}, threading.Event()))
            self.assertEqual(m['first_error']['code'], 'source_semantics_unknown')
            self.assertEqual(tap.starts, 0)
            verify(self, out)

    def test_code_duplicates_errors_missing_and_integer_low_bits_retained(self):
        d = parse_codes('ABCDEF03 ONE\nABCDEF03 TWO\nbad line many\n', Limits())
        self.assertEqual([e['debugid_hex'] for e in d['entries']], ['0xabcdef03']*2)
        self.assertEqual(len(d['duplicates']), 1)
        self.assertEqual(len(d['parse_errors']), 1)
        self.assertEqual(d['entries'][0]['native_identifier'], 'ABCDEF03')
        self.assertTrue(parse_codes(None, Limits())['missing'])
        self.assertEqual(parse_codes('10 NOT_A_FRAME\n', Limits())['availability'], 'available')

    def test_unknown_typed_metadata_not_str_coerced_and_integer_exact(self):
        class Secret:
            def __str__(self): raise AssertionError('must not coerce unknown object')
        encoded = tagged({'value': 2**64-1, 'unknown': Secret(), 'bytes': b'\xff', 'tuple': (1,2)})
        self.assertEqual(encoded['value'], 2**64-1)
        self.assertEqual(encoded['unknown']['$type'], 'unsupported')
        self.assertEqual(encoded['bytes']['base64'], '/w==')
        with self.assertRaises(TransportError): tagged([1]*100, max_nodes=32)

    def test_single_total_record_mapping_and_node_budgets_explicit(self):
        cases = [(Limits(block_bytes=2), [b'one'], Metadata()),
                 (Limits(total_bytes=4), [b'one',b'two'], Metadata()),
                 (Limits(records=1), [b'one',b'two'], Metadata()),
                 (Limits(mapping_bytes=256), [b'one'], Metadata(codes='1 '+('x'*300))),
                 (Limits(code_entries=1), [b'one'], Metadata()),
                 (Limits(nodes=32), [b'one'], Metadata(clock={'numer':1,'denom':1,'mach_absolute_time':1,'nested':[1]*50}))]
        for limits, blocks, metadata in cases:
            with self.subTest(limits=limits), tempfile.TemporaryDirectory() as tmp:
                out = Path(tmp)/'capture'
                m = asyncio.run(source(out, metadata, Tap(blocks), limits=limits).run(lambda _: {'durable': True}, threading.Event()))
                self.assertEqual(m['first_error']['code'], 'budget_exceeded')
                verify(self, out)

    def test_slow_or_invalid_ack_keeps_durable_but_unconfirmed_chunk(self):
        async def slow(_):
            await asyncio.sleep(.2); return {'durable': True}
        for callback, code in [(slow, 'timeout'), (lambda _: None, 'emit_failed')]:
            with self.subTest(code=code), tempfile.TemporaryDirectory() as tmp:
                out = Path(tmp)/'capture'
                m = asyncio.run(source(out, Metadata(), Tap([b'one'],hang=True), limits=Limits(ack_s=.02)).run(callback, threading.Event()))
                self.assertEqual(m['first_error']['code'], code)
                self.assertEqual((m['chunks'], m['consumer_acknowledged_chunks']), (1, 0))
                verify(self, out)

    def test_enter_error_partial_cleanup_preserves_first_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp)/'capture'; tap = Tap(enter_error=PermissionError('denied'), close_error=RuntimeError('close'))
            m = asyncio.run(source(out, Metadata(), tap).run(lambda _: {'durable': True}, threading.Event()))
            self.assertEqual(m['first_error']['code'], 'permission_denied')
            self.assertEqual(m['cleanup'][0]['status'], 'failed')
            self.assertEqual(tap.closes, 1)
            verify(self, out)

    def test_metadata_enter_error_closes_partial_context(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp)/'capture'; metadata = Metadata(open_error=PermissionError('denied'))
            m = asyncio.run(source(out, metadata, Tap()).run(lambda _: {'durable': True}, threading.Event()))
            self.assertEqual(m['first_error']['code'], 'permission_denied')
            self.assertEqual(metadata.close_calls, 1)
            verify(self, out)

    def test_duration_is_total_window_and_close_has_independent_allowance(self):
        class SlowClose(Tap):
            async def close(self):
                await asyncio.sleep(.005); self.closes += 1
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp)/'capture'; tap = SlowClose([b'chunk'], hang=True)
            started = time.monotonic()
            m = asyncio.run(source(out, Metadata(), tap, limits=Limits(duration_s=1, read_s=2, close_s=.1)).run(lambda _: {'durable': True}, threading.Event()))
            elapsed = time.monotonic()-started
            self.assertGreaterEqual(m['capture_window_elapsed_ns'], 10**9)
            self.assertLess(elapsed, 3)
            self.assertEqual(m['termination_reason'], 'duration_limit')
            self.assertTrue(all(c['status']=='local_call_returned' for c in m['cleanup']))
            verify(self, out)

    def test_read_deadline_does_not_reset_each_poll(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp)/'capture'
            m = asyncio.run(source(out, Metadata(), Tap(hang=True), limits=Limits(read_s=.05)).run(lambda _: {'durable': True}, threading.Event()))
            self.assertEqual(m['first_error']['code'], 'timeout')
            self.assertEqual(m['chunks'], 0)
            verify(self, out)

    def test_external_cancellation_writes_terminal_and_does_not_close_borrowed_dvt(self):
        class Provider:
            async def close(self): raise AssertionError('borrowed DVT closed')
        async def run(out):
            s = source(out, Metadata(), Tap(hang=True))
            s.dvt = Provider()
            task = asyncio.create_task(s.run(lambda _: {'durable': True}, threading.Event()))
            while s.manifest is None or 'capture_start_monotonic_ns' not in s.manifest:
                await asyncio.sleep(.001)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError): await task
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp)/'capture'; asyncio.run(run(out)); m,_=verify(self,out)
            self.assertEqual(m['termination_reason'], 'external_cancellation')

    def test_existing_output_rejected_and_unsafe_filters_never_connect(self):
        with tempfile.TemporaryDirectory() as tmp:
            out=Path(tmp)
            with self.assertRaises(FileExistsError):
                asyncio.run(source(out, Metadata(), Tap()).run(lambda _: {'durable': True}, threading.Event()))
        for filters in [[], [{'class':255,'subclass':255,'reason':'all'}],
                        [{'class':49,'subclass':255,'reason':'wildcard'}],
                        [{'class':49,'subclass':128,'reason':''}],
                        [{'class':True,'subclass':1,'reason':'invalid'}]]:
            with self.assertRaises(ValueError): validate_filters(filters)
        with self.assertRaises(ValueError): Limits(duration_s=31)
        with self.assertRaises(ValueError): source('never-created',Metadata(),Tap(),markers={'source':'automatic','markers':[]})
        with self.assertRaises(ValueError): source('never-created',Metadata(),Tap(),markers={'source':'manual','markers':[{'label':'x','host_monotonic_ns':1.5}]})
        with tempfile.TemporaryDirectory() as tmp:
            probe=probe_module();out=Path(tmp)/'capture'
            event=probe.FileStopEvent(Path(tmp)/'stop.requested')
            markers={'source':'manual','markers':[{'label':'still','host_monotonic_ns':2**63+1}]}
            def emit(_):
                event.path.touch();return {'durable':True}
            m=asyncio.run(source(out,Metadata(),Tap([b'raw']),markers=markers).run(emit,event))
            self.assertEqual(m['termination_reason'],'stop_requested')
            retained=json.loads((out/'scene-markers.json').read_text())
            self.assertEqual(retained['markers'][0]['host_monotonic_ns'],2**63+1)
            self.assertEqual(retained['device_time_alignment'],'unknown')
            verify(self,out)

    def test_actual_sdk_static_hashes_signatures_and_configuration_without_connect(self):
        contract=verify_sdk_contract()
        self.assertEqual(len(contract['source_checks']),5)
        from pymobiledevice3.services.dvt.instruments.core_profile_session_tap import CoreProfileSessionTap
        from pymobiledevice3.services.dvt.instruments.device_info import DeviceInfo
        self.assertEqual(list(inspect.signature(CoreProfileSessionTap).parameters), ['dvt','time_config','filters','sample_callstacks'])
        self.assertEqual(list(inspect.signature(CoreProfileSessionTap.get_trace_codes).parameters), ['dvt'])
        self.assertEqual(list(inspect.signature(CoreProfileSessionTap.get_time_config).parameters), ['dvt'])
        self.assertEqual(list(inspect.signature(DeviceInfo.mach_time_info).parameters), ['self'])
        wrapper=SDKRawTap(object(), {}, filters={0x31800000}, sample_callstacks=False)
        config=wrapper.tap._config
        self.assertEqual(config['tc'][0]['kdf2'], {0x31800000})
        self.assertEqual(config['tc'][0]['ta'], [[0],[2]])
        self.assertNotIn('csd',config['tc'][0])
        for unsafe in (None,set(),{0xffffffff},{0x31ff0000},{0x31800001}):
            with self.assertRaises(ValueError):
                SDKRawTap(object(),{},filters=unsafe,sample_callstacks=False)

    def test_sdk_raw_adapter_preserves_first_ack_and_no_reconnect_on_close(self):
        class Service:
            def __init__(self):
                self.messages=asyncio.Queue()
                self.starts=self.stops=0
            async def set_config_(self, config): self.config=config
            async def start(self):
                self.starts+=1
                await self.messages.put(b'ACK-raw')
            async def stop(self): self.stops+=1
        class Channel:
            async def close(self): pass
        async def run():
            wrapper=SDKRawTap(object(),{},filters={0x31800000},sample_callstacks=False)
            service=Service();calls=[]
            async def acquire():
                calls.append(1);return service
            wrapper.tap._service_ref=acquire
            wrapper.tap._channel=Channel()
            await wrapper.start()
            self.assertEqual(await wrapper.read(),b'ACK-raw')
            await service.messages.put(b'last-one')
            await service.messages.put(b'last-two')
            service.messages.shutdown()
            self.assertEqual(await wrapper.read(),b'last-one')
            self.assertEqual(await wrapper.read(),b'last-two')
            with self.assertRaises(EOFError): await wrapper.read()
            await wrapper.close()
            self.assertEqual((len(calls),service.starts,service.stops),(1,1,1))
            self.assertEqual(service.messages.maxsize,2)
        asyncio.run(run())

    def test_cli_capture_requires_reviewed_filters_before_output_or_process(self):
        probe=probe_module()
        with tempfile.TemporaryDirectory() as tmp:
            out=Path(tmp)/'absent'
            with patch.object(probe.subprocess,'Popen') as popen, self.assertRaises(SystemExit):
                probe.main(['--execute','--mode','capture','--device','OFFLINE','--app','example.app','--pid','2358','--output',str(out)])
            popen.assert_not_called()
            self.assertFalse(out.exists())

    def test_preconnection_failure_has_fixed_artifacts_and_no_fabricated_mapping(self):
        probe=probe_module()
        import argparse
        with tempfile.TemporaryDirectory() as tmp:
            args=argparse.Namespace(output=Path(tmp),mode='mapping_only',app='example.app',pid=2358,filter_rows=None,filter_review=None)
            probe.write_connection_failure(args,{'code':'unsupported_version','reason':'synthetic static rejection'})
            m,refs=verify(self,Path(tmp)/'evidence')
            self.assertEqual(refs,[])
            self.assertEqual(m['status'],'failed')
            self.assertIsNone(m['target']['process_instance'])

    def test_probe_mapping_single_owned_connection_and_no_trace_tap(self):
        from types import SimpleNamespace
        from perfcollectios.dtx_budget import BudgetState
        probe=probe_module()
        calls=[]
        class Client:
            udid='OFFLINE';paired=True
            all_values={'DeviceClass':'iPhone','ProductVersion':'16.7'}
            service=SimpleNamespace(mux_device=SimpleNamespace(connection_type='USB'))
            async def get_developer_mode_status(self): return True
            async def close(self): calls.append('usb_close')
        class Dvt:
            async def connect(self): calls.append('dvt_connect')
            async def close(self): calls.append('dvt_close')
        class SDK:
            def __init__(self):
                self.budget=BudgetState();self.dtx_bindings=object()
            async def connect(self, **kwargs):
                self.kwargs=kwargs;calls.append('usb_connect')
                return Client()
            def dvt(self, parent): return Dvt()
        sdk=SDK()
        with tempfile.TemporaryDirectory() as tmp:
            args=SimpleNamespace(output=Path(tmp),device='OFFLINE',app='example.app',pid=2358,
                mode='mapping_only',duration=10,filter_rows=None,filter_review=None,marker_rows=None)
            with patch('perfcollectios.dvt_api.PmdDvtSDK',return_value=sdk), \
                 patch('perfcollectios.dtx_budget.configure_dtx_capacity'), \
                 patch('perfcollectios.frame_trace_source.SDKMetadata',side_effect=lambda *a,**kw:Metadata()), \
                 patch('perfcollectios.frame_trace_source.SDKRawTap',side_effect=AssertionError('mapping started trace')):
                self.assertEqual(asyncio.run(probe.device_run(args,threading.Event())),0)
            self.assertEqual(calls,['usb_connect','dvt_connect','dvt_close','usb_close'])
            self.assertEqual(sdk.kwargs,{'serial':'OFFLINE','connection_type':'USB','autopair':False,'pair_timeout':0})
            verify(self,Path(tmp)/'evidence')

    def test_source_overall_deadline_is_not_read_timeout(self):
        with tempfile.TemporaryDirectory() as tmp:
            out=Path(tmp)/'capture'
            m=asyncio.run(source(out,Metadata(),Tap(hang=True),limits=Limits(overall_s=.1,read_s=2)).run(lambda _: {'durable':True},threading.Event()))
            self.assertEqual(m['first_error']['code'],'timeout')
            self.assertLess(m['observed_duration_ns'],10**9)
            verify(self,out)

    def test_successful_owned_process_releases_log_handles(self):
        probe=probe_module()
        with tempfile.TemporaryDirectory() as tmp:
            code,report=probe.run_owned_process([sys.executable,'-B','-c','print("offline")'],Path(tmp),timeout=5)
            self.assertEqual(code,0)
            self.assertEqual(report['status'],'exited')
            self.assertIn(b'offline',(Path(tmp)/'child.stdout.log').read_bytes())

    def test_real_runner_ignored_cancel_is_reaped_by_parent_not_loop_close(self):
        probe=probe_module()
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            code,process=probe.run_owned_process([sys.executable,'-B',str(Path(__file__).resolve()),'--ignore-child',str(root/'evidence')],root,timeout=3)
            self.assertEqual(code,1)
            self.assertEqual(process['status'],'forced_reap')
            m,_=verify(self,root/'evidence')
            self.assertEqual(m['first_error']['code'],'source_eof')
            self.assertIn('tap_close',m['unsettled_tasks'])
            self.assertEqual(m['consumer_acknowledged_chunks'],1)
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            code,process=probe.run_owned_process([sys.executable,'-B',str(Path(__file__).resolve()),'--blocked-child',str(root/'evidence')],root,timeout=3)
            self.assertEqual(process['status'],'forced_reap')
            m,_=verify(self,root/'evidence')
            self.assertEqual(m['status'],'failed')
            self.assertEqual(m['first_error']['code'],'timeout')
            self.assertEqual(m['chunks'],1)
            self.assertIsNone(m['consumer_acknowledged_chunks'])
            self.assertEqual(m['owner_recovery']['source_final_counters'],'unknown')


async def ignore_child(output):
    class Stubborn(Tap):
        async def close(self):
            while True:
                try: await asyncio.sleep(10)
                except asyncio.CancelledError: pass
    s=source(output,Metadata(),Stubborn([b'confirmed-prefix']),limits=Limits(close_s=.02))
    await s.run(lambda _: {'durable':True},threading.Event())
    # asyncio.run's genuine final cancellation must hang and require process owner.


async def blocked_child(output):
    class Blocked(Tap):
        async def read(self):
            if self.blocks: return self.blocks.pop(0)
            time.sleep(30)  # Deliberately blocks the event loop; only process ownership can bound it.
    await source(output,Metadata(),Blocked([b'prefix'])).run(lambda _: {'durable':True},threading.Event())


if __name__=='__main__':
    if len(sys.argv)>1 and sys.argv[1]=='--ignore-child':
        asyncio.run(ignore_child(Path(sys.argv[2])))
    elif len(sys.argv)>1 and sys.argv[1]=='--blocked-child':
        asyncio.run(blocked_child(Path(sys.argv[2])))
    else:
        unittest.main()

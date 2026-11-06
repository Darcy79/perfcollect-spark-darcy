"""Real SDK allocator/control replies and Foundation types, no phone/provider."""
import asyncio
import json
from pathlib import Path
import sys
import tempfile
import types
import unittest
from unittest.mock import AsyncMock, patch

from perfcollectios import activity_frame_probe as probe, app_sync_diagnostic as sync, native_activity_decoder as native
from test_app_sync_diagnostic import OfflineDvt, synthetic_two_pid_stream, config, ATTRS
from test_activity_stop_tail import guarded_sdk

HERE = Path('docs-local/ios-app-sync-start-repair-20261103')


class DynamicDvt(OfflineDvt):
    def __init__(self, blob, *, fail_open_activity=False, extra_metadata=0):
        super().__init__(blob)
        del self.dtx.open_channel  # Crucial: actual pinned SDK allocator/registry/lock/RPC.
        self.fail_open_activity = fail_open_activity
        self.extra_metadata = extra_metadata
        self.configs = {}
        self.allocated = []
        self.dtx._reader_task = asyncio.create_task(self.dtx._process_incoming_fragments())

    def rpc_reply(self, identifier, value=None):
        from pymobiledevice3.dtx.message import DTXMessage, DTXMessageType
        from pymobiledevice3.dtx.fragment import DTXFragment
        m = DTXMessage(type=DTXMessageType.OK if value is None else DTXMessageType.OBJECT,
                       channel_code=0, identifier=identifier, conversation_index=1)
        if value is not None:m.payload = value
        raw = b''.join(m.chunks())
        f = DTXFragment(index=0, count=1, data_size=len(raw), identifier=identifier,
                        channel_code=0, conversation_index=1, payload=memoryview(raw))
        self.dtx._reader.feed_data(b''.join(f.chunks()))

    async def dispatch(self, channel_code, method, args, expects_reply=True):
        code = channel_code
        from pymobiledevice3.dtx.ns_types import NSMutableArray
        self.counter += 1;identifier = self.counter
        self.requests.append((code, method))
        if expects_reply:self.dtx._pending_replies[identifier] = asyncio.get_running_loop().create_future()
        if method == '_requestChannelWithCode:identifier:':
            new_code, name = int(args[0]), args[1]
            self.channels[new_code] = self.dtx._channels[new_code]
            self.allocated.append((new_code, name))
            if self.fail_open_activity and name.endswith('activitytracetap'):
                self.dtx._reader.feed_eof()  # Models observed EOF; does not claim its remote cause.
            else:self.rpc_reply(identifier)
        elif method == 'processIdentifierForBundleIdentifier:':self.rpc_reply(identifier, 3040)
        elif method == 'runningProcesses':
            self.rpc_reply(identifier, NSMutableArray([
                {'pid':3040,'name':'synthetic-WeChat','path':'/synthetic/WeChat','nested':NSMutableArray([{'x':1}])},
                {'pid':4255,'name':'synthetic-selected','path':'/synthetic/other'}]))
        elif method == 'sysmonProcessAttributes':self.rpc_reply(identifier, NSMutableArray(ATTRS))
        elif method == 'setConfig:':self.configs[code] = args[0]
        elif method == 'start':
            name = self.dtx._channels[code].identifier
            if name.endswith('sysmontap'):self.jobs.append(asyncio.create_task(self.memory_on(code)))
            else:self.jobs.append(asyncio.create_task(self.frames_on(code)))
        elif method == '_channelCanceled:':
            self.jobs.append(asyncio.create_task(self.reply(identifier, int(args[0]))))
        elif expects_reply:self.rpc_reply(identifier)
        return identifier

    async def memory_on(self, code):
        from pymobiledevice3.dtx.ns_types import NSMutableArray
        self.wire(code, {'k':0,'tv':65536})  # Source startup control, not memory observation.
        await asyncio.sleep(.01)
        if self.dtx._reader.at_eof():return
        self.wire(code, NSMutableArray([{'Processes':{
            3040:NSMutableArray([3040,100000,1,11]),4255:NSMutableArray([4255,900000,2,22])},
            'Type':5,'StartMachAbsTime':100,'EndMachAbsTime':200}]))

    async def frames_on(self, code):
        from test_native_activity_realtime import notice
        await asyncio.sleep(.005)
        self.wire(code, notice({'mach_continuous':1,'since1970':1793676135.,'numerator':125,'denominator':3}))
        self.wire(code, self.blob, data=True)


class StartupTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):cls.blob = synthetic_two_pid_stream()

    def scenario(self, fail=False, extra=0, plan='existing_order'):
        async def execute():
            with guarded_sdk() as (_, budget), tempfile.TemporaryDirectory() as temp:
                root = Path(temp);dvt = DynamicDvt(self.blob, fail_open_activity=fail)
                try:
                    # Real SDK DeviceInfo/ProcessControl acquisition and RPC replies.
                    found = await sync.discover_owned(dvt, root/'discovery', app_id='com.synthetic.xin', selected_pids=[4255])
                    self.assertEqual(found['raw_process_count'], 2)
                    self.assertTrue(found['inventory_complete'])
                    self.assertEqual(found['native_omissions'], [])
                    ref = found['discovery_ref']
                    snapshot = json.loads((root/'discovery'/ref['file']).read_bytes())
                    self.assertEqual(snapshot['native_running_processes']['$type'], 'NSMutableArray')
                    # Exercise allocator offsets, not just the observed 5.
                    from pymobiledevice3.services.dvt.instruments.device_info import DeviceInfo
                    for _ in range(extra):await DeviceInfo(dvt).connect()
                    points = []
                    with patch.object(probe, '_open_real_provider', side_effect=AssertionError('No provider')):
                        ac = config(root/'sync');ac.pop('synthetic')
                        result = await sync.run_owned(dvt, ac, candidates=found['candidates'], emit=lambda p:points.append(p) or True,startup_plan=plan)
                    active_code = next(code for code,name in dvt.allocated if name.endswith('activitytracetap'))
                    memory_code = next(code for code,name in dvt.allocated if name.endswith('sysmontap'))
                    self.assertEqual((memory_code,active_code), (4+extra,5+extra))
                    if fail and plan=='channels_before_start':
                        self.assertNotIn(memory_code,dvt.configs)
                        self.assertNotIn((memory_code,'start'),dvt.requests)
                    else:
                        self.assertEqual(dvt.configs[memory_code]['procAttrs'], ATTRS)
                        self.assertEqual(dvt.configs[memory_code]['ur'], 1000)
                        self.assertEqual(dvt.configs[memory_code]['sampleInterval'], 1000000000)
                        self.assertEqual(dvt.configs[memory_code]['sysAttrs'], [])
                    self.assertNotIn('_process_message', dvt.dtx.__dict__)
                    self.assertNotIn('_wait_for_reply', dvt.dtx.__dict__)
                    if fail:
                        activity = result['activity']
                        self.assertEqual(activity['status'], 'failed')
                        self.assertEqual(activity['error']['type'], 'ConnectionTerminatedError')
                        self.assertEqual(activity['error']['stage'], 'start')
                        self.assertEqual(activity['durability']['confirmed_source_messages'], 0)
                        self.assertEqual(activity['native_derivation']['decode_status'], 'not_started')
                        self.assertEqual(activity['native_derivation']['summary_output_status'], 'confirmed')
                        self.assertNotIn('native_summary_error', activity)
                        self.assertEqual(result['memory']['ACKed_points'], 0)
                        if plan=='existing_order':self.assertEqual(result['memory']['source_error']['type'], 'IncompleteReadError')
                        self.assertTrue(any(e['kind']=='reader_exception' for e in budget.snapshot()['events']))
                        summary = json.loads((root/'sync/activity/native-summary.json').read_bytes())
                        self.assertEqual(summary['source_start_error']['type'], 'ConnectionTerminatedError')
                    else:
                        self.assertEqual(result['status'], 'local_sources_completed', result)
                        self.assertEqual(result['frames']['ACKed_points'], 1)
                        self.assertEqual(result['memory']['ACKed_points'], 2)
                        self.assertFalse([e for e in budget.snapshot()['events'] if e['kind']=='reader_exception'])
                    audit = result['startup_audit']['events']
                    if plan=='channels_before_start' and not fail:
                        request_at=next(i for i,e in enumerate(audit) if e['phase']=='RPC_send_begin' and e.get('requested_code')==active_code)
                        config_at=next(i for i,e in enumerate(audit) if e['phase']=='RPC_send_begin' and e.get('channel_code')==memory_code and e.get('method')=='setConfig:')
                        self.assertLess(request_at,config_at)
                    if fail:self.assertEqual(sum(name.endswith('activitytracetap') for _,name in dvt.allocated),1)
                    self.assertTrue(any(e.get('requested_code') == active_code for e in audit))
                    self.assertTrue(any(e['phase']=='RPC_reply_failed' for e in audit) if fail else any(e['phase']=='RPC_reply_received' for e in audit))
                    receipt = {'device_operations':False,'synthetic_EOF_injected':fail,'actual_SDK_allocator':True,
                        'allocated_channels':dvt.allocated,'configs':dvt.configs,'result':result,'wire_budget':budget.snapshot()}
                    (HERE/f'dynamic-{active_code}-{plan}-{ "EOF" if fail else "success"}.json').write_text(json.dumps(receipt,ensure_ascii=False,indent=2),encoding='utf-8')
                finally:await dvt.close()
        asyncio.run(execute())

    def test_actual_allocator_metadata_1_2_3_sysmon_4_activity_5(self):self.scenario()
    def test_extra_existing_metadata_channels_shift_both_codes(self):self.scenario(extra=2)
    def test_observed_EOF_shape_preserves_early_failure_no_durability_KeyError(self):self.scenario(fail=True)
    def test_preacquire_same_codes_before_Sysmon_config_single_change(self):self.scenario(plan='channels_before_start')
    def test_preacquire_EOF_no_second_request_no_Sysmon_start(self):self.scenario(fail=True,plan='channels_before_start')

    def test_Foundation_recursion_dates_dict_keys_and_unknown_types(self):
        from pymobiledevice3.dtx.ns_types import NSMutableArray, NSDate
        value = NSMutableArray([{'nested':NSMutableArray([{7:NSDate(1.25)}])}])
        encoded = sync.encode_sdk(value)
        self.assertEqual(encoded['$type'], 'NSMutableArray')
        text = json.dumps(encoded)
        self.assertIn('NSDate', text);self.assertIn('raw_timestamp', text);self.assertNotIn('unsupported', text)
        with self.assertRaises(ValueError):sync.encode_sdk([object()])
        with self.assertRaises(ValueError):sync.encode_sdk([float('nan')])
        with self.assertRaises(ValueError):sync.encode_sdk(list(range(20001)))

    def test_native_finalize_legacy_early_manifest_without_durability(self):
        with tempfile.TemporaryDirectory() as temp:
            decoder = native.NativeDerivation({'pid':1}, probe.Limits())
            output = probe._Output(Path(temp)/'out', limits=probe.Limits())
            manifest = {'counts':{'rows':0},'error':{'type':'ConnectionTerminatedError','stage':'start'}}
            try:
                decoder.finalize(output,manifest)
                self.assertEqual(manifest['native_derivation']['decode_status'], 'not_started')
                self.assertEqual(manifest['native_derivation']['ACKed_event_rows'], 0)
            finally:decoder.close();output.close()

    def test_failed_prepare_is_cached_and_never_implicitly_retried(self):
        async def execute():
            session = probe._make_sdk_session(None,probe.Limits(),python_parser=False)
            session.tap._service_ref=AsyncMock(side_effect=RuntimeError('synthetic failed acquisition'))
            try:
                for _ in range(2):
                    with self.assertRaises(RuntimeError):await session.prepare()
                session.tap._service_ref.assert_awaited_once()
            finally:await session.close()
        asyncio.run(execute())

    def test_before_early_failure_reproduces_summary_KeyError_and_wrong_stage(self):
        async def execute():
            old_probe = types.ModuleType('perfcollectios._early_before_probe')
            old_native = types.ModuleType('perfcollectios._early_before_native')
            for module,name in ((old_probe,'activity_frame_probe.py'),(old_native,'native_activity_decoder.py')):
                module.__file__=str(HERE/'baseline'/name);sys.modules[module.__name__]=module
                exec(compile(Path(module.__file__).read_bytes(),module.__file__,'exec'),module.__dict__)
            old_native.ROOT = native.ROOT;old_native.DLL = native.DLL
            session = types.SimpleNamespace(start=AsyncMock(side_effect=RuntimeError('synthetic early source fail')),close=AsyncMock())
            with tempfile.TemporaryDirectory() as temp, patch.object(native,'NativeDerivation',old_native.NativeDerivation):
                result = await old_probe.run_capture(config(Path(temp)/'before'), emit=lambda e:None,session_factory=lambda *a:session)
                self.assertEqual(result['native_summary_error']['reason'], "'durability'")
                self.assertEqual(result['error']['stage'], 'close')
                (HERE/'before-early-failure.json').write_text(json.dumps(result,indent=2),encoding='utf-8')
        asyncio.run(execute())


if __name__ == '__main__':unittest.main()

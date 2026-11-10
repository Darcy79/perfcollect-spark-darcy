"""Synthetic regressions for native memory sentinels, CPU scale and source setup."""
import asyncio
import types
import unittest
from unittest.mock import AsyncMock,patch
import json
from perfcollectios.continuous_storage import SourceArchive
from perfcollectios import activity_frame_probe as probe
from perfcollectios.continuous_projection import Binding,Projector
from perfcollectios.stream_process_fields import process_observation,process_metrics
import test_continuous_sdk as sdk_tests

class RuntimeCorrectionTests(unittest.TestCase):
    def test_shared_resident_wrapped_native_value_is_unavailable_with_original(self):
        value=18446744073542844416
        observation=process_observation({'memRShrd':value,'memVirtualSize':450_000_000_000},None)
        self.assertEqual(observation['fields']['memRShrd']['native_value'],value)
        self.assertEqual(observation['fields']['memRShrd']['status'],'invalid_native_value')
        result=process_metrics(observation,include_memory=True,include_io=False,synthetic=False,source_version='fixture',timing={})
        self.assertIsNone(result['memory.resident_shared_bytes']['value'])
        self.assertEqual(result['memory.virtual_bytes']['value'],450_000_000_000)

    def test_older_available_observation_with_wrapped_memory_is_also_unavailable(self):
        observation={'format':'native-process-byte-fields-v1','fields':{'memRShrd':{
            'native_value':18446744073542844416,'status':'available','reason':'old projection'}}}
        result=process_metrics(observation,include_memory=True,include_io=False,synthetic=False,source_version='fixture',timing={})
        self.assertIsNone(result['memory.resident_shared_bytes']['value'])
        self.assertEqual(result['memory.resident_shared_bytes']['native_observation']['native_value'],18446744073542844416)

    def test_source_stop_diagnostic_is_durable_in_existing_status_file(self):
        captured={}
        original=SourceArchive.finish_raw
        def finish(source):
            if source.source in ('app_frames','sysmon') and source.segment>=0:
                path=source.directory(source.segment)/'source-status.jsonl'
                captured[source.source]=[json.loads(line) for line in path.read_bytes().splitlines()]
            return original(source)
        with patch.object(SourceArchive,'finish_raw',finish):
            result,_,_=sdk_tests.MultiSDKTests().run_case()
        self.assertEqual(result['status'],'stopped',result['error'])
        for rows in captured.values():
            diagnostic=next(row for row in rows if row['kind']=='source_stop_diagnostic')
            self.assertEqual(diagnostic['stop_integrity']['status'],'local_cancel_reply_and_queues_drained')
            self.assertLessEqual(len(diagnostic['stop_trace']),16)

    def test_original_activity_close_exception_is_preserved_in_durable_status(self):
        captured=[]
        original_finish=SourceArchive.finish_raw
        original_dispatch=sdk_tests.MultiDvt.dispatch
        async def dispatch(dvt,channel_code,method,args,expects_reply=True):
            if method=='_channelCanceled:':
                channel=dvt.dtx._channels.get(int(args[0]))
                if channel is not None and channel.identifier.endswith('activitytracetap'):
                    raise RuntimeError('synthetic original close failure')
            return await original_dispatch(dvt,channel_code,method,args,expects_reply)
        def finish(source):
            if source.source=='app_frames' and source.segment>=0:
                captured.extend(json.loads(line) for line in (source.directory(source.segment)/'source-status.jsonl').read_bytes().splitlines())
            return original_finish(source)
        with patch.object(sdk_tests.MultiDvt,'dispatch',dispatch),patch.object(SourceArchive,'finish_raw',finish):
            result,_,_=sdk_tests.MultiSDKTests().run_case()
        self.assertEqual(result['status'],'failed')
        diagnostic=next(row for row in captured if row['kind']=='source_stop_diagnostic')
        self.assertEqual(diagnostic['stop_integrity']['error_type'],'RuntimeError')
        self.assertEqual(diagnostic['session_first_error']['reason'],'synthetic original close failure')
        self.assertTrue(any(row['phase']=='close_failed' and row['error_type']=='RuntimeError' for row in diagnostic['stop_trace']))

    def test_unsigned_disk_counter_retains_legacy_semantics(self):
        observation=process_observation({'diskBytesRead':2**64-1},None)
        self.assertEqual(observation['fields']['diskBytesRead']['status'],'available')

    def projection(self):
        points=[]
        source=types.SimpleNamespace(source='sysmon',archive=types.SimpleNamespace(config={'sources':{'sysmon':{'interval_ms':1000}}}))
        source.append_derived=lambda *args:{'synthetic':True}
        p=Projector(source,Binding({'process_id':42}),process_attrs=['pid','uniqueID','cpuUsage','physFootprint'],synthetic=True)
        p.publish=lambda metrics,*args,**kwargs:points.append(metrics)
        return p,points

    def test_cpu_capacity_uses_native_cpu_count_and_warmup(self):
        p,points=self.projection()
        entry={'source_seq':1,'native_ref':{'seq':1},'observed_host_perf_ns':1_000_000_000}
        p.sysmon([{'CPUCount':6,'EnabledCPUs':2,'SystemCPUUsage':{'CPU_TotalLoad':180.}},
                  {'Processes':{42:[42,999,120.,1000]}}],entry)
        self.assertIsNone(points[-1]['cpu.process_percent_of_device_capacity']['value'])
        p.sysmon({'Processes':{42:[42,999,120.,1000]}},{**entry,'source_seq':2,'observed_host_perf_ns':2_000_000_000})
        metric=points[-1]['cpu.process_percent_of_device_capacity']
        self.assertEqual(metric['value'],20.)
        self.assertEqual(metric['unit'],'%')
        self.assertEqual(metric['cpu_count'],6)
        context=points[-1]['cpu.process_percent_of_core']['native_observation']['device_cpu_context']
        self.assertEqual(context['system_cpu_usage']['CPU_TotalLoad'],180.)
        self.assertIsNone(context['system_cpu_percent'])
        p.sysmon({'Processes':{}},{**entry,'source_seq':3,'observed_host_perf_ns':3_000_000_000})
        p.sysmon({'Processes':{42:[42,999,120.,1000]}},{**entry,'source_seq':4,'observed_host_perf_ns':4_000_000_000})
        self.assertEqual(points[-1]['cpu.process_percent_of_device_capacity']['value'],20.)
        p.sysmon({'Processes':{42:[42,999,700.,1000]}},{**entry,'source_seq':5,'observed_host_perf_ns':5_000_000_000})
        self.assertIsNone(points[-1]['cpu.process_percent_of_device_capacity']['value'])
        self.assertEqual(points[-1]['cpu.process_percent_of_core']['value'],700.)

    def test_missing_count_keeps_capacity_unavailable(self):
        p,points=self.projection()
        for i in range(2):p.sysmon({'Processes':{42:[42,999,120.,1000]}},
            {'source_seq':i+1,'native_ref':{'seq':i+1},'observed_host_perf_ns':(i+1)*1_000_000_000})
        self.assertIsNone(points[-1]['cpu.process_percent_of_device_capacity']['value'])
        self.assertEqual(points[-1]['cpu.process_percent_of_core']['value'],120.)

    def test_post_cancel_message_fails_before_sdk_payload_repr(self):
        async def run():
            session=probe._make_sdk_session(None,probe.Limits())
            process=AsyncMock()
            connection=types.SimpleNamespace(_process_message=process,_normalize_reader_exception=lambda exc:exc)
            channel=types.SimpleNamespace(code=2,_closed=True,_queue=asyncio.Queue(maxsize=2),_connection=connection)
            session.service=types.SimpleNamespace(_channel=channel)
            session.install_read_gate()
            try:
                with self.assertRaisesRegex(probe.ProbeError,'after local cancellation'):
                    await connection._process_message(b'opaque',types.SimpleNamespace(channel_code=-2,conversation_index=0))
                process.assert_not_called()
                self.assertEqual(session.source_error['code'],'source_post_cancel_message')
            finally:session.restore_read_gate()
        asyncio.run(run())

    def test_both_archive_versions_request_full_sdk_schema_and_project_no_disk_fields(self):
        configurations=[]
        original=sdk_tests.MultiDvt.dispatch
        async def dispatch(dvt,channel_code,method,args,expects_reply=True):
            if method=='setConfig:' and 'procAttrs' in args[0]:
                configurations.append(args[0])
            return await original(dvt,channel_code,method,args,expects_reply)
        with patch.object(sdk_tests.MultiDvt,'dispatch',dispatch):
            for version in (1,2):
                with self.subTest(schema_version=version):
                    result,points,_=sdk_tests.MultiSDKTests().run_case(schema_version=version)
                    self.assertEqual(result['status'],'stopped',result['error'])
                    self.assertTrue(any(point['source']=='sysmon' for point in points))
                    for point in points:
                        self.assertFalse(any(key.startswith('io.') for key in point['sample']['metrics']))
                    self.assertEqual(result['delivery']['locally_confirmed_ACKs'],len(points))
                    self.assertEqual(result['tail_integrity']['status'],'confirmed_drained')
        expected={'procAttrs':sdk_tests.ATTRS,'sysAttrs':sdk_tests.SYSTEM_ATTRS,'ur':200,
            'sampleInterval':200_000_000,'bm':0,'cpuUsage':True,'physFootprint':True}
        self.assertEqual(configurations,[expected,expected])

if __name__=='__main__':unittest.main()

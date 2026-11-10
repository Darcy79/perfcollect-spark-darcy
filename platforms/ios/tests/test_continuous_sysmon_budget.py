"""Role-specific header bounds and real SDK interleaved full-process batches."""
import asyncio
import base64
import json
from pathlib import Path
import struct
import tempfile
import types
import unittest
from unittest.mock import Mock,AsyncMock

from perfcollectios.capacity import BOUNDED_CAPACITY
from perfcollectios.app_sync_diagnostic import _decode_packet
from perfcollectios.continuous_capture import configure_wire,run_continuous_metrics_owned
from perfcollectios.continuous_codec import decode
from perfcollectios.continuous_verify import verify_archive
from perfcollectios.dtx_budget import configure_dtx_capacity
from perfcollectios.transport import TransportError
from test_activity_stop_tail import guarded_sdk
from test_app_sync_startup import DynamicDvt
from test_continuous_storage import request
from test_native_activity_decoder import op
from long_activity_fixture import configuration

ROOT=Path(__file__).resolve().parents[1];HERE=ROOT/'docs-local/ios-sysmon-message-budget-20261106'
def synthetic_header():
    # DTX magic, header size, fragment range, size, message identifier,
    # conversation index, signed channel and flags.
    return bytearray(struct.pack('<IIHHIIIiI', 0x1f3d5b79, 32, 0, 23, 1376122, 902, 0, -5, 0))
PRIVATE_BATCH=ROOT/'fixtures/sysmon-three-snapshot-large-20261106.json'

class HeaderTests(unittest.TestCase):
    def header(self,*,size=1376122,code=-5,index=0,count=23):
        raw=synthetic_header()
        struct.pack_into('<HHI',raw,8,index,count,size);struct.pack_into('<i',raw,24,code)
        return raw

    def check(self,raw,*,bound=True,legacy=False,buffered=0,assemblies=0):
        async def run():
            from pymobiledevice3.dtx.connection import DTXConnection
            from pymobiledevice3.dtx.channel import DTXChannel
            with guarded_sdk() as (bindings,state):
                bindings=types.SimpleNamespace(**bindings)
                writer=Mock();writer.wait_closed=AsyncMock();writer.get_extra_info.return_value=None
                connection=DTXConnection(asyncio.StreamReader(),writer);connection._handshake_done.set_result(None)
                for code,identifier in [(5,'sysmontap'),(6,'activitytracetap'),(7,'graphics.opengl'),(3,'deviceinfo')]:
                    connection._channels[code]=DTXChannel(code,'com.apple.instruments.server.services.'+identifier,connection)
                connection._channels[8]=DTXChannel(8,'com.apple.xcode.debug-gauge-data-providers.NetworkStatistics',connection)
                configure_wire(types.SimpleNamespace(budget=state),request()['continuous'],connection=connection if bound else None)
                if legacy:
                    state.transport_profile='legacy';state.capacity=BOUNDED_CAPACITY;configure_dtx_capacity(bindings,state)
                connection._fragmenters={i:None for i in range(assemblies)};connection._total_buffered=buffered
                reads=[];original=connection._reader.readexactly
                async def read(n):reads.append(n);return await original(n)
                connection._reader.readexactly=read;connection._reader.feed_data(raw)
                try:
                    try:fragment=await bindings.fragment.DTXFragment.read(connection._reader)
                    except TransportError:return {'rejection':state.rejection,'reads':reads,'snapshot':state.snapshot()}
                    return {'accepted_size':fragment.data_size,'reads':reads,'payload_length':len(fragment.payload),'snapshot':state.snapshot()}
                finally:
                    connection._fragmenters.clear();await connection.aclose()
        return asyncio.run(run())

    def test_actual_header_is_assembled_Sysmon_size_and_legacy_rejects_before_payload(self):
        result=self.check(self.header(),legacy=True)
        self.assertEqual(result['reads'],[32]);self.assertFalse(result['rejection']['payload_read'])
        self.assertEqual(result['rejection']['origin']['channel_role'],'sysmon')
        self.assertEqual(result['rejection']['origin']['registered_channel_code'],5)
        self.assertEqual(result['rejection']['header'],dict(magic=0x1f3d5b79,header_size=32,index=0,count=23,data_size=1376122,identifier=902,conversation_index=0,channel_code=-5,flags=0))

    def test_actual_header_allowed_only_for_bound_continuous_Sysmon(self):
        result=self.check(self.header())
        self.assertEqual(result['accepted_size'],1376122);self.assertEqual(result['payload_length'],0)
        self.assertEqual(result['reads'],[32])
        self.assertEqual(result['snapshot']['capacity']['assembly'],4*1024**2)
        self.assertEqual(result['snapshot']['capacity']['message'],1024**2)

    def test_AppFrames_metadata_graphics_and_unknown_channel_still_reject_above_one_MiB(self):
        for code in (-6,-3,-7,-8,0,-99):
            with self.subTest(code=code):
                result=self.check(self.header(code=code))
                self.assertEqual(result['reads'],[32]);self.assertEqual(result['rejection']['limits']['maximum_declared_bytes'],1024**2)

    def test_unbound_stream_does_not_receive_larger_source_budget(self):
        result=self.check(self.header(),bound=False)
        self.assertFalse(result['rejection']['origin']['registry_bound'])
        self.assertEqual(result['rejection']['limits']['maximum_declared_bytes'],1024**2)

    def test_Sysmon_above_two_MiB_and_fragment_above_128KiB_reject_before_body(self):
        for raw,limit in [(self.header(size=2*1024**2+1),2*1024**2),
                          (self.header(size=128*1024+1,index=1),128*1024)]:
            result=self.check(raw);self.assertEqual(result['reads'],[32])
            self.assertEqual(result['rejection']['limits']['maximum_declared_bytes'],limit)

    def test_aggregate_bytes_and_assembly_count_remain_bounded_before_allocation(self):
        for buffered,count,key in [(3*1024**2,2,'assembly_bytes_above_limit'),(64,4,'assembly_count_above_limit')]:
            result=self.check(self.header(),buffered=buffered,assemblies=count)
            self.assertEqual(result['reads'],[32]);self.assertEqual(result['rejection']['gate'],'dtx_assembly_budget')
            self.assertEqual(result['rejection']['failed_check'],key)
            self.assertEqual(result['rejection']['assembly']['aggregate_byte_limit'],4*1024**2)


@unittest.skipUnless(PRIVATE_BATCH.is_file(), 'requires local device snapshot fixture')
class InterleavedSDKTests(unittest.TestCase):
    def scenario(self,mode,*,save_evidence=False):
        async def run():
            from pymobiledevice3.dtx.message import DTXMessage,DTXMessageType
            from pymobiledevice3.dtx.fragment import DTXFragment
            FIXTURE=json.loads(PRIVATE_BATCH.read_bytes())
            pid=FIXTURE['pid'];initial=base64.b64decode(FIXTURE['initial_DATA_base64']);batch=base64.b64decode(FIXTURE['batch_DATA_base64'])
            app=op(5)*(1048500//len(op(5)));sizes={};ready=asyncio.Event()
            class Dvt(DynamicDvt):
                def __init__(self):super().__init__(b'');self.app_code=None
                def parts(self,code,payload):
                    self.counter+=1;identifier=10000+self.counter
                    message=DTXMessage(type=DTXMessageType.DATA,identifier=identifier,channel_code=-code)
                    message.payload_data=memoryview(payload);raw=b''.join(message.chunks());sizes[code]=len(raw)
                    pieces=[raw[i:i+96*1024] for i in range(0,len(raw),96*1024)]
                    frames=[b''.join(DTXFragment(index=0,count=len(pieces)+1,data_size=len(raw),identifier=identifier,channel_code=-code).chunks())]
                    frames.extend(b''.join(DTXFragment(index=i,count=len(pieces)+1,data_size=len(piece),identifier=identifier,
                        channel_code=-code,payload=memoryview(piece)).chunks()) for i,piece in enumerate(pieces,1))
                    return frames
                def feed(self,frames):
                    for frame in frames:self.dtx._reader.feed_data(frame)
                async def memory_on(self,code):
                    self.feed(self.parts(code,initial));await ready.wait();await asyncio.sleep(.15)
                    if mode=='oversized':
                        header=synthetic_header();struct.pack_into('<I',header,12,2*1024**2+1)
                        struct.pack_into('<i',header,24,-code);self.dtx._reader.feed_data(header);return
                    large=self.parts(code,batch);other=self.parts(self.app_code,app)
                    # Both complete messages are resident before either body:
                    # 1.36MiB Sysmon + nearly 1MiB Activity exceeds old 2MiB
                    # aggregate but is within the explicit new 4MiB bound.
                    self.feed([large[0],other[0]])
                    for index in range(1,max(len(large),len(other))):
                        if index<len(large):self.feed([large[index]])
                        if index<len(other):self.feed([other[index]])
                async def frames_on(self,code):self.app_code=code;ready.set()
                async def graphics_on(self,code):
                    for i in range(2):
                        await asyncio.sleep(.1)
                        if code not in self.dtx._channels:return
                        self.wire(code,{'CoreAnimationFramesPerSecond':60,'Device Utilization %':40,
                            'Renderer Utilization %':30,'Tiler Utilization %':10})
                async def dispatch(self,channel_code,method,args,expects_reply=True):
                    if method=='startSamplingAtTimeInterval:':
                        self.counter+=1;identifier=self.counter
                        self.dtx._pending_replies[identifier]=asyncio.get_running_loop().create_future()
                        self.rpc_reply(identifier);self.jobs.append(asyncio.create_task(self.graphics_on(channel_code)));return identifier
                    if method in ('sysmonProcessAttributes','sysmonSystemAttributes','sampleAttributes:forPIDs:'):
                        from pymobiledevice3.dtx.ns_types import NSMutableArray
                        self.counter+=1;identifier=self.counter;self.dtx._pending_replies[identifier]=asyncio.get_running_loop().create_future()
                        value=NSMutableArray(process_attrs if method=='sysmonProcessAttributes' else system_attrs)
                        if method=='sampleAttributes:forPIDs:':value={pid:{'pid':pid,'net.rx.bytes':123,'net.tx.bytes':456}}
                        self.rpc_reply(identifier,value);return identifier
                    return await super().dispatch(channel_code,method,args,expects_reply)
            with guarded_sdk() as (_,budget),tempfile.TemporaryDirectory() as directory:
                first=_decode_packet('data',initial)[0]
                process_attrs=list(first['ProcessesAttributes'])
                system_attrs=list(first['SystemAttributes'])
                self.assertTrue(system_attrs)
                dvt=Dvt();params=request();params['continuous']['duration_s']=1
                params['continuous']['storage']['segment_max_messages']=64
                config={**configuration(Path(directory)/'capture'),**params,'pid':pid};points=[]
                async def validate():return {'pid':pid,'instance_key':'real-three-snapshot-fixture'}
                try:
                    result=await run_continuous_metrics_owned(dvt,types.SimpleNamespace(budget=budget),config,
                        emit=lambda p:points.append(p) or True,validate_target=validate)
                    verified=verify_archive(config['output'],expect_complete=result['status'] in ('completed','stopped','degraded'))
                    native=[]
                    for path in sorted((Path(config['output'])/'segments/sysmon').glob('*/native-packets.jsonl')):
                        with path.open('rb') as stream:native.extend(json.loads(line) for line in stream)
                    report={'device_operations':False,'mode':mode,'result':result,'points':points,'physical':verified,
                        'wire_message_sizes':sizes,'batch_wire_bytes':len(batch)+16,'app_wire_bytes':len(app)+16,
                        'sysmon_config':next(config for config in dvt.configs.values() if 'procAttrs' in config),
                        'batch_preserved':any(decode(row['decoded_payload'])==batch for row in native if row['kind']=='data')}
                    self.assertEqual(report['sysmon_config']['procAttrs'],process_attrs)
                    self.assertEqual(report['sysmon_config']['sysAttrs'],system_attrs)
                    HERE.mkdir(exist_ok=True);(HERE/(mode+'.json')).write_text(json.dumps(report,indent=2),encoding='utf-8')
                    if save_evidence:
                        import shutil
                        destination=HERE/'evidence'/mode;destination.parent.mkdir(exist_ok=True);shutil.copytree(config['output'],destination)
                    return report
                finally:await dvt.close()
        return asyncio.run(run())

    def test_real_639_process_three_snapshot_batch_and_interleaved_Activity_are_finite_and_archived(self):
        report=self.scenario('interleaved')
        self.assertEqual(report['result']['status'],'completed',report['result']['error'])
        self.assertTrue(report['batch_preserved']);self.assertGreater(report['batch_wire_bytes'],1024**2)
        self.assertGreater(report['batch_wire_bytes']+report['app_wire_bytes'],2*1024**2)
        self.assertEqual(report['result']['sources']['sysmon']['source_observations'],4)
        self.assertEqual(report['result']['native_activity']['metrics']['error_code'],0)
        self.assertEqual(len(report['points']),report['physical']['ACKs'])
        self.assertEqual(report['result']['tail_integrity']['status'],'confirmed_drained')

    def test_shared_error_records_origin_Sysmon_separately_from_observer(self):
        report=self.scenario('oversized');error=report['result']['error']
        self.assertEqual(report['result']['status'],'failed')
        self.assertEqual(error['failure_domain'],'shared_dtx')
        self.assertEqual(error['transport_origin']['channel_role'],'sysmon')
        self.assertIn('source',error['observer_stage']);self.assertTrue(report['points'])


if __name__=='__main__':unittest.main()

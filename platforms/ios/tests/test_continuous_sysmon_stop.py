"""Actual 085614 Sysmon tail ordering with real SDK dispatch and bounded queues."""
from private_replay_refs import load_recording
import asyncio
import base64
import contextlib
import importlib.util
import json
import logging
import shutil
from pathlib import Path
import tempfile
import time
import types
import unittest
from unittest.mock import patch

from perfcollectios import continuous_capture as capture
from perfcollectios.continuous_storage import ConfirmedFile
from perfcollectios.continuous_verify import verify_archive
from test_activity_stop_tail import guarded_sdk
from test_continuous_sdk import MultiDvt,SYSTEM_ATTRS
from test_continuous_storage import request
from long_activity_fixture import configuration

ROOT=Path(__file__).resolve().parents[1];HERE=ROOT/'docs-local/ios-sysmon-stop-fence-20261106'
FIXTURE=load_recording(ROOT/'fixtures/sysmon-stop-tail-20261106.json');PID=FIXTURE['selected_pid']

def load_old(name):
    path=HERE/'baseline'/(name+'.py');spec=importlib.util.spec_from_file_location('perfcollectios._old_stop_'+name,path)
    module=importlib.util.module_from_spec(spec)
    import sys
    sys.modules[spec.name]=module;spec.loader.exec_module(module);return module


class SysmonStopTests(unittest.TestCase):
    def scenario(self,mode,*,save_evidence=False):
        async def run():
            from bpylist2 import archiver
            from pymobiledevice3.dtx.message import DTXMessage,DTXMessageType
            from pymobiledevice3.dtx.fragment import DTXFragment
            initial=base64.b64decode(FIXTURE['initial_DATA_base64'])
            tail=[(item['type'],archiver.archive(item['payload']) if item['type']=='data' else item['payload']) for item in FIXTURE['events']]
            order=[];warnings=[];cancelled=asyncio.Event();tail_sent=asyncio.Event()
            code_used=None
            class Log(logging.Handler):
                def emit(self,record):
                    if 'No channel registered' in record.msg:
                        message=record.args[1]
                        warnings.append({'dropped':True,'channel':record.args[0],'identifier':message.identifier,'type':message.type.name})
                    else:warnings.append({'kind':str(record.msg)[:160],'channel':record.args[0] if record.args and type(record.args[0]) is int else None})
            class Dvt(MultiDvt):
                def __init__(self):
                    super().__init__(count=3,interval=.15)
                    for row in [*self.data.rows,self.data.metadata]:
                        proc=row['values'][row['columns'].index('process')];proc[0]=PID.to_bytes(len(proc[0]),'little')
                def framed(self,code,payload,data=False):
                    self.counter+=1
                    message=DTXMessage(type=DTXMessageType.DATA if data else DTXMessageType.OBJECT,
                        identifier=10000+self.counter,channel_code=-code)
                    if data:message.payload_data=memoryview(payload)
                    else:message.payload=payload
                    raw=b''.join(message.chunks());parts=[raw[i:i+96*1024] for i in range(0,len(raw),96*1024)]
                    if len(parts)==1:
                        self.dtx._reader.feed_data(b''.join(DTXFragment(index=0,count=1,data_size=len(raw),
                            identifier=message.identifier,channel_code=-code,payload=memoryview(raw)).chunks()))
                    else:
                        self.dtx._reader.feed_data(b''.join(DTXFragment(index=0,count=len(parts)+1,data_size=len(raw),
                            identifier=message.identifier,channel_code=-code).chunks()))
                        for i,part in enumerate(parts,1):
                            self.dtx._reader.feed_data(b''.join(DTXFragment(index=i,count=len(parts)+1,data_size=len(part),
                                identifier=message.identifier,channel_code=-code,payload=memoryview(part)).chunks()))
                async def memory_on(self,code):
                    nonlocal code_used
                    code_used=code;self.framed(code,{'k':0});self.framed(code,initial,True)
                async def tail(self,wait_cancel=False):
                    if wait_cancel:await cancelled.wait()
                    await asyncio.sleep(.025)
                    for kind,payload in tail:
                        order.append('tail_DATA' if kind=='data' else 'tail_control_'+str(payload['k']))
                        self.framed(code_used,payload,kind=='data')
                    tail_sent.set()
                async def dispatch(self,channel_code,method,args,expects_reply=True):
                    is_sysmon=channel_code==code_used and code_used is not None
                    if method in ('sysmonProcessAttributes','sysmonSystemAttributes'):
                        from pymobiledevice3.dtx.ns_types import NSMutableArray
                        self.counter+=1;identifier=self.counter
                        self.dtx._pending_replies[identifier]=asyncio.get_running_loop().create_future()
                        self.rpc_reply(identifier,NSMutableArray(FIXTURE['attributes'] if method=='sysmonProcessAttributes' else SYSTEM_ATTRS));return identifier
                    if method=='sampleAttributes:forPIDs:':
                        self.counter+=1;identifier=self.counter
                        self.dtx._pending_replies[identifier]=asyncio.get_running_loop().create_future()
                        self.rpc_reply(identifier,{PID:{'pid':PID,'net.rx.bytes':123,'net.tx.bytes':456}});return identifier
                    if method=='stopSamplingForPIDs:':
                        self.counter+=1;identifier=self.counter
                        self.dtx._pending_replies[identifier]=asyncio.get_running_loop().create_future()
                        # Keep the shared DVT alive long enough to observe late
                        # Sysmon delivery, as the actual multi-source close did.
                        async def reply():await asyncio.sleep(.18);self.rpc_reply(identifier)
                        self.jobs.append(asyncio.create_task(reply()));return identifier
                    if method=='stop' and is_sysmon:
                        self.counter+=1;identifier=self.counter
                        order.append('source_stop_request_reply_'+str(expects_reply))
                        if expects_reply:self.dtx._pending_replies[identifier]=asyncio.get_running_loop().create_future()
                        if not expects_reply:
                            self.jobs.append(asyncio.create_task(self.tail(True)))
                        elif mode=='missing_source_reply':
                            self.jobs.append(asyncio.create_task(self.tail()))
                        elif mode=='tail_after_both_replies':
                            self.rpc_reply(identifier);order.append('source_stop_reply')
                            self.jobs.append(asyncio.create_task(self.tail(True)))
                        elif mode=='tail_after_source_reply':
                            self.rpc_reply(identifier);order.append('source_stop_reply')
                            self.jobs.append(asyncio.create_task(self.tail()))
                        else:
                            async def stop_reply():
                                await self.tail();self.rpc_reply(identifier);order.append('source_stop_reply')
                            self.jobs.append(asyncio.create_task(stop_reply()))
                        return identifier
                    if method=='_channelCanceled:' and int(args[0])==code_used:
                        self.counter+=1;identifier=self.counter
                        self.dtx._pending_replies[identifier]=asyncio.get_running_loop().create_future()
                        order.append('cancel_request')
                        async def cancel_reply():
                            if mode=='tail_after_source_reply':await tail_sent.wait()
                            self.rpc_reply(identifier);order.append('cancel_reply');cancelled.set()
                        self.jobs.append(asyncio.create_task(cancel_reply()));return identifier
                    return await super().dispatch(channel_code,method,args,expects_reply)
            fn=capture.run_continuous_metrics_owned
            if mode=='before':
                old_probe=load_old('activity_frame_probe');old_sources=load_old('continuous_sources');old_capture=load_old('continuous_capture')
                old_sources.probe=old_probe;old_capture.TapSource=old_sources.TapSource;fn=old_capture.run_continuous_metrics_owned
            original=ConfirmedFile.append
            def append(file,raw,**kwargs):
                if file.path.name=='native-packets.jsonl' and file.path.parent.parent.name=='sysmon' and file.length>1000:
                    if mode=='slow_raw_commit':time.sleep(.08)
                    if mode=='raw_write_failure':raise OSError('injected tail archive failure')
                return original(file,raw,**kwargs)
            HERE.mkdir(exist_ok=True)
            # An explicit unsettled-worker failure must be reaped by its
            # process; keep its workspace diagnostics instead of deleting
            # files still owned by the worker during TemporaryDirectory exit.
            directory_owner=(contextlib.nullcontext(tempfile.mkdtemp(prefix='failed-owned-worker-',dir=HERE))
                if mode=='raw_write_failure' else tempfile.TemporaryDirectory())
            with guarded_sdk() as (_,budget),directory_owner as directory,patch.object(ConfirmedFile,'append',append):
                dvt=Dvt();logger=dvt.dtx.logger;handler=Log();logger.addHandler(handler);previous=logger.propagate;logger.propagate=False
                params=request();params['continuous']['duration_s']=1;params['continuous']['stop_grace_s']=1
                params['continuous']['storage']['segment_max_messages']=64
                config={**configuration(Path(directory)/'capture'),**params,'pid':PID};points=[]
                async def validate():return {'pid':PID,'instance_key':'fixture-instance'}
                try:
                    result=await fn(dvt,types.SimpleNamespace(budget=budget),config,emit=lambda p:points.append(p) or True,validate_target=validate)
                    native=[]
                    for path in sorted((Path(config['output'])/'segments/sysmon').glob('*/native-packets.jsonl')):
                        with path.open('rb') as stream:native.extend(json.loads(line) for line in stream)
                    verified=verify_archive(config['output'],expect_complete=result['status'] in ('completed','stopped','degraded'))
                    report={'device_operations':False,'mode':mode,'result':result,'points':points,
                        'sysmon_packets':native,'wire_order':order,'SDK_warnings':warnings,'sysmon_channel':code_used,'physical':verified}
                    HERE.mkdir(exist_ok=True);(HERE/(mode+'.json')).write_text(json.dumps(report,indent=2),encoding='utf-8')
                    if save_evidence:
                        destination=HERE/'evidence'/mode;destination.parent.mkdir(exist_ok=True)
                        shutil.copytree(config['output'],destination)
                    return report
                finally:await dvt.close();logger.removeHandler(handler);logger.propagate=previous
        return asyncio.run(run())

    def good(self,report):
        result=report['result'];self.assertEqual(result['status'],'completed',result['error'])
        self.assertEqual(result['tail_integrity']['status'],'confirmed_drained')
        self.assertFalse([event for event in report['SDK_warnings'] if event.get('dropped')])
        self.assertFalse([event for event in report['SDK_warnings'] if event.get('channel')==report['sysmon_channel']])
        self.assertEqual(len(report['points']),result['delivery']['locally_confirmed_ACKs'])
        state=result['sources']['sysmon'];self.assertEqual(state['source_messages_received'],state['source_messages_fully_derived'])
        self.assertEqual(state['source_observations'],2)
        self.assertTrue(state['termination']['integrity']['source_stop_reply_observed'])
        self.assertLess(report['wire_order'].index('source_stop_reply'),report['wire_order'].index('cancel_request'))
        self.assertEqual([p['kind'] for p in report['sysmon_packets']][-4:],['data','plist','plist','plist'])
        from perfcollectios.continuous_codec import decode
        from bpylist2 import archiver
        raw=decode(report['sysmon_packets'][-4]['decoded_payload'])
        expected=archiver.archive(FIXTURE['events'][0]['payload'])
        self.assertEqual(archiver.unarchive(raw),archiver.unarchive(expected))
        controls=[decode(p['decoded_payload']) for p in report['sysmon_packets'][-3:]]
        self.assertEqual(controls,[item['payload'] for item in FIXTURE['events'][1:]])

    def test_before_control_cancel_reply_overtakes_one_way_stop_and_loses_tail(self):
        report=self.scenario('before')
        self.assertEqual(report['result']['status'],'failed')
        self.assertEqual(report['result']['error']['code'],'source_post_cancel_message')
        self.assertTrue(report['SDK_warnings']);self.assertLess(report['wire_order'].index('cancel_reply'),report['wire_order'].index('tail_DATA'))

    def test_source_stop_reply_fences_real_full_process_tail_and_controls(self):self.good(self.scenario('normal'))
    def test_data_after_source_reply_before_cancel_reply_is_still_archived(self):self.good(self.scenario('tail_after_source_reply'))
    def test_disk_commit_in_progress_during_close_keeps_owned_read_and_ACKs(self):self.good(self.scenario('slow_raw_commit'))

    def test_missing_source_reply_is_bounded_failure_with_prefix(self):
        report=self.scenario('missing_source_reply');self.assertEqual(report['result']['status'],'failed')
        self.assertEqual(report['result']['sources']['sysmon']['tail_integrity']['status'],'unknown')
        self.assertNotIn('cancel_request',report['wire_order']);self.assertTrue(report['points'])

    def test_late_data_after_both_replies_is_not_certified_complete(self):
        report=self.scenario('tail_after_both_replies');self.assertEqual(report['result']['status'],'failed')
        self.assertEqual(report['result']['error']['code'],'source_post_cancel_message')
        self.assertEqual(report['result']['sources']['sysmon']['tail_integrity']['status'],'unknown')

    def test_tail_write_failure_preserves_confirmed_points_and_fails(self):
        report=self.scenario('raw_write_failure');self.assertEqual(report['result']['status'],'failed')
        self.assertTrue(report['points']);self.assertEqual(report['result']['sources']['sysmon']['tail_integrity']['status'],'unknown')


if __name__=='__main__':unittest.main()

"""Actual 085614 Sysmon tail ordering with real SDK dispatch and bounded queues."""
from private_replay_refs import load_recording
import asyncio
import base64
from functools import partial
import importlib.util
import json
import logging
import shutil
import sys
from pathlib import Path
import tempfile
import threading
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

REPLAY_DEADLINE_S=45
STOP_GRACE_S=10
PREFIX_SOURCES={'sysmon','app_frames','graphics','network'}


def load_old(name):
    path=HERE/'baseline'/(name+'.py');spec=importlib.util.spec_from_file_location('perfcollectios._old_stop_'+name,path)
    module=importlib.util.module_from_spec(spec)
    sys.modules[spec.name]=module;spec.loader.exec_module(module);return module


class SysmonStopTests(unittest.TestCase):
    def scenario(self,mode,*,save_evidence=False):
        directory_owner=tempfile.TemporaryDirectory(prefix='sysmon-stop-replay-')
        # Let unittest report a cleanup failure separately from the replay or
        # assertion that caused it, after the event loop and fake DVT exit.
        self.addCleanup(directory_owner.cleanup)
        workers=[];files=[]
        self.addCleanup(self.close_replay_resources,workers,files)

        async def run():
            from bpylist2 import archiver
            from pymobiledevice3.dtx.message import DTXMessage,DTXMessageType
            from pymobiledevice3.dtx.fragment import DTXFragment
            initial=base64.b64decode(FIXTURE['initial_DATA_base64'])
            tail=[(item['type'],archiver.archive(item['payload']) if item['type']=='data' else item['payload']) for item in FIXTURE['events']]
            semantic_fault=mode in ('target_exit_while_stopping','bad_data_while_stopping')
            backpressure=mode in ('short_read_pause','sustained_read_pause')
            pause_evidence={}
            if backpressure:
                tail=[('plist',{'k':100+i}) for i in range(8)]+tail
            if mode=='target_exit_while_stopping':
                tail=[('data',archiver.archive({'Processes':{}}))]*3+tail[:2]
            elif mode=='bad_data_while_stopping':
                tail=[('data',b'not a Sysmon archive')]+tail[:2]
            order=[];warnings=[];cancelled=asyncio.Event();tail_sent=asyncio.Event()
            code_used=None
            loop=asyncio.get_running_loop();stop=asyncio.Event();prefix=set();input_finished=set()
            sysmon_cancel_requested=asyncio.Event();activity_fenced=asyncio.Event()
            append_injected=threading.Event()
            class Log(logging.Handler):
                def emit(self,record):
                    if 'No channel registered' in record.msg:
                        message=record.args[1]
                        warnings.append({'dropped':True,'channel':record.args[0],'identifier':message.identifier,'type':message.type.name})
                    else:warnings.append({'kind':str(record.msg)[:160],'channel':record.args[0] if record.args and type(record.args[0]) is int else None})
            class Dvt(MultiDvt):
                def __init__(self):
                    super().__init__(count=3,interval=.15)
                    # This replay stresses Sysmon close, not an unrelated
                    # Activity burst of 60,000 padding opcodes per sample.
                    self.data.packet=partial(self.data.packet,padding_noops=0)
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
                async def frames_on(self,code):
                    await super().frames_on(code)
                    input_finished.add('app_frames')
                    stop_when_ready()

                async def graphics_on(self,code):
                    await super().graphics_on(code)
                    input_finished.add('graphics')
                    stop_when_ready()

                async def tail(self,wait_cancel=False):
                    if wait_cancel:await cancelled.wait()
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
                        # Put this reply behind the Sysmon tail in the same DTX
                        # FIFO, so network teardown cannot overtake that input.
                        async def reply():
                            await tail_sent.wait()
                            self.rpc_reply(identifier)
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
                        elif mode=='foreign_cancel_ack':
                            self.rpc_reply(identifier);order.append('source_stop_reply')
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
                        order.append('cancel_request');sysmon_cancel_requested.set()
                        if mode=='cancel_future_replaced':
                            async def replace_future():
                                self.dtx._pending_replies[identifier]=loop.create_future()
                                order.append('cancel_future_replaced')
                                self.rpc_reply(identifier);order.append('cancel_reply')
                            await asyncio.create_task(replace_future())
                            return identifier
                        async def cancel_reply():
                            if mode=='foreign_cancel_ack':
                                await activity_fenced.wait()
                                await self.tail()
                            if mode=='tail_after_source_reply':await tail_sent.wait()
                            self.rpc_reply(identifier);order.append('cancel_reply')
                        self.jobs.append(asyncio.create_task(cancel_reply()));return identifier
                    if method=='_channelCanceled:' and mode=='foreign_cancel_ack':
                        channel=self.dtx._channels.get(int(args[0]))
                        if channel is not None and channel.identifier.endswith('activitytracetap'):
                            self.counter+=1;identifier=self.counter
                            self.dtx._pending_replies[identifier]=loop.create_future()
                            async def activity_reply():
                                await sysmon_cancel_requested.wait()
                                self.rpc_reply(identifier)
                            self.jobs.append(asyncio.create_task(activity_reply()))
                            return identifier
                    return await super().dispatch(channel_code,method,args,expects_reply)
            fn=capture.run_continuous_metrics_owned
            tap_source=capture.TapSource
            if mode=='before':
                old_probe=load_old('activity_frame_probe');old_sources=load_old('continuous_sources');old_capture=load_old('continuous_capture')
                old_sources.probe=old_probe;old_capture.TapSource=old_sources.TapSource;fn=old_capture.run_continuous_metrics_owned
                tap_source=old_sources.TapSource
            start_original=tap_source.start

            async def start_and_observe_close(adapter):
                await start_original(adapter)
                session=adapter.session
                trace_original=session.trace_stop
                if adapter.source=='sysmon' and backpressure:
                    read_original=session.read

                    async def pause_once():
                        if tail_sent.is_set() and not pause_evidence:
                            channel_queue=session.service._channel._queue
                            tap_queue=session.service.messages
                            async with asyncio.timeout(5):
                                while not (channel_queue.full() and tap_queue.full() and session.source_waits):
                                    await asyncio.sleep(.001)
                                pause_evidence.update(wait_cap_s=session.read_gate_wait_s,
                                    channel_slots=channel_queue.maxsize,tap_slots=tap_queue.maxsize)
                                if mode=='short_read_pause':
                                    await asyncio.sleep(.35)
                                else:
                                    while session.source_error is None:
                                        await asyncio.sleep(.001)
                        return await read_original()

                    session.read=pause_once
                if adapter.source=='sysmon' and mode=='tail_after_both_replies':
                    drain_held=True
                    pending_original=session.has_stop_tail_pending
                    session.has_stop_tail_pending=lambda: drain_held or pending_original()

                    async def release_drain():
                        nonlocal drain_held
                        await asyncio.sleep(.45)
                        order.append('release_local_drain')
                        drain_held=False

                def trace_stop(phase, **evidence):
                    trace_original(phase, **evidence)
                    if adapter.source=='app_frames' and phase=='cancel_reply_fenced':
                        if mode=='foreign_cancel_ack':
                            order.append('activity_cancel_fenced')
                            activity_fenced.set()
                        return
                    if adapter.source!='sysmon':
                        return
                    if phase=='cancel_reply_fenced':
                        order.append('sysmon_cancel_fenced')
                    if phase=='cancel_reply_returned' and mode=='tail_after_both_replies':
                        self.assertFalse(session.service._channel._closed)
                        order.append('sysmon_ack_while_open')
                        dvt.jobs.append(asyncio.create_task(release_drain()))
                        cancelled.set()
                    if phase=='owned_channel_closed':
                        self.assertTrue(session.service._channel._closed)
                        order.append('local_cancelled')
                        if mode=='before':
                            cancelled.set()

                session.trace_stop=trace_stop

            original=ConfirmedFile.append
            file_init=ConfirmedFile.__init__
            worker_init=capture.StageWorker.__init__

            def track_file(file,*args,**kwargs):
                file_init(file,*args,**kwargs)
                files.append(file)

            def track_worker(worker,*args,**kwargs):
                worker_init(worker,*args,**kwargs)
                workers.append(worker)

            def append(file,raw,**kwargs):
                if file.path.name=='native-packets.jsonl' and file.path.parent.parent.name=='sysmon' and file.length>1000:
                    if mode in ('slow_raw_commit','raw_write_failure'):
                        append_injected.set()
                    if mode=='slow_raw_commit':time.sleep(.08)
                    if mode=='raw_write_failure':raise OSError('injected tail archive failure')
                return original(file,raw,**kwargs)
            with (guarded_sdk() as (_,budget), patch.object(ConfirmedFile,'append',append),
                  patch.object(ConfirmedFile,'__init__',track_file),
                  patch.object(capture.StageWorker,'__init__',track_worker),
                  patch.object(tap_source,'start',start_and_observe_close)):
                dvt=Dvt();logger=dvt.dtx.logger;handler=Log();logger.addHandler(handler)
                original_pending=dvt.dtx._pending_replies
                previous=logger.propagate;previous_level=logger.level
                logger.propagate=False;logger.setLevel(logging.WARNING)
                params=request();params['continuous']['duration_s']=20
                params['continuous']['stop_grace_s']=STOP_GRACE_S
                params['continuous']['storage']['segment_max_messages']=64
                if semantic_fault:
                    params['continuous'].update(schema_version=2,raw_retention_bytes=4*1024**2)
                config={**configuration(Path(directory_owner.name)/'capture'),**params,'pid':PID};points=[]
                async def validate():return {'pid':PID,'instance_key':'fixture-instance'}

                def stop_when_ready():
                    if prefix==PREFIX_SOURCES and input_finished=={'app_frames','graphics'}:
                        stop.set()

                def acknowledge_prefix(source):
                    prefix.add(source)
                    stop_when_ready()

                def emit(point):
                    points.append(point)
                    loop.call_soon_threadsafe(acknowledge_prefix,point['source'])
                    return True

                try:
                    started=time.monotonic()
                    async with asyncio.timeout(REPLAY_DEADLINE_S):
                        result=await fn(dvt,types.SimpleNamespace(budget=budget),config,
                                        emit=emit,validate_target=validate,stop_event=stop)
                    self.assertIs(dvt.dtx._pending_replies,original_pending)
                    self.assertEqual(prefix,PREFIX_SOURCES,result['error'])
                    self.assertTrue(stop.is_set(),result)
                    self.assertTrue(tail_sent.is_set(),result['error'])
                    if mode in ('slow_raw_commit','raw_write_failure'):
                        self.assertTrue(append_injected.is_set(),result['error'])
                    native=[]
                    for path in sorted((Path(config['output'])/'segments/sysmon').glob('*/native-packets.jsonl')):
                        with path.open('rb') as stream:native.extend(json.loads(line) for line in stream)
                    verified=verify_archive(config['output'],expect_complete=result['status'] in ('completed','stopped','degraded'))
                    self.assertEqual(verified['ACKs'],len(points),result['error'])
                    self.assertEqual(result['delivery']['locally_confirmed_ACKs'],len(points),result['error'])
                    diagnostics=[]
                    if semantic_fault:
                        for path in sorted((Path(config['output'])/'segments/sysmon').glob('*/process-observations.jsonl')):
                            with path.open('rb') as stream:diagnostics.extend(json.loads(line) for line in stream)
                    report={'device_operations':False,'mode':mode,'result':result,'points':points,
                        'sysmon_packets':native,'wire_order':order,'SDK_warnings':warnings,'sysmon_channel':code_used,'physical':verified}
                    report['sysmon_diagnostics']=diagnostics
                    report['pause_evidence']=pause_evidence
                    report['elapsed_s']=time.monotonic()-started
                    if save_evidence:
                        destination=HERE/'evidence'/mode;destination.parent.mkdir(exist_ok=True)
                        shutil.copytree(config['output'],destination)
                        with (destination/'replay-report.json').open('x',encoding='utf-8') as out:
                            json.dump(report,out,indent=2)
                    return report
                finally:
                    replay_error=sys.exception()
                    try:
                        async with asyncio.timeout(3):
                            await dvt.close()
                    except Exception as cleanup_error:
                        if replay_error is None:
                            raise
                        replay_error.add_note(f'Fixture DVT close also failed: {cleanup_error!r}')
                    finally:
                        logger.removeHandler(handler);logger.propagate=previous;logger.setLevel(previous_level)
        return asyncio.run(run())

    def close_replay_resources(self,workers,files):
        # Production can delegate unsettled I/O to process reaping. The
        # in-process replay joins its workers before closing owned files.
        deadline=time.monotonic()+5
        for worker in workers:
            worker.close()
            for thread in worker.executor._threads:
                thread.join(max(0,deadline-time.monotonic()))
                self.assertFalse(thread.is_alive(),f'Replay worker {worker.name} did not exit')
        for file in files:
            file.close()

    def good(self,report):
        result=report['result'];self.assertEqual(result['status'],'stopped',result['error'])
        self.assertEqual(result['stop_reason'],'user_requested')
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

    def test_projection_fault_during_stop_drains_quarantined_tail(self):
        for mode,reason in (('target_exit_while_stopping','persistently missing'),
                            ('bad_data_while_stopping','Invalid native Sysmon DATA')):
            with self.subTest(mode=mode):
                report=self.scenario(mode)
                result=report['result'];state=result['sources']['sysmon']
                self.assertEqual(result['status'],'failed')
                self.assertEqual(result['error']['stage'],'sysmon.projection')
                self.assertIn(reason,result['error']['reason'])
                self.assertEqual(state['tail_integrity']['status'],'confirmed_drained')
                self.assertEqual(state['source_messages_received'],state['source_messages_archived'])
                self.assertEqual(state['source_messages_archived'],state['source_messages_fully_derived'])
                self.assertEqual(state['source_observations'],1)
                self.assertIn('local_cancelled',report['wire_order'])
                self.assertLess(report['elapsed_s'],STOP_GRACE_S)
                self.assertEqual({p['source'] for p in report['points']},PREFIX_SOURCES)
                kinds=[entry.get('kind') for entry in report['sysmon_diagnostics']]
                self.assertEqual(kinds.count('sysmon_projection_failed'),1)
                self.assertEqual(kinds.count('sysmon_tail_quarantined'),2)

    def test_before_control_cancel_reply_overtakes_one_way_stop_and_loses_tail(self):
        report=self.scenario('before')
        self.assertEqual(report['result']['status'],'failed')
        self.assertEqual(report['result']['error']['code'],'source_post_cancel_message')
        self.assertEqual(report['result']['error']['stage'],'sysmon.source')
        self.assertTrue(report['SDK_warnings'])
        order=report['wire_order']
        self.assertLess(order.index('cancel_reply'),order.index('local_cancelled'))
        self.assertLess(order.index('local_cancelled'),order.index('tail_DATA'))

    def test_source_stop_reply_fences_real_full_process_tail_and_controls(self):
        report=self.scenario('normal')
        self.good(report)
        order=report['wire_order']
        self.assertLess(order.index('tail_DATA'),order.index('source_stop_reply'))
        self.assertLess(order.index('cancel_reply'),order.index('sysmon_cancel_fenced'))

    def test_data_after_source_reply_before_cancel_reply_is_still_archived(self):
        report=self.scenario('tail_after_source_reply')
        self.good(report)
        order=report['wire_order']
        self.assertLess(order.index('source_stop_reply'),order.index('tail_DATA'))
        self.assertLess(order.index('tail_control_5'),order.index('cancel_reply'))
    def test_other_cancel_reply_cannot_fence_sysmon_while_both_closes_are_pending(self):
        report=self.scenario('foreign_cancel_ack')
        self.good(report)
        order=report['wire_order']
        self.assertLess(order.index('cancel_request'),order.index('activity_cancel_fenced'))
        self.assertLess(order.index('activity_cancel_fenced'),order.index('tail_DATA'))
        self.assertLess(order.index('tail_DATA'),order.index('sysmon_cancel_fenced'))

    def test_disk_commit_in_progress_during_close_keeps_owned_read_and_ACKs(self):self.good(self.scenario('slow_raw_commit'))

    def test_short_backpressure_drains_all_tail_and_persists_acks(self):
        from perfcollectios.continuous_codec import decode
        report=self.scenario('short_read_pause')
        self.good(report)
        self.assertEqual(report['pause_evidence'],{'wait_cap_s':2,'channel_slots':2,'tap_slots':2})
        controls=[decode(p['decoded_payload']) for p in report['sysmon_packets'] if p['kind']=='plist']
        self.assertEqual([p['k'] for p in controls if 100<=p['k']<108],list(range(100,108)))
        self.assertIsNone(report['result']['wire_budget']['budget_error'])

    def test_sustained_backpressure_fails_at_formal_gate_and_preserves_acked_prefix(self):
        report=self.scenario('sustained_read_pause')
        result=report['result']
        self.assertEqual(report['pause_evidence'],{'wait_cap_s':2,'channel_slots':2,'tap_slots':2})
        self.assertEqual(result['status'],'failed',result['error'])
        state=result['sources']['sysmon']
        self.assertEqual(state['tail_integrity']['status'],'unknown')
        error=state['termination']['source_error']
        self.assertEqual(error['code'],'source_backpressure_timeout')
        self.assertGreaterEqual(error['backpressure_diagnostic']['wait_elapsed_ns'],2_000_000_000)
        self.assertIsNone(result['wire_budget']['budget_error'])
        self.assertEqual({p['source'] for p in report['points']},PREFIX_SOURCES)

    def test_missing_source_reply_is_bounded_failure_with_prefix(self):
        report=self.scenario('missing_source_reply');self.assertEqual(report['result']['status'],'failed')
        self.assertEqual(report['result']['sources']['sysmon']['tail_integrity']['status'],'unknown')
        self.assertEqual(report['result']['error']['type'],'TimeoutError')
        self.assertIn(report['result']['error']['stage'],('sysmon.close','stop_grace'))
        self.assertIn('source_stop_request_reply_True',report['wire_order'])
        self.assertNotIn('source_stop_reply',report['wire_order'])
        self.assertNotIn('cancel_request',report['wire_order']);self.assertTrue(report['points'])

    def test_late_data_after_both_replies_is_not_certified_complete(self):
        report=self.scenario('tail_after_both_replies')
        result=report['result'];self.assertEqual(result['status'],'failed',result['error'])
        error=result['error']
        self.assertEqual((error['stage'],error['code']),('sysmon.source','source_post_cancel_message'))
        self.assertIs(error['owned_queue_snapshot']['channel_closed'],False)
        order=report['wire_order']
        self.assertLess(order.index('sysmon_cancel_fenced'),order.index('tail_DATA'))
        self.assertLess(order.index('tail_control_5'),order.index('release_local_drain'))
        self.assertLess(order.index('release_local_drain'),order.index('local_cancelled'))
        self.assertEqual(result['sources']['sysmon']['tail_integrity']['status'],'unknown')
        self.assertEqual(result['sources']['sysmon']['source_observations'],1)
        self.assertEqual([packet['kind'] for packet in report['sysmon_packets']],['plist','data'])
        self.assertFalse([event for event in result['wire_budget']['events'] if event['kind']=='reader_exception'])

    def test_cancel_rpc_return_without_the_original_future_cannot_certify_drain(self):
        report=self.scenario('cancel_future_replaced')
        result=report['result'];self.assertEqual(result['status'],'failed',result['error'])
        error=result['error']
        self.assertEqual((error['stage'],error['code']),('sysmon.source','source_cancel_reply_unconfirmed'))
        self.assertEqual(result['sources']['sysmon']['tail_integrity']['status'],'unknown')
        order=report['wire_order']
        self.assertLess(order.index('cancel_future_replaced'),order.index('cancel_reply'))
        self.assertNotIn('sysmon_cancel_fenced',order)
        self.assertTrue(report['points'])

    def test_tail_write_failure_preserves_confirmed_points_and_fails(self):
        report=self.scenario('raw_write_failure');self.assertEqual(report['result']['status'],'failed')
        error=report['result']['error']
        self.assertEqual((error['stage'],error['type'],error['reason']),
                         ('sysmon.receive','OSError','injected tail archive failure'))
        self.assertTrue(report['points']);self.assertEqual(report['result']['sources']['sysmon']['tail_integrity']['status'],'unknown')


if __name__=='__main__':unittest.main()

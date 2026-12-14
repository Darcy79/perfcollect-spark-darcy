"""Real pinned SDK allocator/read pump, four services, no physical transport."""
import asyncio
import importlib.util
import json
import os
from pathlib import Path
import tempfile
import time
import types
import unittest

from perfcollectios.continuous_capture import run_continuous_metrics_owned
from perfcollectios.continuous_contract import PROJECTION_REF_ENCODING
from perfcollectios.continuous_storage import ConfirmedFile
from unittest.mock import patch
from test_continuous_storage import request,target
from test_activity_stop_tail import guarded_sdk
from test_app_sync_startup import DynamicDvt
from long_activity_fixture import ContinuousData,configuration,binding
from test_native_activity_realtime import notice

ATTRS=['pid','uniqueID','cpuUsage','physFootprint','memResidentSize','diskBytesRead','diskBytesWritten']
SYSTEM_ATTRS=['__vmSwapUsage','threadCount','vmInactiveCount','diskReadOps','diskBytesWritten',
    'physMemSize','vmActiveCount','vmFreeCount','vmPageIns','vmPurgeableCount','vmIntPageCount',
    'vmDecompressions','vmCompressorPageCount','vmReactivations','vmZeroFillCount','vmCowFaults',
    'netBytesOut','diskWriteOps','vmLookups','vmSwapOuts','vmSize','vmPageOuts','vmHits','vmSwapIns',
    'diskBytesRead','vmThrottledCount','vmCompressions','netPacketsOut','vmWireCount','netBytesIn',
    'vmFaults','vmPurges','vmTotalUncompPagesInComp','vmSpeculativeCount','vmUsedCount','netPacketsIn',
    'vmExtPageCount']


class MultiDvt(DynamicDvt):
    def __init__(self,*,count=4,interval=.2,no_instance=False,exit_at=None,reuse_at=None):
        super().__init__(b'');self.data=ContinuousData();self.count=count;self.interval=interval;self.net_samples=0
        self.no_instance=no_instance;self.exit_at=exit_at;self.reuse_at=reuse_at
    def wire(self,code,payload=None,*,reply=None,data=False):
        value=payload
        # Generated device replies follow the requested process schema.
        if type(value) is dict and type(value.get('Processes')) is dict and code in self.configs:
            requested=self.configs[code].get('procAttrs')
            if requested is not None:
                processes={}
                for pid,values in value['Processes'].items():
                    if isinstance(values,list) and len(values)==len(ATTRS):
                        raw=dict(zip(ATTRS,values))
                        values=[raw[name] for name in requested]
                    processes[pid]=values
                value={**value,'Processes':processes}
        return super().wire(code,value,reply=reply,data=data)

    async def dispatch(self,channel_code,method,args,expects_reply=True):
        code=channel_code
        from pymobiledevice3.dtx.ns_types import NSMutableArray
        if method in ('sysmonProcessAttributes','sysmonSystemAttributes','startSamplingAtTimeInterval:',
            'startSamplingForPIDs:','stopSamplingForPIDs:','sampleAttributes:forPIDs:'):
            self.counter+=1;identifier=self.counter;self.requests.append((code,method))
            if expects_reply:self.dtx._pending_replies[identifier]=asyncio.get_running_loop().create_future()
            if method=='sysmonProcessAttributes':self.rpc_reply(identifier,NSMutableArray(ATTRS))
            elif method=='sysmonSystemAttributes':self.rpc_reply(identifier,NSMutableArray(SYSTEM_ATTRS))
            elif method=='sampleAttributes:forPIDs:':
                self.net_samples+=1;self.rpc_reply(identifier,{3040:{'pid':3040,'net.rx.bytes':100*self.net_samples,'net.tx.bytes':200*self.net_samples}})
            elif method=='startSamplingAtTimeInterval:':
                self.rpc_reply(identifier);self.jobs.append(asyncio.create_task(self.graphics_on(code)))
            elif expects_reply:self.rpc_reply(identifier)
            return identifier
        return await super().dispatch(code,method,args,expects_reply)
    async def memory_on(self,code):
        self.wire(code,{'k':0})
        for i in range(self.count):
            await asyncio.sleep(self.interval)
            if code not in self.dtx._channels:return
            instance=None if self.no_instance else 1000 if self.reuse_at is not None and i>=self.reuse_at else 999
            values=dict(zip(ATTRS,[3040,instance,20+i,1000+i,2000+i,3000+i,4000+i]))
            requested=self.configs[code]['procAttrs']
            self.wire(code,{'Processes':{} if self.exit_at is not None and i>=self.exit_at else {3040:[values[key] for key in requested]},
                'StartMachAbsTime':1000+i*100,'EndMachAbsTime':1100+i*100})
    async def frames_on(self,code):
        self.wire(code,notice({'mach_continuous':1000000000000,'since1970':1793676135.,'numerator':125,'denominator':3}))
        for i in range(self.count):
            await asyncio.sleep(self.interval)
            if code not in self.dtx._channels:return
            for blob in self.data.packet(i):self.wire(code,blob,data=True)
    async def graphics_on(self,code):
        for i in range(self.count):
            await asyncio.sleep(self.interval)
            if code not in self.dtx._channels:return
            self.wire(code,{'CoreAnimationFramesPerSecond':60+i,'Device Utilization %':40,'Renderer Utilization %':30,'Tiler Utilization %':10})


class MultiSDKTests(unittest.TestCase):
    def run_case(self,*,slow=0,stop_after=2,no_instance=False,exit_at=None,reuse_at=None,adapters=None,admission=False,freshness=None,count=4,duration_s=3,schema_version=1,delivery_encoding=None):
        async def run():
            with guarded_sdk() as (_,budget),tempfile.TemporaryDirectory() as directory:
                root=Path(directory)/'capture';dvt=MultiDvt(count=count,no_instance=no_instance,exit_at=exit_at,reuse_at=reuse_at);points=[];stop=asyncio.Event()
                params=request();params['continuous']['duration_s']=duration_s
                if schema_version==2:
                    params['continuous'].update(schema_version=2,raw_retention_bytes=32*1024**2)
                if delivery_encoding is not None:
                    params['continuous']['delivery_encoding']=delivery_encoding
                if freshness:params['continuous']['freshness'].update(freshness)
                for source in ('sysmon','network','graphics'):params['continuous']['sources'][source]['interval_ms']=200
                config={**configuration(root),**params}
                admit=None
                if admission:
                    import sys
                    sys.path.insert(0,str(Path(__file__).resolve().parents[3]/'collector'))
                    try:
                        from perfcollect.adapters.ios.ios_continuous_points import PointAdmission
                        admit=PointAdmission(params,{'device_id':config['transport']['serial'],'app_id':config['app_id'],
                            'process_id':config['pid'],'target_generation':0,'process_instance':None})
                    finally:sys.path.pop(0)
                async def timer():await asyncio.sleep(stop_after);stop.set()
                def emit(point):
                    if slow:time.sleep(slow)
                    if admit:admit.admit({'seq':len(points),'point':point},lambda sample,refs:{'durable':True})
                    points.append(point);return True
                timer_task=asyncio.create_task(timer())
                try:
                    result=await run_continuous_metrics_owned(dvt,types.SimpleNamespace(budget=budget),config,
                        emit=emit,validate_target=binding,stop_event=stop,_adapters=adapters)
                    return result,points,[*dvt.requests]
                finally:
                    timer_task.cancel();await asyncio.gather(timer_task,return_exceptions=True);await dvt.close()
        return asyncio.run(run())

    def test_four_real_SDK_services_project_metrics_and_stop_cleanly(self):
        result,points,requests=self.run_case()
        self.assertEqual(result['status'],'stopped',result['error'])
        self.assertEqual({p['source'] for p in points},{'app_frames','sysmon','network','graphics'})
        self.assertTrue(all(p['sample']['source_timestamp']['clock_domain']=='host.perf_counter' for p in points))
        self.assertEqual(result['delivery']['locally_confirmed_ACKs'],len(points))
        self.assertEqual(result['native_activity']['metrics']['error_code'],0)
        for state in result['sources'].values():self.assertEqual(state['source_messages_archived'],state['source_messages_fully_derived'])
        self.assertTrue(any(method=='sampleAttributes:forPIDs:' for _,method in requests))

    def test_process_schema_ab_uses_one_sdk_discovery_and_same_stop_protocol(self):
        attrs=['cpuTotalUser','diskBytesWritten','procAge','pid','vendorExtra','physFootprint',
               'memAnon','startAbsTime','cpuTotalSystem','uniqueID','cpuUsage','memResidentSize','threadCount']
        expected=[name for name in attrs if name!='vendorExtra']
        env='PERFCOLLECT_IOS_SYSMON_PROC_ATTRS'
        configs=[]

        async def snapshots(dvt,code):
            config=dict(dvt.configs[code])
            configs.append(config)
            dvt.wire(code,{'k':0})
            for n in range(1,5):
                await asyncio.sleep(dvt.interval)
                if code not in dvt.dtx._channels:return
                fields={'pid':3040,'uniqueID':999,'startAbsTime':100,'cpuUsage':25 if n<4 else None,
                        'physFootprint':1050+n,'memResidentSize':1024+n,'memAnon':700+n,'diskBytesWritten':5,
                        'procAge':n*200_000_000,'cpuTotalUser':n*40_000_000,'cpuTotalSystem':n*10_000_000,
                        'vendorExtra':-1,'threadCount':8+n}
                dvt.wire(code,{'Processes':{3040:[fields[name] for name in config['procAttrs']]},
                    'CPUCount':6,'EnabledCPUs':6,'StartMachAbsTime':(n-1)*4_800_000,'EndMachAbsTime':n*4_800_000})

        async def frame_notice_only(dvt,code):
            dvt.wire(code,notice({'mach_continuous':1000000000000,'since1970':1793676135.,
                                  'numerator':125,'denominator':3}))

        def run(profile,version,encoding,advertised):
            with patch.dict(os.environ,{}), patch(__name__+'.ATTRS',advertised), patch.object(
                    MultiDvt,'memory_on',snapshots), patch.object(MultiDvt,'frames_on',frame_notice_only):
                if profile is None:
                    os.environ.pop(env,None)
                else:
                    os.environ[env]=profile
                result,points,calls=self.run_case(schema_version=version,delivery_encoding=encoding)
            self.assertEqual(result['status'],'stopped',result['error'])
            self.assertEqual(result['tail_integrity']['status'],'confirmed_drained')
            self.assertEqual(result['delivery']['locally_confirmed_ACKs'],len(points))
            self.assertEqual([method for _,method in calls].count('sysmonProcessAttributes'),1)
            self.assertEqual([method for _,method in calls].count('sysmonSystemAttributes'),1)
            selection=result['sources']['sysmon']['process_schema_selection']
            self.assertTrue({'sysmon','graphics','network'} <= {point['source'] for point in points})
            sysmon=[point['sample'] for point in points if point['source']=='sysmon']
            return selection,sysmon

        a, samples_a=run('full',2,PROJECTION_REF_ENCODING,attrs)
        b, samples_b=run(None,2,PROJECTION_REF_ENCODING,attrs)
        self.assertEqual(a,{'mode':'full','advertised_count':len(attrs),'selected_count':len(attrs)})
        self.assertEqual(b,{'mode':'compact','advertised_count':len(attrs),'selected_count':len(expected)})
        self.assertEqual(configs[0]['procAttrs'],attrs)
        self.assertEqual(configs[1]['procAttrs'],expected)
        self.assertEqual({key for key in configs[0] if configs[0][key]!=configs[1][key]},{'procAttrs'})
        self.assertEqual(configs[1]['sysAttrs'],SYSTEM_ATTRS)
        self.assertEqual((configs[1]['ur'],configs[1]['sampleInterval']),(200,200_000_000))
        cpu='cpu.process_percent_of_core'
        projected=lambda rows:[(sample['target']['process_instance'],sample['native_window'],
            sample['metrics'][cpu]['value'],sample['metrics'][cpu].get('measurement_method'),
            sample['metrics']['memory.resident_bytes']['value']) for sample in rows]
        self.assertEqual(projected(samples_a),projected(samples_b))
        self.assertEqual([p['metrics']['process.thread_count']['value'] for p in samples_b],[9,10,11,12])
        self.assertEqual([row[2] for row in projected(samples_b)],[None,25,25,25])
        self.assertEqual(projected(samples_b)[-1][3],'sysmon_process_counter_delta_v1')

        unknown,_=run('unknown',2,PROJECTION_REF_ENCODING,attrs)
        self.assertEqual(unknown,a)
        self.assertEqual(configs[-1]['procAttrs'],attrs)
        for version in (1,2):
            selection,_=run(None,version,None,attrs)
            self.assertEqual(selection['mode'],'full')
            self.assertEqual(configs[-1]['procAttrs'],attrs)
        unsupported=[name for name in attrs if name!='startAbsTime']
        selection,_=run(None,2,PROJECTION_REF_ENCODING,unsupported)
        self.assertEqual(selection['mode'],'full')
        self.assertEqual(selection['missing_compact_fields'],['startAbsTime'])
        self.assertEqual(configs[-1]['procAttrs'],unsupported)

    def test_slow_global_ACK_does_not_stop_other_raw_sources(self):
        result,points,_=self.run_case(slow=.15,stop_after=2)
        self.assertEqual(result['status'],'stopped',result['error'])
        self.assertGreaterEqual(result['sources']['sysmon']['source_observations'],4)
        self.assertEqual(result['delivery']['locally_confirmed_ACKs'],len(points))

    def test_public_PointAdmission_accepts_all_four_sources(self):
        result,points,_=self.run_case(admission=True)
        self.assertEqual(result['status'],'stopped',result['error'])
        self.assertEqual({p['source'] for p in points},{'app_frames','sysmon','network','graphics'})

    def test_system_cpu_pairs_mach_windows_without_delaying_other_metrics_or_stop(self):
        from perfcollectios.continuous_storage import Archive
        from perfcollectios.continuous_verify import iter_delivery_points,verify_archive
        from pymobiledevice3.dtx.ns_types import NSMutableArray
        from test_sysmon_compact import system_cpu_row

        def process(start,end):
            return {'StartMachAbsTime':start,'EndMachAbsTime':end,
                'Processes':{3040:[3040,999,25,1024,2048,3000,4000]}}

        async def snapshots(dvt,code):
            dvt.wire(code,{'k':0})
            packets=(
                NSMutableArray([process(100,200),system_cpu_row(100,200)]),
                NSMutableArray([system_cpu_row(176,276,load=20),process(200,300),
                                system_cpu_row(201,301,load=40)]),
                system_cpu_row(305,405),
                {'k':0},
                NSMutableArray([process(310,410),system_cpu_row(410,510,load=17)]),
                NSMutableArray([system_cpu_row(305,405),system_cpu_row(410,510,load=39),
                                system_cpu_row(410,510,load=60)]),
                process(410,510),
                NSMutableArray([system_cpu_row(510,610,load=44),process(510,610)]),
                NSMutableArray([process(610,710),system_cpu_row(610,710,total=80)]),
                NSMutableArray([system_cpu_row(710,810,load=45),process(710,810)]),
                NSMutableArray([system_cpu_row(810,910,load=17),system_cpu_row(810,910,load=39),process(810,910)]),
                system_cpu_row(920,1020),
            )
            for packet in packets:
                await asyncio.sleep(.15)
                dvt.wire(code,packet)

        archive_result={}
        original=Archive.final_manifest
        def finalized(archive,receipt):
            original(archive,receipt)
            archive_result['verified']=verify_archive(archive.root)
            archive_result['points']=[row['point'] for row in iter_delivery_points(archive.root)]

        with patch.object(MultiDvt,'memory_on',snapshots),patch.object(Archive,'final_manifest',finalized):
            result,points,_=self.run_case(admission=True,schema_version=2,delivery_encoding=PROJECTION_REF_ENCODING,
                                          stop_after=3,duration_s=5)
        self.assertEqual(result['status'],'stopped',result['error'])
        self.assertEqual(result['tail_integrity']['status'],'confirmed_drained')
        self.assertEqual(archive_result['verified']['ACKs'],len(points))
        self.assertEqual(archive_result['points'],points)
        self.assertEqual({p['source'] for p in points},{'app_frames','sysmon','network','graphics'})
        sysmon=[p for p in points if p['source']=='sysmon']
        cpu=[p['sample']['metrics']['cpu.system_total_pct'] for p in sysmon]
        self.assertEqual([m['value'] for m in cpu],[None,40,35,None,44,None,45,None])
        self.assertIn('warm-up',cpu[0]['reason'])
        self.assertEqual(cpu[1]['native_row_index'],2)
        self.assertIn('Conflicting',cpu[3]['reason'])
        self.assertIn('disagrees',cpu[5]['reason'])
        current,previous=sysmon[2]['evidence_refs']['observations']
        self.assertLess(previous['source_seq'],current['source_seq'])
        self.assertEqual(cpu[2]['native_ref'],previous)
        current,first,conflicting=sysmon[3]['evidence_refs']['observations']
        self.assertEqual(first,sysmon[2]['evidence_refs']['observations'][0])
        self.assertLess(first['source_seq'],conflicting['source_seq'])
        self.assertLess(conflicting['source_seq'],current['source_seq'])
        self.assertEqual((cpu[3]['native_ref'],cpu[3]['native_row_index']),(first,1))
        self.assertEqual((cpu[3]['conflicting_native_ref'],cpu[3]['conflicting_native_row_index']),(conflicting,1))
        self.assertNotIn('conflicting_native_ref',cpu[4])
        self.assertEqual(len(sysmon[4]['evidence_refs']['observations']),1)
        self.assertIn('Conflicting',cpu[7]['reason'])
        self.assertEqual(sysmon[7]['evidence_refs']['observations'],[cpu[7]['native_ref']])
        self.assertEqual(cpu[7]['native_ref'],cpu[7]['conflicting_native_ref'])
        self.assertEqual((cpu[7]['native_row_index'],cpu[7]['conflicting_native_row_index']),(0,1))
        self.assertEqual([p['sample']['metrics']['cpu.process_percent_of_core']['value'] for p in sysmon],
                         [None,25,25,25,25,25,25,25])
        self.assertTrue(all(p['sample']['metrics']['memory.phys_footprint_bytes']['value']==1024 for p in sysmon))

        with patch.object(MultiDvt,'memory_on',snapshots),patch.object(Archive,'final_manifest',finalized):
            result,points,_=self.run_case(admission=True,stop_after=3,duration_s=5)
        self.assertEqual(result['status'],'stopped',result['error'])
        self.assertEqual(archive_result['verified']['ACKs'],len(points))
        self.assertEqual(archive_result['points'],points)
        sysmon=[p for p in points if p['source']=='sysmon']
        current,first,conflicting=sysmon[3]['evidence_refs']['native']
        metric=sysmon[3]['sample']['metrics']['cpu.system_total_pct']
        self.assertIsNone(metric['value'])
        self.assertEqual(first,sysmon[2]['evidence_refs']['native'][0])
        self.assertEqual((metric['native_ref'],metric['conflicting_native_ref']),(first,conflicting))
        self.assertEqual(sysmon[4]['sample']['metrics']['cpu.system_total_pct']['value'],44)

    def test_late_system_cpu_appends_after_durable_process_ack_and_never_claims_ambiguous_window(self):
        from perfcollectios.continuous_storage import Archive,DeliveryArchive
        from perfcollectios.continuous_verify import iter_delivery_points,verify_archive
        from pymobiledevice3.dtx.ns_types import NSMutableArray
        from test_sysmon_compact import system_cpu_row

        def process(start,end):
            return {'StartMachAbsTime':start,'EndMachAbsTime':end,
                'Processes':{3040:[3040,999,25,1024,2048,3000,4000]}}

        handoff={}
        async def snapshots(dvt,code):
            handoff.update(loop=asyncio.get_running_loop(),acked=asyncio.Event())
            dvt.wire(code,{'k':0})
            await asyncio.sleep(.15)
            dvt.wire(code,NSMutableArray([process(100,200),system_cpu_row(100,200)]))
            await asyncio.sleep(.15)
            dvt.wire(code,process(200,300))
            await asyncio.wait_for(handoff['acked'].wait(),2)
            dvt.wire(code,{'k':0})
            dvt.wire(code,NSMutableArray([process(300,400),system_cpu_row(220,320,load=42),
                                          system_cpu_row(320,420,load=40)]))
            await asyncio.sleep(.15)
            dvt.wire(code,process(400,500))
            await asyncio.sleep(.15)
            dvt.wire(code,NSMutableArray([system_cpu_row(450,550,load=41),process(500,600)]))

        original_deliver=DeliveryArchive.deliver_next
        def delivered(archive):
            envelope=original_deliver(archive)
            if envelope and envelope['point']['source']=='sysmon':
                sample=envelope['point']['sample']
                if sample['native_window']['start']==200:
                    handoff['prior']=envelope['point']
                    handoff['loop'].call_soon_threadsafe(handoff['acked'].set)
            return envelope

        original_finish=Archive.final_manifest
        def finalize(archive,receipt):
            original_finish(archive,receipt)
            handoff['verified']=verify_archive(archive.root)
            handoff['replay']=[row['point'] for row in iter_delivery_points(archive.root)]

        with (patch.object(MultiDvt,'memory_on',snapshots),patch.object(DeliveryArchive,'deliver_next',delivered),
              patch.object(Archive,'final_manifest',finalize)):
            result,points,_=self.run_case(admission=True,schema_version=2,delivery_encoding=PROJECTION_REF_ENCODING,
                                           stop_after=3,duration_s=5)
        self.assertEqual(result['status'],'stopped',result['error'])
        self.assertEqual(result['tail_integrity']['status'],'confirmed_drained')
        self.assertEqual(points,handoff['replay'])
        self.assertEqual(len(points),handoff['verified']['ACKs'])
        sysmon=[p for p in points if p['source']=='sysmon']
        key='cpu.system_total_pct'
        self.assertEqual([p['sample']['metrics'][key]['value'] for p in sysmon if key in p['sample']['metrics']],
                         [None,42,40,None,41])
        self.assertEqual(sysmon[1],handoff['prior'])
        self.assertNotIn(key,sysmon[1]['sample']['metrics'])
        late=sysmon[2]
        self.assertEqual(set(late['sample']['metrics']),{key})
        current,prior=late['evidence_refs']['observations']
        self.assertEqual(prior,sysmon[1]['evidence_refs']['observations'][0])
        self.assertEqual(late['sample']['metrics'][key]['matched_process_ref'],prior)
        self.assertEqual(late['sample']['metrics'][key]['native_ref'],current)
        self.assertLess(sysmon[1]['sample']['source_timestamp']['value'],late['sample']['source_timestamp']['value'])
        self.assertEqual(late['sample']['metrics'][key]['display_timestamp'],sysmon[1]['sample']['source_timestamp'])
        self.assertNotIn(key,sysmon[4]['sample']['metrics'])
        self.assertIn('No unique',sysmon[5]['sample']['metrics'][key]['reason'])
        self.assertEqual([p['sample']['metrics']['memory.phys_footprint_bytes']['value'] for p in sysmon
                          if 'memory.phys_footprint_bytes' in p['sample']['metrics']],
                         [1024]*5)

    def test_unmatched_system_cpu_is_settled_once_on_silence_and_stop(self):
        from perfcollectios.continuous_sources import TapSource
        from perfcollectios.continuous_storage import Archive,DeliveryArchive
        from perfcollectios.continuous_verify import iter_delivery_points,verify_archive
        from pymobiledevice3.dtx.ns_types import NSMutableArray
        from test_sysmon_compact import system_cpu_row

        def process(start,end):
            return {'StartMachAbsTime':start,'EndMachAbsTime':end,
                'Processes':{3040:[3040,999,25,1024,2048,3000,4000]}}

        async def snapshots(dvt,code):
            dvt.wire(code,{'k':0})
            await asyncio.sleep(.15)
            dvt.wire(code,NSMutableArray([process(100,200),system_cpu_row(100,200)]))
            await asyncio.sleep(.15)
            dvt.wire(code,process(200,300))

        original_stop=TapSource.stop_receiving
        async def stop_receiving(adapter):
            if adapter.source=='sysmon':
                channel=adapter.session.service._channel
                adapter.dvt.wire(channel.code,process(300,400))
            await original_stop(adapter)

        persisted={}
        original_finish=Archive.final_manifest
        def finalize(archive,receipt):
            original_finish(archive,receipt)
            persisted['verified']=verify_archive(archive.root,expect_complete=receipt['status']=='stopped')
            persisted['points']=[row['point'] for row in iter_delivery_points(archive.root)]

        with (patch.object(MultiDvt,'memory_on',snapshots),patch.object(TapSource,'stop_receiving',stop_receiving),
              patch.object(Archive,'final_manifest',finalize)):
            result,points,_=self.run_case(admission=True,schema_version=2,delivery_encoding=PROJECTION_REF_ENCODING)
        self.assertEqual(result['status'],'stopped',result['error'])
        self.assertEqual(persisted['points'],points)
        self.assertEqual(persisted['verified']['ACKs'],len(points))
        sysmon=[p for p in points if p['source']=='sysmon']
        key='cpu.system_total_pct'
        self.assertEqual([key in p['sample']['metrics'] for p in sysmon],[True,False,True,False,True])
        for pending,settled,reason in ((sysmon[1],sysmon[2],'deadline expired'),
                                       (sysmon[3],sysmon[4],'stopped')):
            metric=settled['sample']['metrics'][key]
            self.assertIsNone(metric['value'])
            self.assertIn(reason,metric['reason'])
            self.assertEqual(metric['matched_process_ref'],pending['evidence_refs']['observations'][0])
            self.assertEqual(metric['display_timestamp'],pending['sample']['source_timestamp'])

        dropped={}
        async def disconnect(dvt,code):
            dropped.update(loop=asyncio.get_running_loop(),acked=asyncio.Event())
            await snapshots(dvt,code)
            await asyncio.wait_for(dropped['acked'].wait(),2)
            dvt.dtx._reader.feed_eof()

        original_deliver=DeliveryArchive.deliver_next
        def delivered(archive):
            envelope=original_deliver(archive)
            if envelope and envelope['point']['source']=='sysmon':
                sample=envelope['point']['sample']
                if sample['native_window']['start']==200 and key not in sample['metrics']:
                    dropped['loop'].call_soon_threadsafe(dropped['acked'].set)
            return envelope

        with (patch.object(MultiDvt,'memory_on',disconnect),patch.object(DeliveryArchive,'deliver_next',delivered),
              patch.object(Archive,'final_manifest',finalize)):
            result,points,_=self.run_case(admission=True,schema_version=2,delivery_encoding=PROJECTION_REF_ENCODING)
        self.assertEqual(result['status'],'failed',result)
        self.assertEqual(persisted['points'],points)
        self.assertEqual(persisted['verified']['ACKs'],len(points))
        sysmon=[p for p in points if p['source']=='sysmon']
        self.assertEqual([key in p['sample']['metrics'] for p in sysmon],[True,False,True])
        metric=sysmon[-1]['sample']['metrics'][key]
        self.assertIsNone(metric['value'])
        self.assertIn('stream failed',metric['reason'])

    def test_native_network_gate_missing_does_not_fail_required_Sysmon(self):
        result,points,requests=self.run_case(no_instance=True)
        self.assertEqual(result['status'],'degraded',result['error'])
        self.assertEqual(result['sources']['network']['status'],'not_started_identity_unavailable')
        self.assertTrue(any(p['source']=='sysmon' for p in points))
        self.assertFalse(any(method=='sampleAttributes:forPIDs:' for _,method in requests))

    def test_selected_PID_exit_stops_all_sources_with_confirmed_prefix(self):
        result,points,_=self.run_case(exit_at=2,count=6)
        self.assertEqual(result['status'],'failed')
        self.assertIn('persistently missing',result['error']['reason'])
        self.assertGreater(result['sources']['sysmon']['source_messages_archived'],0)

    def test_disk_failure_keeps_first_error_and_does_not_claim_healthy(self):
        original=ConfirmedFile.append
        def failing(file,*args,**kwargs):
            if file.path.name=='native-packets.jsonl' and file.path.parent.parent.name=='sysmon' and file.length:
                raise OSError('injected disk write failure')
            return original(file,*args,**kwargs)
        with patch.object(ConfirmedFile,'append',failing):result,_,_=self.run_case()
        self.assertEqual(result['status'],'failed')
        self.assertIn('injected disk write failure',result['error']['reason'])

    def test_sustained_ACK_lag_fails_freshness_before_unbounded_backlog(self):
        result,points,_=self.run_case(slow=.15,freshness={'warn_observation_to_ack_s':.1,
            'max_observation_to_ack_s':.3,'max_oldest_pending_age_s':.3,'violation_grace_s':.1})
        self.assertEqual(result['status'],'failed')
        self.assertEqual(result['stop_reason'],'freshness_budget_exceeded')
        self.assertEqual(result['error']['stage'],'freshness')

    def test_optional_official_unsupported_is_explicit_and_required_sources_continue(self):
        from pymobiledevice3.exceptions import UnrecognizedSelectorError
        class Unsupported:
            async def start(self):raise UnrecognizedSelectorError('fixture official selector unsupported')
            async def stop_receiving(self):pass
            def cleanup(self):return {'closed':True,'source_error':None}
        result,points,_=self.run_case(adapters={'graphics':Unsupported()})
        self.assertEqual(result['status'],'degraded',result['error'])
        self.assertEqual(result['sources']['graphics']['status'],'unsupported')
        self.assertFalse(any(p['source']=='graphics' for p in points))
        self.assertTrue(any(p['source']=='sysmon' for p in points))

    def test_selected_PID_reuse_is_not_silently_rebound(self):
        result,points,_=self.run_case(reuse_at=2)
        self.assertEqual(result['status'],'failed')
        self.assertIn('instance changed',result['error']['reason'])

    def test_user_stop_reason_is_separate_from_duration_limit(self):
        result,_,_=self.run_case()
        self.assertEqual(result['stop_reason'],'user_requested')


if __name__=='__main__':unittest.main()

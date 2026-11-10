"""Real pinned SDK allocator/read pump, four services, no physical transport."""
import asyncio
import importlib.util
import json
from pathlib import Path
import tempfile
import time
import types
import unittest

from perfcollectios.continuous_capture import run_continuous_metrics_owned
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
    def run_case(self,*,slow=0,stop_after=2,no_instance=False,exit_at=None,reuse_at=None,adapters=None,admission=False,freshness=None,count=4,duration_s=3,schema_version=1):
        async def run():
            with guarded_sdk() as (_,budget),tempfile.TemporaryDirectory() as directory:
                root=Path(directory)/'capture';dvt=MultiDvt(count=count,no_instance=no_instance,exit_at=exit_at,reuse_at=reuse_at);points=[];stop=asyncio.Event()
                params=request();params['continuous']['duration_s']=duration_s
                if schema_version==2:
                    params['continuous'].update(schema_version=2,raw_retention_bytes=32*1024**2)
                if freshness:params['continuous']['freshness'].update(freshness)
                for source in ('sysmon','network','graphics'):params['continuous']['sources'][source]['interval_ms']=200
                config={**configuration(root),**params}
                admit=None
                if admission:
                    import sys
                    sys.path.insert(0,str(Path(__file__).resolve().parents[3]/'collector'))
                    try:
                        from ios_continuous_points import PointAdmission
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

    def test_slow_global_ACK_does_not_stop_other_raw_sources(self):
        result,points,_=self.run_case(slow=.15,stop_after=2)
        self.assertEqual(result['status'],'stopped',result['error'])
        self.assertGreaterEqual(result['sources']['sysmon']['source_observations'],4)
        self.assertEqual(result['delivery']['locally_confirmed_ACKs'],len(points))

    def test_public_PointAdmission_accepts_all_four_sources(self):
        result,points,_=self.run_case(admission=True)
        self.assertEqual(result['status'],'stopped',result['error'])
        self.assertEqual({p['source'] for p in points},{'app_frames','sysmon','network','graphics'})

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

"""Batch short-window metrics, recommendations, lifetimes, serial source phases."""
import asyncio
import copy
from pathlib import Path
import tempfile
import types
import unittest
from unittest.mock import AsyncMock,patch

from perfcollectios import ios_target_preparation as prep, fps_candidates as fps, activity_frame_probe as probe
from perfcollectios.capacity import capacity
from perfcollectios.dtx_budget import configure_dtx_capacity
from test_activity_stop_tail import guarded_sdk
from test_app_sync_startup import DynamicDvt
from test_app_sync_diagnostic import synthetic_two_pid_stream,config

ATTRS=['pid','physFootprint','uniqueID','startAbsTime','cpuTotalUser','cpuTotalSystem','procAge','ppid','parentUniqueID']


def catalog():
    rows=[{'pid':3040,'name':'WeChat','bundleIdentifier':'com.synthetic.xin','realAppName':'/x/WeChat.app/WeChat','startDate':{'$type':'NSDate','raw_timestamp':1.}},
          {'pid':4255,'name':'com.apple.WebKit.WebContent','realAppName':'/system/WebContent','startDate':{'$type':'NSDate','raw_timestamp':2.}},
          {'pid':99,'name':'unrelated-high-cpu','realAppName':'/system/Other','startDate':{'$type':'NSDate','raw_timestamp':3.}}]
    return fps.ProcessCatalog(rows,3040,{'file':'synthetic-discovery','sha256':'a'*64},app_id='com.synthetic.xin')


def observed(*,zero=False,restart=False,missing=False):
    c=prep.ShortWindow()
    for i in range(3):
        p={3040:[3040,1000000000,1,10,1000000000+i*(0 if zero else 100000000),0,10000000000+i*1000000000,1,0],
           4255:[4255,200000000,3 if restart and i==2 else 2,20,10000000+i*(0 if zero else 400000000),0,10000000000+i*1000000000,1,0],
           99:[99,1500000000,99,30,1000000000+i*800000000,0,10000000000+i*1000000000,1,0]}
        if missing:
            for values in p.values():values[4]=None
        c.accept({'Processes':p},ATTRS,i+1)
    return {str(pid):c.metrics(pid) for pid in c.states}


class PrepDvt(DynamicDvt):
    async def dispatch(self,channel_code,method,args,expects_reply=True):
        if method in ('sysmonProcessAttributes','sysmonSystemAttributes'):
            from pymobiledevice3.dtx.ns_types import NSMutableArray
            self.counter+=1;identifier=self.counter
            self.dtx._pending_replies[identifier]=asyncio.get_running_loop().create_future()
            self.rpc_reply(identifier,NSMutableArray(ATTRS if method=='sysmonProcessAttributes' else ['physMemSize']))
            return identifier
        return await super().dispatch(channel_code,method,args,expects_reply)

    async def memory_on(self,code):
        from pymobiledevice3.dtx.ns_types import NSMutableArray
        self.wire(code,{'k':0,'tv':65536})
        for i in range(3):
            await asyncio.sleep(.01)
            self.wire(code,NSMutableArray([{'Processes':{
                3040:NSMutableArray([3040,1000000000,1,10,1000000000+i*100000000,0,10000000000+i*1000000000,1,0]),
                4255:NSMutableArray([4255,200000000,2,20,10000000+i*400000000,0,10000000000+i*1000000000,1,0])},'Type':5}]))


class PreparationTests(unittest.TestCase):
    def test_manual_expansion_survives_128_candidate_presentation_bound(self):
        rows=[{'pid':1,'name':'WeChat','path':'/x/WeChat.app/WeChat'}]
        rows.extend({'pid':i,'name':'com.apple.WebKit.WebContent'} for i in range(2,140))
        rows.append({'pid':999,'name':'manual-other'})
        cat=fps.ProcessCatalog(rows,1,{'file':'synthetic','sha256':'a'*64},app_id='com.synthetic.xin')
        pool=prep.candidate_pool(cat,{},[999])
        self.assertEqual(len(pool),128)
        self.assertIn(999,[r['pid'] for r in pool])

    def test_CPU_delta_not_lifetime_and_different_memory_leader(self):
        result=prep.build_result(catalog(),observed(),phase={'status':'completed','finished':True},now_ns=100)
        self.assertEqual(result['recommended_pid'],4255)
        self.assertEqual(result['recommendation']['cpu_leader_pid'],4255)
        self.assertEqual(result['recommendation']['memory_leader_pid'],3040)
        self.assertTrue(result['recommendation']['CPU_memory_leaders_differ'])
        self.assertNotIn(99,[r['pid'] for r in result['candidates']])
        self.assertIn('二者不同',result['recommend_detail'])
        self.assertEqual(next(r for r in result['candidates'] if r['pid']==4255)['cpu_delta_pct'],40.)

    def test_missing_zero_and_probe_failure_do_not_default_to_first(self):
        for measurements,status in [(observed(zero=True),'completed'),(observed(missing=True),'completed'),(observed(),'failed')]:
            result=prep.build_result(catalog(),measurements,phase={'status':status,'finished':True},now_ns=100)
            self.assertIsNone(result['recommended_pid']);self.assertTrue(result['manual_selection_allowed'])
            self.assertEqual(len(result['candidates']),2)

    def test_layer_match_priority_requires_current_snapshot_reference(self):
        cat=catalog();match={'pid':3040,'native_pid_binding':True,'source_ref':{'sha256':'b'*64},'snapshot_id':cat.snapshot}
        result=prep.build_result(cat,observed(),phase={'status':'completed','finished':True},render_match=match)
        self.assertEqual(result['recommended_pid'],3040)
        match['snapshot_id']='stale'
        self.assertEqual(prep.build_result(cat,observed(),phase={'status':'completed','finished':True},render_match=match)['recommended_pid'],4255)

    def test_restart_expiry_or_wrong_app_never_silently_reselect(self):
        result=prep.build_result(catalog(),observed(restart=True),phase={'status':'completed','finished':True},now_ns=100)
        selected=next(r['selection'] for r in result['candidates'] if r['pid']==4255)
        with self.assertRaises(ValueError):prep.validate_selection(selected,catalog(),now_ns=101)
        normal=prep.build_result(catalog(),observed(),phase={'status':'completed','finished':True},now_ns=100)['candidates'][0]['selection']
        self.assertEqual(prep.validate_selection(normal,catalog(),now_ns=101)['pid'],3040)
        with self.assertRaises(ValueError):prep.validate_selection(normal,catalog(),now_ns=30_000_000_100)
        changed=catalog();changed.raw[0]['startDate']['raw_timestamp']=9.
        with self.assertRaises(ValueError):prep.validate_selection(normal,changed,now_ns=101)

    def test_tied_CPU_uses_memory_reference_but_zero_does_not(self):
        metrics=observed();metrics['3040']['cpu']=copy.deepcopy(metrics['4255']['cpu'])
        result=prep.build_result(catalog(),metrics,phase={'status':'completed','finished':True})
        self.assertEqual(result['recommended_pid'],3040)
        self.assertEqual(result['recommendation']['reason'],'cpu_tie_memory_reference')

    def test_full_SDK_one_batch_probe_finishes_cancel_before_return(self):
        async def run():
            with guarded_sdk() as (modules,budget),tempfile.TemporaryDirectory() as temp:
                dvt=PrepDvt(synthetic_two_pid_stream())
                sdk=types.SimpleNamespace(budget=budget,dtx_bindings=types.SimpleNamespace(**modules))
                def configure(profile):budget.capacity=capacity(profile);configure_dtx_capacity(sdk.dtx_bindings,budget)
                sdk.configure_capacity=configure
                from pymobiledevice3.services.dvt.instruments.sysmontap import Sysmontap
                sdk.standard_sysmon=lambda owner,interval:Sysmontap.create(owner,interval)
                try:
                    result=await prep.prepare_targets_owned(dvt,sdk,Path(temp)/'prep',app_id='com.synthetic.xin',expanded_pids=[4255])
                    self.assertEqual(result['phase']['status'],'completed',result['phase'])
                    self.assertTrue(result['phase']['finished'])
                    self.assertEqual(result['recommended_pid'],4255)
                    self.assertEqual(result['phase']['process_samples'],3)
                    self.assertFalse(any(name.endswith('activitytracetap') for _,name in dvt.allocated))
                    self.assertTrue(result['capture_requires_new_owned_dvt'])
                    self.assertEqual(budget.capacity,capacity('minimal'))
                    self.assertTrue(any(e['phase']=='cancel_reply_returned' for e in result['phase']['termination']['events']))
                    page=prep.preparation_page(result,query='synthetic-selected')
                    self.assertEqual(page['rows'][0]['pid'],4255)
                    selected=prep.select_prepared(result,4255)
                    self.assertEqual(selected['selection']['pid'],4255)
                    self.assertIn('selection',selected)
                    self.assertFalse(any(c.identifier.endswith('sysmontap') for c in dvt.dtx._channels.values()))
                    import json
                    (Path(temp)/'automatic-preparation-receipt.json').write_text(json.dumps({'device_operations':False,'result':result},ensure_ascii=False,indent=2),encoding='utf-8')
                finally:await dvt.close()
        asyncio.run(run())

    def test_FPS_entry_refuses_unfinished_preparation_without_device_IO(self):
        async def run():
            with self.assertRaises(ValueError):await prep.capture_selected_frames_owned(object(),{}, {},emit=lambda p:True,preparation_owner_closed=False)
        asyncio.run(run())

    def test_preparation_owner_closes_before_fresh_FPS_and_liveness_TTL_is_start_only(self):
        async def run():
            with guarded_sdk() as (modules,budget),tempfile.TemporaryDirectory() as temp:
                first=PrepDvt(synthetic_two_pid_stream())
                sdk=types.SimpleNamespace(budget=budget,dtx_bindings=types.SimpleNamespace(**modules))
                def configure(profile):budget.capacity=capacity(profile);configure_dtx_capacity(sdk.dtx_bindings,budget)
                sdk.configure_capacity=configure
                from pymobiledevice3.services.dvt.instruments.sysmontap import Sysmontap
                sdk.standard_sysmon=lambda owner,interval:Sysmontap.create(owner,interval)
                try:report=await prep.prepare_targets_owned(first,sdk,Path(temp)/'prep',app_id='com.synthetic.xin',expanded_pids=[4255])
                finally:await first.close()
                selection=prep.select_prepared(report,4255)['selection']
                second=DynamicDvt(synthetic_two_pid_stream());points=[]
                try:
                    result=await prep.capture_selected_frames_owned(second,config(Path(temp)/'FPS'),selection,
                        emit=lambda point:points.append(point) or True,preparation_owner_closed=True)
                    self.assertFalse(result['Sysmon_active_during_FPS'])
                    self.assertGreater(len(points),0)
                    self.assertTrue(all(point['pid']==4255 for point in points))
                    self.assertFalse(any(name.endswith('sysmontap') for _,name in second.allocated))
                    validator=prep.OwnedSelectionValidator(second,selection)
                    try:
                        initial=await validator()
                        with patch.object(prep.time,'monotonic_ns',return_value=selection['expires_monotonic_ns']+1):
                            later=await validator()
                        self.assertEqual(initial['instance_key'],later['instance_key'])
                    finally:await validator.close()
                finally:await second.close()
        asyncio.run(run())

    def test_real_reader_failure_still_returns_manual_candidates_and_closes_phase(self):
        async def run():
            with guarded_sdk() as (modules,budget),tempfile.TemporaryDirectory() as temp:
                dvt=PrepDvt(synthetic_two_pid_stream())
                async def fail(code):
                    dvt.wire(code,{'k':0,'tv':65536});await asyncio.sleep(.005);dvt.dtx._reader.feed_eof()
                dvt.memory_on=fail
                sdk=types.SimpleNamespace(budget=budget,dtx_bindings=types.SimpleNamespace(**modules))
                def configure(profile):budget.capacity=capacity(profile);configure_dtx_capacity(sdk.dtx_bindings,budget)
                sdk.configure_capacity=configure
                from pymobiledevice3.services.dvt.instruments.sysmontap import Sysmontap
                sdk.standard_sysmon=lambda owner,interval:Sysmontap.create(owner,interval)
                try:
                    result=await prep.prepare_targets_owned(dvt,sdk,Path(temp)/'prep',app_id='com.synthetic.xin')
                    self.assertTrue(result['ok']);self.assertTrue(result['phase']['finished'])
                    self.assertEqual(result['phase']['status'],'failed');self.assertIsNone(result['recommended_pid'])
                    self.assertTrue(result['manual_selection_allowed']);self.assertGreaterEqual(len(result['candidates']),1)
                    self.assertEqual(budget.capacity,capacity('minimal'))
                finally:await dvt.close()
        asyncio.run(run())


if __name__=='__main__':unittest.main()

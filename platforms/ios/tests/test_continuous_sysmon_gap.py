"""Synthetic selected-process gaps, with no private device identifiers."""
import types
import unittest
from perfcollectios.continuous_projection import Binding,Projector

ATTRS=['pid','uniqueID','startAbsTime','cpuUsage','physFootprint','procAge','cpuTotalUser','cpuTotalSystem']
class GapTests(unittest.TestCase):
    def setUp(self):
        self.records=[];self.points=[]
        source=types.SimpleNamespace(source='sysmon',archive=types.SimpleNamespace(config={'sources':{'sysmon':{'interval_ms':1000}}}))
        source.append_derived=lambda name,value,seq:self.records.append(value) or {'seq':seq}
        self.p=Projector(source,Binding({'process_id':42}),process_attrs=ATTRS,synthetic=True)
        self.p.publish=lambda metrics,*args,**kwargs:self.points.append(metrics)
    def row(self,n,*,missing=False,instance=7,start=100,cpu=25,age=None,user=None,system=None,end=None):
        self.p.sysmon({'Processes':{} if missing else {42:[42,instance,start,cpu,1024,age,user,system]},
                      'CPUCount':6,'EndMachAbsTime':end},
            {'source_seq':n,'native_ref':{'seq':n},'observed_host_perf_ns':n*1_000_000_000})
    def test_gap_preserves_the_first_valid_native_cpu(self):
        self.row(1);self.row(2);self.row(3,missing=True);self.row(4);self.row(5)
        self.assertEqual(len(self.points),4)
        self.assertEqual([x['cpu.process_percent_of_core']['value'] for x in self.points],[None,25,25,25])
        self.assertEqual(self.records[-3]['kind'],'selected_process_missing')
    def test_first_null_gap_recovery_null_and_steady_null_have_distinct_reasons(self):
        self.row(1,cpu=None);self.row(2);self.row(3,missing=True);self.row(4,cpu=None)
        self.row(5,cpu=None);self.row(6)
        points=[p['cpu.process_percent_of_core'] for p in self.points]
        self.assertEqual([p['value'] for p in points],[None,25,None,None,25])
        self.assertIn('First native CPU snapshot',points[0]['reason'])
        self.assertIn('after a selected-process gap',points[2]['reason'])
        self.assertEqual(points[2]['native_observation']['preceding_missing_selected_process_snapshots'],1)
        self.assertEqual(self.points[2]['cpu.process_percent_of_device_capacity']['reason'],points[2]['reason'])
        self.assertIn('null after warmup',points[3]['reason'])

    def counter_row(self,n,*,cpu=25,**overrides):
        values={'age':n*10**9,'user':n*200_000_000,'system':n*50_000_000,'end':n*24_000_000}
        self.row(n,cpu=cpu,**(values|overrides))

    def calibrate(self):
        for n in (1,2,3):self.counter_row(n)

    def test_one_cross_gap_average_retains_both_endpoints_and_original_null(self):
        self.calibrate()
        self.row(4,missing=True)
        self.counter_row(5,cpu=None)
        self.counter_row(6,cpu=None)
        self.counter_row(7)
        key='cpu.process_percent_of_core'
        self.assertEqual([p[key]['value'] for p in self.points],[None,25,25,25,None,25])
        recovered=self.points[3][key]
        self.assertEqual(recovered['measurement_window']['value'],2)
        self.assertIsNone(recovered['native_observation']['native_value'])
        delta=recovered['native_observation']['counter_delta']
        self.assertEqual((delta['begin_ref'],delta['end_ref']),({'seq':3},{'seq':5}))
        self.assertEqual((delta['window_ns'],delta['user_delta_ns'],delta['system_delta_ns']),
                         (2_000_000_000,400_000_000,100_000_000))
        self.assertAlmostEqual(self.points[3]['cpu.process_percent_of_device_capacity']['value'],25/6)
        stable=('unit','scope','source','source_version','statistic','window','semantic_status','scale')
        self.assertEqual([recovered[k] for k in stable],[self.points[2][key][k] for k in stable])

    def test_counter_reset_clock_regression_or_long_window_keeps_null(self):
        for override in ({'user':0},{'system':0},{'age':3_000_000_000},{'age':9_000_000_000},
                         {'end':72_000_000},{'end':120_000_000*2},{'user':60_000_000_000}):
            with self.subTest(override=override):
                self.setUp()
                self.calibrate()
                self.row(4,missing=True)
                self.counter_row(5,cpu=None,**override)
                self.assertIsNone(self.points[-1]['cpu.process_percent_of_core']['value'])

    def test_counter_disagreement_keeps_null(self):
        for n in (1,2,3):self.counter_row(n,cpu=65)
        self.row(4,missing=True)
        self.counter_row(5,cpu=None)
        self.assertIsNone(self.points[-1]['cpu.process_percent_of_core']['value'])
    def test_third_missing_stops(self):
        self.row(1);self.row(2,missing=True);self.row(3,missing=True)
        with self.assertRaisesRegex(ValueError,'persistently missing'):self.row(4,missing=True)
        self.assertEqual(len(self.points),1)
    def test_changed_unique_id_stops(self):
        self.row(1);self.row(2,missing=True)
        with self.assertRaisesRegex(ValueError,'instance changed'):self.row(3,instance=8)
    def test_changed_start_stops(self):
        self.row(1);self.row(2,missing=True)
        with self.assertRaisesRegex(ValueError,'instance changed'):self.row(3,start=101)
    def test_no_identity_cannot_resume(self):
        self.row(1,instance=None,start=None);self.row(2,missing=True)
        with self.assertRaisesRegex(ValueError,'cannot resume'):self.row(3,instance=None,start=None)
    def test_elapsed_bound_on_return(self):
        self.row(1);self.row(2,missing=True)
        with self.assertRaisesRegex(ValueError,'cannot resume'):self.row(7)
    def test_elapsed_bound_on_missing(self):
        self.row(1);self.row(2,missing=True)
        with self.assertRaisesRegex(ValueError,'persistently missing'):self.row(7,missing=True)
    def test_present_null_record_is_malformed(self):
        with self.assertRaisesRegex(ValueError,'field count'):
            self.p.sysmon({'Processes':{42:None}},{'source_seq':1})
    def test_bad_schema_still_fails(self):
        with self.assertRaisesRegex(ValueError,'schema'):
            self.p.sysmon({'Processes':[]},{'source_seq':1})
class GapSDKTests(unittest.TestCase):
    def test_missing_then_silent_stops_at_wall_clock_bound(self):
        import asyncio
        from unittest.mock import patch
        import test_continuous_sdk as sdk_tests
        async def snapshots(dvt,code):
            dvt.wire(code,{'k':0})
            await asyncio.sleep(.15)
            dvt.wire(code,{'Processes':{3040:[3040,999,20,1000,2000,3000,4000]}})
            await asyncio.sleep(.15)
            dvt.wire(code,{'Processes':{}})
        with patch.object(sdk_tests.MultiDvt,'memory_on',snapshots):
            result,points,_=sdk_tests.MultiSDKTests().run_case(duration_s=8,stop_after=7)
        self.assertEqual(result['status'],'failed')
        self.assertIn('missing duration exceeded',result['error']['reason'])
        self.assertEqual(result['delivery']['locally_confirmed_ACKs'],len(points))

    def test_four_sources_survive_one_missing_snapshot(self):
        import asyncio
        from unittest.mock import patch
        import test_continuous_sdk as sdk_tests
        async def snapshots(dvt,code):
            dvt.wire(code,{'k':0})
            for i in range(6):
                await asyncio.sleep(.15)
                if code not in dvt.dtx._channels:return
                dvt.wire(code,{'Processes':{} if i==2 else {3040:[3040,999,20+i,1000+i,2000+i,3000+i,4000+i]},
                    'StartMachAbsTime':1000+i*100,'EndMachAbsTime':1100+i*100})
        with patch.object(sdk_tests.MultiDvt,'memory_on',snapshots):
            result,points,_=sdk_tests.MultiSDKTests().run_case()
        self.assertEqual(result['status'],'stopped',result['error'])
        self.assertEqual({p['source'] for p in points},{'sysmon','app_frames','graphics','network'})
        self.assertEqual(result['delivery']['locally_confirmed_ACKs'],len(points))
        cpu=[p['sample']['metrics']['cpu.process_percent_of_core']['value'] for p in points if p['source']=='sysmon']
        self.assertEqual(cpu,[None,21,23,24,25])
        self.assertEqual(result['tail_integrity']['status'],'confirmed_drained')

    def test_counter_recovery_is_admitted_and_archived_with_the_same_ack(self):
        import asyncio
        from unittest.mock import patch
        from perfcollectios.continuous_lean import LeanArchive
        from perfcollectios.continuous_verify import iter_delivery_points,verify_archive
        import test_continuous_sdk as sdk_tests

        attrs=[*sdk_tests.ATTRS,'procAge','cpuTotalUser','cpuTotalSystem']
        async def snapshots(dvt,code):
            dvt.wire(code,{'k':0})
            for i in range(6):
                await asyncio.sleep(.25)
                n=i+1
                values=[3040,999,None if i==4 else 25,1000,2000,3000,4000,
                        n*400_000_000,n*80_000_000,n*20_000_000]
                dvt.wire(code,{'Processes':{} if i==3 else {3040:values},
                    'CPUCount':6,'EndMachAbsTime':n*9_600_000})
        finalize=LeanArchive.final_manifest
        checked={}
        def save(archive,receipt):
            finalize(archive,receipt)
            checked['archive']=verify_archive(archive.root)
            checked['points']=[e['point'] for e in iter_delivery_points(archive.root)]
        with (patch.object(sdk_tests,'ATTRS',attrs),
              patch.object(sdk_tests.MultiDvt,'memory_on',snapshots),
              patch.object(LeanArchive,'final_manifest',save)):
            result,points,_=sdk_tests.MultiSDKTests().run_case(admission=True,schema_version=2,stop_after=3.5,duration_s=6)
        self.assertEqual(result['status'],'stopped',result['error'])
        self.assertEqual(checked['points'],points)
        self.assertEqual(checked['archive']['ACKs'],len(points))
        recovered=[p for p in points if p['source']=='sysmon' and
                   p['sample']['metrics']['cpu.process_percent_of_core'].get('measurement_method')]
        self.assertEqual(len(recovered),1)
        self.assertEqual(len(recovered[0]['evidence_refs']['observations']),2)
        self.assertEqual(recovered[0]['sample']['metrics']['cpu.process_percent_of_core']['measurement_window']['value'],.8)

if __name__=='__main__':unittest.main()

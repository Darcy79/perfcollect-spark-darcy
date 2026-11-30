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
class NetworkSchedulingMarginTests(unittest.TestCase):
    def test_same_instance_within_margin_keeps_proof_but_later_does_not(self):
        for delay_ns, accepted in ((2_010_000_000, True), (2_251_000_000, False)):
            with self.subTest(delay_ns=delay_ns):
                binding=Binding({'process_id':42},network_recheck_s=2.25)
                source=types.SimpleNamespace(append_derived=lambda name,value,seq: {'seq':seq})
                instance={'pid':42,'startAbsTime':600}
                binding.update(instance,source,1)
                binding.note_sysmon_seen(900_000_000,source,1)
                binding.note_sysmon_missing(950_000_000)
                binding.update(instance,source,2)
                observed=1_000_000_000
                binding.note_sysmon_seen(observed+delay_ns,source,2)
                self.assertEqual(binding.network_identity(observed),(0,{'seq':2}) if accepted else None)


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



class NetworkGapSDKTests(unittest.IsolatedAsyncioTestCase):
    async def run_gap(self,mode,*,schema_version=2):
        import asyncio
        import json
        from pathlib import Path
        import tempfile
        from unittest.mock import patch

        from perfcollectios.continuous_capture import run_continuous_metrics_owned
        from perfcollectios.continuous_verify import iter_delivery_points,verify_archive
        from long_activity_fixture import binding,configuration
        from test_activity_stop_tail import guarded_sdk
        import test_continuous_sdk as sdk_tests
        from test_continuous_storage import request

        loop=asyncio.get_running_loop()
        baseline=asyncio.Event()
        staged=asyncio.Event()
        settled=asyncio.Event()
        next_supported=asyncio.Event()
        stop=asyncio.Event()
        pending={}
        points=[]
        attrs=[*sdk_tests.ATTRS,'startAbsTime']
        original_identity=Binding.network_identity
        def network_identity(self,observed):
            if self.sysmon_missing_since is not None and observed>=self.sysmon_missing_since and not pending:
                pending['observed']=observed
                loop.call_soon_threadsafe(staged.set)
            return original_identity(self,observed)

        async def snapshots(dvt,code):
            def emit_sysmon(start):
                dvt.wire(code,{'Processes':{} if start is None else {3040:[3040,999,25,1000,2000,3000,4000,start]}})
            dvt.wire(code,{'k':0})
            await asyncio.sleep(.1)
            emit_sysmon(100)
            await asyncio.wait_for(baseline.wait(),3)
            emit_sysmon(None)
            await asyncio.wait_for(staged.wait(),3)
            if mode=='stop':
                stop.set()
            elif mode=='reused':
                emit_sysmon(101)
            elif mode=='confirmed':
                emit_sysmon(100)
            if mode=='expired':
                await asyncio.wait_for(settled.wait(),3)
                emit_sysmon(100)

        def emit(point):
            points.append(point)
            if point['source']=='network':
                sample=point['sample'];metric=sample['metrics']['network.process_rx_bytes']
                if metric['value'] is not None:loop.call_soon_threadsafe(baseline.set)
                stamp=sample['source_timestamp']['value']
                if pending.get('observed')==stamp:
                    loop.call_soon_threadsafe(settled.set)
                elif pending and stamp>pending['observed'] and metric['value'] is not None:
                    loop.call_soon_threadsafe(next_supported.set)
            return True

        async def stop_when_ready():
            await asyncio.wait_for(settled.wait(),6)
            if mode in ('confirmed','expired'):
                await asyncio.wait_for(next_supported.wait(),3)
            stop.set()

        with guarded_sdk() as (_,budget),tempfile.TemporaryDirectory() as directory, patch.object(
                sdk_tests,'ATTRS',attrs),patch.object(sdk_tests.MultiDvt,'memory_on',snapshots),patch.object(
                Binding,'network_identity',network_identity):
            root=Path(directory)/'capture'
            params=request()
            policy=params['continuous'];policy['duration_s']=6
            policy['stop_grace_s']=4
            policy['storage']['segment_max_messages']=3
            policy['sources']['graphics'].update(enabled=False,required=False)
            if schema_version==2:
                policy.update(schema_version=2,raw_retention_bytes=4*1024**2)
            if mode=='expired':
                policy['freshness'].update(max_observation_to_ack_s=.5,max_oldest_pending_age_s=.5,
                                           warn_observation_to_ack_s=.2)
            for source in ('sysmon','network','graphics'):
                policy['sources'][source]['interval_ms']=200
            cfg={**configuration(root),**params,'app_id':'com.tencent.xin'}
            dvt=sdk_tests.MultiDvt(count=1)
            watch=asyncio.create_task(stop_when_ready())
            try:
                receipt=await run_continuous_metrics_owned(dvt,types.SimpleNamespace(budget=budget),cfg,
                    emit=emit,validate_target=binding,stop_event=stop)
                if mode!='reused':
                    self.assertEqual(receipt['status'],'stopped',receipt['error'])
                verification=verify_archive(root,expect_complete=mode!='reused')
                replay=[envelope['point'] for envelope in iter_delivery_points(root)]
                if mode=='confirmed':
                    recovered=next(p for p in replay if p['source']=='network'
                        and p['sample']['source_timestamp']['value']==pending['observed'])
                    ref=recovered['evidence_refs']['identity_gate']
                    self.assertEqual((ref['source'],ref['file']),('sysmon','target-liveness.jsonl'))
                    with (root/'segments/sysmon'/f"{ref['segment_id']:06d}"/ref['file']).open('rb') as stream:
                        stream.seek(ref['offset'])
                        proof=json.loads(stream.read(ref['length']))
                    self.assertEqual(proof['kind'],'network_identity_reconfirmed')
                    self.assertEqual(proof['native_instance']['startAbsTime'],100)
                    self.assertLessEqual(proof['missing_since_host_perf_ns'],pending['observed'])
                    self.assertGreater(proof['observed_host_perf_ns'],pending['observed'])
            finally:
                watch.cancel()
                await asyncio.gather(watch,return_exceptions=True)
                await dvt.close()
        self.assertEqual(replay,points)
        self.assertEqual(verification['ACKs'],len(points))
        self.assertEqual(receipt['delivery']['locally_confirmed_ACKs'],len(points))
        network=[p for p in points if p['source']=='network']
        self.assertEqual(list(range(len(network))),[p['sample']['source_observation_seq'] for p in network])
        self.assertEqual(sorted(p['sample']['source_timestamp']['value'] for p in network),
                         [p['sample']['source_timestamp']['value'] for p in network])
        point=next(p for p in network if p['sample']['source_timestamp']['value']==pending['observed'])
        sample=point['sample']
        attribution=sample['payload']['network_attribution']
        metric=sample['metrics']['network.process_rx_bytes']
        member=attribution['members'][0]
        self.assertEqual((attribution['scope'],attribution['coverage'],attribution['miniapp_attribution']),
                         ('wechat_main_process_only','partial','unproven'))
        if mode=='confirmed':
            self.assertEqual(receipt['status'],'stopped',receipt['error'])
            self.assertEqual((metric['value'],metric['counter_continuity']),(300,'continuous'))
            self.assertEqual(member['native_instance'],{'uniqueID':999,'startAbsTime':100})
            counter=member['counters']['net.rx.bytes']
            self.assertEqual((counter['status'],counter['delta_bytes'],counter['end_host_perf_ns']),
                             ('continuous',100,pending['observed']))
            later=network[network.index(point)+1]['sample']['payload']['network_attribution']['members'][0]
            self.assertEqual(later['counters']['net.rx.bytes']['delta_bytes'],100)
        else:
            self.assertIsNone(metric['value'])
            self.assertIsNone(member['native_instance'])
            self.assertIsNone(member['counters']['net.rx.bytes']['delta_bytes'])
            if mode=='reused':
                self.assertEqual(receipt['status'],'failed')
                self.assertIn('instance changed',receipt['error']['reason'])
            else:
                self.assertEqual(receipt['status'],'stopped',receipt['error'])
                if mode=='expired':
                    later=next(p for p in network[network.index(point)+1:]
                        if p['sample']['metrics']['network.process_rx_bytes']['value'] is not None)
                    member=later['sample']['payload']['network_attribution']['members'][0]
                    self.assertIsNone(member['counters']['net.rx.bytes']['delta_bytes'])

    async def test_lean_confirms_original_network_point_and_ack(self):
        await self.run_gap('confirmed')

    async def test_full_archive_confirms_original_network_point_and_ack(self):
        await self.run_gap('confirmed',schema_version=1)

    async def test_stop_without_confirmation_preserves_gap(self):
        await self.run_gap('stop')

    async def test_same_pid_different_start_preserves_gap(self):
        await self.run_gap('reused',schema_version=1)

    async def test_late_same_instance_does_not_retroactively_bridge_gap(self):
        await self.run_gap('expired')

if __name__=='__main__':unittest.main()

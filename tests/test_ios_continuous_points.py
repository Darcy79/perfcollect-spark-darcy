import copy
import json
from pathlib import Path
import sys
import unittest
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'collector'))
from ios_continuous_points import PointAdmission
from platform_live import LiveBatchProjection
from test_ios_continuous_contract import request


class ContinuousPointTests(unittest.TestCase):
    def setUp(self):
        self.points=json.loads((Path(__file__).parent/'fixtures/ios-continuous-points-v1.json').read_bytes())['points']
        self.request=request();self.request['continuous']['run_id']='EXAMPLE-NOT-A-RUN'
        self.admission=PointAdmission(self.request,self.points[0]['point']['sample']['target'])
        self.saved=[];self.live=LiveBatchProjection()

    def persist(self,sample,refs):
        self.saved.append((sample,refs))
        self.live.accept([sample],len(self.saved))
        return {'durable':True}

    def test_four_sources_preserve_twenty_metrics_and_publish_before_end(self):
        for point in self.points:
            self.admission.admit(point,self.persist)
            self.assertEqual(self.live.total,point['seq']+1)
        self.assertEqual(len(self.live.latest),20)
        self.assertEqual(self.live.latest['cpu.process_percent_of_core']['value'],127.5)
        self.assertEqual(self.saved[0][0]['metrics']['cpu.process_percent_of_core']['value'],None)
        self.assertNotIn('cpu.process_percent_of_core',self.saved[1][0]['metrics'])
        self.assertEqual(self.live.latest['fps']['scope'],'display')
        self.assertEqual(self.live.latest['fps.object_ea32485a2d08']['scope'],'process')

    def test_device_normalized_cpu_reaches_public_live_series(self):
        key='cpu.process_percent_of_device_capacity'
        for envelope in self.points:
            metrics=envelope['point']['sample']['metrics']
            original=metrics.get('cpu.process_percent_of_core')
            if original is not None:
                metrics[key]={**original,'value':None if original['value'] is None else original['value']/6,
                              'scale':'percent_of_device_capacity','source':'fixture.cpuUsage/CPUCount'}
            self.admission.admit(envelope,self.persist)
        self.assertEqual(self.live.latest[key]['value'],127.5/6)
        self.assertEqual(self.live.latest[key]['scope'],'process')

    def test_process_activity_scope_and_units_reach_live_samples(self):
        point=copy.deepcopy(self.points[0])
        metrics=point['point']['sample']['metrics']
        base=metrics['memory.resident_bytes']
        fields={'io.process_disk_read_bytes_per_second':(0,'bytes/s','process'),
                'io.process_disk_write_bytes_per_second':(None,'bytes/s','process'),
                'process.thread_count':(178,'count','process'),
                'cpu.system_total_pct':(45.1,'%','device')}
        for key,(value,unit,scope) in fields.items():
            metrics[key]={**base,'value':value,'unit':unit,'scope':scope,'reason':'fixture observation'}
        for key,overrides in [('cpu.system_total_pct',{'value':101}),('cpu.system_total_pct',{'scope':'process'}),
                              ('process.thread_count',{'value':1.5}),
                              ('io.process_disk_read_bytes_per_second',{'unit':'bytes'})]:
            bad=copy.deepcopy(point)
            bad['point']['sample']['metrics'][key].update(overrides)
            with self.subTest(key=key,overrides=overrides),self.assertRaises(ValueError):
                self.admission.admit(bad,self.persist)
        self.admission.admit(point,self.persist)
        for key,(value,unit,scope) in fields.items():
            self.assertEqual(self.live.latest[key]['value'],value)

    def test_compact_points_remain_live_without_rolling_raw_references(self):
        from ios_continuous_points import DERIVED_FILE
        self.request['continuous'].update(schema_version=2,raw_retention_bytes=32<<20)
        admission=PointAdmission(self.request,self.points[0]['point']['sample']['target'])
        for envelope in self.points:
            point=envelope['point'];point['format']='ios-continuous-point-v2'
            refs=point['evidence_refs']
            refs['observations']=refs.pop('native')
            for ref in refs['observations']:ref['file']='observations.jsonl'
            for ref in refs['derived']:ref['file']=DERIVED_FILE[point['source']]
            bad=copy.deepcopy(envelope)
            bad['point']['evidence_refs']['observations'][0]['file']='raw-window.bin'
            with self.assertRaises(ValueError):admission.admit(bad,self.persist)
            self.assertTrue(admission.admit(envelope,self.persist)['durable'])
            self.assertEqual(self.live.total,envelope['seq']+1)

    def test_network_before_durable_identity_is_rejected_without_advancing(self):
        point=copy.deepcopy(self.points[1]);point['seq']=0
        point['point']['sample'].update(index=0,sample_id='EXAMPLE-NOT-A-RUN:0')
        with self.assertRaisesRegex(ValueError,'durable Sysmon'):self.admission.admit(point,self.persist)
        self.assertEqual(self.admission.seq,0);self.assertEqual(self.saved,[])

    def test_process_reuse_is_rejected_even_with_same_pid(self):
        self.admission.admit(self.points[0],self.persist)
        point=copy.deepcopy(self.points[1]);point['point']['sample']['target']['process_instance']['value']=100002
        with self.assertRaisesRegex(ValueError,'instance changed'):self.admission.admit(point,self.persist)
        self.assertEqual(len(self.saved),1)

    def test_device_graphics_cannot_claim_process_scope(self):
        for point in self.points[:2]:self.admission.admit(point,self.persist)
        point=copy.deepcopy(self.points[2]);point['point']['sample']['metrics']['fps']['scope']='process'
        with self.assertRaisesRegex(ValueError,'scope/unit'):self.admission.admit(point,self.persist)
        self.assertEqual(self.admission.source_sequences['graphics'],0)

    def test_cross_source_order_is_allowed_but_per_source_clock_cannot_regress(self):
        self.admission.admit(self.points[0],self.persist)
        point=copy.deepcopy(self.points[1]);point['point']['sample']['source_timestamp']['value']=90_000_000_000
        self.admission.admit(point,self.persist)
        for point in self.points[2:4]:self.admission.admit(point,self.persist)
        point=copy.deepcopy(self.points[4]);point['point']['sample']['source_timestamp']['value']=99_000_000_000
        with self.assertRaisesRegex(ValueError,'clock'):self.admission.admit(point,self.persist)

    def test_fsync_failure_poison_prevents_ack_or_automatic_retry(self):
        def broken(sample,refs):raise OSError('injected fsync failure')
        with self.assertRaises(OSError):self.admission.admit(self.points[0],broken)
        self.assertEqual(self.admission.seq,0)
        with self.assertRaisesRegex(RuntimeError,'poisoned'):self.admission.admit(self.points[0],self.persist)
        self.assertEqual(self.saved,[])

    def test_last_duplicate_is_idempotent_but_different_content_is_rejected(self):
        self.admission.admit(self.points[0],self.persist)
        self.assertTrue(self.admission.admit(self.points[0],self.persist)['duplicate'])
        self.assertEqual(len(self.saved),1)
        point=copy.deepcopy(self.points[0]);point['point']['sample']['metrics']['memory.resident_bytes']['value']=0
        with self.assertRaises(ValueError):self.admission.admit(point,self.persist)

    def test_reference_escape_and_wrong_source_are_rejected(self):
        for field,value in (('file','../../outside'),('source','network'),('segment_id',1000000),('length',False)):
            point=copy.deepcopy(self.points[0]);point['point']['evidence_refs']['native'][0][field]=value
            with self.subTest(field=field),self.assertRaises(ValueError):self.admission.admit(point,self.persist)
        self.assertEqual(self.saved,[])

    def test_sentinels_boolean_and_nonfinite_values_are_not_plotted_as_valid(self):
        for value in (-1,True,float('nan'),float('inf'),2**1000):
            point=copy.deepcopy(self.points[0]);point['point']['sample']['metrics']['memory.resident_bytes']['value']=value
            with self.subTest(value=value),self.assertRaises(ValueError):self.admission.admit(point,self.persist)
        self.assertEqual(self.saved,[])

    def test_point_budget_counts_all_sources_not_only_fps(self):
        self.request['continuous']['limits'].update(max_windows=1,max_points=1)
        admission=PointAdmission(self.request,self.points[0]['point']['sample']['target'])
        admission.admit(self.points[0],self.persist)
        with self.assertRaisesRegex(ValueError,'limit'):admission.admit(self.points[1],self.persist)

    def test_logical_hour_has_no_old_4096_point_limit_or_growing_sequence_ledger(self):
        # Public envelopes only: this is not a native trace or wall-clock soak.
        sources=[self.points[4],self.points[1],self.points[2],self.points[3]]
        for second in range(3601):
            for template in sources:
                point=copy.deepcopy(template);sequence=self.admission.seq;sample=point['point']['sample']
                point['seq']=sequence;sample.update(sample_id='EXAMPLE-NOT-A-RUN:'+str(sequence),index=sequence,
                    source_observation_seq=second)
                sample['source_timestamp']['value']=100_000_000_000+second*1_000_000_000
                self.admission.admit(point,lambda sample,refs:{'durable':True})
        self.assertEqual(self.admission.seq,14404)
        self.assertEqual(self.admission.source_sequences,{s:3601 for s in ('app_frames','sysmon','network','graphics')})
        self.assertEqual(len(self.admission.objects),1)
        self.assertLess(len(self.admission.last_bytes),1024**2)


if __name__=='__main__':unittest.main()

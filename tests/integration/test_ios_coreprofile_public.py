"""Synthetic native windows through public admission, storage and projection."""
import copy
import csv
import io
import json
from pathlib import Path
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
from perfcollect.adapters.ios.ios_coreprofile import KEYS, UNITS, STATISTICS, SOURCE, validate_metrics
from perfcollect.adapters.ios.ios_continuous_backend import request_for
from perfcollect.adapters.ios.ios_continuous_points import PointAdmission
from platform_capture import BatchReceiver, CONTRACT, read_events
from perfcollect.capture.platform_live import LiveBatchProjection
from perfcollect.reports.platform_export import export_model, render_platform_html, render_platform_csv


def window_metrics(window, reason=None):
    values=[80,0,0,0] if window else [None]*4
    result={}
    for i,key in enumerate(KEYS):
        weighted=i in (0,3)
        result[key]=dict(value=values[i],unit=UNITS[i],scope='system_graphics',source=SOURCE,
            source_version='coreprofile-system-graphics-v1',statistic=STATISTICS[i],
            semantic_status='system_graphics_event_cadence',quality={'status':'synthetic'},
            reason=reason,native_window=window,
            view=dict(version=1,label=['系统图形事件 FPS','Jank','BigJank','Stutter'][i],
                      group='FPS',color='#123456',summary=['weighted_mean' if weighted else 'sum']))
        if window and weighted:result[key]['aggregation']={'weight':1e9}
    return result


def sample_envelope():
    fixture=json.loads((ROOT/'tests/fixtures/ios-continuous-points-v1.json').read_bytes())['points']
    envelope=copy.deepcopy(next(p for p in fixture if p['point']['source']=='app_frames'))
    point=envelope['point'];sample=point['sample'];envelope['seq']=0
    sample.update(index=0,sample_id=point['run_id']+':0',source_observation_seq=0)
    window=dict(clock_domain='kdebug_native_ticks',segment=0,begin_tick='1000000000',
                end_tick='2000000000',elapsed_ticks='1000000000',timebase_numer=1,timebase_denom=1,
                interval_count=80,classified_intervals=77,jank_count=0,big_jank_count=0,jank_elapsed_ticks='0')
    sample.update(native_window=window,metrics=window_metrics(window))
    return envelope


class CoreProfilePublicTests(unittest.TestCase):
    def test_native_window_reaches_durable_live_history_and_exports_for_both_targets(self):
        for app in ('com.synthetic.game','com.tencent.xin'):
            envelope=sample_envelope();point=envelope['point'];sample=point['sample']
            sample['target']['app_id']=app
            sample['payload']={'frame_intervals_ns': [12_500_000] * 80}
            request=request_for(point['run_id'],60,coreprofile=True)
            with tempfile.TemporaryDirectory() as directory:
                path=Path(directory)/'capture.jsonl'
                receiver=BatchReceiver(path,point['run_id'],'ios',capacity_profile=request['profile'],continuous_request=request)
                def event(seq,kind,payload):
                    return {'contract_version':CONTRACT,'session_id':point['run_id'],'platform':'ios',
                            'adapter_id':'synthetic.coreprofile','adapter_version':'1','event_seq':seq,'event':kind,'payload':payload}
                try:
                    receiver.emit(event(0,'session_info',{'selected_target':sample['target']}))
                    receiver.emit(event(1,'sample_batch',{'batch_id':'0','validation':'passed','samples':[sample],
                        'continuous_point':{k:v for k,v in point.items() if k!='sample'}|{'seq':0}}))
                    receiver.emit(event(2,'session_end',{'status':'complete','sample_count':1,'batch_count':1}))
                finally:receiver.close()
                rows=list(read_events(path));model=export_model(rows)
                self.assertEqual(model['samples'],[sample])
                live=LiveBatchProjection().accept([sample],1)
                self.assertEqual(live['platform_series'][0]['values'][KEYS[0]],80)
                self.assertEqual(live['platform_series'][0]['weights'][KEYS[0]],1e9)
                self.assertEqual(live['platform_latest'][KEYS[1]]['value'],0)
                self.assertIn('系统图形事件 FPS',render_platform_html(rows))
                records=list(csv.DictReader(io.StringIO(render_platform_csv(rows).lstrip('\ufeff'))))
                self.assertEqual(len(records),4)
                self.assertEqual(records[0]['scope'],'system_graphics')
                self.assertEqual(json.loads(records[0]['native_window'])['interval_count'],80)

    def test_rejects_fabricated_values_scope_window_and_weights(self):
        sample=sample_envelope()['point']['sample']
        for change in ({'value':60},{'scope':'process'},{'aggregation':{'weight':3}},
                       {'native_window':None},{'source':'engine'}):
            changed=copy.deepcopy(sample);changed['metrics'][KEYS[0]].update(change)
            with self.subTest(change=change),self.assertRaises(ValueError):validate_metrics(changed)
        prior=validate_metrics(sample)
        with self.assertRaises(ValueError):validate_metrics(sample,prior)
        changed=copy.deepcopy(sample);del changed['metrics'][KEYS[2]]
        with self.assertRaises(ValueError):validate_metrics(changed)

    def test_rejects_bad_intervals_and_frames_on_non_coreprofile_samples(self):
        sample = sample_envelope()['point']['sample']
        for intervals in ([12_500_000] * 79, [12_500_000] * 79 + [0],
                          [12_500_000] * 79 + [True], [1] * 80):
            with self.subTest(intervals=intervals[-2:]), self.assertRaises(ValueError):
                validate_metrics(sample | {'payload': {'frame_intervals_ns': intervals}})
        # A historical window has no interval payload.
        self.assertIsNotNone(validate_metrics(sample))
        fixture = json.loads((ROOT/'tests/fixtures/ios-continuous-points-v1.json').read_bytes())['points']
        envelope = copy.deepcopy(next(p for p in fixture if p['point']['source'] == 'sysmon'))
        point = envelope['point']
        system_sample = point['sample']
        envelope['seq'] = 0
        system_sample.update(index=0, sample_id=point['run_id']+':0', source_observation_seq=0,
                             payload={'frame_intervals_ns': [1]})
        admission = PointAdmission(request_for(point['run_id'],60,coreprofile=True), system_sample['target'])
        with self.assertRaisesRegex(ValueError, 'system graphics source'):
            admission.admit(envelope, lambda *_: {'durable': True})

    def test_unavailable_is_null_and_requires_reason(self):
        sample=sample_envelope()['point']['sample']
        sample.update(native_window=None,metrics=window_metrics(None,'no_recent_graphics_events'))
        self.assertIsNone(validate_metrics(sample))
        with self.assertRaisesRegex(ValueError, 'complete native window'):
            validate_metrics(sample | {'payload': {'frame_intervals_ns': [1]}})
        sample['metrics'][KEYS[1]]['value']=0
        with self.assertRaises(ValueError):validate_metrics(sample)

    def test_explicit_coreprofile_request_is_optional_without_weakening_legacy(self):
        from perfcollect.adapters.ios.ios_continuous_contract import validate_request
        for raw in (None,4<<20):
            request=request_for('fixture',60,raw_retention_bytes=raw,coreprofile=True)
            self.assertFalse(validate_request(request)['continuous']['sources']['app_frames']['required'])
            del request['continuous']['frame_source']
            with self.assertRaises(ValueError):validate_request(request)

    def test_failed_persistence_does_not_advance_window(self):
        envelope=sample_envelope();point=envelope['point']
        admission=PointAdmission(request_for(point['run_id'],60,coreprofile=True),point['sample']['target'])
        with self.assertRaises(RuntimeError):admission.admit(envelope,lambda *args: {'durable':False})
        self.assertIsNone(admission.coreprofile_window)


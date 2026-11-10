"""Public admission and shared presentation of a synthetic host queue window."""
import copy
import csv
import io
import json
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'collector'))
from ios_continuous_points import PointAdmission, QUEUE_REFERENCE_KEY
from platform_live import LiveBatchProjection
from platform_export import render_platform_html, render_platform_csv, export_model
from test_ios_continuous_contract import request


def metric():
    return dict(value=60, unit='fps', scope='wechat_host_queue',
                source='Activity.CAImageQueue.ImageQueueSample',
                semantic_status='reference_not_presented_fps',
                statistic='unique_samples_per_native_window_second', quality={'status':'observed_prefix'},
                view=dict(version=1, label='微信宿主队列采样 FPS（参考）', group='FPS',
                          color='#66bb6a', summary=['mean','min','max']),
                host=dict(pid=900, instance_sha256='a'*64, path='/synthetic/WeChat.app/WeChat'),
                system=dict(pid=20, instance_sha256='b'*64, path='/usr/libexec/backboardd'),
                queue=dict(id_hex='abcd', scope_hex='0102', time_mapping_seq=0, segment=0))


class QueueReferenceTests(unittest.TestCase):
    def setUp(self):
        points=json.loads((Path(__file__).parent/'fixtures/ios-continuous-points-v1.json').read_bytes())['points']
        self.envelope=copy.deepcopy(next(p for p in points if p['point']['source']=='app_frames'))
        point=self.envelope['point'];sample=point['sample']
        self.envelope['seq']=0
        sample.update(index=0,sample_id=point['run_id']+':0',source_observation_seq=0)
        sample['target']['app_id']='com.tencent.xin'
        sample['metrics']={QUEUE_REFERENCE_KEY:metric()}
        self.config=request();self.config['continuous']['run_id']=point['run_id']

    def admit(self, envelope=None):
        envelope=envelope or self.envelope
        admission=PointAdmission(self.config,envelope['point']['sample']['target'])
        saved=[]
        admission.admit(envelope,lambda sample,refs: (saved.append(sample) or {'durable':True}))
        return saved[0]

    def test_reference_reuses_live_history_and_exports_preserving_selected_cpu(self):
        sample=self.admit()
        self.assertNotEqual(sample['target']['process_id'],sample['metrics'][QUEUE_REFERENCE_KEY]['host']['pid'])
        live=LiveBatchProjection().accept([sample],1)
        self.assertEqual(live['platform_latest'][QUEUE_REFERENCE_KEY]['value'],60)
        rows=[{'event':'meta','format':'perfcollect-platform-v1'},
              {'event':'sample_batch','payload':{'samples':[sample]}},
              {'event':'session_end','payload':{'status':'complete'}}]
        self.assertEqual(export_model(rows)['samples'][0],sample)
        self.assertIn(metric()['view']['label'],render_platform_html(rows))
        record=next(csv.DictReader(io.StringIO(render_platform_csv(rows).lstrip('\ufeff'))))
        self.assertEqual((record['value'],record['scope'],record['label']),
                         ('60','wechat_host_queue',metric()['view']['label']))

    def test_reference_rejects_misleading_or_incomplete_attribution(self):
        for change in ({'semantic_status':'presented_fps'}, {'source':'engine'},
                       {'scope':'process'}, {'host':None}, {'queue':{}},
                       {'system':metric()['host']}, {'view':{**metric()['view'],'label':'FPS'}}):
            with self.subTest(change=change):
                envelope=copy.deepcopy(self.envelope)
                envelope['point']['sample']['metrics'][QUEUE_REFERENCE_KEY].update(change)
                with self.assertRaises(ValueError):self.admit(envelope)
        self.envelope['point']['sample']['target']['app_id']='com.other.app'
        with self.assertRaises(ValueError):self.admit()

    def test_missing_reference_is_not_zero_and_requires_reason(self):
        value=self.envelope['point']['sample']['metrics'][QUEUE_REFERENCE_KEY]
        value.update(value=None,queue=None,reason='ambiguous_active_queues')
        sample=self.admit()
        self.assertIsNone(sample['metrics'][QUEUE_REFERENCE_KEY]['value'])
        del value['reason']
        with self.assertRaises(ValueError):self.admit()

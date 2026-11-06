"""Public continuous lifecycle/admission; injected worker never opens a device."""
import copy
import json
from pathlib import Path
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'collector'))
from ios_continuous_backend import IOSContinuousBackend,PROFILE,PROFILES,request_for
from ios_app_frames import PROFILE as OLD_PROFILE
from platform_capture import BatchReceiver,read_events,event_capacity
from platform_live import LiveBatchProjection


class ContinuousBackendTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.root=Path(self.temp.name)
        self.points=json.loads((Path(__file__).parent/'fixtures/ios-continuous-points-v1.json').read_bytes())['points']
        self.run='EXAMPLE-NOT-A-RUN';self.stop=threading.Event();self.cancel=False;self.source_override={}
        now=time.monotonic_ns()
        self.selection={'pid':4329,'app_id':'com.synthetic.metrics','snapshot_id':'saved','name':'fixture',
            'path':'/fixture/App','prepared_monotonic_ns':now,'expires_monotonic_ns':now+30_000_000_000,
            'discovery_instance':{'uniqueID':100001},'preparation_finished':True}
        self.backend=IOSContinuousBackend(SimpleNamespace(transport=SimpleNamespace(execution='synthetic')),object,
            worker=self.worker,continuous_worker=self.worker,capture_profile=PROFILE)
        self.path=self.root/'report.jsonl';self.backend.configure_capture_output(self.path)
        self.backend.set_process_evidence_root(self.root/'prepare')
        policy=self.backend.capture_request_for_session(self.run)
        self.receiver=BatchReceiver(self.path,self.run,'ios',capacity_profile=PROFILE,continuous_request=policy)
        self.live=LiveBatchProjection();self.visible=[]

    def tearDown(self):self.receiver.close();self.temp.cleanup()

    def worker(self,root,mode,serial,app,folder,stop,**kwargs):
        if mode=='prepare':
            return {'result':{'ok':True,'snapshot_id':'saved','candidates':[{'pid':4329,
                'candidate_basis':'bundle_pid_snapshot','selection':self.selection}], 'presentation':{}}}
        self.assertEqual(kwargs['continuous_request']['continuous']['run_id'],self.run)
        counts={s:0 for s in ('app_frames','sysmon','network','graphics')}
        for entry in self.points:
            point=copy.deepcopy(entry['point']);self.assertTrue(kwargs['on_point'](point))
            counts[point['source']]+=1
            self.assertEqual(self.receiver.count,entry['seq']+1)
            self.visible.append(self.live.total)
            if self.cancel:break
        if self.cancel:stop.set()
        source={'status':'stopped' if self.cancel else 'completed','stop_reason':'user_requested' if self.cancel else 'duration_elapsed',
            'delivery':{k:sum(counts.values()) for k in ('confirmed_points','observed_ACKs','locally_confirmed_ACKs')},
            'sources':{s:{'status':'stopped','source_messages_received':n,'source_messages_archived':n,
                'tail_integrity':{'status':'confirmed_drained'},
                'source_messages_fully_derived':n,'read_handoff':{'closed':True,'maximum_read_tasks':1,
                    'unsettled':False,'retained_result':None,'delivery_failure':None}} for s,n in counts.items()},
            'native_activity':{'metrics':{'error_code':0},'protocol_resets':0,'argument_mismatches':0,
                'parameter_records_pending':0,'orphan_parameters':0},'outer_owner_audit':{'status':'closed'}}
        source.update(copy.deepcopy(self.source_override))
        for name,state in source.get('sources',{}).items():
            state['termination']=({'integrity':{'status':'local_cancel_reply_and_queues_drained',
                'source_stop_reply_required':name=='sysmon','source_stop_reply_observed':name=='sysmon'},'source_error':None}
                if name in ('app_frames','sysmon') else {'closed':True,'cancel_reply_observed':True,'source_error':None,
                    'queues':{'channel_qsize':0,'payload_pending':0,'serial_handler_active':False}})
        return {'status':'returned','public_owner_error':None,'cleanup':[{'status':'closed'}],'result':{'continuous':source}}

    def emit(self,event):
        ack=self.receiver.emit(event)
        if event['event']=='sample_batch' and not ack['duplicate']:
            self.live.accept(event['payload']['samples'],time.time())
        return ack

    def collect(self):
        with patch('ios_continuous_evidence.seal_archive',return_value={'format':'mock-only'}):
            self.backend.collect(self.run,'fixture-device','com.synthetic.metrics',self.emit,self.stop)
        self.receiver.close();return list(read_events(self.path))

    def test_five_points_are_durable_and_visible_before_worker_returns(self):
        rows=self.collect()
        self.assertEqual(self.visible,[1,2,3,4,5]);self.assertEqual(len(self.live.latest),20)
        self.assertEqual(rows[-1]['payload']['status'],'complete')
        self.assertEqual(rows[-1]['payload']['sample_count'],5)
        self.assertEqual([e['payload']['samples'][0]['index'] for e in rows if e.get('event')=='sample_batch'],list(range(5)))
        self.assertEqual(self.receiver.samples,set());self.assertEqual(self.receiver.batches,set())

    def test_optional_network_unavailable_preserves_completion_and_reason(self):
        worker=self.worker
        def degraded(*args,**kwargs):
            receipt=worker(*args,**kwargs)
            source=receipt['result']['continuous'];source['status']='degraded'
            source['sources']['network'].update(availability='unavailable',reason='selected_PID_mismatch_after_first_reply')
            return receipt
        self.backend._continuous_worker=degraded
        terminal=self.collect()[-1]['payload']
        self.assertEqual(terminal['status'],'complete')
        self.assertEqual(terminal['capability_status'],'degraded')
        self.assertIn('network: selected_PID_mismatch_after_first_reply',terminal['reason'])
        self.assertEqual(terminal['sample_count'],5)

    def test_stop_retains_prefix_without_changing_to_duration_complete(self):
        self.cancel=True;terminal=self.collect()[-1]['payload']
        self.assertEqual(terminal['status'],'cancelled');self.assertEqual(terminal['sample_count'],1)

    def test_outer_owner_pending_cannot_be_reported_as_complete(self):
        self.source_override={'outer_owner_audit':{'status':'pending'}}
        terminal=self.collect()[-1]['payload']
        self.assertEqual(terminal['status'],'failed');self.assertIn('外层资源',terminal['reason'])

    def test_shared_transport_failure_identifies_sender_and_observer(self):
        self.source_override={'error':{'code':'budget_exceeded','stage':'app_frames.source',
            'observer_stage':'app_frames.source','reason':'message too large',
            'transport_origin':{'channel_role':'sysmon'}}}
        terminal=self.collect()[-1]['payload']
        self.assertEqual(terminal['status'],'failed')
        self.assertIn('消息来源：sysmon，观察位置：app_frames.source',terminal['reason'])

    def test_unknown_pending_network_read_cannot_be_reported_as_complete(self):
        worker=self.worker
        def pending(*args,**kwargs):
            receipt=worker(*args,**kwargs)
            if args[1]=='capture':receipt['result']['continuous']['sources']['network']['read_handoff']['retained_result']={'state':'cancelled_consumption_unknown'}
            return receipt
        self.backend._continuous_worker=pending
        terminal=self.collect()[-1]['payload']
        self.assertEqual(terminal['status'],'failed');self.assertIn('network',terminal['reason'])

    def test_drained_sysmon_without_source_stop_reply_is_incomplete(self):
        worker=self.worker
        def missing(*args,**kwargs):
            receipt=worker(*args,**kwargs)
            if args[1]=='capture':
                del receipt['result']['continuous']['sources']['sysmon']['termination']['integrity']['source_stop_reply_observed']
            return receipt
        self.backend._continuous_worker=missing
        terminal=self.collect()[-1]['payload']
        self.assertEqual(terminal['status'],'failed')
        self.assertIn('Sysmon',terminal['reason'])

    def test_missing_source_and_unacknowledged_point_are_not_success(self):
        self.source_override={'delivery':{'confirmed_points':5,'observed_ACKs':4,'locally_confirmed_ACKs':4}}
        terminal=self.collect()[-1]['payload']
        self.assertEqual(terminal['status'],'failed');self.assertIn('ACK',terminal['reason'])

    def test_empty_queues_do_not_replace_tail_integrity_proof(self):
        worker=self.worker
        def unknown(*args,**kwargs):
            receipt=worker(*args,**kwargs)
            if args[1]=='capture':
                receipt['result']['continuous']['sources']['network']['tail_integrity']={'status':'unknown'}
            return receipt
        self.backend._continuous_worker=unknown
        terminal=self.collect()[-1]['payload']
        self.assertEqual(terminal['status'],'failed');self.assertIn('尾部完整性',terminal['reason'])

    def test_switching_to_old_profiles_preserves_their_original_budgets(self):
        self.assertIn(OLD_PROFILE,[p['id'] for p in self.backend.capture_profiles])
        self.backend.set_capture_profile(OLD_PROFILE)
        self.assertFalse(self.backend._continuous);self.assertEqual(self.backend.default_capture_window['duration_s'],180)
        for profile,seconds in PROFILES.items():
            self.backend.set_capture_profile(profile)
            self.assertTrue(self.backend._continuous);self.assertEqual(self.backend.default_capture_window['duration_s'],seconds)
            self.assertEqual(self.backend.capture_profile_id,profile)

    def test_unintegrated_runtime_is_rejected_before_device_discovery(self):
        from ios_app_frames import run_worker
        from unittest.mock import Mock
        self.backend._continuous_worker=run_worker
        self.backend.adapter.discover=Mock(side_effect=AssertionError('must not open device discovery'))
        with patch('ios_continuous_backend.verify_sources',side_effect=ValueError('source version mismatch')):
            with self.assertRaisesRegex(ValueError,'公共接线'):
                self.backend.devices()
        self.backend.adapter.discover.assert_not_called()

    def test_runtime_preflight_runs_again_before_target_capture(self):
        from ios_app_frames import run_worker
        self.backend._continuous_worker=run_worker
        with patch('ios_continuous_backend.verify_sources') as verify:
            self.backend.validate_target('fixture-device','com.synthetic.metrics',self.stop)
        verify.assert_called_once_with(self.backend._fps_source)

    def test_receiver_rejects_missing_or_foreign_policy_before_creating_file(self):
        for policy in (None,request_for('another-session',180)):
            target=self.root/'not-created.jsonl'
            with self.assertRaises(ValueError):BatchReceiver(target,self.run,'ios',capacity_profile=PROFILE,continuous_request=policy)
            self.assertFalse(target.exists())
        with self.assertRaises(ValueError):event_capacity('android',PROFILE)

    def test_point_admission_failure_does_not_advance_receiver(self):
        self.receiver.emit({'contract_version':'perfcollect-adapter-v0.1-draft','session_id':self.run,'platform':'ios',
            'adapter_id':'fixture','adapter_version':'1','event_seq':0,'event':'session_info',
            'payload':{'selected_target':self.points[0]['point']['sample']['target']}})
        bad=copy.deepcopy(self.points[0]['point']);bad['sample']['index']=1
        event={'contract_version':'perfcollect-adapter-v0.1-draft','session_id':self.run,'platform':'ios',
            'adapter_id':'fixture','adapter_version':'1','event_seq':1,'event':'sample_batch',
            'payload':{'batch_id':'0','validation':'passed','samples':[bad['sample']],
                'continuous_point':{k:v for k,v in bad.items() if k!='sample'}|{'seq':0}}}
        with self.assertRaises(ValueError):self.receiver.emit(event)
        self.assertEqual(self.receiver.seq,1);self.assertEqual(self.receiver.count,0)


if __name__=='__main__':unittest.main()

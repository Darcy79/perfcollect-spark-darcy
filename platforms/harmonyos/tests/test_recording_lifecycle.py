from pathlib import Path
import sys
import unittest

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/'src'))
from perfcollectharmony.adapter import HarmonyAdapter
from perfcollectharmony.recording_lifecycle import RecordingLimits,RecordingLifecycle,RecordingLimitReached
from test_native_stream_capture import prepared,NativeProducer,PACKAGE


class RecordingLifecycleTests(unittest.TestCase):
    def test_explicit_plan_does_not_expand_n_or_enable_device_execution(self):
        adapter=HarmonyAdapter.bounded('synthetic-no-hdc');apps,_=prepared()
        request=adapter.prepare_app_window(apps,'s','PHONE',PACKAGE,connection_generation='g1')
        plan=adapter.plan_manual_recording(request)
        self.assertFalse(plan['device_execution_enabled']);self.assertEqual([],plan['commands'])
        self.assertEqual(30,request.rounds);self.assertEqual(300,plan['limits']['max_samples'])
        self.assertEqual('probe_required',plan['status'])
        for limits in (RecordingLimits(max_samples=0),RecordingLimits(max_duration_s=float('inf')),
                       RecordingLimits(max_raw_bytes=1),RecordingLimits(idle_timeout_s=400)):
            with self.assertRaises(ValueError):limits.validate()

    def run_window(self,life,emit):
        adapter=HarmonyAdapter.bounded('synthetic-no-hdc');apps,help_response=prepared()
        request=adapter.prepare_app_window(apps,'s','PHONE',PACKAGE,connection_generation='g1')
        life.begin()
        return adapter.collect_app_window(request,lambda event:life.forward(event,emit),life.stop_event,
            apps_response=apps,help_response=help_response,authorized=True,
            allow_unverified_remote_stop=True,runner=NativeProducer())

    def test_user_stop_retains_seven_acked_points_and_never_claims_remote_exit(self):
        life=RecordingLifecycle('s');offered=[]
        def emit(event):
            offered.append(event)
            if event['event']=='sample_batch' and event['payload']['samples'][0]['seq']==6:
                life.request_stop();life.request_stop()
            return {'durable':True}
        result=self.run_window(life,emit);snapshot=life.snapshot()
        self.assertEqual(('cancelled',7),(result.status,result.sample_count))
        self.assertEqual((7,'user_stop','ended'),(snapshot['acknowledged_samples'],snapshot['stop_reason'],snapshot['state']))
        self.assertEqual('unverified',snapshot['remote_cleanup'])
        self.assertEqual(1,sum(e['event']=='session_end' for e in offered))

    def test_sample_limit_is_a_safety_stop_not_completed_manual_recording(self):
        life=RecordingLifecycle('s',limits=RecordingLimits(max_samples=3))
        result=self.run_window(life,lambda _:None)
        self.assertEqual(('cancelled',3),(result.status,result.sample_count))
        self.assertEqual('max_samples',life.snapshot()['termination_kind'])

    def test_deadlines_and_raw_quota_stop_only_the_local_lifecycle(self):
        clock=[0];life=RecordingLifecycle('s',limits=RecordingLimits(max_duration_s=2,idle_timeout_s=1),clock_ns=lambda:clock[0])
        life.begin();clock[0]=2_000_000_000;life.poll()
        self.assertEqual('max_duration',life.snapshot()['stop_reason'])
        clock[0]=0;idle=RecordingLifecycle('s',limits=RecordingLimits(max_duration_s=2,idle_timeout_s=1),clock_ns=lambda:clock[0])
        idle.begin();clock[0]=1_000_000_000;idle.poll();self.assertEqual('idle_timeout',idle.snapshot()['stop_reason'])
        raw=RecordingLifecycle('s',limits=RecordingLimits(max_raw_bytes=65536));raw.begin();calls=[]
        with self.assertRaises(RecordingLimitReached):
            raw.forward({'session_id':'s','event_seq':0,'event':'diagnostic',
                'payload':{'stage':'stream_raw_segment','bytes':65537}},calls.append)
        self.assertEqual([],calls);self.assertEqual(0,raw.snapshot()['acknowledged_raw_bytes'])

    def test_foreign_session_rejected_and_sink_failure_has_no_faked_ack(self):
        life=RecordingLifecycle('s');life.begin()
        with self.assertRaises(ValueError):life.forward({'session_id':'other','event_seq':0},lambda _:None)
        self.assertFalse(life.stop_event.is_set())
        event={'session_id':'s','event_seq':0,'event':'sample_batch',
            'payload':{'validation':'passed','samples':[{'seq':0}]}}
        def bad(_):raise OSError('synthetic fsync failure')
        with self.assertRaises(OSError):life.forward(event,bad)
        self.assertEqual(0,life.snapshot()['acknowledged_samples'])
        self.assertEqual('sink_failed',life.snapshot()['state']);self.assertIsNone(life.snapshot()['source_terminal'])

    def test_natural_source_end_is_not_user_stop_and_terminal_count_must_match(self):
        life=RecordingLifecycle('s');result=self.run_window(life,lambda _:None)
        self.assertEqual(('complete',30),(result.status,result.sample_count))
        self.assertEqual('source_ended',life.snapshot()['termination_kind'])
        other=RecordingLifecycle('s');other.begin()
        with self.assertRaises(ValueError):
            other.forward({'session_id':'s','event_seq':0,'event':'session_end',
                'payload':{'sample_count':1,'batch_count':1}},lambda _:None)
        self.assertIsNone(other.snapshot()['source_terminal'])

from copy import deepcopy
from dataclasses import replace
from pathlib import Path
import sys
import threading
import time
import unittest
from unittest.mock import Mock

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/'src'))
from perfcollectharmony.adapter import HarmonyAdapter
from test_native_stream_capture import prepared,NativeProducer,PACKAGE


class AppWindowTests(unittest.TestCase):
    def setUp(self):
        self.adapter=HarmonyAdapter.bounded('synthetic-no-hdc')
        self.apps,self.help=prepared()
        self.request=self.adapter.prepare_app_window(self.apps,'app-30','PHONE',PACKAGE,connection_generation='g1')

    def collect(self,producer=None,callback=None):
        self.events=[];self.stop=threading.Event()
        def emit(event):
            self.events.append(deepcopy(event))
            if callback is not None:return callback(event,self.stop)
        return self.adapter.collect_app_window(self.request,emit,self.stop,apps_response=self.apps,
            help_response=self.help,authorized=True,allow_unverified_remote_stop=True,
            runner=producer or NativeProducer())

    def test_exact_main_thirty_points_one_terminal_without_promoting_readiness(self):
        producer=NativeProducer();result=self.collect(producer)
        self.assertEqual(('complete',30,30),(result.status,result.sample_count,result.batch_count))
        self.assertEqual(1,producer.calls)
        samples=[e['payload']['samples'][0] for e in self.events if e['event']=='sample_batch']
        self.assertEqual(list(range(30)),[s['seq'] for s in samples])
        self.assertTrue(all(s['target']['process_id']==123 and s['target']['app_id']==PACKAGE for s in samples))
        self.assertTrue(all(s['metrics']['cpu_process_pct']['value']==12.5 for s in samples))
        self.assertTrue(all(s['metrics']['mem_pss_kb']['value']==100000 for s in samples))
        self.assertEqual(1,sum(e['event']=='session_end' for e in self.events))
        first=self.events[0]['payload'];last=self.events[-1]['payload']
        self.assertEqual(30,first['capture_request']['rounds'])
        self.assertEqual('finite_app_window',first['capture_route'])
        self.assertEqual('finite_app_validation',last['capture_mode'])
        self.assertEqual('probe_required',last['readiness']['status'])
        self.assertEqual('unverified',last['remote_cleanup'])

    def test_stop_after_seven_retains_acknowledged_points_and_cancelled_terminal(self):
        def callback(event,stop):
            if event['event']=='sample_batch' and event['payload']['samples'][0]['seq']==6:stop.set()
        result=self.collect(callback=callback)
        self.assertEqual(('cancelled',7),(result.status,result.sample_count))
        self.assertEqual(7,self.events[-1]['payload']['sample_count'])

    def test_timeout_after_partial_rounds_retains_four_points_failed(self):
        def runner(argv,*args,**kwargs):
            altered=(*argv[:-1],argv[-1].replace('-N 30','-N 5'))
            return replace(NativeProducer('timeout')(altered,*args,**kwargs),argv=tuple(argv))
        result=self.collect(runner)
        self.assertEqual(('failed',4),(result.status,result.sample_count))
        self.assertTrue(self.events[-1]['payload']['transport']['timed_out'])

    def test_later_wrong_pid_fails_after_one_without_substitution(self):
        result=self.collect(NativeProducer('later_pid'))
        self.assertEqual(('failed',1),(result.status,result.sample_count))
        self.assertEqual('target_mismatch',self.events[-1]['payload']['failure']['code'])

    def test_suffix_or_ambiguous_main_not_silently_selected(self):
        with self.assertRaises(ValueError):
            self.adapter.collect_app_window(replace(self.request,process_name=PACKAGE+':worker'),lambda _:None,
                apps_response=self.apps,help_response=self.help,authorized=True,allow_unverified_remote_stop=True)
        self.apps['evidence']['processes']['stdout']+='\nu0 456 1 0 0 0 0 '+PACKAGE
        self.apps['apps'][0]['pids'].append(456)
        with self.assertRaises(ValueError):
            self.adapter.prepare_app_window(self.apps,'s','PHONE',PACKAGE,connection_generation='g1')
        request=self.adapter.prepare_app_window(self.apps,'s','PHONE',PACKAGE,connection_generation='g1',selected_pid=456)
        self.assertEqual(456,request.pid)

    def test_authorization_stop_acceptance_and_stale_snapshot_do_not_launch(self):
        runner=Mock()
        for flags in ({},{'authorized':True},{'allow_unverified_remote_stop':True}):
            with self.assertRaises(ValueError):
                self.adapter.collect_app_window(self.request,lambda _:None,apps_response=self.apps,
                    help_response=self.help,runner=runner,**flags)
        self.apps['evidence']['processes']['received_host_monotonic_ns']=time.monotonic_ns()-31_000_000_000
        with self.assertRaises(ValueError):
            self.adapter.collect_app_window(self.request,lambda _:None,apps_response=self.apps,help_response=self.help,
                authorized=True,allow_unverified_remote_stop=True,runner=runner)
        runner.assert_not_called()

    def test_old_collect_gate_unchanged_and_window_limit_is_finite(self):
        runner=Mock();events=[]
        result=self.adapter.collect_stream(self.request,events.append,apps_response=self.apps,
            help_response=self.help,runner=runner)
        self.assertEqual(('failed',0),(result.status,result.sample_count));runner.assert_not_called()
        for options in ({'rounds':31},{'timeout_s':61}):
            with self.assertRaises(ValueError):
                self.adapter.prepare_app_window(self.apps,'s','PHONE',PACKAGE,connection_generation='g1',**options)

    def test_burst_window_does_not_claim_verified_incremental_delivery(self):
        result=self.collect(NativeProducer(one_chunk=True))
        self.assertEqual('complete',result.status)
        self.assertEqual('unverified',self.events[-1]['payload']['readiness']['incremental_flush'])

    def test_storage_refusal_propagates_without_fabricated_terminal(self):
        def reject(event,stop):
            if event['event']=='sample_batch':raise OSError('synthetic disk failure')
        with self.assertRaisesRegex(OSError,'disk failure'):self.collect(callback=reject)
        self.assertFalse(any(e['event']=='session_end' for e in self.events))

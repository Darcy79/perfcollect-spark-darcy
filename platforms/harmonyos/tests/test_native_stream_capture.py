from dataclasses import asdict, replace
import base64
import json
from pathlib import Path
import sys
import threading
import time
import unittest
from unittest.mock import Mock

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/'src'))
from perfcollectharmony.adapter import HarmonyAdapter
from perfcollectharmony.hdc import CommandResult
from perfcollectharmony.stream_capture import StreamRequest

PACKAGE='org.example.nativehost'


def prepared():
    raw='u0 123 1 0 0 0 0 '+PACKAGE
    apps={'status':'complete','connect_key':'PHONE','apps':[{'package':PACKAGE,'pids':[123]}],
        'evidence':{'processes':asdict(CommandResult(('synthetic','ps -ef'),0,raw,'',received_host_monotonic_ns=time.monotonic_ns()))}}
    help_response=CommandResult(('synthetic','--help'),0,'-N  times\n-PID  process\n-c  cpu\n-r  memory\n','')
    return apps,help_response


def native_round(index,*,pid=123,name=PACKAGE,stamp=None):
    fields={'timestamp':str(1000+index*1000 if stamp is None else stamp),'ProcId':str(pid),
        'ProcAppName':name,'ProcCpuUsage':'12.5','pss':'100000'}
    return ''.join('order:'+str(i)+' '+key+'='+value+'\n' for i,(key,value) in enumerate(fields.items()))


class NativeProducer:
    def __init__(self,scenario='normal',one_chunk=False):
        self.scenario=scenario; self.finished=False; self.one_chunk=one_chunk; self.calls=0; self.raw=b''
    def __call__(self,argv,timeout,budget,*,on_chunk,stop_event,idle_timeout_s,on_chunk_state=None):
        self.calls+=1; count=int(argv[-1].split()[2]); chunks=[]
        for i in range(count):
            row=native_round(i,pid=456 if self.scenario=='first_pid' or (self.scenario=='later_pid' and i==1) else 123,
                stamp=1000 if self.scenario=='clock' and i==1 else None)
            if self.scenario=='malformed' and i==1: row+='bad native line\n'
            chunks.append(row.encode())
        if self.scenario=='partial': chunks[-1]=b'order:0 timestamp=9000\norder:1 Pro'
        elif self.scenario not in ('timeout','cancel'): chunks.append(b'command exec finished!\n')
        if self.one_chunk: chunks=[b''.join(chunks)]
        if self.scenario=='burst':chunks=[b''.join(chunks[:2]),b''.join(chunks[2:])]
        clock_base=time.monotonic_ns()-10000000000
        for i,data in enumerate(chunks):
            if stop_event.is_set(): break
            self.raw+=data
            stamp=clock_base+i*1000000000
            if on_chunk_state is not None:on_chunk_state({'received_host_monotonic_ns':stamp,
                'local_process_running_at_read':self.scenario!='after_exit'})
            on_chunk('stdout',data,stamp)
        self.finished=True
        timed=self.scenario=='timeout'
        return CommandResult(tuple(argv),-1 if timed else 0,self.raw.decode(),' ',timed_out=timed,
            output_complete=not timed and not stop_event.is_set(),local_process_reaped=True,
            output_omission_reason='idle_timeout' if timed else 'stop_requested' if stop_event.is_set() else None,
            process_exit_observed_host_monotonic_ns=clock_base+(len(chunks)+1)*1000000000)


def setup_ready():
    adapter=HarmonyAdapter.bounded('synthetic-hdc-never-execute'); request=StreamRequest('native-test','PHONE',PACKAGE,123,rounds=3,connection_generation='synthetic-generation')
    apps,help_response=prepared(); events=[]; producer=NativeProducer()
    ready=adapter.probe_stream(request,events.append,apps_response=apps,help_response=help_response,authorized=True,runner=producer)
    return adapter,request,apps,help_response,ready


def capture(scenario='normal',*,one_chunk=False,on_event=None):
    adapter,request,apps,help_response,ready=setup_ready(); events=[]; stop=threading.Event(); producer=NativeProducer(scenario,one_chunk)
    def emit(event):
        if on_event is not None: on_event(event,stop,producer)
        events.append(event)
    result=adapter.collect_stream(request,emit,stop,apps_response=apps,help_response=help_response,
        readiness=ready,allow_unverified_remote_stop=True,runner=producer)
    return result,events,producer


class NativeStreamCaptureTests(unittest.TestCase):
    def test_unverified_readiness_and_probe_authorization_never_launch(self):
        adapter=HarmonyAdapter.bounded('synthetic'); request=StreamRequest('s','PHONE',PACKAGE,123,connection_generation='synthetic-generation')
        apps,help_response=prepared(); runner=Mock()
        state=adapter.probe_stream(request,lambda event:None,apps_response=apps,help_response=help_response,runner=runner)
        self.assertEqual('probe_required',state['status']); runner.assert_not_called()
        events=[]
        result=adapter.collect_stream(request,events.append,apps_response=apps,help_response=help_response,runner=runner)
        self.assertEqual(('failed',0),(result.status,result.sample_count));runner.assert_not_called()
        self.assertEqual('probe_required',events[-1]['payload']['failure']['code'])

    def test_explicit_pid_probe_delivers_native_rounds_and_records_observed_flush_only(self):
        adapter,request,apps,help_response,ready=setup_ready()
        self.assertEqual('ready_for_finite_stream',ready['status'])
        self.assertEqual('probe_required',ready['remote_stop'])
        self.assertEqual(5,ready['probe_result']['sample_count'])
        events=[]; runner=Mock()
        adapter.collect_stream(request,events.append,apps_response=apps,help_response=help_response,readiness=ready,runner=runner)
        runner.assert_not_called(); self.assertEqual('probe_required',events[-1]['payload']['failure']['code'])

    def test_rounds_are_durably_offered_before_window_finish_with_raw_bytes_first(self):
        def check(event,stop,producer):
            if event['event']=='sample_batch': self.assertFalse(producer.finished)
        result,events,producer=capture(on_event=check)
        self.assertEqual(('complete',3,3),(result.status,result.sample_count,result.batch_count))
        samples=[e['payload']['samples'][0] for e in events if e['event']=='sample_batch']
        self.assertEqual([0,1,2],[s['seq'] for s in samples])
        self.assertEqual([1000,2000,3000],[s['source_timestamp']['value'] for s in samples])
        self.assertEqual(12.5,samples[0]['metrics']['cpu_process_pct']['value'])
        self.assertEqual('unknown',samples[0]['hosted_target']['mini_program_attribution'])
        self.assertIsNone(samples[0]['metrics']['fps']['value'])
        raw=b''.join(base64.b64decode(e['payload']['base64']) for e in events if e['payload'].get('stage')=='stream_raw_segment')
        self.assertEqual(producer.raw,raw)
        self.assertEqual(list(range(len(events))),[e['event_seq'] for e in events])

    def test_initial_wrong_pid_has_no_samples_or_automatic_retry(self):
        result,events,producer=capture('first_pid')
        self.assertEqual(('failed',0),(result.status,result.sample_count));self.assertEqual(1,producer.calls)
        self.assertEqual('target_mismatch',events[-1]['payload']['failure']['code'])

    def test_later_pid_clock_or_malformed_tail_keeps_already_acknowledged_round(self):
        for scenario in ('later_pid','clock','malformed'):
            result,events,_=capture(scenario,one_chunk=True)
            self.assertEqual(('failed',1),(result.status,result.sample_count),scenario)
            self.assertEqual(1,events[-1]['payload']['sample_count'])

    def test_partial_eof_or_timeout_preserves_completed_independent_rounds(self):
        for scenario in ('partial','timeout'):
            result,events,_=capture(scenario)
            self.assertEqual(('failed',2),(result.status,result.sample_count))
            self.assertEqual(2,events[-1]['payload']['sample_count'])

    def test_cancellation_after_first_ack_does_not_publish_later_buffered_rounds(self):
        def stop_after_one(event,stop,producer):
            if event['event']=='sample_batch': stop.set()
        result,events,_=capture(one_chunk=True,on_event=stop_after_one)
        self.assertEqual(('cancelled',1),(result.status,result.sample_count))
        self.assertEqual('probe_required',events[-1]['payload']['remote_stop'])

    def test_sink_refusal_or_exception_propagates_without_fake_terminal(self):
        adapter,request,apps,help_response,ready=setup_ready()
        for refusal in (True,False):
            events=[]
            def emit(event):
                if event['event']=='sample_batch':
                    if refusal: return False
                    raise OSError('synthetic durable sink full')
                events.append(event)
            with self.assertRaises((RuntimeError,OSError)):
                adapter.collect_stream(request,emit,apps_response=apps,help_response=help_response,
                    readiness=ready,allow_unverified_remote_stop=True,runner=NativeProducer())
            self.assertFalse(any(e['event']=='session_end' for e in events))

    def test_stale_or_other_target_readiness_refuses_before_transport(self):
        adapter,request,apps,help_response,ready=setup_ready()
        for changed in ({**ready,'pid':456},{**ready,'observed_host_monotonic_ns':0},
                {**ready,'connection_generation':'other'},{**ready,'output_budget_bytes':12345},{**ready,'probe_rounds':10},
                {**ready,'requested_window_rounds':60},{**ready,'window_timeout_s':60}):
            runner=Mock();events=[]
            result=adapter.collect_stream(request,events.append,apps_response=apps,help_response=help_response,
                readiness=changed,allow_unverified_remote_stop=True,runner=runner)
            self.assertEqual(0,result.sample_count);runner.assert_not_called()

    def test_probe_refuses_first_round_early_then_end_burst_and_after_exit_reads(self):
        adapter,request,apps,help_response,_=setup_ready()
        for scenario in ('burst','after_exit'):
            state=adapter.probe_stream(request,lambda event:None,apps_response=apps,help_response=help_response,
                authorized=True,runner=NativeProducer(scenario))
            self.assertEqual(5,state['probe_result']['sample_count'])
            self.assertEqual('probe_required',state['status'])
            self.assertTrue(state['raw_segment_observations'])

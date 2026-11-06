from private_recordings import LocalRecording, fixture_pid
from copy import deepcopy
from dataclasses import asdict
import hashlib
import json
from pathlib import Path
import sys
import threading
import time
import unittest

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/'src'))
from perfcollectharmony.adapter import HarmonyAdapter
from perfcollectharmony.hdc import CommandResult
from perfcollectharmony.incremental import IncrementalRounds
from perfcollectharmony.parser import parse_rounds
from perfcollectharmony.stream_capture import StreamRequest, _probe_decision
from test_native_stream_capture import setup_ready,NativeProducer

FIXTURE=LocalRecording('real_pid_single_rounds_20261022.json')


class StreamProbeTerminalTests(unittest.TestCase):
    def test_recorded_five_round_arrivals_keep_existing_100ms_gate(self):
        recorded=LocalRecording('real_pid_five_round_arrivals_20261022.json')
        terminal=recorded['terminal']
        decision=_probe_decision({},terminal)
        self.assertEqual('complete',decision['probe_result']['status'])
        self.assertEqual(5,decision['probe_result']['sample_count'])
        self.assertEqual('probe_required',decision['status'])
        self.assertEqual('unverified',decision['incremental_flush'])
        self.assertTrue(decision['first_round_before_local_command_exit'])
        observations=terminal['round_observations']
        self.assertEqual(77304700,observations[1]['received_host_monotonic_ns']-observations[0]['received_host_monotonic_ns'])

    def test_final_decision_is_in_the_single_terminal_before_ack_for_all_outcomes(self):
        for scenario in ('normal','first_pid','later_pid','partial','timeout','burst'):
            adapter,request,apps,help_response,_=setup_ready();events=[];ended=False
            def emit(event):
                nonlocal ended
                self.assertFalse(ended,'event offered after receiver ended')
                if event['event']=='session_end':
                    self.assertIn('probe_readiness',event['payload']);ended=True
                events.append(json.loads(json.dumps(event)))
                return {'durable':True}
            returned=adapter.probe_stream(request,emit,apps_response=apps,help_response=help_response,
                authorized=True,runner=NativeProducer(scenario))
            self.assertTrue(ended)
            self.assertEqual(returned,events[-1]['payload']['probe_readiness'])
            self.assertEqual(events[-1]['payload']['sample_count'],returned['probe_result']['sample_count'])
            self.assertEqual(1,sum(e['event']=='session_end' for e in events))

    def test_terminal_refusal_or_disk_error_does_not_return_readiness(self):
        adapter,request,apps,help_response,_=setup_ready()
        for raise_error in (False,True):
            def emit(event):
                if event['event']=='session_end':
                    self.assertIn('probe_readiness',event['payload'])
                    if raise_error:raise OSError('synthetic terminal fsync failure')
                    return False
            with self.assertRaises((OSError,RuntimeError)):
                adapter.probe_stream(request,emit,apps_response=apps,help_response=help_response,
                    authorized=True,runner=NativeProducer())

    def test_recorded_three_single_rounds_parse_exactly_and_preserve_raw_identity(self):
        for item in FIXTURE['records']:
            raw=item['stdout'].encode();self.assertEqual(item['stdout_sha256'],hashlib.sha256(raw).hexdigest())
            for size in (1,17,4096):
                parser=IncrementalRounds();rounds=[]
                for index in range(0,len(raw),size):rounds.extend(parser.feed(raw[index:index+size]))
                rounds.extend(parser.finish())
                self.assertEqual(1,len(rounds));self.assertEqual(182,len(rounds[0]['fields']))
                self.assertEqual(str(item['pid']),rounds[0]['fields']['ProcId'])
                self.assertEqual(item['name'],rounds[0]['fields']['ProcAppName'])

    def test_real_fields_in_explicitly_synthetic_five_round_sequence_reach_durable_terminal(self):
        for item in FIXTURE['records']:
            adapter=HarmonyAdapter.bounded('synthetic-not-hdc')
            host='com.tencent.wechat'
            ps='\n'.join('u0 '+str(record['pid'])+' 570 0 0 0 0 '+record['name'] for record in FIXTURE['records'])
            apps={'status':'complete','connect_key':'PHONE','apps':[{'package':host,'pids':[fixture_pid('host')]}],
                'evidence':{'processes':asdict(CommandResult(('synthetic',),0,ps,'',received_host_monotonic_ns=time.monotonic_ns()))}}
            help_response=CommandResult(('synthetic',),0,'-N  times\n-PID  process\n-c  cpu\n-r  memory\n','')
            request=StreamRequest('real-fields-offline','PHONE',host,item['pid'],rounds=5,
                process_name=item['name'],connection_generation='synthetic-generation')
            original=parse_rounds(item['stdout'])[0];events=[]
            def runner(argv,timeout,budget,*,on_chunk,stop_event,idle_timeout_s,on_chunk_state):
                raw=b'';base=time.monotonic_ns()-10000000000
                for index in range(6):
                    if index<5:
                        fields=dict(original);fields['timestamp']=str(int(original['timestamp'])+index*1000)
                        data=('\r\n'+''.join('order:'+str(n)+' '+key+'='+value+'\r\n' for n,(key,value) in enumerate(fields.items()))).encode()
                    else:data=b'command exec finished!\r\n'
                    stamp=base+index*1000000000
                    on_chunk_state({'received_host_monotonic_ns':stamp,'local_process_running_at_read':True})
                    raw+=data;on_chunk('stdout',data,stamp)
                return CommandResult(tuple(argv),0,raw.decode(),'',output_complete=True,
                    process_exit_observed_host_monotonic_ns=base+7000000000,local_process_reaped=True)
            result=adapter.probe_stream(request,lambda event:events.append(deepcopy(event)),
                apps_response=apps,help_response=help_response,authorized=True,runner=runner)
            self.assertEqual('ready_for_finite_stream',result['status'])
            self.assertEqual(result,events[-1]['payload']['probe_readiness'])
            samples=[event['payload']['samples'][0] for event in events if event['event']=='sample_batch']
            self.assertEqual(5,len(samples))
            self.assertTrue(all(sample['target']['process_id']==item['pid'] for sample in samples))
            self.assertEqual(float(original['ProcCpuUsage']),samples[0]['metrics']['cpu_process_pct']['value'])
            self.assertEqual(int(original['pss']),samples[0]['metrics']['mem_pss_kb']['value'])
            self.assertTrue(all(sample['hosted_target']['mini_program_attribution']=='unknown' for sample in samples))

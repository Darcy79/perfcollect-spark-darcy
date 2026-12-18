from pathlib import Path
import sys
import threading
import time
import unittest
from unittest.mock import Mock,patch

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/'src'))
from perfcollectharmony.adapter import HarmonyAdapter
from perfcollectharmony.hdc import CommandResult,HdcClient,bounded_runner
from perfcollectharmony.process_selection import observe_process_candidates
from test_native_stream_capture import PACKAGE,native_round,prepared
from test_process_selection import apps,NAME


class CandidateObservationTests(unittest.TestCase):
    def setUp(self):
        self.adapter=HarmonyAdapter.bounded('synthetic-never-hdc')
        self.apps=apps(time.monotonic_ns());_,self.help=prepared()
        self.raw=[];self.calls=[];self.now=time.monotonic_ns();self.seconds=1
        self.clock=Mock();self.clock.monotonic_ns.side_effect=lambda:self.now
        self.response_mode='normal';self.values={123:2.5,456:8.5}
        def probe(key,pid,**kwargs):
            self.calls.append((pid,kwargs));self.now+=int(self.seconds*1e9)
            name=PACKAGE if pid==123 else NAME
            text=native_round(0,pid=pid if self.response_mode!='mismatch' else 999,name=name)
            text=text.replace('ProcCpuUsage=12.5','ProcCpuUsage='+str(self.values[pid]))
            complete=self.response_mode!='timeout'
            return CommandResult(('fake',f'SP_daemon -N 1 -PID {pid} -c -r'),0 if complete else -1,
                text+'command exec finished!\n','',timed_out=not complete,output_complete=complete)
        self.adapter.client.probe_pid=probe

    def run_pass(self,**kwargs):
        with patch('perfcollectharmony.process_selection.time',self.clock):
            return observe_process_candidates(self.adapter,self.apps,PACKAGE,self.help,
                connect_key='PHONE',connection_generation='g1',record_raw=self.raw.append,authorized=True,**kwargs)

    def test_one_pass_all_candidates_metrics_and_evidence_limited_recommendation(self):
        progress=[];result=self.run_pass(on_progress=progress.append)
        self.assertEqual([123,456],[p for p,_ in self.calls])
        self.assertEqual(2,len(self.raw));self.assertEqual(2,len(progress))
        self.assertEqual('complete',result['status']);self.assertEqual(456,result['recommended_pid'])
        self.assertEqual(8.5,result['recommendation']['basis_value'])
        self.assertEqual('heuristic',result['recommendation']['status'])
        self.assertEqual(100000,result['candidates'][1]['metrics']['mem_pss_kb']['value'])
        self.assertEqual('not_automatically_verified',result['mini_program_attribution'])
        self.assertTrue(all(c['duration_ms']==1000 for c in result['candidates']))

    def test_plan_only_no_command_and_strict_budgets(self):
        result=observe_process_candidates(self.adapter,self.apps,PACKAGE,self.help,
            connect_key='PHONE',connection_generation='g1')
        self.assertEqual('plan_only',result['status']);self.assertFalse(self.calls)
        for bad in ({'max_candidates':9},{'max_candidates':True},{'total_timeout_s':26},
                    {'per_pid_timeout_s':float('nan')},{'total_timeout_s':0}):
            with self.assertRaises(ValueError):self.run_pass(**bad)

    def test_cap_keeps_uncovered_candidate_with_reason_and_partial_coverage(self):
        result=self.run_pass(max_candidates=1)
        self.assertEqual(1,len(self.calls));self.assertEqual('partial',result['status'])
        self.assertEqual('candidate_limit_exceeded',result['candidates'][1]['snapshot_reason'])
        self.assertIsNone(result['candidates'][1]['metrics']['cpu_process_pct']['value'])
        self.assertEqual(1,result['recommendation']['observed_complete_candidates'])
        self.assertEqual(2,result['recommendation']['total_candidates'])

    def test_total_deadline_trims_command_budget_and_stops_scheduling(self):
        self.seconds=2
        result=self.run_pass(total_timeout_s=2,per_pid_timeout_s=5)
        self.assertEqual(2,self.calls[0][1]['timeout_s'])
        self.assertEqual(1,len(self.calls))
        self.assertEqual('total_budget_exhausted',result['candidates'][1]['snapshot_reason'])

    def test_cancel_before_or_between_commands_preserves_observed_rows(self):
        stop=threading.Event();stop.set()
        result=self.run_pass(stop_event=stop)
        self.assertEqual('cancelled',result['status']);self.assertFalse(self.calls)
        stop.clear()
        result=self.run_pass(stop_event=stop,on_progress=lambda _:stop.set())
        self.assertEqual(1,len(self.calls));self.assertEqual('cancelled',result['status'])
        self.assertEqual(2.5,result['candidates'][0]['metrics']['cpu_process_pct']['value'])
        self.assertEqual('cancelled',result['candidates'][1]['snapshot_reason'])

    def test_timeout_halts_to_avoid_remote_competition(self):
        self.response_mode='timeout';result=self.run_pass()
        self.assertEqual(1,len(self.calls));self.assertEqual(1,len(self.raw))
        self.assertEqual('previous_probe_incomplete_remote_state_unknown',result['candidates'][1]['snapshot_reason'])
        self.assertIsNone(result['recommended_pid'])

    def test_target_mismatch_does_not_replace_pid_and_halts(self):
        self.response_mode='mismatch';result=self.run_pass()
        self.assertEqual(1,len(self.calls));self.assertEqual('previous_pid_probe_rejected',result['candidates'][1]['snapshot_reason'])
        self.assertIsNone(result['candidates'][0]['metrics']['mem_pss_kb']['value'])

    def test_zero_or_tied_activity_does_not_force_unique_recommendation(self):
        for values,reason in (({123:0,456:0},'no_positive_complete_observation'),({123:2,456:2},'tied_activity')):
            self.values=values;result=self.run_pass()
            self.assertIsNone(result['recommended_pid']);self.assertEqual(reason,result['recommendation']['reason'])

    def test_raw_or_progress_sink_failure_prevents_further_commands(self):
        with patch('perfcollectharmony.process_selection.time',self.clock):
            with self.assertRaises(RuntimeError):
                observe_process_candidates(self.adapter,self.apps,PACKAGE,self.help,connect_key='PHONE',
                    connection_generation='g1',record_raw=lambda _:False,authorized=True)
        self.assertEqual(1,len(self.calls));self.calls.clear()
        with self.assertRaises(RuntimeError):self.run_pass(on_progress=lambda _:False)
        self.assertEqual(1,len(self.calls))

    def test_cancel_propagates_to_real_local_transport_without_hdc(self):
        stop = threading.Event()
        prefix = b'local test only'
        seen = bytearray()

        def on_chunk(stream, data, _stamp):
            if stream == 'stdout':
                seen.extend(data)
                if seen == prefix:
                    stop.set()

        def local(argv, timeout, budget, **kwargs):
            self.assertIs(stop, kwargs['stop_event'])
            self.assertEqual(0.5, timeout)
            return bounded_runner((sys.executable, '-c',
                "import os,time; os.write(1,b'local test only'); time.sleep(10)"),
                5, budget, on_chunk=on_chunk, **kwargs)

        with patch('perfcollectharmony.hdc.bounded_runner', side_effect=local):
            result = HdcClient('never-run-hdc', output_budget_bytes=262144).probe_pid(
                'PHONE', 123, timeout_s=0.5, stop_event=stop)
        self.assertEqual(prefix, bytes(seen), result)
        self.assertEqual(prefix.decode(), result.stdout)
        self.assertTrue(stop.is_set())
        self.assertEqual('stop_requested', result.output_omission_reason)
        self.assertFalse(result.timed_out)
        self.assertTrue(result.local_process_reaped)
        self.assertFalse(result.output_complete)

    def test_later_transport_exception_retains_prior_observation_and_records_failure(self):
        original=self.adapter.client.probe_pid
        self.apps['evidence']['processes']['stdout']+='\nu0 789 1 0 0 0 0 '+NAME+':other'
        def broken(key,pid,**kwargs):
            if pid==456:
                self.calls.append((pid,kwargs))
                raise OSError('synthetic connection lost')
            return original(key,pid,**kwargs)
        self.adapter.client.probe_pid=broken
        result=self.run_pass()
        self.assertEqual('partial',result['status'])
        self.assertEqual(2,result['attempted_commands'])
        self.assertEqual(2.5,result['candidates'][0]['metrics']['cpu_process_pct']['value'])
        self.assertEqual('transport_exception',result['candidates'][1]['snapshot_reason'])
        self.assertIsNone(result['candidates'][1]['metrics']['mem_pss_kb']['value'])
        self.assertEqual('OSError',self.raw[-1]['transport_error']['type'])
        self.assertIsNone(self.raw[-1]['response'])
        self.assertEqual('previous_probe_incomplete_remote_state_unknown',result['candidates'][2]['snapshot_reason'])
        self.assertEqual([123,456],[pid for pid,_ in self.calls])

    def test_transport_failure_evidence_sink_error_still_propagates(self):
        self.adapter.client.probe_pid=Mock(side_effect=OSError('synthetic transport'))
        def reject(_):raise OSError('synthetic storage failure')
        with self.assertRaisesRegex(OSError,'storage failure'):
            observe_process_candidates(self.adapter,self.apps,PACKAGE,self.help,connect_key='PHONE',
                connection_generation='g1',record_raw=reject,authorized=True)

    def test_invalid_progress_callback_is_rejected_before_commands(self):
        with self.assertRaises(ValueError):self.run_pass(on_progress=42)
        self.assertFalse(self.calls)

from copy import deepcopy
from dataclasses import asdict,replace
from pathlib import Path
import sys
import time
import itertools
import unittest
from unittest.mock import Mock,patch

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/'src'))
from perfcollectharmony.adapter import HarmonyAdapter
from perfcollectharmony.hdc import CommandResult,HdcClient
from perfcollectharmony.process_selection import process_candidates,select_user_process,prepare_user_stream
from test_native_stream_capture import prepared,native_round,NativeProducer,PACKAGE

NAME=PACKAGE+':remoteNotification'
APP_STAMPS=itertools.count(time.monotonic_ns()-1_000_000_000,1000)


def apps(stamp=None):
    result,_=prepared()
    result['evidence']['processes']['stdout']+='\nu0 456 1 0 0 0 0 '+NAME
    result['evidence']['processes']['received_host_monotonic_ns']=stamp if stamp is not None else next(APP_STAMPS)
    return result


def identity(pid=456,ticks='100',boot='denied',stamp=None):
    stat=str(pid)+' (comm with spaces) '+' '.join(['S']+['0']*18+[ticks])
    return {key:CommandResult(('synthetic',),0,text,'',received_host_monotonic_ns=stamp or time.monotonic_ns())
            for key,text in (('boot_id',boot),('proc_stat',stat))}


def select(response=None,**kwargs):
    return select_user_process(response or apps(),PACKAGE,456,NAME,connect_key='PHONE',
        connection_generation='g1',**kwargs)


class ProcessSelectionTests(unittest.TestCase):
    def setUp(self):
        global APP_STAMPS
        APP_STAMPS=itertools.count(time.monotonic_ns()-1_000_000_000,1000)

    def test_candidates_keep_related_names_no_blacklist_and_missing_not_zero(self):
        result=process_candidates(apps(),PACKAGE,connect_key='PHONE',connection_generation='g1')
        self.assertEqual([123,456],[r['pid'] for r in result['candidates']])
        self.assertEqual(NAME,result['candidates'][1]['name'])
        self.assertIsNone(result['candidates'][1]['metrics']['cpu_process_pct']['value'])
        self.assertEqual('snapshot_not_requested',result['candidates'][1]['snapshot_reason'])

    def test_candidate_scope_freshness_and_snapshot_budget(self):
        for kwargs in ({'connect_key':'OTHER','connection_generation':'g1'},
                       {'connect_key':'PHONE','connection_generation':''},
                       {'connect_key':'PHONE','connection_generation':'g1','snapshots':[{}]*9}):
            with self.assertRaises(ValueError):process_candidates(apps(),PACKAGE,**kwargs)
        with self.assertRaises(ValueError):
            process_candidates(apps(time.monotonic_ns()-31_000_000_000),PACKAGE,connect_key='PHONE',connection_generation='g1')

    def test_snapshot_single_explicit_call_raw_ack_before_mapping(self):
        adapter=HarmonyAdapter.bounded('never-run');_,help_response=prepared()
        response=CommandResult(('fake','SP_daemon -N 1 -PID 456 -c -r'),0,
            native_round(0,pid=456,name=NAME)+'command exec finished!\n','')
        adapter.client.probe_pid=Mock(return_value=response);raw=[]
        result=adapter.probe_process_snapshot(apps(),PACKAGE,456,NAME,help_response,
            connect_key='PHONE',connection_generation='g1',record_raw=raw.append,authorized=True)
        adapter.client.probe_pid.assert_called_once_with('PHONE',456)
        self.assertEqual(response.stdout,raw[0]['response']['stdout'])
        self.assertEqual(12.5,result['metrics']['cpu_process_pct']['value'])
        self.assertEqual(100000,result['metrics']['mem_pss_kb']['value'])
        projection=adapter.process_candidates(apps(),PACKAGE,connect_key='PHONE',connection_generation='g1',snapshots=[result])
        self.assertEqual(1000,projection['candidates'][1]['source_timestamp_ms'])

    def test_snapshot_default_plan_and_raw_rejection_never_publish(self):
        adapter=HarmonyAdapter.bounded('never-run');_,help_response=prepared()
        adapter.client.probe_pid=Mock(return_value=CommandResult(('fake',),0,'',''))
        plan=adapter.probe_process_snapshot(apps(),PACKAGE,456,NAME,help_response,
            connect_key='PHONE',connection_generation='g1')
        self.assertEqual('plan_only',plan['execution']);adapter.client.probe_pid.assert_not_called()
        with self.assertRaises(RuntimeError):
            adapter.probe_process_snapshot(apps(),PACKAGE,456,NAME,help_response,
                connect_key='PHONE',connection_generation='g1',authorized=True,record_raw=lambda _:False)

    def test_snapshot_wrong_target_is_missing_without_substitution(self):
        adapter=HarmonyAdapter.bounded('never-run');_,help_response=prepared()
        adapter.client.probe_pid=Mock(return_value=CommandResult(('fake','SP_daemon -N 1 -PID 456 -c -r'),0,
            native_round(0)+'command exec finished!\n',''))
        result=adapter.probe_process_snapshot(apps(),PACKAGE,456,NAME,help_response,
            connect_key='PHONE',connection_generation='g1',record_raw=lambda _:None,authorized=True)
        self.assertEqual('rejected',result['status']);self.assertIn('mismatch',result['reason'])
        self.assertIsNone(result['metrics']['mem_pss_kb']['value'])

    def test_snapshot_transport_enforces_single_n1_and_256k_15s(self):
        with patch('perfcollectharmony.hdc.bounded_runner',return_value=CommandResult(('fake',),0,'','')) as run:
            HdcClient('fake',output_budget_bytes=2*1024*1024).probe_pid('PHONE',456)
        argv,deadline,budget=run.call_args.args
        self.assertEqual('SP_daemon -N 1 -PID 456 -c -r',argv[-1])
        self.assertEqual((15.0,262144),(deadline,budget))

    def test_selection_requires_explicit_exact_related_pair(self):
        for pid,name in ((123,NAME),(456,PACKAGE),(789,NAME)):
            with self.assertRaises(ValueError):
                select_user_process(apps(),PACKAGE,pid,name,connect_key='PHONE',connection_generation='g1')

    def test_prepare_requires_new_snapshot_and_retains_unknown_instance_annotation(self):
        source=apps();s=select(source,scene_note='示例小游戏')
        with self.assertRaises(ValueError):prepare_user_stream(s,'s',source)
        request=prepare_user_stream(s,'s',apps(),rounds=5)
        self.assertEqual((456,NAME),(request.pid,request.process_name))
        self.assertEqual('user_selected_process',request.user_selection['selection_mode'])
        self.assertEqual('示例小游戏',request.user_selection['scene_note'])
        self.assertEqual('unknown',request.user_selection['preflight_instance']['status'])

    def test_partial_ticks_accept_same_and_reject_changed_missing_or_old(self):
        source=apps();s=select(source,identity_results=identity())
        self.assertEqual('partial',s['instance']['status'])
        request=prepare_user_stream(s,'s',apps(),identity_results=identity())
        self.assertEqual('100',request.user_selection['preflight_instance']['start_ticks'])
        for fresh in (None,identity(ticks='101'),identity(stamp=source['evidence']['processes']['received_host_monotonic_ns'])):
            with self.assertRaises(ValueError):prepare_user_stream(s,'s',apps(),identity_results=fresh)

    def test_changed_boot_or_disappeared_process_rejected_without_fallback(self):
        s=select(identity_results=identity(boot='11111111-1111-1111-1111-111111111111'))
        with self.assertRaises(ValueError):
            prepare_user_stream(s,'s',apps(),identity_results=identity(boot='22222222-2222-2222-2222-222222222222'))
        gone=apps();gone['evidence']['processes']['stdout']=gone['evidence']['processes']['stdout'].splitlines()[0]
        with self.assertRaises(ValueError):prepare_user_stream(s,'s',gone)

    def test_receipt_binds_current_apps_and_request_scope(self):
        adapter=HarmonyAdapter.bounded('never-run');_,help_response=prepared()
        s=select();fresh=apps();request=prepare_user_stream(s,'s',fresh)
        adapter.stream_readiness(request,fresh,help_response)
        for changed in (replace(request,pid=123,process_name=PACKAGE),replace(request,connection_generation='g2')):
            with self.assertRaises(ValueError):adapter.stream_readiness(changed,fresh,help_response)
        with self.assertRaises(ValueError):adapter.stream_readiness(request,apps(),help_response)

    def test_selected_suffix_probe_and_stream_keep_receipt_and_fail_on_returned_main(self):
        adapter=HarmonyAdapter.bounded('never-run');_,help_response=prepared()
        s=select(scene_note='manual game');fresh=apps();request=prepare_user_stream(s,'s',fresh,rounds=3)
        producer=NativeProducer()
        def suffix_runner(*args,**kwargs):
            callback=kwargs['on_chunk']
            kwargs['on_chunk']=lambda stream,data,stamp:callback(stream,data.replace(
                ('ProcAppName='+PACKAGE+'\n').encode(),('ProcAppName='+NAME+'\n').encode()).replace(b'ProcId=123\n',b'ProcId=456\n'),stamp)
            return producer(*args,**kwargs)
        events=[]
        ready=adapter.probe_stream(request,events.append,apps_response=fresh,help_response=help_response,
            authorized=True,runner=suffix_runner)
        self.assertEqual('ready_for_finite_stream',ready['status'])
        samples=[e['payload']['samples'][0] for e in events if e['event']=='sample_batch']
        self.assertEqual(5,len(samples));self.assertEqual(456,samples[0]['target']['process_id'])
        self.assertEqual('manual game',samples[0]['hosted_target']['user_selection']['scene_note'])
        self.assertEqual('unknown',samples[0]['hosted_target']['mini_program_attribution'])
        events=[]
        result=adapter.collect_stream(request,events.append,apps_response=fresh,help_response=help_response,
            readiness=ready,allow_unverified_remote_stop=True,runner=NativeProducer())
        self.assertEqual(('failed',0),(result.status,result.sample_count))
        self.assertEqual('target_mismatch',events[-1]['payload']['failure']['code'])

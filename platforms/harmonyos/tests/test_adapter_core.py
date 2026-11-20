from private_recordings import LocalRecording, local_recording, assert_updated_smartperf_mapping
from pathlib import Path
from dataclasses import replace
import ast
import json
import hashlib
import sys
import threading
import unittest

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/'src'))
from perfcollectharmony.core import CaptureRequest,CaptureHooks,collect_core
from perfcollectharmony.adapter import HarmonyAdapter
from perfcollectharmony.replay import replay_raw
from perfcollectharmony.provenance import process_identity, session_provenance
from test_session import FakeClient,chunk,ok_result


class AdapterCoreTests(unittest.TestCase):
    def request(self,**kwargs):
        return CaptureRequest('test-session','PHONE','com.example.app',duration_s=0,chunk_rounds=2,**kwargs)

    def test_describe_is_pure_and_declares_batch_unknowns(self):
        client=FakeClient([]);a=HarmonyAdapter(client);description=a.describe()
        self.assertEqual(0,client.chunk_calls)
        self.assertEqual(('harmonyos','batch',10),(description['platform'],description['mode'],description['batch_limit']))
        self.assertIsNone(description['stop']['normal_upper_bound_seconds'])
        fps=next(m for m in description['metrics'] if m['key']=='fps')
        self.assertEqual(('fps','unknown','unknown'),(fps['unit'],fps['scope'],fps['availability']))

    def test_whole_batch_is_emitted_once_with_all_points_and_stable_ids(self):
        events=[];client=FakeClient([ok_result(chunk(1000,10))])
        request=replace(self.request(max_batches=1),chunk_rounds=10)
        r=HarmonyAdapter(client).collect(request,events.append)
        batches=[e for e in events if e['event']=='sample_batch']
        self.assertEqual(1,len(batches));self.assertEqual(10,r.sample_count)
        samples=batches[0]['payload']['samples']
        self.assertEqual(list(range(10)),[s['seq'] for s in samples])
        self.assertEqual(list(range(1000,11000,1000)),[s['source_timestamp']['value'] for s in samples])
        self.assertEqual(10,len({s['sample_id'] for s in samples}))
        self.assertEqual(list(range(len(events))),[e['event_seq'] for e in events])
        self.assertEqual('session_info',events[0]['event']);self.assertEqual('session_end',events[-1]['event'])
        self.assertTrue(events[-1]['payload']['local_core_finally_completed'])
        self.assertEqual(chunk(1000,10),batches[0]['payload']['raw_evidence']['result']['stdout'])
        self.assertEqual(1000,batches[0]['payload']['source_origin']['value'])

    def test_formal_batch_projects_each_round_but_offline_replay_keeps_legacy_fields(self):
        first = chunk(1000, 2).replace('order:4 pss=100000', 'order:4 pss=100000\norder:5 fpsJitters=98;;120', 1)
        raw = first.replace('order:4 pss=100000\ncommand exec finished!',
                            'order:4 pss=100000\norder:5 fpsJitters=80;;80;;95\ncommand exec finished!')
        adapter = HarmonyAdapter.bounded('never-launch-hdc')
        adapter.client.shell = FakeClient([ok_result(raw)]).shell
        adapter.hooks = CaptureHooks(provenance=lambda c, k, stop: session_provenance(object(), k, stop),
                                     identity=lambda c, k, pid: process_identity(object(), k, pid))
        live, replay = [], []
        self.assertEqual(2, adapter.collect(self.request(max_batches=1), live.append).sample_count)
        self.assertEqual(2, replay_raw(raw, 'com.example.app', 'replay', replay.append).sample_count)
        live_samples = next(event['payload']['samples'] for event in live if event['event'] == 'sample_batch')
        replay_batch = next(event for event in replay if event['event'] == 'sample_batch')
        self.assertEqual('offline_replay', replay_batch['execution'])
        for original, replayed, expected in zip(live_samples, replay_batch['payload']['samples'],
                                                ([98, 120], [80, 80, 95])):
            self.assertEqual(expected, original['frame_intervals_ns'])
            self.assertNotIn('frame_intervals_ns', replayed)
            self.assertEqual(expected, replayed['metrics']['frame_intervals_ns']['value'])
            self.assertEqual(expected, replayed['native']['frame_intervals_ns'])

    def test_late_invalid_round_rejects_entire_first_batch_and_keeps_raw(self):
        raw=chunk(1000,2).replace('timestamp=2000','timestamp=1000');events=[]
        r=HarmonyAdapter(FakeClient([ok_result(raw)])).collect(self.request(),events.append)
        self.assertEqual(('failed',0),(r.status,r.sample_count))
        self.assertFalse(any(e['event']=='sample_batch' for e in events))
        raw_events=[e for e in events if e['event']=='diagnostic' and e['payload'].get('stage')=='first_response']
        self.assertEqual(raw,raw_events[0]['payload']['result']['stdout'])

    def test_later_rejected_batch_does_not_drop_or_replace_prior_points(self):
        events=[];raw=chunk(3000,2,pid='456')
        r=HarmonyAdapter(FakeClient([ok_result(chunk(1000,2)),ok_result(raw)])).collect(self.request(),events.append)
        self.assertEqual(('failed',2,1),(r.status,r.sample_count,r.batch_count))
        self.assertEqual(1,len([e for e in events if e['event']=='sample_batch']))
        self.assertTrue(any(e['payload'].get('stage')=='batch_rejected' for e in events))

    def test_emit_failure_stops_commands_and_cleanup_runs_once(self):
        for adapter in (False,True):
            events=[];closed=[];client=FakeClient([ok_result(chunk(1000,2))])
            hooks=CaptureHooks(cleanup=lambda:closed.append(True))
            def emit(event):
                kind=event['event'] if adapter else event.kind
                events.append(kind)
                if kind=='sample_batch':raise OSError('storage failed')
            with self.assertRaisesRegex(OSError,'storage failed'):
                if adapter:HarmonyAdapter(client,hooks=hooks).collect(self.request(),emit)
                else:collect_core(client,self.request(),emit,hooks=hooks)
            self.assertEqual(1,client.chunk_calls);self.assertEqual([True],closed)
            self.assertNotIn('session_end',events)

    def test_initial_emit_rejection_and_cleanup_failure_never_emit_success_end(self):
        client=FakeClient([]);closed=[]
        with self.assertRaises(RuntimeError):
            HarmonyAdapter(client,hooks=CaptureHooks(cleanup=lambda:closed.append(True))).collect(self.request(),lambda e:False)
        self.assertEqual(0,client.chunk_calls);self.assertEqual([True],closed)
        events=[]
        def cleanup():raise OSError('cleanup failed')
        with self.assertRaises(OSError):
            HarmonyAdapter(FakeClient([ok_result(chunk(1000,2))]),hooks=CaptureHooks(cleanup=cleanup)).collect(self.request(max_batches=1),events.append)
        self.assertFalse(any(e['event']=='session_end' for e in events))

    def test_stop_before_and_between_batches_starts_no_new_command(self):
        stop=threading.Event();stop.set();client=FakeClient([]);events=[];closed=[]
        r=HarmonyAdapter(client,hooks=CaptureHooks(cleanup=lambda:closed.append(True))).collect(self.request(),events.append,stop)
        self.assertEqual(('cancelled',0),(r.status,r.sample_count));self.assertEqual(0,client.chunk_calls)
        self.assertEqual([True],closed)
        stop.clear();client=FakeClient([ok_result(chunk(1000,2))]);events=[]
        def emit(event):
            events.append(event)
            if event['event']=='sample_batch':stop.set()
        r=HarmonyAdapter(client).collect(self.request(),emit,stop)
        self.assertEqual(('complete','user_stop',2),(r.status,r.reason,r.sample_count))
        self.assertEqual(1,client.chunk_calls)

    def test_stop_during_sync_command_is_not_immediate_cancellation(self):
        entered=threading.Event();release=threading.Event();stop=threading.Event();events=[];errors=[]
        class Blocking(FakeClient):
            def shell(self,key,command,timeout_s=15):
                if not command.startswith('param get'):
                    entered.set();release.wait(2)
                return super().shell(key,command,timeout_s)
        client=Blocking([ok_result(chunk(1000,2))])
        def run():
            try:HarmonyAdapter(client).collect(self.request(),events.append,stop)
            except Exception as exc:errors.append(exc)
        worker=threading.Thread(target=run);worker.start()
        try:
            self.assertTrue(entered.wait(1));stop.set();self.assertTrue(worker.is_alive())
        finally:release.set();worker.join(3)
        self.assertFalse(worker.is_alive());self.assertEqual([],errors);self.assertEqual(1,client.chunk_calls)
        self.assertEqual(2,events[-1]['payload']['sample_count'])

    def test_repeated_calls_do_not_reuse_sequences_identity_or_source_origin(self):
        client=FakeClient([ok_result(chunk(1000,2)),ok_result(chunk(9000,2,pid='456'))]);a=HarmonyAdapter(client)
        first=[];second=[]
        a.collect(self.request(max_batches=1),first.append)
        a.collect(replace(self.request(max_batches=1),session_id='other-session'),second.append)
        for events,pid,origin in ((first,123,1000),(second,456,9000)):
            self.assertEqual(list(range(len(events))),[e['event_seq'] for e in events])
            batch=next(e['payload'] for e in events if e['event']=='sample_batch')
            self.assertEqual(pid,batch['target']['process_id']);self.assertEqual(origin,batch['source_origin']['value'])

    def test_core_has_no_storage_html_or_web_import_and_sink_mutation_is_isolated(self):
        tree=ast.parse((ROOT/'src/perfcollectharmony/core.py').read_text(encoding='utf-8'))
        imports=[n.module for n in ast.walk(tree) if isinstance(n,ast.ImportFrom)]
        self.assertFalse(any(name in ('jsonl_writer','report','web','session','diagnostics') for name in imports))
        stop=threading.Event();client=FakeClient([ok_result(chunk(1000,2))]);events=[]
        def emit(event):
            events.append(event)
            if event.kind=='session_info':event.payload['meta']['provenance']['sp_daemon']['value']='bad-mutation'
            if event.kind=='sample_batch':stop.set()
        r=collect_core(client,self.request(),emit,stop)
        self.assertEqual(2,r.sample_count)
        batch=next(e.payload for e in events if e.kind=='sample_batch')
        self.assertEqual('unknown',batch['samples'][0]['metrics']['fps']['source_version'])

    def test_real_raw_fixture_replay_matches_checked_mapping(self):
        text=(local_recording('real_sp_daemon_last2.txt')).read_bytes().decode('utf-8');events=[]
        r=replay_raw(text,next(line.split('=',1)[1] for line in text.splitlines() if ' ProcAppName=' in line),'fixture-real-last2-v1',events.append)
        self.assertEqual((2,1,'complete'),(r.sample_count,r.batch_count,r.status))
        batch=next(e['payload'] for e in events if e['event']=='sample_batch')
        expected=LocalRecording('real_adapter_last2_expected.json')
        self.assertEqual(expected['source_raw_sha256'],hashlib.sha256((local_recording('real_sp_daemon_last2.txt')).read_bytes()).hexdigest())
        self.assertEqual(expected['source_origin'],batch['source_origin'])
        for point,want in zip(batch['samples'],expected['samples']):
            self.assertEqual(want['source_timestamp'],point['source_timestamp'])
            assert_updated_smartperf_mapping(self,want,point)
            self.assertEqual(want['raw_fields'],point['native']['raw_fields'])
        self.assertTrue(all(e['execution']=='offline_replay' for e in events))

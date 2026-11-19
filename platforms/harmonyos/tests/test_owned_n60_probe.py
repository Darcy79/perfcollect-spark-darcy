from dataclasses import replace
import hashlib
import json
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/'src'));sys.path.insert(0,str(ROOT))
from perfcollectharmony.hdc import spooled_runner,build_owned_n60_wrapper,build_owned_stop_command
from perfcollectharmony.hdc import _available_pipe_bytes
from perfcollectharmony.owned_probe import ControlEvidence,execute_owned_probe,ProbeSinkError
from perfcollectharmony.raw_spool import RawSpool,SpoolQuotaExceeded
from tools.probe_owned_n60 import synthetic_inputs,synthetic_transport

NONCE='a'*32


class OwnedN60Tests(unittest.TestCase):
    def run_probe(self,directory,scenario='normal',stop_after=35,emit=None):
        request,apps,help_response=synthetic_inputs();events=[];actions=[]
        def sink(event):
            events.append(event)
            if emit:return emit(event)
        result=execute_owned_probe(None,request,Path(directory)/'raw',sink,apps_response=apps,
            help_response=help_response,authorized=True,nonce=NONCE,stop_after=stop_after,
            transport=synthetic_transport(Path(directory)/'stop',scenario,actions))
        return result,events,actions

    def test_single_local_producer_crosses_30_stops_at_35_and_drains_owned_wait(self):
        with tempfile.TemporaryDirectory() as directory:
            result,events,actions=self.run_probe(directory)
            self.assertEqual(('stopped',35,35),(result['status'],result['sample_count'],result['batch_count']))
            self.assertEqual(1,len(actions));self.assertTrue(result['transport']['raw_complete'])
            self.assertTrue(result['transport']['local_process_reaped'])
            self.assertEqual('owned_exit_observed',result['remote_cleanup'])
            self.assertEqual(143,result['owned_wait']['wait_returncode'])
            self.assertEqual(list(range(35)),[e['payload']['samples'][0]['seq'] for e in events if e['event']=='sample_batch'])
            self.assertEqual(1,sum(e['event']=='probe_end' for e in events))

    def test_changed_identity_refuses_stop_and_retains_acknowledged_points(self):
        with tempfile.TemporaryDirectory() as directory:
            result,events,actions=self.run_probe(directory,'mismatch')
            self.assertEqual([],actions);self.assertFalse((Path(directory)/'stop').exists())
            self.assertEqual(('incomplete',35,'unverified'),(result['status'],result['sample_count'],result['remote_cleanup']))
            self.assertIn('stop refused',result['failure'])
            manifest=json.loads((Path(directory)/'raw/manifest.json').read_text(encoding='utf-8'))
            self.assertTrue(manifest['local_process_reaped'])

    def test_finite_60_natural_end_is_distinct_from_active_stop(self):
        with tempfile.TemporaryDirectory() as directory:
            result,_,actions=self.run_probe(directory,stop_after=None)
            self.assertEqual(('complete',60),(result['status'],result['sample_count']))
            self.assertFalse(result['stop_requested']);self.assertEqual([],actions)

    def test_merged_hdc_control_is_separated_from_metric_lines(self):
        with tempfile.TemporaryDirectory() as directory:
            result,_,actions=self.run_probe(directory,'merged')
            self.assertEqual(('stopped',35),(result['status'],result['sample_count']))
            self.assertEqual(1,len(actions));self.assertFalse(result['control_invalid'])

    def test_sink_failure_is_not_acknowledged_or_swallowed(self):
        with tempfile.TemporaryDirectory() as directory:
            def reject(event):
                if event['event']=='sample_batch':raise ValueError('disk unavailable')
            with self.assertRaises(ProbeSinkError):self.run_probe(directory,emit=reject)
            manifest=json.loads((Path(directory)/'raw/manifest.json').read_text())
            self.assertTrue(manifest['local_process_reaped']);self.assertFalse(manifest['outcome']['raw_complete'])

    def test_control_nonce_parent_and_start_are_all_required(self):
        for frame in (f'PCH1 {"b"*32} READY 101 1:500 202 101:600\n',
                      f'PCH1 {NONCE} READY 101 1:500 202 999:600\n'):
            control=ControlEvidence(NONCE);control.feed(frame.encode())
            self.assertIsNone(control.stop_owner());self.assertTrue(control.invalid)
        control=ControlEvidence(NONCE)
        control.feed(f'PCH1 {NONCE} READY 101 1:500 202 101:600\n'.encode())
        control.feed(f'PCH1 {NONCE} EXIT 101 1:500 202 101:601 0\n'.encode())
        self.assertTrue(control.invalid);self.assertIsNone(control.exit)

    def test_preexisting_stop_never_launches_transport(self):
        request,apps,help_response=synthetic_inputs();stop=threading.Event();stop.set()
        with patch('perfcollectharmony.owned_probe.run_owned_n60') as launch:
            with self.assertRaises(ValueError):execute_owned_probe(None,request,'unused',lambda _:None,
                apps_response=apps,help_response=help_response,authorized=True,stop_event=stop)
            launch.assert_not_called()

    def test_commands_are_n60_scoped_and_admission_never_silently_enables(self):
        request,apps,help_response=synthetic_inputs()
        wrapper=build_owned_n60_wrapper(request,NONCE)
        self.assertIn('SP_daemon -N 60 -PID 123 -c -r',wrapper)
        self.assertIn('kill -TERM "$child"',wrapper)
        self.assertNotIn('kill -0',wrapper)
        self.assertIn('wait "$child"; rc=$?',wrapper)
        self.assertIn('current_id=$(ident "$child")',wrapper)
        self.assertIn('[ "$current_id" != "$child_id" ]',wrapper)
        for word in ('pkill','killall','SP_daemon -stop','SP_daemon -clear'):self.assertNotIn(word,wrapper)
        control=ControlEvidence(NONCE);control.feed(f'PCH1 {NONCE} READY 101 1:500 202 101:600\n'.encode())
        command=build_owned_stop_command(control.stop_owner());self.assertIn('kill -USR1 101',command)
        self.assertIn('1:500',command)
        with tempfile.TemporaryDirectory() as directory:
            for req,authorized in ((request,False),(replace(request,rounds=30),True)):
                with self.assertRaises(ValueError):execute_owned_probe(None,req,Path(directory)/'raw',lambda _:None,
                    apps_response=apps,help_response=help_response,authorized=authorized)
            self.assertFalse((Path(directory)/'raw').exists())


class RawSpoolTests(unittest.TestCase):
    def test_three_mib_full_raw_with_bounded_prefix_and_durable_segment_before_callback(self):
        with tempfile.TemporaryDirectory() as directory:
            path=Path(directory)/'raw';observed=0;state={}
            def chunk(stream,data,stamp):
                nonlocal observed
                record=state['spool_segment']
                with (path/'raw.bin').open('rb') as source:
                    source.seek(record['offset']);self.assertEqual(data,source.read(record['bytes']))
                self.assertEqual(hashlib.sha256(data).hexdigest(),record['sha256'])
                observed+=len(data)
            result=spooled_runner((sys.executable,'-c','import sys;sys.stdout.buffer.write(b"x"*(3*1024*1024))'),15,path,
                on_chunk=chunk,on_chunk_state=state.update)
            self.assertTrue(result.transport_ok);self.assertEqual(3*1024*1024,observed)
            self.assertEqual(observed,result.persisted_output_bytes);self.assertLessEqual(len(result.stdout_prefix),65536)
            self.assertFalse(hasattr(result,'stdout'));self.assertFalse(hasattr(result,'output_complete'))
            self.assertEqual(hashlib.sha256(b'x'*observed).hexdigest(),result.persisted_stdout_sha256)

    def test_slow_ack_does_not_cut_off_readable_pipe_after_child_exits(self):
        payload = b'a' * 240
        chunks = []
        def read_limit(pipe):
            return min(_available_pipe_bytes(pipe), 16)
        def slow_ack(stream, data, stamp):
            chunks.append(data)
            time.sleep(.06)

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'raw'
            with patch('perfcollectharmony.hdc._available_pipe_bytes', side_effect=read_limit):
                result = spooled_runner(
                    (sys.executable, '-c', 'import os; os.write(1,b"a"*240)'),
                    5, path, on_chunk=slow_ack)
            self.assertTrue(result.transport_ok)
            self.assertTrue(result.local_process_reaped)
            self.assertEqual(payload, b''.join(chunks))
            self.assertEqual(payload, (path / 'raw.bin').read_bytes())

    def test_quota_marks_incomplete_and_never_offers_unpersisted_chunk(self):
        with tempfile.TemporaryDirectory() as directory:
            chunks=[]
            result=spooled_runner((sys.executable,'-c','import sys;sys.stdout.buffer.write(b"x"*300000)'),10,
                Path(directory)/'raw',max_raw_bytes=65536,on_chunk=lambda s,d,t:chunks.append(d))
            self.assertTrue(result.quota_exceeded);self.assertFalse(result.raw_complete)
            self.assertEqual(sum(map(len,chunks)),result.persisted_output_bytes)
            self.assertGreater(result.unpersisted_observed_bytes,0);self.assertTrue(result.local_process_reaped)

    def test_exclusive_directory_and_index_quota(self):
        with tempfile.TemporaryDirectory() as directory:
            path=Path(directory)/'raw';spool=RawSpool(path,max_segments=1)
            spool.append('stdout',b'a',1)
            with self.assertRaises(SpoolQuotaExceeded):spool.append('stderr',b'b',2)
            spool.finish({'raw_complete':False})
            with self.assertRaises(FileExistsError):RawSpool(path)
            self.assertEqual(b'a',(path/'raw.bin').read_bytes())

    def test_disk_fsync_failure_reaps_owned_child_before_propagating(self):
        with tempfile.TemporaryDirectory() as directory:
            chunks=[]
            with patch('perfcollectharmony.raw_spool.os.fsync',side_effect=OSError('disk error')):
                with self.assertRaisesRegex(OSError,'disk error'):
                    spooled_runner((sys.executable,'-c','import time;print("raw",flush=True);time.sleep(10)'),5,
                        Path(directory)/'raw',on_chunk=lambda *args:chunks.append(args))
            self.assertEqual([],chunks)
            # The manifest is written before its final fsync, and identifies the
            # original failure plus local wait result without claiming raw ACKs.
            manifest=json.loads((Path(directory)/'raw/manifest.json').read_text())
            self.assertTrue(manifest['local_process_reaped'])
            self.assertEqual(0,manifest['indexed_raw_bytes']);self.assertGreater(manifest['physical_raw_bytes'],0)

    def test_index_byte_quota_prevents_write_and_does_not_fake_hash(self):
        with tempfile.TemporaryDirectory() as directory:
            spool=RawSpool(Path(directory)/'raw',max_index_bytes=256)
            spool.append('stdout',b'a',1)
            with self.assertRaises(SpoolQuotaExceeded):spool.append('stdout',b'b',2)
            spool.finish({'raw_complete':False})
            self.assertEqual(hashlib.sha256(b'a').hexdigest(),spool.hashes['stdout'].hexdigest())

    def test_prelaunch_stop_never_spawns_and_ignored_grace_is_incomplete(self):
        with tempfile.TemporaryDirectory() as directory:
            stop=threading.Event();stop.set()
            with patch('perfcollectharmony.hdc.subprocess.Popen') as launch:
                result=spooled_runner(('unused',),5,Path(directory)/'pre',stop_intent_event=stop,on_stop=lambda _:None)
                launch.assert_not_called();self.assertFalse(result.raw_complete)
            intent=threading.Event()
            result=spooled_runner((sys.executable,'-c','import time;print("ready",flush=True);time.sleep(10)'),5,
                Path(directory)/'grace',stop_intent_event=intent,on_stop=lambda _:None,
                on_chunk=lambda *args:intent.set(),stop_grace_s=.1)
            self.assertEqual('stop_grace_timeout',result.reason);self.assertFalse(result.raw_complete)
            self.assertTrue(result.local_process_reaped);self.assertEqual('unverified',result.remote_cleanup)

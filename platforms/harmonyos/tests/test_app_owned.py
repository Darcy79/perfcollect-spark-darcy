from copy import deepcopy
from pathlib import Path
import json
import sys
import tempfile
import threading
import unittest
from unittest.mock import Mock

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/'src'));sys.path.insert(0,str(ROOT))
from perfcollectharmony.adapter import HarmonyAdapter,ADAPTER_CONTRACT
from perfcollectharmony.owned_probe import ProbeSinkError
from perfcollectharmony.raw_spool import verify_owned_spool_archive
from tools.probe_owned_n60 import synthetic_inputs,synthetic_transport


class AppOwnedTests(unittest.TestCase):
    def setup_prepared(self):
        request,apps,help_response=synthetic_inputs()
        adapter=HarmonyAdapter.bounded('synthetic-never-hdc')
        prepared=adapter.prepare_app_owned(apps,'owned-app-test',request.connect_key,request.package,
            help_response=help_response,connection_generation='synthetic',timeout_s=15)
        return adapter,prepared,apps,help_response

    def test_pure_preparation_and_explicit_admission_preserve_30_point_route(self):
        adapter,prepared,apps,help_response=self.setup_prepared()
        self.assertEqual(60,prepared['request']['rounds']);self.assertEqual(123,prepared['target']['pid'])
        self.assertEqual('probe_required',prepared['device_qualification']);self.assertFalse(prepared['ordinary_recording'])
        self.assertFalse(prepared['request']['include_temperature']);self.assertFalse(prepared['limits']['automatic_restart'])
        short=adapter.prepare_app_window(apps,'short','SYNTHETIC','org.example.probe',connection_generation='synthetic')
        self.assertEqual(30,short.rounds)
        transport=Mock()
        with tempfile.TemporaryDirectory() as directory:
            for authorization,accept in ((False,True),(True,False)):
                with self.assertRaises(ValueError):adapter.collect_app_owned(prepared,lambda _:None,
                    spool_directory=Path(directory)/'raw',apps_response=apps,help_response=help_response,
                    authorized=authorization,allow_unverified_remote_stop=accept,transport=transport)
            altered=deepcopy(prepared);altered['request']['include_fps']=True
            with self.assertRaises(ValueError):adapter.collect_app_owned(altered,lambda _:None,
                spool_directory=Path(directory)/'raw',apps_response=apps,help_response=help_response,
                authorized=True,allow_unverified_remote_stop=True,transport=transport)
            transport.assert_not_called();self.assertFalse((Path(directory)/'raw').exists())

    def test_external_stop_event_drives_single_owned_transport_and_public_acks(self):
        adapter,prepared,apps,help_response=self.setup_prepared();stop=threading.Event();events=[];actions=[]
        with tempfile.TemporaryDirectory() as directory:
            path=Path(directory)/'raw'
            def emit(event):
                events.append(event)
                self.assertEqual(ADAPTER_CONTRACT,event['contract_version'])
                if event['event']=='sample_batch' and event['payload']['samples'][0]['seq']==34:stop.set()
                return {'durable':True}
            result=adapter.collect_app_owned(prepared,emit,stop,spool_directory=path,
                apps_response=apps,help_response=help_response,authorized=True,allow_unverified_remote_stop=True,
                transport=synthetic_transport(Path(directory)/'stop',actions=actions))
            self.assertEqual(('cancelled',35,35),(result.status,result.sample_count,result.batch_count));self.assertEqual(1,len(actions))
            samples=[e['payload']['samples'][0] for e in events if e['event']=='sample_batch']
            self.assertEqual(list(range(35)),[s['seq'] for s in samples])
            self.assertEqual((100000,'kB'),(samples[0]['metrics']['mem_pss_kb']['value'],samples[0]['metrics']['mem_pss_kb']['unit']))
            self.assertEqual(25,samples[0]['metrics']['cpu_total_pct']['value'])
            self.assertEqual(10000,samples[0]['metrics']['mem_gpu_kb']['value'])
            self.assertNotIn('fps',samples[0]['metrics']);self.assertNotIn('power_battery_pct',samples[0]['metrics'])
            self.assertEqual(list(range(len(events))),[e['event_seq'] for e in events])
            self.assertTrue(next(e for e in events if e['event']=='sample_batch')['payload']['round_observation']['local_process_running_at_read'])
            terminal=events[-1]['payload'];self.assertEqual('user_stop',terminal['termination_kind'])
            self.assertNotIn('stdout_prefix',terminal['owned_probe']['transport'])
            verify_owned_spool_archive(path,terminal['spool_archive'],'owned-app-test')
            self.assertEqual('probe_required',terminal['device_qualification'])

    def test_source_failure_keeps_public_prefix_and_history_archive(self):
        adapter,prepared,apps,help_response=self.setup_prepared();events=[]
        with tempfile.TemporaryDirectory() as directory:
            path=Path(directory)/'raw'
            result=adapter.collect_app_owned(prepared,events.append,spool_directory=path,
                apps_response=apps,help_response=help_response,authorized=True,allow_unverified_remote_stop=True,
                transport=synthetic_transport(Path(directory)/'stop','source_failure'))
            self.assertEqual(('failed',21),(result.status,result.sample_count))
            terminal=events[-1]['payload'];self.assertEqual('source_failure',terminal['termination_kind'])
            self.assertEqual('unverified',terminal['remote_cleanup']);verify_owned_spool_archive(path,terminal['spool_archive'],'owned-app-test')

    def test_rejected_sink_propagates_without_fabricated_terminal(self):
        adapter,prepared,apps,help_response=self.setup_prepared();events=[]
        with tempfile.TemporaryDirectory() as directory:
            path=Path(directory)/'raw'
            def emit(event):
                events.append(event)
                if event['event']=='sample_batch':return False
            with self.assertRaises(ProbeSinkError):adapter.collect_app_owned(prepared,emit,spool_directory=path,
                apps_response=apps,help_response=help_response,authorized=True,allow_unverified_remote_stop=True,
                transport=synthetic_transport(Path(directory)/'stop'))
            self.assertFalse(any(e['event']=='session_end' for e in events))
            self.assertTrue(json.loads((path/'manifest.json').read_text())['local_process_reaped'])

    def test_stopped_before_launch_is_zero_point_public_session_without_spool(self):
        adapter,prepared,apps,help_response=self.setup_prepared();stop=threading.Event();stop.set();events=[];transport=Mock()
        with tempfile.TemporaryDirectory() as directory:
            path=Path(directory)/'raw'
            result=adapter.collect_app_owned(prepared,events.append,stop,spool_directory=path,
                apps_response=apps,help_response=help_response,authorized=True,allow_unverified_remote_stop=True,transport=transport)
            self.assertEqual(('cancelled',0),(result.status,result.sample_count));transport.assert_not_called()
            self.assertFalse(path.exists());self.assertEqual(['session_info','session_end'],[e['event'] for e in events])

    def test_stop_while_acknowledging_session_info_does_not_launch_or_require_spool(self):
        adapter,prepared,apps,help_response=self.setup_prepared()
        stop=threading.Event();events=[];transport=Mock()
        with tempfile.TemporaryDirectory() as directory:
            path=Path(directory)/'raw'
            def emit(event):
                events.append(event)
                if event['event']=='session_info':stop.set()
            result=adapter.collect_app_owned(prepared,emit,stop,spool_directory=path,
                apps_response=apps,help_response=help_response,authorized=True,
                allow_unverified_remote_stop=True,transport=transport)
            self.assertEqual(('cancelled',0),(result.status,result.sample_count))
            self.assertEqual(['session_info','session_end'],[e['event'] for e in events])
            terminal=events[-1]['payload']
            self.assertFalse(terminal['local_transport_started'])
            self.assertIsNone(terminal['spool_archive'])
            transport.assert_not_called()
            self.assertFalse(path.exists())

    def test_failed_stop_control_drains_raw_without_adding_points(self):
        adapter,prepared,apps,help_response=self.setup_prepared()
        stop=threading.Event();events=[];actions=[]
        with tempfile.TemporaryDirectory() as directory:
            path=Path(directory)/'raw'
            def emit(event):
                events.append(event)
                if event['event']=='sample_batch' and event['payload']['samples'][0]['seq']==34:
                    stop.set()
            result=adapter.collect_app_owned(prepared,emit,stop,spool_directory=path,
                apps_response=apps,help_response=help_response,authorized=True,
                allow_unverified_remote_stop=True,
                transport=synthetic_transport(Path(directory)/'stop','control_failure',actions))
            self.assertEqual(('failed',35),(result.status,result.sample_count))
            self.assertIn('control channel failed',result.reason)
            self.assertEqual(1,len(actions))
            terminal=events[-1]['payload']
            self.assertEqual('unverified',terminal['remote_cleanup'])
            self.assertTrue(terminal['spool_archive']['raw_complete'])
            self.assertIn(b'command exec finished!',(path/'raw.bin').read_bytes())
            self.assertFalse(terminal['owned_probe']['stop_accepted'])
            self.assertTrue(terminal['owned_probe']['transport']['local_process_reaped'])
            verify_owned_spool_archive(path,terminal['spool_archive'],'owned-app-test')

    def test_stop_on_final_ack_preserves_natural_complete(self):
        adapter,prepared,apps,help_response=self.setup_prepared()
        stop=threading.Event();events=[];actions=[]
        with tempfile.TemporaryDirectory() as directory:
            def emit(event):
                events.append(event)
                if event['event']=='sample_batch' and event['payload']['samples'][0]['seq']==59:
                    stop.set()
            result=adapter.collect_app_owned(prepared,emit,stop,spool_directory=Path(directory)/'raw',
                apps_response=apps,help_response=help_response,authorized=True,
                allow_unverified_remote_stop=True,
                transport=synthetic_transport(Path(directory)/'stop','linger_after_finish',actions))
            self.assertEqual(('complete',60),(result.status,result.sample_count))
            self.assertEqual([],actions)
            self.assertEqual('source_ended',events[-1]['payload']['termination_kind'])

    def test_archive_tampering_is_rejected_without_loading_device_code(self):
        adapter,prepared,apps,help_response=self.setup_prepared();stop=threading.Event();events=[]
        with tempfile.TemporaryDirectory() as directory:
            path=Path(directory)/'raw'
            def emit(event):
                events.append(event)
                if event['event']=='sample_batch':stop.set()
            adapter.collect_app_owned(prepared,emit,stop,spool_directory=path,apps_response=apps,
                help_response=help_response,authorized=True,allow_unverified_remote_stop=True,
                transport=synthetic_transport(Path(directory)/'stop'))
            archive=events[-1]['payload']['spool_archive']
            with (path/'raw.bin').open('r+b') as raw:raw.write(b'X')
            with self.assertRaisesRegex(ValueError,'integrity mismatch'):verify_owned_spool_archive(path,archive,'owned-app-test')

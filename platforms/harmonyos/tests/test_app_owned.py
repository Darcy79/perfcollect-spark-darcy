from copy import deepcopy
from dataclasses import replace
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
from perfcollectharmony.hdc import build_owned_n60_wrapper
from perfcollectharmony.owned_probe import ProbeSinkError
from perfcollectharmony.stream_capture import StreamRequest
from perfcollectharmony.raw_spool import verify_owned_spool_archive
from tools.probe_owned_n60 import synthetic_inputs,synthetic_transport


OPTION_HELP = '-f frames\n-t sensors\n-net network\n-g gpu\n'
ALL_OPTIONS = dict(include_temperature=True, include_fps=True, include_network=True, include_gpu=True)


class AppOwnedTests(unittest.TestCase):
    def setup_prepared(self, **options):
        request,apps,help_response=synthetic_inputs()
        if options:
            help_response = replace(help_response, stdout=help_response.stdout + OPTION_HELP)
        adapter=HarmonyAdapter.bounded('synthetic-never-hdc')
        prepared=adapter.prepare_app_owned(apps,'owned-app-test',request.connect_key,request.package,
            help_response=help_response,connection_generation='synthetic',timeout_s=15,**options)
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
                transport=synthetic_transport(Path(directory)/'stop','optional_metrics',actions=actions))
            self.assertEqual(('cancelled',35,35),(result.status,result.sample_count,result.batch_count));self.assertEqual(1,len(actions))
            samples=[e['payload']['samples'][0] for e in events if e['event']=='sample_batch']
            self.assertEqual(list(range(35)),[s['seq'] for s in samples])
            self.assertEqual((100000,'kB'),(samples[0]['metrics']['mem_pss_kb']['value'],samples[0]['metrics']['mem_pss_kb']['unit']))
            self.assertEqual(25,samples[0]['metrics']['cpu_total_pct']['value'])
            self.assertEqual(10000,samples[0]['metrics']['mem_gpu_kb']['value'])
            self.assertEqual('1000',samples[0]['native']['raw_fields']['gpuFrequency'])
            for key in ('fps','refreshrate','frame_intervals_ns','therm_soc_c','net_up_delta',
                        'gpu_load','gpu_cur_freq','therm_gpu_c','jank.sp_frame_intervals',
                        'jank.sp_frame_intervals_big','power_battery_pct'):
                self.assertNotIn(key,samples[0]['metrics'])
            self.assertEqual(4200,samples[0]['metrics']['mem_native_heap_kb']['value'])
            self.assertEqual(800,samples[0]['metrics']['mem_arkts_heap_kb']['value'])
            self.assertEqual(list(range(len(events))),[e['event_seq'] for e in events])
            self.assertTrue(next(e for e in events if e['event']=='sample_batch')['payload']['round_observation']['local_process_running_at_read'])
            terminal=events[-1]['payload'];self.assertEqual('user_stop',terminal['termination_kind'])
            self.assertNotIn('stdout_prefix',terminal['owned_probe']['transport'])
            verify_owned_spool_archive(path,terminal['spool_archive'],'owned-app-test')
            self.assertEqual('probe_required',terminal['device_qualification'])

    def test_optional_command_and_collect_time_help_gate(self):
        adapter,prepared,apps,help_response=self.setup_prepared(**ALL_OPTIONS)
        self.assertEqual('-PID -c -r -f -t -net -g',prepared['readiness']['command_family'])
        self.assertIn('GPU load/frequency',prepared['metrics'])
        self.assertIn('owned_optional_metric_combination: -PID -c -r -f -t -net -g',prepared['unverified'])
        self.assertEqual('probe_required',prepared['device_qualification'])
        command=build_owned_n60_wrapper(StreamRequest(**prepared['request']),'a'*32)
        self.assertEqual(1,command.count('SP_daemon'))
        self.assertNotIn('-PKG',command)
        self.assertNotIn('package',prepared['readiness']['optional_metric_options'])
        _,fps_only,_,_=self.setup_prepared(include_fps=True)
        fps_command=build_owned_n60_wrapper(StreamRequest(**fps_only['request']),'a'*32)
        self.assertIn('SP_daemon -N 60 -PID 123 -c -r -f &',fps_command)
        self.assertNotIn('-PKG',fps_command)
        self.assertIn('SP_daemon -N 60 -PID 123 -c -r -f -t -net -g',command)
        with tempfile.TemporaryDirectory() as directory:
            path=Path(directory)/'raw';transport=Mock()
            for line in OPTION_HELP.splitlines():
                flag=line.split()[0]
                with self.subTest(flag=flag):
                    incomplete=replace(help_response,stdout=help_response.stdout.replace(line+'\n',''))
                    with self.assertRaisesRegex(ValueError,'optional flag absent.*'+flag):
                        adapter.prepare_app_owned(apps,'owned-app-test','SYNTHETIC','org.example.probe',
                            help_response=incomplete,connection_generation='synthetic',**ALL_OPTIONS)
                    with self.assertRaisesRegex(ValueError,'optional flag absent.*'+flag):
                        adapter.collect_app_owned(prepared,lambda _:None,spool_directory=path,
                            apps_response=apps,help_response=incomplete,authorized=True,
                            allow_unverified_remote_stop=True,transport=transport)
            transport.assert_not_called()
            self.assertFalse(path.exists())

    def test_optional_metrics_are_acknowledged_per_round_with_missing_values_and_archive(self):
        adapter,prepared,apps,help_response=self.setup_prepared(**ALL_OPTIONS)
        events=[]
        with tempfile.TemporaryDirectory() as directory:
            path=Path(directory)/'raw'
            transport=Mock(wraps=synthetic_transport(Path(directory)/'stop','optional_metrics'))
            def emit(event):
                events.append(event)
                return {'durable':True}
            result=adapter.collect_app_owned(prepared,emit,spool_directory=path,
                apps_response=apps,help_response=help_response,authorized=True,
                allow_unverified_remote_stop=True,transport=transport)
            transport.assert_called_once()
            self.assertEqual(prepared['request'],events[0]['payload']['capture_request'])
            batches=[e['payload'] for e in events if e['event']=='sample_batch']
            self.assertEqual(60,len(batches))
            self.assertTrue(all(len(batch['samples'])==1 for batch in batches))
            samples=[batch['samples'][0] for batch in batches]
            self.assertEqual(list(range(60)),[s['seq'] for s in samples])
            expected={'fps':59,'refreshrate':120,'frame_intervals_ns':[16666666,100000000,300000000],
                'therm_soc_c':40,'net_up_delta':210,'net_down_delta':918,'gpu_load':32.5,
                'gpu_cur_freq':1000,'jank.sp_frame_intervals':2,'jank.sp_frame_intervals_big':1,
                'cpu_process_pct':12.5,'mem_native_heap_kb':4200,
                'mem_arkts_heap_kb':800}
            for sample in samples:
                metrics=sample['metrics']
                self.assertNotIn('therm_gpu_c', metrics)
                for key,value in expected.items():
                    if sample['seq']!=1 or key.startswith(('cpu_','mem_')):
                        self.assertEqual(value,metrics[key]['value'],key)
                self.assertEqual(('bytes/s','device','native_rate'),tuple(metrics['net_up_delta'][k]
                    for k in ('unit','scope','statistic')))
                self.assertEqual('%',metrics['gpu_load']['unit'])
                self.assertEqual('Hz',metrics['gpu_cur_freq']['unit'])
            missing=samples[1]['metrics']
            for key,reason in (('fps','unknown_na'),('gpu_cur_freq','unknown_na'),
                    ('therm_soc_c','missing_field'),('net_up_delta','missing_field'),
                    ('frame_intervals_ns','missing_field'),('gpu_load','missing_field'),
                    ('jank.sp_frame_intervals','missing_field'),('jank.sp_frame_intervals_big','missing_field')):
                self.assertIsNone(missing[key]['value'])
                self.assertEqual(reason,missing[key]['reason_code'])
            self.assertTrue(batches[0]['round_observation']['local_process_running_at_read'])
            self.assertEqual(('complete',60,60),(result.status,result.sample_count,result.batch_count))
            terminal=events[-1]['payload']
            self.assertEqual(('source_ended',60,60),(terminal['termination_kind'],
                terminal['sample_count'],terminal['batch_count']))
            self.assertTrue(terminal['spool_archive']['raw_complete'])
            verify_owned_spool_archive(path,terminal['spool_archive'],'owned-app-test')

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
            self.assertEqual(('complete',60),(result.status,result.sample_count),
                f'events={[event["event"] for event in events]!r}, '
                f'terminal={events[-1]["payload"] if events else None!r}, actions={actions!r}')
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

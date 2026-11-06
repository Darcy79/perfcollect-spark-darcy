from private_recordings import local_recording
import base64
from copy import deepcopy
from dataclasses import asdict,replace
from pathlib import Path
import sys
import threading
import time
import unittest
from unittest.mock import Mock

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/'src'))
from perfcollectharmony.adapter import HarmonyAdapter
from perfcollectharmony.hdc import CommandResult,build_pid_stream_command
from perfcollectharmony.parser import parse_rounds
from test_native_stream_capture import prepared,NativeProducer,PACKAGE


class TemperatureWindowTests(unittest.TestCase):
    def setUp(self):
        self.adapter=HarmonyAdapter.bounded('synthetic-never-hdc')
        self.apps,self.help=prepared();self.help=replace(self.help,stdout=self.help.stdout+'-t  temperature\n')
        self.request=self.adapter.prepare_app_window(self.apps,'temperature','PHONE',PACKAGE,
            connection_generation='g1',rounds=5,timeout_s=25,include_temperature=True)

    def runner(self,scenario='normal',thermal=b'order:5 soc_thermal=60\norder:6 shell_front=34.341\n'):
        producer=NativeProducer(scenario)
        def run(*args,**kwargs):
            self.command=args[0][-1];callback=kwargs['on_chunk']
            kwargs['on_chunk']=lambda stream,data,stamp:callback(stream,data+thermal if b'order:0' in data else data,stamp)
            return producer(*args,**kwargs)
        return run

    def collect(self,runner=None,callback=None):
        self.events=[];stop=threading.Event()
        def emit(event):
            self.events.append(deepcopy(event))
            if callback is not None:return callback(event,stop)
        return self.adapter.collect_app_window(self.request,emit,stop,apps_response=self.apps,
            help_response=self.help,authorized=True,allow_unverified_remote_stop=True,runner=runner or self.runner())

    def samples(self):return [e['payload']['samples'][0] for e in self.events if e['event']=='sample_batch']

    def test_explicit_flag_only_changes_selected_command_and_requires_bool(self):
        self.assertEqual('SP_daemon -N 30 -PID 123 -c -r',build_pid_stream_command(123,30))
        self.assertEqual('SP_daemon -N 5 -PID 123 -c -r -t',build_pid_stream_command(123,5,include_temperature=True))
        default=self.adapter.prepare_app_window(self.apps,'default','PHONE',PACKAGE,connection_generation='g1')
        self.assertIs(False,default.include_temperature)
        for value in (1,'true',None):
            with self.assertRaises(ValueError):replace(self.request,include_temperature=value).validate()

    def test_missing_or_near_match_help_flag_rejects_before_transport(self):
        runner=Mock()
        for tail in ('','-tt  unrelated\n','-t1  unrelated\n'):
            help_response=replace(self.help,stdout=prepared()[1].stdout+tail)
            with self.assertRaises(ValueError):
                self.adapter.collect_app_window(self.request,lambda _:None,apps_response=self.apps,
                    help_response=help_response,authorized=True,allow_unverified_remote_stop=True,runner=runner)
        runner.assert_not_called()

    def test_temperature_maps_device_scope_and_raw_values_without_accuracy_claim(self):
        result=self.collect()
        self.assertEqual(('complete',5),(result.status,result.sample_count))
        self.assertTrue(self.command.endswith(' -c -r -t'))
        metric=self.samples()[0]['metrics']['therm_shell_front_c']
        self.assertEqual((34.341,'C','device','SP_daemon.shell_front'),
            tuple(metric[k] for k in ('value','unit','scope','source')))
        self.assertEqual('unverified',metric['semantic_status'])
        self.assertEqual('34.341',metric['raw'])
        self.assertTrue(self.events[0]['payload']['capture_request']['include_temperature'])
        self.assertEqual('unverified',self.events[0]['payload']['temperature_request']['combination_validation'])

    def test_missing_na_invalid_temperature_keeps_cpu_pss_and_null_reason(self):
        for thermal,reason in ((b'','missing_field'),(b'order:5 soc_thermal=NA\n','unknown_na'),
                               (b'order:5 soc_thermal=NaN\n','invalid_value')):
            result=self.collect(self.runner(thermal=thermal));self.assertEqual('complete',result.status)
            metric=self.samples()[0]['metrics']['therm_soc_c']
            self.assertIsNone(metric['value']);self.assertEqual(reason,metric['reason_code'])
            self.assertEqual(12.5,self.samples()[0]['metrics']['cpu_process_pct']['value'])
            self.assertEqual(100000,self.samples()[0]['metrics']['mem_pss_kb']['value'])

    def test_cpu_only_readiness_cannot_authorize_other_parameter_combination(self):
        plain=replace(self.request,include_temperature=False)
        ready=self.adapter.probe_stream(plain,lambda _:None,apps_response=self.apps,
            help_response=self.help,authorized=True,runner=NativeProducer())
        self.assertEqual('ready_for_finite_stream',ready['status'])
        runner=Mock();events=[]
        result=self.adapter.collect_stream(self.request,events.append,apps_response=self.apps,
            help_response=self.help,readiness=ready,allow_unverified_remote_stop=True,runner=runner)
        self.assertEqual(('failed',0),(result.status,result.sample_count));runner.assert_not_called()

    def test_stop_and_timeout_retain_valid_temperature_points(self):
        def cancel(event,stop):
            if event['event']=='sample_batch' and event['payload']['samples'][0]['seq']==1:stop.set()
        result=self.collect(callback=cancel)
        self.assertEqual(('cancelled',2),(result.status,result.sample_count))
        self.assertEqual(60,self.samples()[1]['metrics']['therm_soc_c']['value'])
        result=self.collect(self.runner('timeout'))
        self.assertEqual(('failed',4),(result.status,result.sample_count))
        self.assertTrue(all(s['metrics']['therm_shell_front_c']['value']==34.341 for s in self.samples()))

    def test_existing_real_temperature_fields_replay_exact_bytes_not_new_combo_evidence(self):
        raw=(local_recording('real_sp_daemon_last2.txt')).read_bytes()
        rows=parse_rounds(raw.decode());package=rows[0]['ProcAppName'];pid=int(rows[0]['ProcId'])
        apps={'status':'complete','connect_key':'PHONE','apps':[{'package':package,'pids':[pid]}],
            'evidence':{'processes':asdict(CommandResult(('synthetic-ps',),0,
                f'u0 {pid} 570 0 0 0 0 {package}','',received_host_monotonic_ns=time.monotonic_ns()))}}
        self.apps=apps
        self.request=self.adapter.prepare_app_window(apps,'real-fields-replay','PHONE',package,
            connection_generation='offline-only',rounds=2,include_temperature=True)
        def replay(argv,timeout,budget,*,on_chunk,on_chunk_state,**kwargs):
            stamp=time.monotonic_ns()
            on_chunk_state({'local_process_running_at_read':True,'received_host_monotonic_ns':stamp})
            for index in range(0,len(raw),17):on_chunk('stdout',raw[index:index+17],stamp)
            return CommandResult(tuple(argv),0,raw.decode(),'',output_complete=True,local_process_reaped=True)
        result=self.collect(replay)
        self.assertEqual(('complete',2),(result.status,result.sample_count))
        self.assertEqual([60,60],[s['metrics']['therm_soc_c']['value'] for s in self.samples()])
        self.assertEqual([34.341,34.341],[s['metrics']['therm_shell_front_c']['value'] for s in self.samples()])
        restored=b''.join(base64.b64decode(e['payload']['base64']) for e in self.events
            if e['event']=='diagnostic' and e['payload'].get('stage')=='stream_raw_segment')
        self.assertEqual(raw,restored)

from private_recordings import local_recording
import base64
from copy import deepcopy
from dataclasses import asdict,replace
import itertools
from pathlib import Path
import sys
import threading
import time
import unittest
from unittest.mock import Mock, patch

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/'src'))
from perfcollectharmony.adapter import HarmonyAdapter
from perfcollectharmony.hdc import CommandResult,build_pid_stream_command
from perfcollectharmony.parser import parse_rounds
from perfcollectharmony.metrics import map_round
from test_native_stream_capture import prepared,NativeProducer,PACKAGE

OPTIONS=('include_temperature','include_fps','include_network','include_gpu')
FIELDS={'fps':'59','fpsJitters':'16666666;;33333333','refreshrate':'120','networkUp':'210',
    'networkDown':'918','gpu':'41','gpuLoad':'32.5','gpuFrequency':'279000000','gpuPss':'250','memAvailable':'3000','memFree':'100',
    'memTotal':'16000','TotalcpuUsage':'38.5','cpu0Usage':'50','cpu0Frequency':'749000'}


class OptionalMetricsWindowTests(unittest.TestCase):
    def setUp(self):
        self.adapter=HarmonyAdapter.bounded('synthetic-no-hdc');self.apps,self.help=prepared()
        self.help=replace(self.help,stdout=self.help.stdout+'-f frames\n-t sensors\n-net network\n-g gpu\n')
        self.request=self.adapter.prepare_app_window(self.apps,'options','PHONE',PACKAGE,
            connection_generation='g1',rounds=5,**dict.fromkeys(OPTIONS,True))

    def producer(self,scenario='normal',fields=None):
        fields=FIELDS if fields is None else fields;native=NativeProducer(scenario)
        suffix=''.join(f'order:{i+5} {key}={value}\n' for i,(key,value) in enumerate(fields.items())).encode()
        def run(*args,**kwargs):
            self.command=args[0][-1];cb=kwargs['on_chunk']
            kwargs['on_chunk']=lambda stream,data,stamp:cb(stream,data+suffix if b'order:0' in data else data,stamp)
            return native(*args,**kwargs)
        return run

    def collect(self,runner=None,callback=None):
        self.events=[];stop=threading.Event()
        def emit(event):
            self.events.append(deepcopy(event))
            if callback is not None:return callback(event,stop)
        return self.adapter.collect_app_window(self.request,emit,stop,apps_response=self.apps,
            help_response=self.help,authorized=True,allow_unverified_remote_stop=True,runner=runner or self.producer())

    def samples(self):return [e['payload']['samples'][0] for e in self.events if e['event']=='sample_batch']

    def test_all_boolean_combinations_build_one_command_with_safe_package(self):
        commands=set()
        for bits in itertools.product((False,True),repeat=4):
            flags=dict(zip(OPTIONS,bits));cmd=build_pid_stream_command(123,5,package=PACKAGE,**flags)
            commands.add(cmd)
            for flag,enabled in zip(('-t','-f','-net','-g'),bits):self.assertEqual(enabled,flag in cmd.split())
            self.assertNotIn('-PKG',cmd.split())
        self.assertEqual(16,len(commands))
        self.assertEqual('SP_daemon -N 5 -PID 123 -c -r',build_pid_stream_command(123,5))
        self.assertEqual('SP_daemon -N 5 -PID 123 -c -r -f',build_pid_stream_command(123,5,include_fps=True))
        for bad in ('com.example.app;id','bad name'):
            with self.assertRaises(ValueError):build_pid_stream_command(123,5,include_fps=True,package=bad)
        for option in OPTIONS:
            with self.assertRaises(ValueError):build_pid_stream_command(123,5,**{option:1})

    def test_each_requested_help_flag_required_before_launch(self):
        runner=Mock()
        for flag in ('-f','-t','-net','-g'):
            help_response=replace(self.help,stdout='\n'.join(line for line in self.help.stdout.splitlines()
                if not line.startswith(flag+' ')))
            with self.assertRaises(ValueError):
                self.adapter.collect_app_window(self.request,lambda _:None,apps_response=self.apps,
                    help_response=help_response,authorized=True,allow_unverified_remote_stop=True,runner=runner)
        runner.assert_not_called()

    def test_cpu_evidence_never_crosses_optional_parameter_families(self):
        plain=replace(self.request,**dict.fromkeys(OPTIONS,False))
        ready=self.adapter.probe_stream(plain,lambda _:None,apps_response=self.apps,
            help_response=self.help,authorized=True,runner=NativeProducer())
        for option in ('include_fps','include_network','include_gpu'):
            runner=Mock();events=[]
            result=self.adapter.collect_stream(replace(plain,**{option:True}),events.append,
                apps_response=self.apps,help_response=self.help,readiness=ready,
                allow_unverified_remote_stop=True,runner=runner)
            self.assertEqual(('failed',0),(result.status,result.sample_count));runner.assert_not_called()

    def test_all_reported_fields_keep_scopes_units_and_same_round_delivery(self):
        result=self.collect();self.assertEqual(('complete',5),(result.status,result.sample_count))
        self.assertEqual('SP_daemon -N 5 -PID 123 -c -r -f -t -net -g',self.command)
        m=self.samples()[0]['metrics']
        for key,value,unit,scope in (('cpu_total_pct',38.5,'%','device'),('sys_mem_available_kb',3000,'kB','device'),
                ('sys_mem_total_kb',16000,'kB','device'),('sys_mem_free_kb',100,'kB','device'),
                ('mem_gpu_kb',250,'kB','process'),('cpu_0_usage_pct',50,'%','device'),
                ('fps',59,'fps','unknown'),('gpu_load',32.5,'%','device'),
                ('gpu_cur_freq',279000000,'Hz','device'),
                ('net_up_delta',210,'bytes/s','device'),('net_down_delta',918,'bytes/s','device')):
            self.assertEqual((value,unit,scope),tuple(m[key][f] for f in ('value','unit','scope')))
            self.assertEqual('unverified',m[key]['semantic_status'])
        self.assertEqual([16666666,33333333],m['frame_intervals_ns']['value'])
        self.assertEqual('unknown',m['frame_intervals_ns']['scope'])
        self.assertEqual('native_rate',m['net_up_delta']['statistic'])
        for key in ('jank.sp_frame_intervals','jank.sp_frame_intervals_big'):
            self.assertEqual((0,'count','unknown','window_count',['sum']),
                tuple(m[key][field] for field in ('value','unit','scope','statistic'))+(m[key]['view']['summary'],))
        self.assertEqual('unverified',self.events[0]['payload']['optional_metric_request']['combination_validation'])

    def test_native_finite_window_projects_intervals_without_leaking_into_probes(self):
        events = []
        with patch('perfcollectharmony.hdc.bounded_runner', side_effect=self.producer()):
            result = self.adapter.collect_app_window(self.request, events.append, apps_response=self.apps,
                help_response=self.help, authorized=True, allow_unverified_remote_stop=True)
        self.assertEqual(('complete', 5), (result.status, result.sample_count))
        for event in events:
            if event['event'] == 'sample_batch':
                sample, = event['payload']['samples']
                self.assertEqual([16666666, 33333333], sample['frame_intervals_ns'])
                self.assertEqual('unknown', sample['metrics']['frame_intervals_ns']['scope'])
            else:
                self.assertNotIn('frame_intervals_ns', event['payload'])
        probe_events = []
        with patch('perfcollectharmony.hdc.bounded_runner', side_effect=self.producer()):
            self.adapter.probe_stream(self.request, probe_events.append, apps_response=self.apps,
                help_response=self.help, authorized=True)
        probe_samples = [sample for event in probe_events if event['event'] == 'sample_batch'
                         for sample in event['payload']['samples']]
        self.assertEqual(5, len(probe_samples))
        self.assertTrue(all('frame_intervals_ns' not in sample for sample in probe_samples))
        self.collect()
        self.assertTrue(all('frame_intervals_ns' not in sample for sample in self.samples()))

    def test_missing_na_invalid_optional_metrics_do_not_zero_or_drop_cpu_pss(self):
        for fields,reason in (({},'missing_field'),(dict.fromkeys(('fps','fpsJitters','networkUp','gpuLoad'),'NA'),'unknown_na'),
                (dict.fromkeys(('fps','fpsJitters','networkUp','gpuLoad'),'NaN'),'invalid_value')):
            self.assertEqual('complete',self.collect(self.producer(fields=fields)).status)
            m=self.samples()[0]['metrics']
            for key in ('fps','frame_intervals_ns','net_up_delta','gpu_load','sys_mem_available_kb','mem_gpu_kb'):
                self.assertIsNone(m[key]['value'])
                self.assertEqual('missing_field' if key in ('sys_mem_available_kb','mem_gpu_kb') else reason,m[key]['reason_code'])
            self.assertEqual(12.5,m['cpu_process_pct']['value']);self.assertEqual(100000,m['mem_pss_kb']['value'])

    def test_real_zero_stays_zero_separate_gpu_memory_and_load(self):
        self.collect(self.producer(fields={'gpu':'42','gpuLoad':'0','gpuPss':'250','networkUp':'0','fps':'0'}))
        m=self.samples()[0]['metrics']
        self.assertEqual((0,250),(m['gpu_load']['value'],m['mem_gpu_kb']['value']))
        self.assertNotIn('therm_gpu_c',m)
        self.assertEqual('42',self.samples()[0]['native']['raw_fields']['gpu'])
        self.assertEqual(0,m['net_up_delta']['value']);self.assertIsNone(m['net_up_delta']['reason_code'])

    def test_stop_timeout_target_failure_keep_acknowledged_optional_values(self):
        def cancel(event,stop):
            if event['event']=='sample_batch' and event['payload']['samples'][0]['seq']==1:stop.set()
        result=self.collect(callback=cancel);self.assertEqual(('cancelled',2),(result.status,result.sample_count))
        self.assertEqual(59,self.samples()[1]['metrics']['fps']['value'])
        result=self.collect(self.producer('timeout'));self.assertEqual(('failed',4),(result.status,result.sample_count))
        self.assertEqual(918,self.samples()[-1]['metrics']['net_down_delta']['value'])
        result=self.collect(self.producer('later_pid'));self.assertEqual(('failed',1),(result.status,result.sample_count))

    def test_old_real_multi_metric_fields_roundtrip_without_new_combo_claim(self):
        raw=(local_recording('real_sp_daemon_last2.txt')).read_bytes();rows=parse_rounds(raw.decode())
        package=rows[0]['ProcAppName'];pid=int(rows[0]['ProcId'])
        self.apps={'status':'complete','connect_key':'PHONE','apps':[{'package':package,'pids':[pid]}],
            'evidence':{'processes':asdict(CommandResult(('synthetic-ps',),0,
                f'u0 {pid} 570 0 0 0 0 {package}','',received_host_monotonic_ns=time.monotonic_ns()))}}
        self.request=self.adapter.prepare_app_window(self.apps,'golden','PHONE',package,connection_generation='offline',
            rounds=2,**dict.fromkeys(OPTIONS,True))
        def replay(argv,timeout,budget,*,on_chunk,on_chunk_state,**kwargs):
            stamp=time.monotonic_ns();on_chunk_state({'local_process_running_at_read':True})
            for i in range(0,len(raw),31):on_chunk('stdout',raw[i:i+31],stamp)
            return CommandResult(tuple(argv),0,raw.decode(),'',output_complete=True)
        self.assertEqual('complete',self.collect(replay).status)
        for index,sample in enumerate(self.samples()):
            golden=map_round(rows[index],round_index=index,package=package)['metrics']
            for key,item in golden.items():
                self.assertEqual(tuple(item[k] for k in ('value','raw','unit','scope','source')),
                    tuple(sample['metrics'][key][k] for k in ('value','raw','unit','scope','source')))
        restored=b''.join(base64.b64decode(e['payload']['base64']) for e in self.events
            if e['event']=='diagnostic' and e['payload'].get('stage')=='stream_raw_segment')
        self.assertEqual(raw,restored)

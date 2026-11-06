"""Public admission and display boundaries for independent iOS sources."""
import copy
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock,patch
from types import SimpleNamespace

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'collector'))
from platform_capture import BatchReceiver,IOS_COMBINED_PROFILE,IOS_NETWORK_PROFILE,IOS_NETWORK30_PROFILE,read_events
from platform_live import LiveBatchProjection
from ios_backend import IOSBackend


class CombinedPublicTests(unittest.TestCase):
    def network30_receiver(self):
        self.receiver.close();self.path=Path(self.temp.name)/'network30.jsonl'
        self.receiver=BatchReceiver(self.path,self.first['session_id'],'ios',capacity_profile=IOS_NETWORK30_PROFILE)
        self.receiver.emit(self.first)

    def known_instance(self,event):
        event['payload']['samples'][0]['target']['process_instance']={'value':'native-instance-42'}
        return event

    def test_network30_rejects_unknown_instance_before_any_sample_is_durable(self):
        self.network30_receiver()
        for instance in (None,{}, {'value':'unknown'},{'value':''},{'value':'42','reason':'No native instance identifier'}):
            event=self.event('sysmon',0,100,1)
            event['payload']['samples'][0]['target']['process_instance']=instance
            with self.assertRaisesRegex(ValueError,'known native'):self.receiver.emit(event)
        self.assertEqual(self.receiver.count,0)
        self.receiver.emit(self.known_instance(self.event('sysmon',0,100,1)))
        self.receiver.emit(self.known_instance(self.network_event(0,90,2)))
        self.assertEqual(self.receiver.count,2)

    def test_network30_limits_are_independent_from_15s_and_reserve_terminal_events(self):
        self.network30_receiver()
        for i in range(40):self.receiver.emit(self.known_instance(self.event('sysmon',i,i,1+i)))
        with self.assertRaisesRegex(ValueError,'per-source'):
            self.receiver.emit(self.known_instance(self.event('sysmon',40,40,41)))
        for i in range(40):self.receiver.emit(self.event('graphics',i,i,41+i))
        for i in range(32):self.receiver.emit(self.known_instance(self.network_event(i,i,81+i)))
        with self.assertRaisesRegex(ValueError,'112'):
            self.receiver.emit(self.known_instance(self.network_event(32,32,113)))
        for i in range(113,115):
            e=copy.deepcopy(self.first);e.update(event='diagnostic',event_seq=i,payload={'reason':'fixture'});self.receiver.emit(e)
        e=copy.deepcopy(self.first);e.update(event='session_end',event_seq=115,payload={'status':'complete','sample_count':112,'batch_count':112})
        self.receiver.emit(e)
        self.assertEqual(self.receiver.seq,116)

    def test_network30_backend_selects_explicit_window_and_preserves_15s(self):
        backend=IOSBackend(Mock(),Mock(),capture_profile=IOS_NETWORK30_PROFILE)
        self.assertEqual(backend.default_capture_window['rounds'],112)
        backend._stream_injected=False;backend.configure_capture_output(self.path)
        transport=Mock();factory=Mock();factory.return_value.collect.return_value={'status':'complete'}
        with patch.dict(sys.modules,{'perfcollectios':SimpleNamespace(IOSAdapter=factory),
                'perfcollectios.combined_stream':SimpleNamespace(CombinedTransport=transport)}),patch('platform_evidence.publish_archive'):
            backend.set_capture_options({'include_gpu':True});backend.collect('s','d','a',Mock(),Mock())
        transport.assert_called_once_with(self.path.parent,include_gpu=True,max_points=112,duration_s=30,include_network=True,network_window_s=30)
        self.assertEqual(backend.request_type.interactive.call_args.kwargs['event_budget'],116)
        backend.set_capture_profile(IOS_NETWORK_PROFILE)
        self.assertEqual(backend.default_capture_window['rounds'],72)
        self.assertEqual(backend.default_capture_window['duration_s'],15)
        self.assertFalse(backend._include_gpu)

    def test_network_diagnostics_cannot_bypass_total_event_budget(self):
        self.network_receiver()
        for seq in range(1,76):
            event=copy.deepcopy(self.first);event.update(event='diagnostic',event_seq=seq,payload={'reason':'fixture'})
            self.receiver.emit(event)
        with self.assertRaisesRegex(ValueError,'budget'):
            event['event_seq']=76;self.receiver.emit(event)

    def network_receiver(self):
        self.receiver.close()
        self.path=Path(self.temp.name)/'network.jsonl'
        self.receiver=BatchReceiver(self.path,self.first['session_id'],'ios',capacity_profile=IOS_NETWORK_PROFILE)
        self.receiver.emit(self.first)

    def network_event(self,sequence,stamp,event_seq):
        event=self.event('network',sequence,stamp,event_seq)
        sample=event['payload']['samples'][0]
        sample['target']['process_id']=42
        metric=next(iter(sample['metrics'].values()))
        metric.update(value=0,unit='bytes',scope='process',statistic='cumulative_counter')
        sample['metrics']={'network.process_rx_bytes':copy.deepcopy(metric),'network.process_tx_bytes':copy.deepcopy(metric)}
        return event

    def test_network_requires_prior_durable_matching_process_instance_and_byte_semantics(self):
        self.network_receiver()
        with self.assertRaisesRegex(ValueError,'durable Sysmon'):
            self.receiver.emit(self.network_event(0,90,1))
        self.receiver.emit(self.event('sysmon',0,100,1))
        before=self.path.read_bytes()
        for mutate in (lambda s:s['target'].update(process_id=43),
                       lambda s:s['target'].update(process_instance={'value':'different'}),
                       lambda s:s['metrics']['network.process_rx_bytes'].update(unit='bytes/s')):
            event=self.network_event(0,90,2);mutate(event['payload']['samples'][0])
            with self.assertRaises(ValueError):self.receiver.emit(event)
            self.assertEqual(self.path.read_bytes(),before)
        self.receiver.emit(self.network_event(0,90,2))
        self.assertEqual(self.receiver.count,2)
        with self.assertRaisesRegex(ValueError,'sequence'):
            self.receiver.emit(self.network_event(0,95,3))
        with self.assertRaisesRegex(ValueError,'regressed'):
            self.receiver.emit(self.network_event(1,89,3))

    def test_network_profile_keeps_per_source_and_total_limits(self):
        self.network_receiver()
        for i in range(32):self.receiver.emit(self.event('sysmon',i,i,1+i))
        with self.assertRaisesRegex(ValueError,'per-source'):
            self.receiver.emit(self.event('sysmon',32,32,33))
        for i in range(24):self.receiver.emit(self.event('graphics',i,i,33+i))
        for i in range(16):self.receiver.emit(self.network_event(i,i,57+i))
        with self.assertRaisesRegex(ValueError,'72'):
            self.receiver.emit(self.network_event(16,16,73))

    def test_network_backend_is_explicit_and_retains_previous_combined_plan(self):
        backend=IOSBackend(Mock(),Mock(),capture_profile=IOS_COMBINED_PROFILE)
        self.assertFalse(backend._network_mode)
        backend.set_capture_profile(IOS_NETWORK_PROFILE)
        self.assertEqual(backend.default_capture_window['duration_s'],15)
        self.assertEqual(backend.default_capture_window['rounds'],72)
        backend._stream_injected=False;backend.configure_capture_output(self.path)
        transport=Mock();factory=Mock();factory.return_value.collect.return_value={'status':'complete'}
        with patch.dict(sys.modules,{'perfcollectios':SimpleNamespace(IOSAdapter=factory),
                'perfcollectios.combined_stream':SimpleNamespace(CombinedTransport=transport)}),patch('platform_evidence.publish_archive'):
            backend.collect('s','d','a',Mock(),Mock())
        transport.assert_called_once_with(self.path.parent,include_gpu=False,max_points=72,duration_s=15,include_network=True)
        backend.set_capture_profile(IOS_COMBINED_PROFILE)
        self.assertEqual(backend.default_capture_window['duration_s'],30)
        self.assertFalse(backend._network_mode)

    def setUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.path=Path(self.temp.name)/'report.jsonl'
        fixture=list(read_events(Path(__file__).parent/'fixtures/harmony_adapter_synthetic.jsonl'))
        self.first=copy.deepcopy(fixture[0]);self.first['platform']='ios'
        self.batch=copy.deepcopy(next(x for x in fixture if x['event']=='sample_batch'))
        self.receiver=BatchReceiver(self.path,self.first['session_id'],'ios',capacity_profile=IOS_COMBINED_PROFILE)
        self.receiver.emit(self.first)

    def tearDown(self):
        self.receiver.close();self.temp.cleanup()

    def event(self,source,sequence,stamp,event_seq):
        event=copy.deepcopy(self.batch);event.update(platform='ios',event_seq=event_seq)
        payload=event['payload'];payload['batch_id']='batch-'+str(event_seq)
        sample=payload['samples'][0];payload['samples']=[sample]
        sample.update(sample_id='sample-'+str(event_seq),index=0,observation_mode='metric_update',
                      observation_source=source,source_observation_seq=sequence)
        sample['source_timestamp']={'value':stamp,'unit':'ns','clock_domain':'host.monotonic.'+source+'_observation'}
        sample['target']['process_id']=42 if source=='sysmon' else None
        metric=copy.deepcopy(next(iter(sample['metrics'].values())))
        sample['metrics']={'memory.phys_footprint_bytes' if source=='sysmon' else 'fps':metric}
        return event

    def test_cross_source_late_arrival_is_durable_but_same_source_regression_is_rejected(self):
        self.receiver.emit(self.event('sysmon',0,100,1))
        self.receiver.emit(self.event('graphics',0,90,2))
        before=self.path.read_bytes()
        with self.assertRaisesRegex(ValueError,'regressed'):
            self.receiver.emit(self.event('graphics',1,89,3))
        self.assertEqual(self.path.read_bytes(),before)
        self.receiver.emit(self.event('graphics',1,95,3))
        self.assertEqual(self.receiver.count,3)

    def test_source_sequence_clock_identity_and_metric_cannot_be_spoofed(self):
        mutations=[lambda s:s.update(source_observation_seq=True),
                   lambda s:s['source_timestamp'].update(clock_domain='device.unknown'),
                   lambda s:s['target'].update(process_id=42),
                   lambda s:s.update(metrics={'cpu.fake':next(iter(s['metrics'].values()))}),
                   lambda s:s.update(observation_mode='full_snapshot')]
        before=self.path.read_bytes()
        for mutate in mutations:
            event=self.event('graphics',0,90,1);mutate(event['payload']['samples'][0])
            with self.assertRaises(ValueError):self.receiver.emit(event)
            self.assertEqual(self.path.read_bytes(),before)

    def test_source_and_total_event_limits_are_independent(self):
        for i in range(64):self.receiver.emit(self.event('sysmon',i,i+100,i+1))
        with self.assertRaisesRegex(ValueError,'per-source'):
            self.receiver.emit(self.event('sysmon',64,200,65))
        for i in range(32):self.receiver.emit(self.event('graphics',i,i+100,i+65))
        with self.assertRaisesRegex(ValueError,'96'):
            self.receiver.emit(self.event('graphics',32,200,97))

    def test_display_preserves_pid_and_independent_cadence_without_rewriting_arrival(self):
        live=LiveBatchProjection();events=[self.event('sysmon',0,2000000000,1),
            self.event('graphics',0,1000000000,2),self.event('sysmon',1,3000000000,3),
            self.event('graphics',1,2000000000,4)]
        for event in events: state=live.accept(event['payload']['samples'],0)
        self.assertEqual(state['platform_target']['process_id'],42)
        self.assertEqual(state['platform_source_intervals_ms'],{'sysmon':1000,'graphics':1000})
        self.assertEqual([p['time'] for p in state['platform_series']],[1000000000,2000000000,2000000000,3000000000])
        self.assertEqual(events[0]['payload']['samples'][0]['source_timestamp']['value'],2000000000)
        self.assertEqual(len(state['platform_latest']),2)

    def test_backend_constructs_combined_transport_and_preserves_old_choices(self):
        adapter=Mock();adapter.transport.execution='synthetic';request=Mock()
        backend=IOSBackend(adapter,request,capture_profile='sdk_standard_paced_stream',stream_window='short')
        backend.set_capture_profile(IOS_COMBINED_PROFILE)
        self.assertEqual(backend.default_capture_window['duration_s'],30)
        backend._stream_injected=False;backend.configure_capture_output(self.path)
        transport=Mock();factory=Mock();factory.return_value.collect.return_value={'status':'complete'}
        with patch.dict(sys.modules,{'perfcollectios':SimpleNamespace(IOSAdapter=factory),
                'perfcollectios.combined_stream':SimpleNamespace(CombinedTransport=transport)}),patch('platform_evidence.publish_archive'):
            backend.collect('s','d','a',Mock(),Mock())
        transport.assert_called_once_with(self.path.parent,max_points=96,duration_s=30,include_gpu=False)
        backend.set_capture_profile('sdk_standard_paced_stream')
        self.assertEqual(backend.default_capture_window['rounds'],3)

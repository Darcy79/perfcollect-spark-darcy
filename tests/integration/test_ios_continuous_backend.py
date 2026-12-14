"""Public continuous lifecycle/admission; injected worker never opens a device."""
import copy
import json
from pathlib import Path
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch, Mock
from perfcollect.adapters.ios.ios_continuous_backend import IOSContinuousBackend,PROFILE,PROFILES,request_for
from perfcollect.adapters.ios.ios_backend import run_worker
from platform_capture import BatchReceiver,read_events,event_capacity
from perfcollect.capture.platform_live import LiveBatchProjection


class ContinuousBackendTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.root=Path(self.temp.name)
        self.points=json.loads((Path(__file__).parents[1]/'fixtures/ios-continuous-points-v1.json').read_bytes())['points']
        self.run='EXAMPLE-NOT-A-RUN';self.stop=threading.Event();self.cancel=False;self.source_override={}
        self.bundle_main={'pid':4329,'app_id':'com.synthetic.metrics','selection_origin':'exact_bundle_main_owned_snapshot'}
        self.backend=IOSContinuousBackend(SimpleNamespace(transport=SimpleNamespace(execution='synthetic')),
            continuous_worker=self.worker,capture_profile=PROFILE,recording_mode='diagnostic')
        self.path=self.root/'report.jsonl';self.backend.configure_capture_output(self.path)
        policy=self.backend.capture_request_for_session(self.run)
        self.receiver=BatchReceiver(self.path,self.run,'ios',capacity_profile=PROFILE,continuous_request=policy)
        self.live=LiveBatchProjection();self.visible=[]

    def tearDown(self):self.receiver.close();self.temp.cleanup()

    def worker(self,root,serial,app,folder,stop,**kwargs):
        self.assertTrue(kwargs['on_selected']({'format':'ios-owned-target-v1','app_id':app,
            'selected_process':{'pid':self.bundle_main['pid'],'selection':self.bundle_main,
            'instance_status':'matched_discovery_fields'}}))
        self.assertEqual(kwargs['continuous_request']['continuous']['run_id'],self.run)
        counts={s:0 for s in ('app_frames','sysmon','network','graphics')}
        for entry in self.points:
            point=copy.deepcopy(entry['point']);self.assertTrue(kwargs['on_point'](point))
            counts[point['source']]+=1
            self.assertEqual(self.receiver.count,entry['seq']+1)
            self.visible.append(self.live.total)
            if self.cancel:break
        if self.cancel:stop.set()
        source={'status':'stopped' if self.cancel else 'completed','stop_reason':'user_requested' if self.cancel else 'duration_elapsed',
            'delivery':{k:sum(counts.values()) for k in ('confirmed_points','observed_ACKs','locally_confirmed_ACKs')},
            'sources':{s:{'status':'stopped','source_messages_received':n,'source_messages_archived':n,
                'tail_integrity':{'status':'confirmed_drained'},
                'source_messages_fully_derived':n,'read_handoff':{'closed':True,'maximum_read_tasks':1,
                    'unsettled':False,'retained_result':None,'delivery_failure':None}} for s,n in counts.items()},
            'coreprofile_graphics':{'source':'CoreProfile.KDebug.0x31800318','scope':'system_graphics',
                'status':'windows_emitted'},'outer_owner_audit':{'status':'closed'}}
        source.update(copy.deepcopy(self.source_override))
        for name,state in source.get('sources',{}).items():
            state['termination']=({'integrity':{'status':'local_cancel_reply_and_queues_drained',
                'source_stop_reply_required':name=='sysmon','source_stop_reply_observed':name=='sysmon'},'source_error':None}
                if name in ('app_frames','sysmon') else {'closed':True,'cancel_reply_observed':True,'source_error':None,
                    'queues':{'channel_qsize':0,'payload_pending':0,'serial_handler_active':False}})
        return {'status':'returned','public_owner_error':None,'cleanup':[{'status':'closed'}],'result':{'continuous':source}}

    def emit(self,event):
        ack=self.receiver.emit(event)
        if event['event']=='sample_batch' and not ack['duplicate']:
            self.live.accept(event['payload']['samples'],time.time())
        return ack

    def collect(self):
        with patch('perfcollect.adapters.ios.ios_continuous_evidence.seal_archive',return_value={'format':'mock-only'}):
            self.backend.collect(self.run,'fixture-device','com.synthetic.metrics',self.emit,self.stop)
        self.receiver.close();return list(read_events(self.path))

    def test_sysmon_system_windows_reach_public_report_across_packet_boundaries(self):
        from platform_paths import platform_root, use_backend_source
        use_backend_source(platform_root('ios'), 'perfcollectios')
        from perfcollectios.continuous_codec import encode
        from perfcollectios.continuous_projection import Binding, Projector
        from perfcollectios.continuous_storage import Archive, DeliveryArchive

        # The archive codec also recognizes SDK-specific classes. This fixture
        # supplies only built-in plist values and runs without the device SDK.
        sdk_types = SimpleNamespace(NSMutableArray=None, NSDate=None, NSUUID=None)
        sdk = patch.dict(sys.modules, {'pymobiledevice3.dtx.ns_types': sdk_types})
        sdk.start()
        self.addCleanup(sdk.stop)
        target = self.points[0]['point']['sample']['target']
        pid = target['process_id']
        instance = target['process_instance']['value']

        def process(n):
            return {'Processes': {pid: [pid, instance, 24., 2048]},
                    'StartMachAbsTime': 100*n+1, 'EndMachAbsTime': 100*(n+1)}

        def system(n, loads, total=50.):
            return {'StartMachAbsTime': 100*n+1, 'EndMachAbsTime': 100*(n+1),
                    'CPUCount': 2, 'SystemCPUUsage': {'CPU_TotalLoad': total},
                    'PerCPUUsage': [{'CPU_TotalLoad': load} for load in loads]}

        # The pair for process(2) arrives on its own before a heartbeat. The bad
        # breakdown for process(3) must leave the other metrics and process(4) intact.
        # An implausibly long warm-up must not suppress later healthy windows.
        warmup = {**system(0, [20, 30]), 'EndMachAbsTime': 2**60}
        packets = [[warmup, process(0)], [process(1), system(1, [20, 30])],
                   [system(2, [20, 30])], {'k': 1024}, [process(2)],
                   [process(3), system(3, [2, 3])], [system(4, [20, 30]), process(4)],
                   [system(5, [20, 30])], [process(5), system(5, [10, 40])],
                   [process(6), system(6, [0, 0], total=0.)],
                   [process(7)], {'k': 1024}, [system(7, [20, 30])]]
        policy = self.backend.capture_request_for_session(self.run)
        archive = Archive(self.root / 'sysmon-replay', policy)
        source = archive.sources['sysmon']
        projector = Projector(source, Binding(target),
                              process_attrs=['pid', 'uniqueID', 'cpuUsage', 'physFootprint'])
        self.points = []

        def receive(point):
            self.points.append({'seq': len(self.points), 'point': point})
            return True

        delivery = DeliveryArchive(archive, receive)
        try:
            for i, packet in enumerate(packets, 1):
                source.append_native('plist', None, i*100_000_000, encoded_payload=encode(packet))
            source.finish_raw()
            while source.derived_seq < source.confirmed_seq:
                projector.process(source.read_next())
            projector.finish()
            while delivery.deliver_next() is not None:
                pass
            delivery.seal()
        finally:
            source.close_files()
            delivery.close_files()
            archive.close()

        rows = self.collect()
        self.assertEqual(rows[-1]['payload']['status'], 'complete')
        batches = [r['payload'] for r in rows if r['event'] == 'sample_batch']
        samples = [batch['samples'][0] for batch in batches]
        self.assertEqual(len(samples), 9)
        self.assertEqual([s['index'] for s in samples], list(range(9)))
        metrics = [s['metrics'] for s in samples]
        self.assertEqual([m['cpu.system_total_pct']['value'] for m in metrics[:7]],
                         [None, 25., 25., None, 25., None, 0.])
        self.assertIn('warm-up', metrics[0]['cpu.system_total_pct']['reason'])
        refs = batches[2]['continuous_point']['evidence_refs']['native']
        system_ref = metrics[2]['cpu.system_total_pct']['native_ref']
        self.assertIn(system_ref, refs)
        self.assertLess(system_ref['source_seq'], refs[0]['source_seq'])
        self.assertIn('per-core', metrics[3]['cpu.system_total_pct']['reason'])
        conflict = metrics[5]['cpu.system_total_pct']
        self.assertIn('conflict', conflict['reason'].lower())
        self.assertEqual((conflict['native_ref']['source_seq'], conflict['native_row_index']), (8, 0))
        self.assertEqual((conflict['conflicting_native_ref']['source_seq'], conflict['conflicting_native_row_index']), (9, 1))
        conflict_refs = batches[5]['continuous_point']['evidence_refs']['native']
        self.assertEqual({ref['source_seq'] for ref in conflict_refs}, {8, 9})
        self.assertEqual([m['cpu.process_percent_of_core']['value'] for m in metrics[1:8]], [24.]*7)
        self.assertEqual([m['memory.phys_footprint_bytes']['value'] for m in metrics[:8]], [2048]*8)
        self.assertNotIn('cpu.system_total_pct', metrics[7])
        self.assertEqual(set(metrics[8]), {'cpu.system_total_pct'})
        late = metrics[8]['cpu.system_total_pct']
        self.assertEqual(late['value'], 25.)
        self.assertGreater(late['native_ref']['source_seq'], late['matched_process_ref']['source_seq'])
        from perfcollect.reports.platform_export import chart_sample
        self.assertEqual(chart_sample(samples[8])['source_timestamp'], samples[7]['source_timestamp'])
        self.assertEqual(self.live.points[-1]['time'], self.live.points[-2]['time'])

    def test_five_points_are_durable_and_visible_before_worker_returns(self):
        rows=self.collect()
        self.assertEqual(self.visible,[1,2,3,4,5]);self.assertEqual(len(self.live.latest),20)
        self.assertEqual(rows[-1]['payload']['status'],'complete')
        self.assertEqual(rows[-1]['payload']['sample_count'],5)
        self.assertEqual([e['payload']['samples'][0]['index'] for e in rows if e.get('event')=='sample_batch'],list(range(5)))
        self.assertEqual(self.receiver.samples,set());self.assertEqual(self.receiver.batches,set())

    def test_unresolved_bundle_preserves_failure_report_with_no_points(self):
        self.backend._continuous_worker=lambda *args,**kwargs: {'public_owner_error':'bundle unavailable'}
        rows=self.collect()
        self.assertTrue(rows[1]['payload']['target_resolution_failed'])
        self.assertEqual(rows[-1]['payload']['status'],'failed')
        self.assertEqual(rows[-1]['payload']['sample_count'],0)
        self.assertIn('bundle unavailable',rows[-1]['payload']['reason'])

    def test_activity_receipt_cannot_substitute_for_coreprofile(self):
        self.source_override={'native_activity':{'metrics':{'error_code':0},'protocol_resets':0,
            'argument_mismatches':0,'parameter_records_pending':0,'orphan_parameters':0},
            'coreprofile_graphics':None}
        self.assertEqual(self.collect()[-1]['payload']['status'],'failed')

    def test_direct_start_uses_owned_bundle_binding(self):
        self.assertFalse(self.backend.supports_process_selection)
        self.assertFalse(hasattr(self.backend,'process_candidates'))
        self.assertFalse(hasattr(self.backend,'collect_hosted_scene'))
        rows=self.collect()
        info=next(r['payload'] for r in rows if r.get('event')=='session_info')
        self.assertEqual(info['selected_target']['process_id'],4329)
        self.assertNotIn('user_selected_process',info)

    def test_coreprofile_unavailable_keeps_resource_report_and_explains_missing_metrics(self):
        self.source_override={'native_activity':None,'coreprofile_graphics':{
            'source':'CoreProfile.KDebug.0x31800318','scope':'system_graphics','status':'unavailable','reason':'unsupported_kdebug_v3'}}
        terminal=self.collect()[-1]['payload']
        self.assertEqual(terminal['status'],'complete')
        self.assertIn('unsupported_kdebug_v3',terminal['reason'])

    def test_unsealed_coreprofile_is_not_complete(self):
        self.source_override={'coreprofile_graphics':{
            'source':'CoreProfile.KDebug.0x31800318','scope':'system_graphics','status':'unsealed'}}
        self.assertEqual(self.collect()[-1]['payload']['status'],'failed')

    def test_sealed_graphics_gap_keeps_healthy_resource_report(self):
        self.source_override={'status':'degraded','coreprofile_graphics':{
            'source':'CoreProfile.KDebug.0x31800318','scope':'system_graphics','status':'partial',
            'reason':'coreprofile_ingress_overflow','emitted_windows':2,'missing_points':1}}
        terminal=self.collect()[-1]['payload']
        self.assertEqual(terminal['status'],'complete')
        self.assertIn('图形源过载',terminal['reason'])

    def test_partial_graphics_without_gap_evidence_fails(self):
        self.source_override={'status':'degraded','coreprofile_graphics':{
            'source':'CoreProfile.KDebug.0x31800318','scope':'system_graphics','status':'partial',
            'reason':'coreprofile_ingress_overflow','emitted_windows':2,'missing_points':0}}
        self.assertEqual(self.collect()[-1]['payload']['status'],'failed')

    def test_optional_network_unavailable_preserves_completion_and_reason(self):
        worker=self.worker
        def degraded(*args,**kwargs):
            receipt=worker(*args,**kwargs)
            source=receipt['result']['continuous'];source['status']='degraded'
            source['sources']['network'].update(availability='unavailable',reason='selected_PID_mismatch_after_first_reply')
            return receipt
        self.backend._continuous_worker=degraded
        terminal=self.collect()[-1]['payload']
        self.assertEqual(terminal['status'],'complete')
        self.assertEqual(terminal['capability_status'],'degraded')
        self.assertIn('network: selected_PID_mismatch_after_first_reply',terminal['reason'])
        self.assertEqual(terminal['sample_count'],5)

    def test_stop_retains_prefix_without_changing_to_duration_complete(self):
        self.cancel=True;terminal=self.collect()[-1]['payload']
        self.assertEqual(terminal['status'],'cancelled');self.assertEqual(terminal['sample_count'],1)

    def test_outer_owner_pending_cannot_be_reported_as_complete(self):
        self.source_override={'outer_owner_audit':{'status':'pending'}}
        terminal=self.collect()[-1]['payload']
        self.assertEqual(terminal['status'],'failed');self.assertIn('外层资源',terminal['reason'])

    def test_shared_transport_failure_identifies_sender_and_observer(self):
        self.source_override={'error':{'code':'budget_exceeded','stage':'app_frames.source',
            'observer_stage':'app_frames.source','reason':'message too large',
            'transport_origin':{'channel_role':'sysmon'}}}
        terminal=self.collect()[-1]['payload']
        self.assertEqual(terminal['status'],'failed')
        self.assertIn('消息来源：sysmon，观察位置：app_frames.source',terminal['reason'])

    def test_unknown_pending_network_read_cannot_be_reported_as_complete(self):
        worker=self.worker
        def pending(*args,**kwargs):
            receipt=worker(*args,**kwargs)
            receipt['result']['continuous']['sources']['network']['read_handoff']['retained_result']={'state':'cancelled_consumption_unknown'}
            return receipt
        self.backend._continuous_worker=pending
        terminal=self.collect()[-1]['payload']
        self.assertEqual(terminal['status'],'failed');self.assertIn('network',terminal['reason'])

    def test_drained_sysmon_without_source_stop_reply_is_incomplete(self):
        worker=self.worker
        def missing(*args,**kwargs):
            receipt=worker(*args,**kwargs)
            del receipt['result']['continuous']['sources']['sysmon']['termination']['integrity']['source_stop_reply_observed']
            return receipt
        self.backend._continuous_worker=missing
        terminal=self.collect()[-1]['payload']
        self.assertEqual(terminal['status'],'failed')
        self.assertIn('Sysmon',terminal['reason'])

    def test_missing_source_and_unacknowledged_point_are_not_success(self):
        self.source_override={'delivery':{'confirmed_points':5,'observed_ACKs':4,'locally_confirmed_ACKs':4}}
        terminal=self.collect()[-1]['payload']
        self.assertEqual(terminal['status'],'failed');self.assertIn('ACK',terminal['reason'])

    def test_empty_queues_do_not_replace_tail_integrity_proof(self):
        worker=self.worker
        def unknown(*args,**kwargs):
            receipt=worker(*args,**kwargs)
            receipt['result']['continuous']['sources']['network']['tail_integrity']={'status':'unknown'}
            return receipt
        self.backend._continuous_worker=unknown
        terminal=self.collect()[-1]['payload']
        self.assertEqual(terminal['status'],'failed');self.assertIn('尾部完整性',terminal['reason'])

    def test_only_continuous_durations_are_exposed_and_legacy_rejected(self):
        self.assertEqual(self.backend.capture_profiles,[{'id':name,'label':str(seconds//60)+'分钟'}
                         for name,seconds in PROFILES.items()])
        for old in ('ios_app_frames_180s','ios_app_frames_receive_25s','sdk_standard_paced_stream',
                    'sdk_graphics_controlled','sdk_sysmon_graphics_combined_30s',
                    'sdk_sysmon_graphics_network_15s','sdk_sysmon_graphics_network_30s'):
            with self.subTest(old=old):
                with self.assertRaisesRegex(ValueError,'持续采集方案'):
                    self.backend.set_capture_profile(old)
                with self.assertRaisesRegex(ValueError,'持续采集方案'):
                    IOSContinuousBackend(capture_profile=old)
        for profile,seconds in PROFILES.items():
            self.backend.set_capture_profile(profile)
            self.assertEqual(self.backend.default_capture_window['duration_s'],seconds)
            self.assertEqual(self.backend.capture_profile_id,profile)

    def test_default_backend_exposes_manual_without_duration_options(self):
        with patch.dict('os.environ', {}, clear=True):
            backend = IOSContinuousBackend(self.backend.adapter)
        self.assertEqual(backend.capture_profiles, [])
        self.assertEqual(backend.default_capture_window['mode'], 'manual')
        self.assertIsNone(backend.default_capture_window['duration_s'])
        policy = backend.capture_request_for_session('default-manual')['continuous']
        self.assertEqual(policy['stop_policy'], 'manual')
        self.assertIsNone(policy['duration_s'])
        self.assertEqual(policy['schema_version'], 2)
        backend.set_capture_profile(PROFILE + '_60s')
        self.assertEqual(backend.default_capture_window['duration_s'], 60)
        self.assertTrue(backend.capture_profiles)

    def test_user_stop_remains_cancelled_when_optional_frame_source_is_unavailable(self):
        self.cancel = True
        self.source_override = {'coreprofile_graphics': {
            'source': 'CoreProfile.KDebug.0x31800318', 'scope': 'system_graphics',
            'status': 'unavailable', 'reason': 'unsupported_kdebug_v3'}}
        terminal = self.collect()[-1]['payload']
        self.assertEqual((terminal['status'], terminal['stop_reason']), ('cancelled', 'user_requested'))
        self.assertIn('unsupported_kdebug_v3', terminal['reason'])

    def test_manual_sidecar_caps_emit_explicit_missing_state_and_keep_session_stoppable(self):
        from perfcollect.adapters.ios.ios_continuous_contract import SIDECAR_POINT_LIMITS
        from platform_paths import platform_root, use_backend_source
        use_backend_source(platform_root('ios'), 'perfcollectios')
        from perfcollectios import network_state_sidecar, temperature_sidecar
        self.assertEqual(SIDECAR_POINT_LIMITS, {'temperature': temperature_sidecar.FAST_MAX_POINTS,
                                                'network_state': network_state_sidecar.MAX_POINTS})
        self.backend.set_capture_profile('manual')
        self.backend.capture_request_for_session(self.run)
        self.cancel = True
        events = []
        self.receiver.close()
        self.receiver = SimpleNamespace(count=0, close=lambda: None)

        def emit(event):
            events.append(event)
            if event['event'] == 'sample_batch':
                self.receiver.count += 1
                self.live.accept(event['payload']['samples'], time.time())
            return {'durable': True}

        def worker(*args, **kwargs):
            receipt = self.worker(*args, **kwargs)
            for name, limit in SIDECAR_POINT_LIMITS.items():
                point = {'point_seq': limit - 1}
                if name == 'temperature':
                    point.update(format='perfcollectios-temperature-observation-v1',
                                 host_observed_perf_ns=42, metrics={})
                self.assertTrue(kwargs['on_' + name](point))
            return receipt

        self.backend._continuous_worker = worker
        with patch('perfcollect.adapters.ios.ios_continuous_evidence.seal_archive', return_value={'format': 'mock-only'}):
            self.backend.collect(self.run, 'fixture-device', 'com.synthetic.metrics', emit, self.stop)
        statuses = [e['payload'] for e in events if e['payload'].get('kind') == 'ios_sidecar_status_v1']
        self.assertEqual({p['source']: p['point_count'] for p in statuses}, SIDECAR_POINT_LIMITS)
        self.assertTrue(all(p['availability'] == 'unavailable' and p['reason'] == 'point_limit' for p in statuses))
        terminal = events[-1]['payload']
        self.assertEqual((terminal['status'], terminal['stop_reason']), ('cancelled', 'user_requested'))
        self.assertEqual(set(terminal['sidecar_availability']), set(SIDECAR_POINT_LIMITS))

    def test_worker_admits_only_continuous_bundle_main(self):
        from ios_continuous_worker import validate_capture_request
        request={'mode':'capture','target_mode':'bundle_main',
                 'continuous_request':request_for('fixture',60,coreprofile=True)}
        self.assertEqual(validate_capture_request(request),request['continuous_request'])
        for changes in ({'mode':'prepare'}, {'target_mode':'selected'}, {'selection':None}, {'pid':4329},
                        {'receive_audit':False}, {'continuous_request':request_for('fixture',60)}):
            with self.subTest(changes=changes),self.assertRaises(ValueError):
                validate_capture_request(request|changes)

    def test_owned_worker_launches_bundle_mode_and_closes_resources_in_order(self):
        import asyncio
        from types import ModuleType
        from unittest.mock import AsyncMock
        from ios_continuous_worker import execute

        closed=[]
        def closer(name):
            async def close():
                closed.append(name)
            return close

        device=SimpleNamespace(udid='fixture-device',paired=True,all_values={'DeviceClass':'iPhone','ProductVersion':'26.6.1'},
            service=SimpleNamespace(mux_device=SimpleNamespace(connection_type='USB')),
            get_developer_mode_status=AsyncMock(return_value=True),close=closer('lockdown'))
        rsd=SimpleNamespace(aopen=AsyncMock(return_value=object()),aclose=closer('rsd'))
        dvt=SimpleNamespace(connect=AsyncMock(),close=closer('dvt'))
        budget=SimpleNamespace(enable_stream=Mock(),guard=lambda coro:coro,snapshot=lambda:{})
        sdk=SimpleNamespace(budget=budget,connect=AsyncMock(return_value=device),
                            rsd_owner=Mock(return_value=rsd),dvt=Mock(return_value=dvt))

        async def bounded(coro,*args,**kwargs):
            return await coro

        async def capture(owner,config,**options):
            self.assertIs(owner,dvt)
            self.assertEqual(config['app_id'],'com.synthetic.metrics')
            self.assertNotIn('pid',config)
            self.assertTrue(config['coreprofile_graphics_enabled'])
            self.assertIs(options['diagnostics_lockdown'],device)
            self.assertTrue(options['on_selected']({'pid':4329}))
            return {'continuous':{}}

        with patch.object(sys,'path',[str(Path(__file__).resolve().parents[2]/'platforms/ios/src'), *sys.path]):
            from perfcollectios import dvt_api
        package=ModuleType('perfcollectios')
        package.activity_frame_probe=SimpleNamespace(verify_sdk_contract=Mock())
        bindings={'perfcollectios':package,
            'perfcollectios.ios_target_preparation':SimpleNamespace(capture_bundle_frames_owned=capture),
            'perfcollectios.dvt_api':dvt_api,
            'perfcollectios.frame_trace_source':SimpleNamespace(bounded=bounded),
            'perfcollectios.rsd_route':SimpleNamespace(
                version_route=lambda *_:{'route':'windows_usb_rsd_coredevice'},validate_rsd=Mock())}
        request={'mode':'capture','target_mode':'bundle_main','ios_source':str(self.root),
            'serial':'fixture-device','app_id':'com.synthetic.metrics','output':str(self.root/'source'),
            'continuous_request':request_for('fixture',60,coreprofile=True),'network_state_enabled':True}
        accepted=Mock(return_value=True)
        with patch.dict(sys.modules,bindings),patch('perfcollect.adapters.ios.ios_backend.verify_sources') as verify, \
             patch.object(dvt_api,'PmdDvtSDK',return_value=sdk), \
             patch.object(dvt_api,'validate_rsd'):
            result=asyncio.run(execute(request,Mock(),self.stop,accepted))
        verify.assert_called_once_with(self.root)
        accepted.assert_called_once_with({'pid':4329})
        self.assertEqual(result['status'],'returned')
        self.assertEqual(closed,['dvt','rsd','lockdown'])
        self.assertEqual(result['result']['continuous']['outer_owner_audit']['status'],'closed')

    def test_unintegrated_runtime_is_rejected_before_device_discovery(self):
        from unittest.mock import Mock
        self.backend._continuous_worker=run_worker
        self.backend.adapter.discover=Mock(side_effect=AssertionError('must not open device discovery'))
        with patch('perfcollect.adapters.ios.ios_continuous_backend.verify_sources',side_effect=ValueError('source version mismatch')):
            with self.assertRaisesRegex(ValueError,'公共接线'):
                self.backend.devices()
        self.backend.adapter.discover.assert_not_called()

    def test_runtime_preflight_runs_again_before_target_capture(self):
        self.backend._continuous_worker=run_worker
        with patch('perfcollect.adapters.ios.ios_continuous_backend.verify_sources') as verify:
            self.backend.validate_target('fixture-device','com.synthetic.metrics',self.stop)
        verify.assert_called_once_with(self.backend._ios_source)

    def test_receiver_rejects_missing_or_foreign_policy_before_creating_file(self):
        for policy in (None,request_for('another-session',180)):
            target=self.root/'not-created.jsonl'
            with self.assertRaises(ValueError):BatchReceiver(target,self.run,'ios',capacity_profile=PROFILE,continuous_request=policy)
            self.assertFalse(target.exists())
        with self.assertRaises(ValueError):event_capacity('android',PROFILE)

    def test_point_admission_failure_does_not_advance_receiver(self):
        self.receiver.emit({'contract_version':'perfcollect-adapter-v0.1-draft','session_id':self.run,'platform':'ios',
            'adapter_id':'fixture','adapter_version':'1','event_seq':0,'event':'session_info',
            'payload':{'selected_target':self.points[0]['point']['sample']['target']}})
        bad=copy.deepcopy(self.points[0]['point']);bad['sample']['index']=1
        event={'contract_version':'perfcollect-adapter-v0.1-draft','session_id':self.run,'platform':'ios',
            'adapter_id':'fixture','adapter_version':'1','event_seq':1,'event':'sample_batch',
            'payload':{'batch_id':'0','validation':'passed','samples':[bad['sample']],
                'continuous_point':{k:v for k,v in bad.items() if k!='sample'}|{'seq':0}}}
        with self.assertRaises(ValueError):self.receiver.emit(event)
        self.assertEqual(self.receiver.seq,1);self.assertEqual(self.receiver.count,0)


if __name__=='__main__':unittest.main()

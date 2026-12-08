import sys
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import Mock, patch
from dataclasses import dataclass
import tempfile
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'collector'))
from harmony_backend import HarmonyBackend

@dataclass
class Response:
    stdout: str = 'synthetic'


class HarmonyBridgeTests(unittest.TestCase):
    def test_process_candidate_projection_keeps_related_pid_and_receipt(self):
        import threading
        native = {'status': 'complete'}
        self.backend.adapter.apps.return_value = native
        project = Mock(return_value={'candidates':[{'pid':42,'name':'com.host:xweb',
            'metrics':{'cpu_process_pct':{'value':0,'unit':'%'},'mem_pss_kb':{'value':1024,'unit':'kB'}}}],
            'recommended_pid':42,'recommendation':{'observed_complete_candidates':1}})
        select = Mock(return_value={'pid':42,'process_name':'com.host:xweb'})
        with patch.dict(sys.modules, {'perfcollectharmony.process_selection': NS(
                observe_process_candidates=project, select_user_process=select)}):
            result = self.backend.process_candidates('d','com.host',threading.Event())
        self.assertEqual(result['candidates'][0]['selection']['process_name'],'com.host:xweb')
        self.assertEqual(result['capture_rounds'],5)
        self.assertTrue(result['candidates'][0]['recommended'])
        self.assertEqual(result['candidates'][0]['metrics']['cpu_process_pct']['value'],0)
        self.assertNotIn('can_observe',result['candidates'][0])
        self.assertTrue(project.call_args.kwargs['authorized'])
        self.assertEqual(project.call_args.kwargs['total_timeout_s'],20)
        self.assertEqual(self.backend.adapter.apps.call_count,2)
        self.backend.adapter.apps.reset_mock()
        self.backend.client.shell.reset_mock()
        quick = Mock(return_value={'candidates':[{'pid':42,'name':'com.host:xweb'}]})
        with patch.dict(sys.modules, {'perfcollectharmony.process_selection': NS(
                process_candidates=quick, select_user_process=select)}):
            listed = self.backend.process_candidates('d','com.host',threading.Event(), measure=False)
        self.backend.adapter.apps.assert_called_once()
        self.backend.client.shell.assert_not_called()
        self.assertFalse(listed['candidates'][0]['recommended'])
        self.assertEqual(listed['candidates'][0]['selection']['pid'], 42)

    def test_process_observation_requires_current_scope_and_bounds_attempts(self):
        import threading
        self.backend._process_scope = {'serial':'d','package':'com.host','generation':'g',
                                      'attempts':0,'raw':[],'observations':[],'folder':Path(self.temp.name)}
        snapshot = Mock(return_value={'pid':42,'metrics':{}})
        selection = {'pid':42,'process_name':'com.host:xweb','connection_generation':'g'}
        with patch.dict(sys.modules, {'perfcollectharmony.process_selection':NS(probe_process_snapshot=snapshot)}):
            for _ in range(8):
                self.assertTrue(self.backend.observe_process('d','com.host',selection,threading.Event())['ok'])
            with self.assertRaisesRegex(ValueError,'8次'):
                self.backend.observe_process('d','com.host',selection,threading.Event())
            with self.assertRaisesRegex(ValueError,'失效'):
                self.backend.observe_process('other','com.host',selection,threading.Event())
        self.assertEqual(snapshot.call_count,8)

    def test_selected_stream_prepares_subprocess_and_preserves_selection(self):
        import threading
        self.backend._process_scope={'serial':'d','package':'com.host','generation':'g',
                                    'raw':[{'raw':'evidence'}],'observations':[],'folder':Path(self.temp.name)}
        selection={'pid':42,'process_name':'com.host:xweb','connection_generation':'g'}
        request=NS(user_selection={'pid':42,'process_name':'com.host:xweb'})
        prepare=Mock(return_value=request)
        emit=Mock(return_value={'ack':True})
        with patch.dict(sys.modules, {'perfcollectharmony.process_selection':NS(prepare_user_stream=prepare)}):
            self.backend.collect_selected_process('s','d','com.host',selection,emit,threading.Event(),
                                                  scene='game',finite_probe=True)
        self.assertEqual(prepare.call_args.args[0]['pid'],42)
        self.assertEqual(prepare.call_args.kwargs['rounds'],5)
        self.assertIs(self.backend.adapter.probe_stream.call_args.args[0],request)
        forward=self.backend.adapter.probe_stream.call_args.args[1]
        self.assertEqual(forward({'event':'session_info','payload':{}}),{'ack':True})
        self.assertEqual(emit.call_args.args[0]['payload']['user_selected_process']['pid'],42)
        self.backend.adapter.collect.assert_not_called()

    def test_stream_admission_refuses_accumulated_samples_before_ack(self):
        import threading
        prepare,collect=Mock(return_value='request'),Mock(return_value='done')
        emit=Mock(return_value={'durable':True})
        with patch.dict(sys.modules, {'perfcollectharmony.app_window':NS(
                prepare_app_window=prepare,collect_app_window=collect)}):
            self.backend.collect('s','d','example.app',emit,threading.Event())
        forward=collect.call_args.args[2]
        with self.assertRaisesRegex(ValueError,'逐点'):
            forward({'event':'sample_batch','payload':{'samples':[{},{}]}})
        emit.assert_not_called()
        one={'event':'sample_batch','payload':{'samples':[{}]}}
        self.assertEqual(forward(one),{'durable':True})
        emit.assert_called_once_with(one)

    def test_selected_stream_revalidation_failure_never_falls_back(self):
        import threading
        self.backend._process_scope={'serial':'d','package':'com.host','generation':'g','folder':Path(self.temp.name)}
        with patch.dict(sys.modules, {'perfcollectharmony.process_selection':NS(
                prepare_user_stream=Mock(side_effect=ValueError('PID changed')))}):
            with self.assertRaisesRegex(ValueError,'PID changed'):
                self.backend.collect_selected_process('s','d','com.host',
                    {'pid':42,'connection_generation':'g'},Mock(),threading.Event(),finite_probe=True)
        self.backend.adapter.probe_stream.assert_not_called()
        self.backend.adapter.collect.assert_not_called()

    def test_stream_probe_binds_fresh_pid_and_labels_finite_observation(self):
        import threading
        native = {'status': 'complete', 'evidence': {'processes': 'raw'}}
        self.backend.adapter.apps.return_value = native
        select = Mock(return_value=NS(selected_pid=42))
        request_type = Mock(return_value='stream-request')
        emit, stop = Mock(), threading.Event()
        with patch.dict(sys.modules, {
            'perfcollectharmony.hosted_target': NS(select_host_binding=select),
            'perfcollectharmony.stream_capture': NS(StreamRequest=request_type)}):
            self.backend.collect_stream_probe('s', 'd', 'com.host', emit, stop, scene='首页')
        select.assert_called_once_with(native, 's', 'd', 'com.host')
        self.assertEqual(request_type.call_args.args, ('s', 'd', 'com.host', 42))
        self.assertEqual(request_type.call_args.kwargs['rounds'], 5)
        self.assertTrue(request_type.call_args.kwargs['connection_generation'])
        call = self.backend.adapter.probe_stream.call_args
        self.assertTrue(call.kwargs['authorized'])
        self.assertIs(call.kwargs['apps_response'], native)
        event = {'event': 'session_info', 'payload': {}}
        call.args[1](event)
        payload = emit.call_args.args[0]['payload']
        self.assertEqual(payload['public_capture_route'], 'finite_stream_probe')
        self.assertEqual(payload['hosted_target']['mini_program_attribution'], 'unknown')
        self.assertIn('5轮', payload['public_notice'])
        self.assertEqual(event['payload'], {})
        self.backend.adapter.collect.assert_not_called()

    def test_hosted_scene_uses_fresh_snapshot_and_preserves_ack(self):
        import threading
        binding, lifecycle, collect = Mock(), Mock(), Mock(return_value='result')
        select = Mock(return_value=binding)
        make_lifecycle = Mock(return_value=lifecycle)
        module = NS(select_host_binding=select, HostedLifecycle=make_lifecycle, collect_hosted=collect)
        self.backend.request_type = Mock(return_value='request')
        native = {'status': 'complete', 'evidence': {'processes': 'raw'}}
        self.backend.adapter.apps.return_value = native
        emit, stop = Mock(), threading.Event()
        with patch.dict(sys.modules, {'perfcollectharmony.hosted_target': module}):
            self.assertEqual(self.backend.collect_hosted_scene('s', 'd', 'com.host', '首页', emit, stop), 'result')
        self.backend.adapter.apps.assert_called_once_with('d', stop_event=stop, include_labels=False)
        select.assert_called_once_with(native, 's', 'd', 'com.host')
        lifecycle.mark.assert_called_once_with('enter_mini_program', '首页')
        self.assertEqual(collect.call_args.args[:4], (self.backend.adapter, 'request', binding, lifecycle))
        forward = collect.call_args.args[4]
        event = {'event': 'session_info', 'payload': {}}
        self.assertIs(forward(event), emit.return_value)
        self.assertEqual(emit.call_args.args[0]['payload']['host_selection_evidence'], native)
        self.assertEqual(event['payload'], {})
        self.backend.adapter.collect.assert_not_called()

    def test_hosted_binding_failure_never_falls_back(self):
        import threading
        module = NS(select_host_binding=Mock(side_effect=ValueError('ambiguous PID')),
                    HostedLifecycle=Mock(), collect_hosted=Mock())
        with patch.dict(sys.modules, {'perfcollectharmony.hosted_target': module}):
            with self.assertRaisesRegex(ValueError, 'ambiguous PID'):
                self.backend.collect_hosted_scene('s', 'd', 'com.host', '首页', Mock(), threading.Event())
        module.collect_hosted.assert_not_called()
        self.backend.adapter.collect.assert_not_called()

    def test_bridge_selects_bounded_transport_for_all_device_queries(self):
        adapter = Mock()
        limits = dict(max_duration_s=100, max_samples=120, max_raw_bytes=65536,
                      max_segments=200, max_index_bytes=65536)
        adapter.app_recording_limits.return_value = limits
        factory = Mock(return_value=adapter)
        modules = {
            'perfcollectharmony': NS(__file__=Path(__file__).resolve().parents[1] /
                                    'platforms/harmonyos/src/perfcollectharmony/__init__.py'),
            'perfcollectharmony.hdc': NS(HdcClient=Mock(), find_hdc=Mock(return_value='hdc-path')),
            'perfcollectharmony.adapter': NS(HarmonyAdapter=NS(bounded=factory)),
            'perfcollectharmony.core': NS(CaptureRequest=Mock()),
            'perfcollectharmony.app_discovery': NS(discover_apps=Mock()),
        }
        with patch.dict(sys.modules, modules):
            backend = HarmonyBackend()
        factory.assert_called_once_with('hdc-path', output_budget_bytes=2 * 1024 * 1024)
        self.assertEqual({key: backend.default_capture_window[key] for key in limits}, limits)
        self.assertIs(backend.client, adapter.client)

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.backend = HarmonyBackend.__new__(HarmonyBackend)
        self.backend.client = Mock()
        self.backend.client.shell.return_value = Response()
        self.backend.client.process_identity.return_value = {}
        self.backend.adapter = Mock()
        self.backend.adapter.apps.return_value = {}
        self.backend._device_info = {}
        self.backend._discovery_models = {}
        self.backend._discovery_ids = {}
        self.backend.set_process_evidence_root(self.temp.name)

    def test_devices_keep_offline_and_exclude_uart(self):
        self.backend.client.list_targets.return_value = (NS(ok=True), [
            NS(connect_key='online', usable=True, state='Connected', is_uart=False),
            NS(connect_key='offline', usable=False, state='Offline', is_uart=False),
            NS(connect_key='uart', usable=True, state='Connected', is_uart=True)])
        devices = self.backend.devices()
        self.assertEqual([d['serial'] for d in devices], ['online', 'offline'])
        self.assertEqual(devices[0]['state'], 'device')
        self.assertNotEqual(devices[1]['state'], 'device')
        self.assertTrue(all(d['platform'] == 'harmonyos' for d in devices))

    def test_failed_enumeration_is_not_empty_success(self):
        self.backend.client.list_targets.return_value = (NS(ok=False, combined_output='hdc unavailable'), [])
        with self.assertRaisesRegex(RuntimeError, 'hdc unavailable'):
            self.backend.devices()

    def test_discovery_model_cached_only_while_connected(self):
        phone = NS(connect_key='private-key', usable=True, state='Connected', is_uart=False)
        self.backend.client.list_targets.return_value = (NS(ok=True), [phone])
        self.backend.client.shell.return_value = NS(ok=True,stdout='MODEL-C')
        for _ in range(2):
            self.assertEqual(self.backend.devices()[0]['model'], 'MODEL-C')
        self.backend.client.shell.assert_called_once_with('private-key', 'param get const.product.model', timeout_s=2)
        self.backend.client.list_targets.return_value = (NS(ok=True), [])
        self.backend.devices()
        self.assertFalse(self.backend._discovery_models)

    def test_apps_preserve_failure_and_partial_warnings(self):
        self.backend.adapter.apps.return_value = {'status':'complete', 'apps':[
            {'package':'example.app','foreground':None, 'display_name':'中文应用'}], 'warning':'foreground unknown'}
        data = self.backend.apps('device')
        self.assertTrue(data['ok'])
        self.assertEqual(data['apps'][0]['pkg'], 'example.app')
        self.assertEqual(data['apps'][0]['label'], '中文应用')
        self.assertEqual(data['warnings'], ['foreground unknown'])
        self.backend.adapter.apps.return_value = {'status':'failed', 'apps':[], 'failure':'permission denied'}
        self.assertFalse(self.backend.apps('device')['ok'])
        self.backend.adapter.apps.return_value['failure'] = {'code':'device_unavailable', 'reason':'explicit selected device is unavailable'}
        self.assertIn('恢复连接', self.backend.apps('device')['error'])

    def test_apps_save_original_label_query_without_extra_queries(self):
        import json
        native = {'status':'complete','apps':[],
                  'label_query':{'state':'queried'},
                  'label_diagnostics':{'reason':'unresolved_resource_id'},
                  'evidence':{'labels':{'stdout':'raw resource id'}}}
        self.backend.adapter.apps.return_value = native
        result = self.backend.apps('device')
        self.backend.adapter.apps.assert_called_once()
        self.assertTrue(self.backend.adapter.apps.call_args.kwargs['include_labels'])
        self.assertTrue(self.backend.adapter.apps.call_args.kwargs['include_installed'])
        saved = json.loads(Path(result['label_evidence_path']).read_text(encoding='utf-8'))
        self.assertEqual(saved, native)
        self.assertEqual(result['label_diagnostics'], native['label_diagnostics'])
        result['label_query']['state'] = 'changed'
        self.assertEqual(native['label_query']['state'], 'queried')

    def test_preparation_wifi_recovers_selected_phone_once(self):
        serial = '192.168.10.249:65512'
        self.backend._wifi_selection = (serial, 'verified-id')
        self.backend._wifi_query_lock = threading.Lock()
        self.backend.connect_endpoint = Mock()
        self.backend._physical_identity = Mock(return_value='verified-id')
        offline = {'status':'failed', 'failure':{'code':'device_unavailable'}}
        ready = {'status':'complete', 'apps':[{'package':'example.app','pids':[17]}]}
        self.backend.adapter.apps.side_effect = [offline, ready, offline, offline]
        self.assertTrue(self.backend.apps(serial)['ok'])
        result = self.backend.application_readiness(serial, 'example.app', threading.Event(), force=True)
        self.assertFalse(result['ok'])
        self.assertEqual(self.backend.connect_endpoint.call_count, 2)
        self.backend.connect_endpoint.assert_called_with(serial)
        self.assertEqual(self.backend.adapter.apps.call_count, 4)

    def test_preparation_wifi_blocks_changed_identity_until_reselection(self):
        serial = '192.168.10.249:65512'
        self.backend._wifi_selection = (serial, 'original')
        self.backend._wifi_query_lock = threading.Lock()
        self.backend.connect_endpoint = Mock()
        self.backend._physical_identity = Mock(return_value='different')
        self.backend.adapter.apps.return_value = {'status':'failed', 'failure':{'code':'device_unavailable'}}
        for _ in range(2):
            with self.assertRaisesRegex(RuntimeError, '身份'):
                self.backend.apps(serial)
        self.backend.connect_endpoint.assert_called_once_with(serial)
        self.backend.adapter.apps.assert_called_once()

    def test_application_readiness_reuses_catalog_then_refreshes_only_process_snapshot(self):
        import threading
        self.backend.adapter.apps.return_value={'status':'complete','apps':[
            {'package':'example.app','display_name':'应用','pids':[],'running':False,
             'capture_identity_supported':True}], 'listing_scope':'running_and_bm_label_catalog',
             'catalog_count':1,'running_count':0}
        apps=self.backend.apps('device')
        self.assertFalse(apps['apps'][0]['running'])
        self.assertEqual(apps['listing_scope'],'running_and_bm_label_catalog')
        not_running=self.backend.application_readiness('device','example.app',threading.Event())
        self.assertFalse(not_running['ok'])
        self.assertIn('先在手机打开',not_running['notice'])
        self.assertEqual(self.backend.adapter.apps.call_count, 2)
        self.backend.adapter.apps.return_value={'status':'complete','apps':[
            {'package':'example.app','pids':[42]}]}
        ready=self.backend.application_readiness('device','example.app',threading.Event(),force=True)
        self.assertTrue(ready['ok'])
        self.assertFalse(self.backend.adapter.apps.call_args.kwargs['include_labels'])
        self.assertNotIn('include_installed',self.backend.adapter.apps.call_args.kwargs)
        self.backend.adapter.apps.return_value['listing_scope']='installed_catalog'
        self.assertIn('设备返回的应用目录',self.backend.apps('device')['application_notice'])

    def test_application_readiness_blocks_cancelled_failed_and_unsupported_targets(self):
        import threading
        stop=threading.Event();stop.set()
        self.assertFalse(self.backend.application_readiness('d','example.app',stop)['ok'])
        self.backend.adapter.apps.assert_not_called()
        stop.clear()
        self.backend.adapter.apps.return_value={'status':'failed','apps':[]}
        self.assertFalse(self.backend.application_readiness('d','example.app',stop,force=True)['ok'])
        self.backend._remember_apps('d',{'status':'complete','apps':[
            {'package':'example.123','pids':[],'capture_identity_supported':False}]})
        self.assertIn('尚未支持',self.backend.application_readiness('d','example.123',stop)['notice'])

    def test_metadata_is_display_only_and_cleared_after_failed_preflight(self):
        self.backend.adapter.preflight.return_value = {'status':'ready', 'target':{
            'connect_key':'device', 'metadata':{'model':{'value':'phone'}, 'os':{'value':'version'},
                                               'transport':{'value':'usb'},
                                               'ram_nominal_gb':{'value':12,'source':'hidumper -c base:ohos.boot.vendor.ddrsize'},
                                               'ram_total_bytes':{'value':12223909888},
                                               'network_state':{'state':'cellular','display_label':'移动网络'}}}}
        self.assertEqual(self.backend.prepare('device'), 'device')
        self.assertEqual(self.backend.revalidate_connection('device'), 'device')
        self.backend.adapter.preflight.assert_called_with('device', include_metadata=False)
        info = self.backend.device_info('device')
        self.assertEqual(info['system_version'], 'version')
        self.assertEqual(info['ram_nominal_gb'], 12)
        self.assertEqual(info['ram_total_bytes'], 12223909888)
        self.assertEqual(info['ram_nominal_source'], info['metadata']['ram_nominal_gb']['source'])
        self.assertEqual(info['network_state']['state'], 'cellular')
        info['metadata']['model']['value'] = 'modified'
        self.assertEqual(self.backend.device_info('device')['model'], 'phone')
        self.backend.adapter.preflight.return_value = {'status':'failed', 'failure':'offline'}
        with self.assertRaisesRegex(RuntimeError, 'offline'):
            self.backend.revalidate_connection('device')
        self.assertIsNone(self.backend.device_info('device'))

    def test_ordinary_start_overlaps_reads_and_discards_snapshot_on_connection_change(self):
        import threading
        backend = self.backend
        backend.capture_profile = 'app_recording'
        backend._app_help = Mock()
        stop = threading.Event()
        for changed in (False, True):
            backend._app_help.get.reset_mock()
            querying, validated = threading.Event(), threading.Event()
            backend._device_info['d'] = {}
            snapshot = {'status':'complete'}
            def query(serial, stop_event):
                backend._app_help.get.assert_called_once_with(serial)
                self.assertIs(stop_event, stop)
                querying.set()
                self.assertTrue(validated.wait(3))
                return snapshot
            def validate(serial):
                self.assertTrue(querying.wait(3))
                if changed:
                    backend._device_info[serial] = {}
                validated.set()
            backend.adapter.recording_target_snapshot.side_effect = query
            with patch.object(backend, 'revalidate_connection', side_effect=validate):
                collect = backend.prepare_ordinary_capture('d', stop)
            if changed:
                self.assertEqual(collect, backend.collect)
            else:
                self.assertIs(collect.keywords['startup_snapshot'], snapshot)
                self.assertIs(collect.keywords['help_response'], backend._app_help.get.return_value)

    def test_reset_removes_device_metadata(self):
        self.backend._device_info['old'] = {'model':'old'}
        self.backend.reset()
        self.assertIsNone(self.backend.device_info('old'))

    def test_collect_uses_selected_identity_and_manual_stop(self):
        import threading
        emit, stop = Mock(return_value='ack'), threading.Event()
        prepare, collect = Mock(return_value='request'), Mock(return_value='done')
        with patch.dict(sys.modules, {'perfcollectharmony.app_window':NS(
                prepare_app_window=prepare,collect_app_window=collect)}):
            self.assertEqual(self.backend.collect('session','device','example.app',emit,stop),'done')
        self.assertEqual(prepare.call_args.args[1:],('session','device','example.app'))
        self.assertEqual(prepare.call_args.kwargs['rounds'],30)
        self.assertEqual(prepare.call_args.kwargs['timeout_s'],45)
        self.assertIs(collect.call_args.args[3],stop)
        self.assertEqual(collect.call_args.args[2]({'event':'session_info','payload':{}}),'ack')
        self.assertEqual(emit.call_args.args[0]['payload']['public_capture_route'],'ordinary_app_window')
        self.backend.adapter.collect.assert_not_called()

    def test_ordinary_app_binding_failure_does_not_use_legacy_collection(self):
        import threading
        collect=Mock()
        with patch.dict(sys.modules, {'perfcollectharmony.app_window':NS(
                prepare_app_window=Mock(side_effect=ValueError('target disappeared')),
                collect_app_window=collect)}):
            with self.assertRaisesRegex(ValueError,'target disappeared'):
                self.backend.collect('s','d','example.app',Mock(),threading.Event())
        collect.assert_not_called()
        self.backend.adapter.collect.assert_not_called()

    def test_temperature_is_explicit_finite_request_and_preserves_public_notice(self):
        import threading
        self.backend._include_temperature=True
        self.backend.default_capture_window={'rounds':5,'timeout_s':25,'metrics':['CPU','PSS','设备温度']}
        prepare,collect=Mock(return_value='request'),Mock(return_value='done')
        emit=Mock(return_value='ack')
        with patch.dict(sys.modules, {'perfcollectharmony.app_window':NS(
                prepare_app_window=prepare,collect_app_window=collect)}):
            self.backend.collect('s','d','example.app',emit,threading.Event())
        self.assertIs(prepare.call_args.kwargs['include_temperature'],True)
        self.assertEqual(prepare.call_args.kwargs['rounds'],5)
        self.assertEqual(prepare.call_args.kwargs['timeout_s'],25)
        collect.call_args.args[2]({'event':'session_info','payload':{}})
        payload=emit.call_args.args[0]['payload']
        self.assertEqual(payload['public_capture_window']['rounds'],5)
        self.assertIn('尚未经真机验证',payload['public_notice'])

    def test_temperature_option_rejects_ambiguous_values_before_backend_import(self):
        with self.assertRaisesRegex(ValueError,'bool'):
            HarmonyBackend(include_temperature='true')
        with patch.dict('os.environ',{'PERFCOLLECT_HARMONY_TEMPERATURE':'yes'}):
            with self.assertRaisesRegex(ValueError,'0 or 1'):
                HarmonyBackend()

    def test_optional_metric_flags_forward_without_enabling_other_groups(self):
        import threading
        self.backend._include_fps=True
        self.backend._include_network=True
        self.backend.default_capture_window={'rounds':5,'timeout_s':25,'metrics':['CPU','PSS','源FPS','网络原值']}
        prepare,collect=Mock(return_value='request'),Mock(return_value='done')
        with patch.dict(sys.modules, {'perfcollectharmony.app_window':NS(
                prepare_app_window=prepare,collect_app_window=collect)}):
            self.backend.collect('s','d','example.app',Mock(),threading.Event())
        options=prepare.call_args.kwargs
        self.assertIs(options['include_fps'],True)
        self.assertIs(options['include_network'],True)
        self.assertNotIn('include_gpu',options)
        self.assertNotIn('include_temperature',options)
        self.assertEqual(options['rounds'],5)

    def test_owned_library_wiring_uses_current_inputs_and_same_stop(self):
        import threading
        self.backend.capture_profile='owned_n60'
        for name in ('temperature','fps','network','gpu'):
            setattr(self.backend,'_include_'+name,True)
        self.backend.capture_notice='受控采集'
        self.backend.default_capture_window={'rounds':60,'timeout_s':90}
        self.backend.configure_capture_output(Path(self.temp.name)/'capture.jsonl')
        self.backend.adapter.prepare_app_owned.return_value={'device_qualification':'probe_required'}
        stop=threading.Event();emit=Mock(return_value={'durable':True})
        self.backend.collect('s','d','example.app',emit,stop)
        for name in ('temperature','fps','network','gpu'):
            self.assertIs(self.backend.adapter.prepare_app_owned.call_args.kwargs['include_'+name],True)
        args=self.backend.adapter.collect_app_owned.call_args
        self.assertIs(args.args[2],stop)
        self.assertEqual(args.kwargs['spool_directory'],Path(self.temp.name)/'owned-raw')
        args.args[1]({'event':'session_info','payload':{}})
        self.assertEqual(emit.call_args.args[0]['payload']['public_capture_route'],'controlled_app_owned_n60')
        self.backend.adapter.collect.assert_not_called()

    def test_manual_recording_wiring_preserves_durable_ack_and_stop(self):
        import threading
        self.backend.capture_profile='app_recording'
        self.backend.capture_notice='手动采集'
        self.backend.default_capture_window={'mode':'manual','rounds':None}
        self.backend._include_fps=True
        self.backend.configure_capture_output(Path(self.temp.name)/'capture.jsonl')
        self.backend.adapter.prepare_app_recording.return_value={'ordinary_recording':True}
        self.backend.adapter.recording_target_snapshot.return_value = {'status': 'complete', 'apps': []}
        stop=threading.Event(); ack={'durable':True}; emit=Mock(return_value=ack)
        self.backend.collect('s','d','example.app',emit,stop)
        self.backend.adapter.recording_target_snapshot.assert_called_once_with('d', stop_event=stop)
        self.backend.adapter.apps.assert_not_called()
        args=self.backend.adapter.collect_app_recording.call_args
        self.assertIs(args.args[2],stop)
        self.assertTrue(args.kwargs['authorized'])
        self.assertIs(args.args[1]({'event':'session_info','payload':{}}),ack)
        self.assertEqual(emit.call_args.args[0]['payload']['public_capture_route'],'app_recording')
        self.assertTrue(self.backend.adapter.prepare_app_recording.call_args.kwargs['include_fps'])
        self.backend.adapter.collect_app_owned.assert_not_called()
        self.assertNotIn('wechat_game', self.backend.adapter.prepare_app_recording.call_args.kwargs)
        self.backend.collect('s2','d','com.tencent.wechat',emit,stop)
        options = self.backend.adapter.prepare_app_recording.call_args.kwargs
        self.assertIs(options['wechat_game'], True)
        self.assertIs(options['stop_event'], stop)

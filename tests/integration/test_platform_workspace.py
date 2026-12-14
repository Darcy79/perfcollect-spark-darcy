import json
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch
from perfcollect.workbench.workspace import Preparation
from perfcollect.adapters.platform_workspace import run_platform_capture
from perfcollect.adapters.harmonyos.harmony_workspace import HARMONY_CAPTURE_POLICY
from perfcollect.capture.platform_capture_policy import ApplicationCapturePolicy
from fixtures.platform_fake_backend import FakeBackend, PACKAGE
from perfcollect.workbench.web import WebServer


def until(predicate):
    deadline=time.monotonic()+4
    while not predicate():
        if time.monotonic()>deadline:raise AssertionError("timed out")
        time.sleep(.01)


class PlatformWorkspaceTests(unittest.TestCase):
    def test_preflight_timeout_keeps_target_page_until_user_starts_again(self):
        self.backend.revalidate_connection = Mock(side_effect=[TimeoutError('设备复核超时'), None])
        attempts = 0
        def take_request():
            nonlocal attempts
            attempts += 1
            if attempts == 2:
                self.assertEqual(self.web.status['phase'], 'waiting')
                self.assertIn('设备复核超时', self.web.status['start_validation_error'])
                self.assertFalse(list(Path(self.temp.name).rglob('*.jsonl')))
                return None
            return {'name': PACKAGE}
        self.web.take_start_request = take_request
        run_platform_capture(self.web, 'FAKE-HARMONY', self.backend,
                             platform='harmonyos', policy=HARMONY_CAPTURE_POLICY)
        self.assertEqual(self.backend.revalidate_connection.call_count, 2)

    def test_warmup_owner_is_closed_after_capture_or_preparation_failure(self):
        self.backend.warmup=Mock()
        self.backend.close_warmup=Mock()
        self.run_immediately()
        self.backend.warmup.assert_called_once_with('FAKE-HARMONY')
        self.backend.close_warmup.assert_called_once_with()
        self.backend.close_warmup.reset_mock()
        self.backend.warmup.side_effect=RuntimeError('warmup fixture failure')
        with self.assertRaisesRegex(RuntimeError,'warmup fixture failure'):
            self.run_immediately()
        self.backend.close_warmup.assert_called_once_with()

    def test_start_revalidates_connection_without_repeating_catalog_preparation(self):
        self.backend.revalidate_connection=Mock()
        self.backend.prepare=Mock()
        self.backend.device_info=Mock(return_value={'connection':{'label':'Wi-Fi'}})
        self.run_immediately()
        self.backend.revalidate_connection.assert_called_once_with('FAKE-HARMONY')
        self.backend.prepare.assert_not_called()
        self.assertEqual(self.web.status['connection']['label'],'Wi-Fi')

    def test_application_refresh_calls_backend_refresh_without_changing_normal_lookup(self):
        self.backend.apps=Mock(return_value={'ok':True,'apps':[]})
        self.backend.refresh_apps=Mock(return_value={'ok':True,'apps':[{'pkg':'fresh.app'}]})
        self.run_immediately()
        self.assertEqual(self.web.list_device_apps()['apps'],[])
        self.assertEqual(self.web.list_device_apps(force=True)['apps'],[{'pkg':'fresh.app'}])
        self.backend.apps.assert_called_once_with('FAKE-HARMONY')
        self.backend.refresh_apps.assert_called_once_with('FAKE-HARMONY')

    def test_persistence_timing_survives_coarse_monotonic_clock(self):
        # Reproduce Windows GetTickCount64 returning one tick throughout a write.
        with patch('perfcollect.adapters.platform_workspace.time.monotonic_ns',return_value=1000000000):
            self.run_immediately()
        self.assertGreater(self.web.status['platform_persist_ms'],0)

    def test_process_scene_switch_preserves_mode_and_selects_related_process(self):
        from perfcollect.adapters.platform_targets import PROCESS_SELECTION
        self.backend.supports_process_selection = True
        self.backend.supports_stream_probe = True
        receipt={'pid':42,'process_name':PACKAGE+':worker'}
        self.backend.process_candidates=Mock(return_value={'ok':True,'capture_route':'finite_stream_probe',
            'candidates':[{'pid':42,'name':receipt['process_name'],'selection':receipt}]})
        original=self.backend.collect
        self.backend.collect_selected_process=Mock(side_effect=lambda sid,dev,pkg,selected,emit,stop,**kw:
                                                   original(sid,dev,pkg,emit,stop))
        take=self.web.take_start_request
        def choose():
            self.assertTrue(self.web.switch_cb(PACKAGE,PROCESS_SELECTION)[0])
            self.assertEqual(self.web.status['process_pattern'],PROCESS_SELECTION)
            token=self.web.probe_candidates()['candidates'][0]['selection_id']
            self.assertTrue(self.web.request_start(selection_id=token,hosted_scene='测试场景')[0])
            return take()
        self.web.take_start_request=choose
        result=run_platform_capture(self.web,'FAKE-HARMONY',self.backend,
            platform='harmonyos',policy=HARMONY_CAPTURE_POLICY)
        self.assertEqual(result.samples,2)
        self.assertEqual(self.backend.collect_selected_process.call_args.args[3],receipt)
        self.assertEqual(self.backend.collect_selected_process.call_args.kwargs['scene'],'测试场景')
        self.assertEqual(self.web.status['hosted_scene'],'测试场景')

    def test_user_selected_process_routes_receipt_without_host_fallback(self):
        self.backend.supports_process_selection = True
        self.backend.supports_stream_probe = True
        original = self.backend.collect
        selection = {'pid':42,'process_name':'com.host:xweb'}
        def collect(sid, serial, package, receipt, emit, stop, **kwargs):
            self.assertEqual(receipt,selection)
            self.assertTrue(kwargs['finite_probe'])
            return original(sid,serial,package,emit,stop)
        self.backend.collect_selected_process=Mock(side_effect=collect)
        self.backend.collect=Mock(side_effect=AssertionError('no host fallback'))
        self.web.take_start_request=Mock(return_value={'name':PACKAGE,'selected_process':selection,
                                                     'capture_route':'finite_stream_probe'})
        result=run_platform_capture(self.web,'FAKE-HARMONY',self.backend,
                                    platform='harmonyos',policy=HARMONY_CAPTURE_POLICY)
        self.assertEqual(result.samples,2)
        self.assertEqual(self.web.status['platform_terminal_status'],'complete')
        self.backend.collect.assert_not_called()

    def test_probe_requires_explicit_backend_capability(self):
        self.web.status.update(phase='waiting', capture_format='perfcollect-platform-v1')
        self.assertFalse(self.web.request_start(capture_route='finite_stream_probe')[0])
        self.web.status['supports_stream_probe'] = True
        self.assertFalse(self.web.request_start(capture_route='arbitrary')[0])
        self.assertIsNone(self.web.take_start_request())

    def test_probe_dispatch_preserves_samples_and_separate_result(self):
        self.backend.supports_stream_probe = True
        original = self.backend.collect
        def probe(sid, serial, pkg, emit, stop, scene=None):
            stop.set()
            original(sid, serial, pkg, emit, stop)
            return {'status':'probe_required', 'remote_stop':'probe_required'}
        self.backend.collect_stream_probe = Mock(side_effect=probe)
        self.backend.collect = Mock(side_effect=AssertionError('no ordinary fallback'))
        self.web.take_start_request = Mock(return_value={'name':PACKAGE, 'capture_route':'finite_stream_probe'})
        result = run_platform_capture(self.web, 'FAKE-HARMONY', self.backend,
                                      platform='harmonyos', policy=HARMONY_CAPTURE_POLICY)
        self.assertEqual(result.samples, 2)
        self.assertEqual(self.web.status['platform_capture_route'], 'finite_stream_probe')
        self.assertEqual(self.web.status['platform_probe_result']['remote_stop'], 'probe_required')
        self.backend.collect.assert_not_called()

    def test_hosted_start_requires_capability_and_bounded_scene(self):
        self.web.status.update(phase='waiting', capture_format='perfcollect-platform-v1')
        self.assertFalse(self.web.request_start(hosted_scene='首页')[0])
        self.web.status['supports_selected_process_scene'] = True
        self.assertFalse(self.web.request_start(hosted_scene='首页')[0])
        self.assertFalse(self.web.request_start(selection_id='invalid',hosted_scene='首页')[0])
        self.web.status['supports_hosted_scene'] = True
        for scene in ('', ' ', 'a\nb', '中' * 86, 123):
            self.assertFalse(self.web.request_start(hosted_scene=scene)[0])
        self.assertIsNone(self.web.take_start_request())

    def test_hosted_workspace_calls_explicit_bridge(self):
        self.backend.supports_hosted_scene = True
        original = self.backend.collect
        self.backend.collect_hosted_scene = Mock(side_effect=lambda sid, serial, pkg, scene, emit, stop:
                                                original(sid, serial, pkg, emit, stop))
        self.backend.collect = Mock(side_effect=AssertionError('no ordinary fallback'))
        self.web.take_start_request = Mock(return_value={'name': PACKAGE, 'hosted_scene': '首页'})
        # Fixture emits a batch then waits for manual stop.
        self.backend.collect_hosted_scene.side_effect = lambda sid, serial, pkg, scene, emit, stop: (
            stop.set(), original(sid, serial, pkg, emit, stop))[-1]
        result = run_platform_capture(self.web, 'FAKE-HARMONY', self.backend,
                                      platform='harmonyos', policy=HARMONY_CAPTURE_POLICY)
        self.assertEqual(result.samples, 2)
        self.assertEqual(self.web.status['hosted_scene'], '首页')
        self.backend.collect.assert_not_called()

    def test_terminal_ack_is_not_backend_exit_or_output_close(self):
        original = self.backend.collect
        def collect(*args):
            result = original(*args)
            self.assertTrue(self.web.status['platform_terminal_durable'])
            self.assertFalse(self.web.status['platform_backend_exited'])
            self.assertFalse(self.web.status['platform_output_closed'])
            return result
        self.backend.collect = collect
        self.run_immediately()
        self.assertTrue(self.web.status['platform_backend_exited'])
        self.assertTrue(self.web.status['platform_output_closed'])

    def test_backend_display_metadata_is_published_after_revalidation(self):
        self.backend.device_info = Mock(side_effect=[{'model':'before'}, {'model':'after', 'system_version':'test-os'}])
        self.run_immediately()
        self.assertEqual(self.web.status['device_info'], {'model':'after', 'system_version':'test-os'})
        self.assertEqual(self.backend.device_info.call_count, 2)
        path = Path(self.temp.name) / self.web.status['report_name']
        meta = json.loads(path.read_text(encoding='utf-8').splitlines()[0])
        self.assertEqual(meta['device_info'], {'model':'after', 'system_version':'test-os'})

    def test_cancelled_batch_capture_retains_samples_and_execution(self):
        from fixtures.platform_fake_backend import FakeBackend
        original = FakeBackend.collect
        self.backend.execution = 'synthetic'
        def collect(session, serial, package, emit, stop):
            def forward(event):
                if event['event'] == 'sample_batch':
                    stop.set()
                if event['event'] == 'session_end':
                    event['payload']['status'] = 'cancelled'
                return emit(event)
            return original(self.backend, session, serial, package, forward, stop)
        self.backend.collect = collect
        result = self.run_immediately()
        self.assertEqual((result.status, result.samples), ('cancelled', 2))
        path = Path(self.temp.name) / self.web.status['report_name']
        rows = [json.loads(line) for line in path.read_text(encoding='utf-8').splitlines()]
        self.assertEqual(rows[0]['execution'], 'synthetic')
        self.assertEqual(rows[-1]['payload']['status'], 'cancelled')
        self.assertEqual(self.web.status['execution'], 'synthetic')

    def test_injected_policy_accepts_non_harmony_identifier_and_display(self):
        policy = ApplicationCapturePolicy(
            lambda target, pattern: None if target == 'fixture:application' else 'bad fixture target',
            'Fixture transport', 'Select fixture target')
        receiver = Mock(ended=True, end_status='complete', count=0)
        self.backend.collect = Mock()
        def choose():
            self.assertEqual(self.web.status['connection']['label'], 'Fixture transport')
            self.assertEqual(self.web.status['message'], 'Select fixture target')
            self.assertFalse(self.web.switch_cb(PACKAGE, '')[0])
            self.assertFalse(self.web.switch_cb('fixture:application', 'process')[0])
            self.assertTrue(self.web.switch_cb('fixture:application', '')[0])
            self.assertTrue(self.web.request_start()[0])
            return original_take()
        original_take = self.web.take_start_request
        self.web.take_start_request = choose
        with patch('perfcollect.adapters.platform_workspace.BatchReceiver', return_value=receiver) as factory, \
                patch('perfcollect.reports.platform_export.ensure_report_exports') as export:
            result = run_platform_capture(self.web, 'FAKE-HARMONY', self.backend,
                                          platform='ios', policy=policy)
        export.assert_called_once_with(factory.call_args.args[0])
        self.assertEqual(result.status, 'complete')
        self.assertEqual(factory.call_args.args[2], 'ios')
        self.assertEqual(self.backend.collect.call_args.args[2], 'fixture:application')
        self.assertTrue(self.web.status['report_name'].replace('\\', '/').startswith('ios/'))

    def test_invalid_start_request_rejected_before_prepare_or_files(self):
        self.web.take_start_request = Mock(return_value={'name': 'invalid:target'})
        self.backend.prepare = Mock()
        with self.assertRaisesRegex(ValueError, 'Harmony应用包名'):
            run_platform_capture(self.web, 'FAKE-HARMONY', self.backend,
                                 platform='harmonyos', policy=HARMONY_CAPTURE_POLICY)
        self.backend.prepare.assert_not_called()
        self.assertFalse(list(Path(self.temp.name).iterdir()))

    def test_harmony_policy_preserves_package_constraints(self):
        self.assertIsNone(HARMONY_CAPTURE_POLICY.target_error(PACKAGE, ''))
        for target, pattern in [('single', ''), ('com.app;cmd', ''), (None, ''),
                                (PACKAGE, 'appbrand')]:
            with self.subTest(target=target, pattern=pattern):
                self.assertIsNotNone(HARMONY_CAPTURE_POLICY.target_error(target, pattern))

    def run_immediately(self):
        self.web.take_start_request = Mock(return_value={'name': PACKAGE})
        return run_platform_capture(self.web, 'FAKE-HARMONY', self.backend,
                                    platform='harmonyos', policy=HARMONY_CAPTURE_POLICY)

    def test_receiver_initialization_failure_releases_output_lock(self):
        from perfcollect.storage.run_lock import is_run_active
        with patch('perfcollect.adapters.platform_workspace.BatchReceiver', side_effect=OSError('open failed')):
            with self.assertRaisesRegex(OSError, 'open failed'):
                self.run_immediately()
        directories = list((Path(self.temp.name) / 'harmonyos').iterdir())
        self.assertEqual(len(directories), 1)
        self.assertFalse(is_run_active(self.temp.name, directories[0].name, 'harmonyos'))
        self.assertFalse(self.web.status['running'])

    def test_capture_failure_not_masked_by_receiver_cleanup(self):
        from platform_capture import BatchReceiver
        from perfcollect.storage.run_lock import is_run_active
        receivers = []
        def create(*args, **kwargs):
            receiver = BatchReceiver(*args, **kwargs)
            close = receiver.close
            def fail_close():
                close()
                raise OSError('close failed')
            receiver.close = Mock(side_effect=fail_close)
            receivers.append(receiver)
            return receiver
        primary = RuntimeError('device disconnected')
        self.backend.collect = Mock(side_effect=primary)
        with patch('perfcollect.adapters.platform_workspace.BatchReceiver', side_effect=create):
            with self.assertRaises(RuntimeError) as caught:
                self.run_immediately()
        self.assertIs(caught.exception, primary)
        self.assertIn('close failed', primary.__notes__[0])
        self.assertTrue(self.web.status['platform_backend_exited'])
        self.assertFalse(self.web.status['platform_terminal_durable'])
        self.assertFalse(self.web.status['platform_output_closed'])
        receivers[0].close.assert_called_once()
        self.assertTrue(receivers[0].stream.closed)
        self.assertFalse(is_run_active(self.temp.name, self.web.status['run_id'], 'harmonyos'))
        self.assertFalse(self.web.status['running'])
        evidence = Path(self.temp.name) / self.web.status['report_name']
        self.assertEqual(json.loads(evidence.read_text(encoding='utf-8'))['event'], 'meta')

    def test_cleanup_failure_cannot_report_complete(self):
        from perfcollect.storage.run_lock import is_run_active
        receiver = Mock(ended=True, end_status='complete', count=0)
        receiver.close.side_effect = OSError('flush failed')
        self.backend.collect = Mock()
        with patch('perfcollect.adapters.platform_workspace.BatchReceiver', return_value=receiver):
            with self.assertRaisesRegex(OSError, 'flush failed'):
                self.run_immediately()
        receiver.close.assert_called_once()
        self.assertFalse(is_run_active(self.temp.name, self.web.status['run_id'], 'harmonyos'))
        self.assertFalse(self.web.status['running'])

    def test_backend_capture_profile_selected_before_prepare(self):
        self.backend.capture_profiles=[{'id':'graphics','label':'全屏FPS','options':[{'id':'include_gpu'}]}]
        calls=[]
        self.backend.set_capture_profile=lambda profile:calls.append(('profile',profile))
        self.backend.set_capture_options=lambda options:calls.append(('options',options))
        prepare=self.backend.prepare
        self.backend.prepare=lambda serial:(calls.append(('prepare',serial)),prepare(serial))[1]
        collect=self.backend.collect
        def collect_now(sid,serial,package,emit,stop):
            def forward(event):
                ack=emit(event)
                if event['event']=='sample_batch':stop.set()
                return ack
            return collect(sid,serial,package,forward,stop)
        self.backend.collect=collect_now
        self.web.take_start_request=Mock(return_value={'name':PACKAGE,'capture_profile':'graphics','capture_options':{'include_gpu':True}})
        result=run_platform_capture(self.web,'FAKE-HARMONY',self.backend,platform='harmonyos',policy=HARMONY_CAPTURE_POLICY)
        self.assertEqual(result.status,'complete')
        self.assertEqual(calls[0],('profile','graphics'))
        self.assertEqual(calls[1],('options',{'include_gpu':True}))
        self.assertEqual(calls[2],('prepare','FAKE-HARMONY'))

    def setUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.web=WebServer(port=0,output_dir=self.temp.name)
        self.backend=FakeBackend()
        self.prep=Preparation(self.web,manager_factory=lambda:Mock(),harmony_factory=lambda:self.backend)
        self.web.preparation=self.prep
        self.threads=[]

    def tearDown(self):
        if self.web._stop_cb:self.web._stop_cb()
        self.prep.closed.set()
        for t in self.threads:t.join(4)
        self.temp.cleanup()

    def launch(self):
        self.assertTrue(self.prep.set_platform("harmonyos")[0])
        self.prep.refresh()
        self.assertEqual(self.prep.snapshot()["devices"][0]["serial"],"FAKE-HARMONY")
        self.assertTrue(self.prep.choose("FAKE-HARMONY",platform="harmonyos")[0])
        self.assertTrue(self.prep.ready.wait(2))
        def work():
            error=None
            try:
                result=run_platform_capture(self.web,self.prep.serial,self.backend,
                                            platform='harmonyos', policy=HARMONY_CAPTURE_POLICY)
                self.web.set_status(capture_outcome=result.to_dict())
            except Exception as exc:error=str(exc)
            finally:self.prep.reset(error)
        t=threading.Thread(target=work);t.start();self.threads.append(t)
        until(lambda:self.web.status.get("phase")=="waiting")
        return t

    def test_select_start_stop_save_and_reenter(self):
        t=self.launch()
        self.assertFalse(self.web.request_start()[0])
        self.assertTrue(self.web.list_device_apps()["ok"])
        self.assertTrue(self.web.switch_cb(PACKAGE,"")[0])
        self.assertTrue(self.web.request_start()[0])
        self.assertFalse(self.web.request_start()[0])
        until(lambda:self.web.status.get("platform_samples")==2)
        self.assertFalse(self.web.switch_cb("other.app","")[0])
        self.assertFalse(self.prep.set_platform("android")[0])
        self.web._stop_cb();t.join(3)
        self.assertFalse(t.is_alive())
        self.assertTrue(self.web.status["completed"])
        self.assertEqual(self.web.status['capture_outcome']['status'], 'complete')
        self.assertEqual(self.web.status['capture_outcome']['samples'], 2)
        path=Path(self.temp.name)/self.web.status["report_name"]
        rows=[json.loads(x) for x in path.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(rows[-1]["event"],"session_end")
        self.assertIsNone(self.web.platform_apps)
        self.assertTrue(self.prep.set_platform("android")[0])

    def test_cancel_waiting_does_not_create_output(self):
        t=self.launch();self.web._stop_cb();t.join(3)
        self.assertFalse(list(Path(self.temp.name).rglob("*.jsonl")))
        self.assertTrue(self.prep.snapshot()["available"])
        self.assertEqual(self.web.status['capture_outcome']['status'], 'cancelled')

    def test_prepare_failure_returns_to_connection_without_data(self):
        self.prep.set_platform("harmonyos");self.prep.refresh()
        self.prep.choose("missing",platform="harmonyos")
        until(lambda:not self.prep.busy)
        self.assertFalse(self.prep.ready.is_set())
        self.assertTrue(self.prep.accepting)
        self.assertFalse(list(Path(self.temp.name).rglob("*.jsonl")))

    def test_missing_backend_does_not_fabricate_no_authorization(self):
        self.prep.backends.harmony_factory=Mock(side_effect=RuntimeError("backend absent"))
        self.prep.set_platform("harmonyos");self.prep.refresh()
        self.assertEqual(self.prep.snapshot()["message"],"backend absent")
        self.assertFalse(self.prep.snapshot()["devices"])

    def test_stale_discovery_cannot_replace_new_platform_devices(self):
        gate=threading.Event();entered=threading.Event()
        def devices():entered.set();gate.wait(2);return [{"serial":"STALE"}]
        self.backend.devices=devices
        self.prep.set_platform("harmonyos")
        t=threading.Thread(target=self.prep.refresh);t.start();entered.wait(2)
        self.prep.set_platform("android")
        from dataclasses import replace
        self.prep.platforms['android']=replace(self.prep.platforms['android'],devices=lambda:[{'serial':'NEW'}])
        self.assertTrue(self.prep.snapshot()['discovery_pending'])
        self.prep.refresh()  # The previous platform still owns its blocked query.
        self.assertFalse(self.prep.snapshot()['discovery_pending'])
        gate.set();t.join(2)
        self.assertEqual(self.prep.snapshot()["devices"],[{'serial':'NEW'}])

    def test_backend_failure_retains_incomplete_evidence_and_releases_lock(self):
        from perfcollect.storage.run_lock import is_run_active
        def fail(*args):raise RuntimeError("fixture disconnected")
        self.backend.collect=fail
        t=self.launch();self.web.switch_cb(PACKAGE,"");self.web.request_start();t.join(3)
        self.assertIn("fixture disconnected",self.web.status["completion_error"])
        self.assertTrue(self.prep.accepting)
        self.assertFalse(is_run_active(self.temp.name,self.web.status["run_id"],"harmonyos"))

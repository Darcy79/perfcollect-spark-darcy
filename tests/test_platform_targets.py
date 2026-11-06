import sys
from pathlib import Path
import threading
import tempfile
import unittest
from unittest.mock import Mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'collector'))
from platform_targets import PlatformProcessTargets, PROCESS_SELECTION
from web import WebServer


class PlatformProcessTargetTests(unittest.TestCase):
    def setUp(self):
        self.now = 100
        self.stop = threading.Event()
        self.backend = Mock()
        self.backend.process_candidates.return_value = {'ok': True, 'capture_route': 'finite_stream_probe',
            'candidates': [{'pid': 42, 'name': 'com.host:xweb', 'recommended': True,
                            'detail': 'active CPU observation', 'selection': {'pid': 42, 'receipt': 'private'},
                            'can_observe': True}]}
        self.targets = PlatformProcessTargets(self.backend, 'device', self.stop, clock=lambda:self.now)
        self.context = ('device', PROCESS_SELECTION, 'com.host')

    def token(self):
        return self.targets.probe(self.context)['candidates'][0]['selection_id']

    def test_opaque_selection_keeps_package_separate_from_process(self):
        token = self.token()
        selected, error = self.targets.select_token(self.context, token)
        self.assertIsNone(error)
        self.assertEqual(selected['name'], 'com.host')
        self.assertEqual(selected['selected_process']['pid'], 42)
        self.assertEqual(selected['capture_route'], 'finite_stream_probe')
        self.assertNotIn('selection', self.targets.probe(self.context)['candidates'][0])
        self.assertTrue(self.targets.probe(self.context)['candidates'][0]['recommended'])
        self.assertIsNotNone(self.targets.select(self.context, '42')[1])

    def test_direct_application_probe_respects_backend_readiness_and_forced_refresh(self):
        self.backend.supports_application_readiness=True
        self.backend.default_capture_window={'rounds':30}
        self.backend.application_readiness.return_value={'ok':False,'notice':'请先打开应用'}
        context=('device','','example.app')
        result=self.targets.probe(context,force=True)
        self.assertTrue(result['direct'])
        self.assertFalse(result['ok'])
        self.assertEqual(result['presentation']['notice'],'请先打开应用')
        self.assertEqual(result['capture_rounds'],30)
        self.backend.application_readiness.assert_called_once_with('device','example.app',self.stop,force=True)
        self.backend.application_readiness.return_value={'ok':True,'notice':'已运行'}
        self.assertTrue(self.targets.probe(context)['ok'])
        self.backend.application_readiness.return_value={}
        self.assertFalse(self.targets.probe(context)['ok'])
        self.backend.application_readiness.side_effect=RuntimeError('snapshot failed')
        self.assertIn('snapshot failed',self.targets.probe(context)['presentation']['notice'])

    def test_refresh_expiration_and_target_change_reject_old_token(self):
        first = self.token()
        self.assertEqual(first, self.token())
        self.targets.probe(self.context, force=True)
        self.assertIsNotNone(self.targets.select_token(self.context, first)[1])
        second = self.token()
        self.assertIsNotNone(self.targets.select_token(('other', PROCESS_SELECTION, 'com.host'), second)[1])
        self.now += 30
        self.assertIsNotNone(self.targets.select_token(self.context, second)[1])
        self.assertEqual(self.backend.process_candidates.call_count, 2)

    def test_switch_during_probe_discards_reply(self):
        original = self.backend.process_candidates.return_value
        def probe(*args):
            self.targets.invalidate()
            return original
        self.backend.process_candidates.side_effect = probe
        self.assertFalse(self.targets.probe(self.context)['ok'])

    def test_measurement_preserves_zero_and_is_not_automatically_requested(self):
        token = self.token()
        self.backend.observe_process.assert_not_called()
        observation = {'metrics': {'cpu_process_pct': {'value': 0, 'unit': '%'}}}
        self.backend.observe_process.return_value = {'ok': True, 'observation': observation}
        self.assertTrue(self.targets.observe_token(self.context, token)['ok'])
        public = self.targets.probe(self.context)
        self.assertEqual(public['candidates'][0]['observation'], observation)
        self.backend.observe_process.assert_called_once()
        self.assertEqual(self.backend.observe_process.call_args.args[2]['receipt'], 'private')

    def test_measurement_invalidation_and_failure_never_return_stale_value(self):
        token = self.token()
        def observe(*args):
            self.targets.invalidate()
            return {'ok': True, 'observation': {'metrics': {'cpu': 999}}}
        self.backend.observe_process.side_effect = observe
        self.assertFalse(self.targets.observe_token(self.context, token)['ok'])
        self.backend.observe_process.side_effect = OSError('read failed')
        self.assertIn('read failed', self.targets.observe_token(self.context, self.token())['error'])

    def test_concurrent_observation_and_start_rejected(self):
        token = self.token()
        entered, release = threading.Event(), threading.Event()
        def observe(*args):
            entered.set()
            if not release.wait(3): raise AssertionError('timeout')
            return {'ok': True, 'observation': {}}
        self.backend.observe_process.side_effect = observe
        worker = threading.Thread(target=lambda:self.targets.observe_token(self.context, token))
        worker.start()
        try:
            self.assertTrue(entered.wait(2))
            self.assertFalse(self.targets.observe_token(self.context, token)['ok'])
            self.assertIsNotNone(self.targets.select_token(self.context, token)[1])
        finally:
            release.set();worker.join(3)
        self.assertIsNone(self.targets.select_token(self.context, token)[1])

    def test_direct_application_stays_direct_and_invalid_candidates_fail(self):
        self.assertTrue(self.targets.probe(('device', '', 'com.host'))['direct'])
        self.assertIsNone(self.targets.select(('device', '', 'com.host'), '')[1])
        self.backend.process_candidates.return_value['candidates'] *= 2
        self.assertFalse(self.targets.probe(self.context)['ok'])
        self.backend.observe_process.assert_not_called()

    def test_http_host_service_rejects_measurement_outside_preparation(self):
        with tempfile.TemporaryDirectory() as folder:
            web = WebServer(output_dir=folder)
            web.attach_device_services(context='device', targets=self.targets,
                applications=lambda force=False:{}, abort=lambda:None)
            web.set_pending_target('com.host', PROCESS_SELECTION)
            web.set_status(phase='waiting', supports_stream_probe=True)
            token = web.probe_candidates()['candidates'][0]['selection_id']
            self.backend.observe_process.return_value = {'ok': True, 'observation': {}}
            self.assertTrue(web.observe_candidate(token)['ok'])
            self.assertTrue(web.request_start(selection_id=token)[0])
            request = web.take_start_request()
            self.assertEqual(request['selected_process']['pid'], 42)
            web.set_status(phase='running')
            self.assertFalse(web.observe_candidate(token)['ok'])


if __name__ == '__main__': unittest.main()

import os
import sys
import tempfile
import threading
import unittest
from unittest.mock import Mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', 'collector'))
from android_targets import AndroidTargetQueries
from web import WebServer


class TargetPolicyTests(unittest.TestCase):
    def test_token_resolves_to_pid_and_expires_on_invalidation(self):
        queries = Mock()
        queries.probe_candidates.return_value = {'ok': True, 'candidates': [{'pid': 42, 'name': 'game'}]}
        policy = AndroidTargetQueries(lambda: queries)
        context = (object(), 'appbrand', 'game')
        token = policy.probe(context)['candidates'][0]['selection_id']
        self.assertEqual(policy.select_token(context, token), ({'pid': 42, 'name': 'game'}, None))
        policy.invalidate()
        self.assertIsNone(policy.select_token(context, token)[0])
        self.assertIsNone(policy.select_token(context, 'forged')[0])

    def test_cache_isolated_by_device_target_and_expiry(self):
        queries = Mock()
        queries.probe_candidates.return_value = {'ok': True, 'candidates': []}
        now = [0]
        policy = AndroidTargetQueries(lambda: queries, clock=lambda: now[0])
        device = object()
        context = (device, 'appbrand', 'game')
        policy.probe(context)
        policy.probe(context)
        self.assertEqual(queries.probe_candidates.call_count, 1)
        now[0] = 9
        policy.probe(context)
        policy.probe((object(), 'appbrand', 'game'))
        policy.probe((device, 'appbrand', 'other'))
        self.assertEqual(queries.probe_candidates.call_count, 4)

    def test_invalidated_inflight_probe_cannot_publish_old_candidates(self):
        entered, release = threading.Event(), threading.Event()
        queries = Mock()
        def probe(*args):
            entered.set()
            release.wait(2)
            return {'ok': True, 'candidates': [{'pid': 1}]}
        queries.probe_candidates.side_effect = probe
        policy = AndroidTargetQueries(lambda: queries)
        results = []
        worker = threading.Thread(target=lambda: results.append(policy.probe((object(), 'p', 'game'))))
        worker.start()
        try:
            self.assertTrue(entered.wait(1))
            policy.invalidate()
        finally:
            release.set()
            worker.join(2)
        self.assertFalse(results[0]['ok'])
        self.assertEqual(results[0]['candidates'], [])

    def test_direct_target_never_queries_android(self):
        queries = Mock()
        policy = AndroidTargetQueries(lambda: queries)
        selected, error = policy.select((None, '', 'bundle.name'), None)
        self.assertEqual(selected, {'pid': None, 'name': 'bundle.name'})
        self.assertIsNone(error)
        queries.probe_candidates.assert_not_called()

    def test_web_accepts_injected_target_policy_without_android_pid_rules(self):
        policy = Mock()
        policy.select.return_value = ({'name': 'bundle', 'target_token': 'opaque'}, None)
        with tempfile.TemporaryDirectory() as folder:
            server = WebServer(output_dir=folder, target_queries=policy)
            self.assertTrue(server.request_start('not-a-pid')[0])
            request = server.take_start_request()
        self.assertEqual(request['target_token'], 'opaque')
        policy.select.assert_called_once()

    def test_target_change_during_selection_rejects_start(self):
        policy = Mock()
        with tempfile.TemporaryDirectory() as folder:
            server = WebServer(output_dir=folder, target_queries=policy)
            def select(*args):
                server.set_pending_target('new.game', '')
                return {'pid': 42, 'name': 'old.game'}, None
            policy.select.side_effect = select
            self.assertFalse(server.request_start(42)[0])
            self.assertIsNone(server.take_start_request())

    def test_presentation_preserves_raw_identity_and_zero_values(self):
        from android_targets import present_android_targets
        raw = {'ok': True, 'candidates': [{'pid': 42, 'index': 0, 'rss_mb': 0, 'cpu_delta_pct': 0}]}
        result = present_android_targets(raw)
        self.assertNotIn('presentation', raw)
        self.assertEqual(result['candidates'], raw['candidates'])
        display = result['presentation']['candidates']['42']
        self.assertIn('appbrand0', display['label'])
        self.assertIn('0 MB', display['detail'])
        self.assertIn('0%', display['detail'])

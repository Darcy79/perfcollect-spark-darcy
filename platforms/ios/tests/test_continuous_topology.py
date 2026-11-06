"""Full selected-target SDK topology, budgets and evidence; never opens a phone."""
import asyncio
import json
from pathlib import Path
import tempfile
import time
import types
import unittest
from unittest.mock import patch

from perfcollectios.dtx_budget import (BudgetState, MAX_TRANSACTION_BYTES, MAX_TRANSACTION_FRAGMENTS,
    MAX_SESSION_WIRE_BYTES, MAX_SESSION_FRAGMENTS, CONTINUOUS_CHANNEL_ROLES)
from perfcollectios.transport import TransportError
from perfcollectios import ios_target_preparation as prep
from perfcollectios.continuous_capture import configure_wire
from test_activity_stop_tail import guarded_sdk
from test_continuous_sdk import MultiDvt
from test_continuous_storage import request
from long_activity_fixture import configuration

HERE = Path('docs-local/ios-dtx-topology-20261105')


class FullTopologyTests(unittest.TestCase):
    def scenario(self, legacy=False):
        async def run():
            with guarded_sdk() as (_, budget), tempfile.TemporaryDirectory() as temp:
                dvt = MultiDvt(count=4, interval=.2)
                params = request()
                params['continuous']['duration_s'] = 2
                for source in ('sysmon', 'graphics', 'network'):
                    params['continuous']['sources'][source]['interval_ms'] = 200
                now = time.monotonic_ns()
                selection = {'schema': 'ios-selected-process-v1', 'preparation_finished': True,
                    'pid': 3040, 'name': 'synthetic-WeChat', 'path': '/synthetic/WeChat',
                    'app_id': 'com.synthetic.xin', 'prepared_monotonic_ns': now,
                    'expires_monotonic_ns': now + 30_000_000_000}
                config = {**configuration(Path(temp) / 'capture'), **params}
                config['app_id'] = selection['app_id']
                points = []
                try:
                    result = await prep.capture_selected_frames_owned(dvt, config, selection,
                        emit=lambda point: points.append(point) or True,
                        preparation_owner_closed=True, sdk=types.SimpleNamespace(budget=budget))
                    result = result['continuous']
                    report = {'device_operations': False, 'result': result, 'allocated': dvt.allocated,
                            'sources': sorted({p['source'] for p in points}), 'point_count': len(points),
                            'wire_budget': budget.snapshot()}
                    HERE.mkdir(exist_ok=True)
                    (HERE / ('before-topology.json' if legacy else 'after-topology.json')).write_text(json.dumps(report, indent=2), encoding='utf-8')
                    return report
                finally:
                    await dvt.close()
        if legacy:
            with patch.object(BudgetState, 'select_transport_profile', lambda self, profile: None):
                return asyncio.run(run())
        return asyncio.run(run())

    def test_legacy_eight_channel_gate_reproduces_actual_startup_failure(self):
        result = self.scenario(legacy=True)
        self.assertEqual(result['result']['status'], 'failed')
        evidence = result['wire_budget']['budget_rejection']
        self.assertEqual(evidence['gate'], 'dtx_registered_channels')
        self.assertEqual(evidence['observed']['registered_channels'], 9)
        self.assertEqual(evidence['limits']['registered_channels'], 8)
        self.assertLessEqual(evidence['observed']['message_bytes'], evidence['limits']['message_bytes'])
        self.assertLessEqual(evidence['observed']['pending_replies'], 16)
        self.assertEqual(result['point_count'], 0)
        HERE.mkdir(exist_ok=True)
        (HERE / 'before-topology.json').write_text(json.dumps(result, indent=2), encoding='utf-8')

    def test_full_selection_validator_schema_four_source_topology(self):
        result = self.scenario()
        self.assertEqual(result['result']['status'], 'completed', result['result']['error'])
        self.assertEqual(result['sources'], ['app_frames', 'graphics', 'network', 'sysmon'])
        self.assertEqual(result['result']['tail_integrity']['status'], 'confirmed_drained')
        self.assertIsNone(result['wire_budget']['budget_rejection'])
        self.assertEqual(result['wire_budget']['transport_budget']['peaks']['registered_channels'], 9)
        expected = ['deviceinfo', 'processcontrol', 'deviceinfo', 'deviceinfo', 'sysmontap',
                    'activitytracetap', 'graphics.opengl', 'NetworkStatistics']
        self.assertEqual([code for code, _ in result['allocated']], list(range(1, 9)))
        self.assertEqual([identifier.rsplit('services.', 1)[-1] if 'services.' in identifier else identifier.rsplit('.', 1)[-1]
                          for _, identifier in result['allocated']], expected)
        HERE.mkdir(exist_ok=True)
        (HERE / 'after-topology.json').write_text(json.dumps(result, indent=2), encoding='utf-8')


class BudgetGateTests(unittest.TestCase):
    def connection(self, identifiers=('ctrl',)):
        return types.SimpleNamespace(_channels={code: types.SimpleNamespace(identifier=name, _closed=False)
            for code, name in enumerate(identifiers)}, _pending_replies={})

    def test_message_and_pending_reply_gates_are_independent_and_legacy_limits_unchanged(self):
        for key in ('message_bytes', 'pending_replies'):
            state = BudgetState()
            conn = self.connection()
            conn._pending_replies = dict.fromkeys(range(16))
            state.check_message(conn, bytes(state.capacity.message))
            if key == 'message_bytes':
                raw = bytes(state.capacity.message + 1)
            else:
                conn._pending_replies[16] = None
                raw = b''
            with self.assertRaises(TransportError):
                state.check_message(conn, raw)
            self.assertEqual(state.rejection['gate'], 'dtx_' + key)
            self.assertEqual(len(state.rejection['failed_checks']), 1)
            self.assertEqual(state.transport_limits()['registered_channels'], 8)

    def test_continuous_rejects_extra_metadata_even_below_total_limit_and_unknown_roles(self):
        for identifiers, role, count, limit in [
            (['ctrl'] + ['com.apple.instruments.server.services.deviceinfo'] * 4, 'metadata', 4, 3),
            (['ctrl', 'unreviewed-secret-must-not-appear'], 'unreviewed', 1, 0),
        ]:
            state = BudgetState()
            state.select_transport_profile('continuous_metrics_v1')
            with self.assertRaises(TransportError):
                state.check_message(self.connection(identifiers), b'')
            self.assertEqual(state.rejection['failed_checks'], [
                {'gate': 'dtx_channel_role', 'role': role, 'observed': count, 'limit': limit}])
            self.assertNotIn('secret-must-not-appear', json.dumps(state.snapshot()))

    def test_legacy_ninth_channel_rejected_and_evidence_is_bounded(self):
        state = BudgetState()
        state.check_message(self.connection(['ctrl'] * 8), b'')
        with self.assertRaises(TransportError):
            state.check_message(self.connection(['ctrl'] * 100), b'')
        self.assertEqual(state.rejection['gate'], 'dtx_registered_channels')
        self.assertEqual(len(state.rejection['channels']), 9)
        state = BudgetState()
        state.select_transport_profile('continuous_metrics_v1')
        identifiers = [name for name, (_, count) in CONTINUOUS_CHANNEL_ROLES.items() for _ in range(count)]
        state.check_message(self.connection(identifiers), b'')
        with self.assertRaises(TransportError):
            state.check_message(self.connection(identifiers + [identifiers[-1]]), b'')
        self.assertEqual(state.rejection['gate'], 'dtx_registered_channels')
        self.assertEqual(state.rejection['failed_checks'][0]['limit'], 9)

    def test_continuous_and_legacy_progress_and_session_quotas_stay_finite(self):
        for continuous in (False, True):
            for gate in ('progress_wire_bytes', 'progress_fragments', 'session_wire_bytes', 'session_fragments'):
                state = BudgetState()
                state.enable_stream()
                byte_limit, fragment_limit = MAX_SESSION_WIRE_BYTES, MAX_SESSION_FRAGMENTS
                if continuous:
                    with guarded_sdk():
                        config = request()['continuous']
                        config['limits']['max_wire_bytes'] = 100 if gate.startswith('session') else 10**9
                        config['limits']['max_wire_fragments'] = 2 if gate.startswith('session') else 10**9
                        configure_wire(types.SimpleNamespace(budget=state), config)
                    byte_limit, fragment_limit = config['limits']['max_wire_bytes'], config['limits']['max_wire_fragments']
                if gate == 'session_wire_bytes':state.wire_bytes = byte_limit
                elif gate == 'session_fragments':state.fragments = fragment_limit
                elif gate == 'progress_wire_bytes':state.progress_wire_bytes = MAX_TRANSACTION_BYTES
                else:state.progress_fragments = MAX_TRANSACTION_FRAGMENTS
                with self.assertRaises(TransportError):
                    state.charge(1)
                self.assertEqual(state.rejection['gate'], 'dtx_' + gate)


if __name__ == '__main__':
    unittest.main()

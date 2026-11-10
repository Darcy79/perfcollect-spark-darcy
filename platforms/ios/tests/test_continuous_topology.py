"""Offline DTX topology and transport budget gates."""
import json
import types
import unittest

from perfcollectios.dtx_budget import (BudgetState, MAX_TRANSACTION_BYTES, MAX_TRANSACTION_FRAGMENTS,
    MAX_SESSION_WIRE_BYTES, MAX_SESSION_FRAGMENTS, CONTINUOUS_CHANNEL_ROLES)
from perfcollectios.transport import TransportError
from perfcollectios.continuous_capture import configure_wire
from test_activity_stop_tail import guarded_sdk
from test_continuous_storage import request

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

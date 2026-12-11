"""Synthetic RenderService receipts. No device or local HDC process is opened."""
from dataclasses import replace
from pathlib import Path
import sys
import threading
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
from perfcollectharmony.adapter import HarmonyAdapter
from perfcollectharmony.hdc import CommandResult, HdcClient
from perfcollectharmony.render_surface import observe_wagame_surface, read_wagame_surface_timestamps

GAME = 'wagame-test-13Surface'
OTHER = 'wagame-test-130Surface'
ENUMERATE = 'hidumper -s RenderService -a surface'


def surface(name, node=501, layer=701, visible=1):
    header = f'surface [{name}] NodeId[{node}] LayerId[{layer}]:\n'
    return header if visible is None else header + f'  zOrder = 0, visibleNum = {visible}\n'


def timing(name, data='90:91\n80:82\n'):
    return f'-- The recently fps records info of screens:\nsurface [{name}]:\n{data}'


def adapter_for(surfaces, timestamps, *, stop_after=None):
    calls = []
    def runner(argv, timeout):
        command = argv[-1]
        calls.append((tuple(argv), timeout))
        if stop_after is not None and stop_after[0] == command:
            stop_after[1].set()
        text = surfaces if command == ENUMERATE else timestamps
        if isinstance(text, Exception):
            raise text
        if isinstance(text, CommandResult):
            return text
        return CommandResult(tuple(argv), 0, text, '')
    return HarmonyAdapter(HdcClient('synthetic-hdc', runner=runner)), calls


class RenderSurfaceTests(unittest.TestCase):
    def test_complete_frame_records_require_a_unique_cleanly_terminated_section(self):
        clean = timing(GAME)
        for response, complete in (
                (clean, True),
                (clean + 'surface [composer]:\n11:21\n', True),
                (clean + timing(GAME), False),
                (clean.rstrip(), False),
                (timing(GAME, '90:91\n80:bad\n'), False),
                (CommandResult(('fake',), 0, clean, '', output_complete=False), False)):
            with self.subTest(response=response):
                adapter, _ = adapter_for(surface(GAME), response)
                snapshot = adapter.observe_wagame_surface('PHONE')
                self.assertEqual(complete, snapshot.get('frame_records_complete', False))

    def test_direct_timing_reads_one_exact_name_and_returns_no_identity(self):
        for output, status in ((timing(GAME), 'observed'),
                               (timing(OTHER), 'layer_section_missing'),
                               (timing(GAME) + timing(GAME), 'ambiguous_layer_section'),
                               (timing(GAME, 'malformed timestamp'), 'no_timestamp_pairs'),
                               (CommandResult(('fake',), 0, timing(GAME), '', output_complete=False),
                                'timing_query_failed')):
            with self.subTest(status=status):
                adapter, calls = adapter_for('', output)
                with patch('perfcollectharmony.render_surface.time') as clock:
                    clock.monotonic.return_value = 10.0
                    clock.monotonic_ns.side_effect = [10, 30]
                    result = read_wagame_surface_timestamps(adapter.client, 'PHONE', GAME,
                                                           stop_event=threading.Event(), deadline_s=10.25)
                self.assertEqual(status, result['status'])
                self.assertEqual({'enumeration': None, 'timestamps': 20}, result['command_durations_ns'])
                self.assertTrue({'layer', 'buffer_queue_id', 'producer_pid'}.isdisjoint(result))
                self.assertEqual([(f'hidumper -s RenderService -a "{GAME} fps"', .25)],
                                 [(argv[-1], timeout) for argv, timeout in calls])

    def test_enum_diagnostics_distinguish_empty_malformed_hidden_and_ambiguous(self):
        for output, status, counts in (
                (' \n', 'no_game_surface', (True, 0, 0, 0, 0)),
                (surface('composer'), 'no_game_surface', (False, 0, 0, 0, 0)),
                (surface(GAME, node='unrecognized'), 'no_game_surface', (False, 1, 0, 0, 0)),
                (surface(GAME, visible=0) + surface(OTHER, visible=None), 'surface_selection_required',
                 (False, 2, 2, 0, 1)),
                (surface(GAME) + surface(OTHER), 'surface_selection_required', (False, 2, 2, 2, 0))):
            with self.subTest(counts=counts):
                adapter, calls = adapter_for(output, '')
                snapshot = adapter.observe_wagame_surface('PHONE')
                self.assertEqual(status, snapshot['status'])
                evidence = snapshot['enumeration']
                self.assertEqual(counts, tuple(evidence[key] for key in (
                    'empty_output', 'game_headers', 'parsed_game_layers', 'visible_game_layers',
                    'unknown_visibility_layers')))
                self.assertNotIn(GAME, repr(evidence))
                self.assertEqual(1, len(calls))

    def test_retry_timeouts_share_one_deadline_and_skip_late_timing_command(self):
        for after_enum, status, timeouts in ((10.25, 'observed', [.5, .25]),
                                             (10.5, 'recheck_deadline_elapsed', [.5])):
            with self.subTest(after_enum=after_enum):
                adapter, calls = adapter_for(surface(GAME), timing(GAME))
                with patch('perfcollectharmony.render_surface.time') as clock:
                    clock.monotonic.side_effect = [10.0, after_enum]
                    snapshot = observe_wagame_surface(adapter.client, 'PHONE', deadline_s=10.5)
                self.assertEqual(status, snapshot['status'])
                self.assertEqual(timeouts, [timeout for _, timeout in calls])

    def test_monotonic_phase_timings_keep_enumerated_queue_on_timing_failure(self):
        failed = CommandResult(('synthetic',), 1, '', 'failure')
        adapter, calls = adapter_for(surface(GAME) + 'BufferQueue:\n default-size = [1, 1], uniqueId = 17\n', failed)
        with patch('perfcollectharmony.render_surface.time') as clock:
            clock.monotonic_ns.side_effect = [10, 25, 30, 75]
            snapshot = observe_wagame_surface(adapter.client, 'PHONE')
        self.assertEqual('timing_query_failed', snapshot['status'])
        self.assertEqual('17', snapshot['buffer_queue_id'])
        self.assertEqual({'enumeration': 15, 'timestamps': 45}, snapshot['command_durations_ns'])
        self.assertEqual(2, len(calls))

    def test_explicit_disconnect_is_distinct_from_a_source_failure(self):
        disconnect = CommandResult(('synthetic',), 0, '[Fail] device disconnected', '')
        unavailable = CommandResult(('synthetic',), 1, '', 'Permission denied')
        for surfaces, clock, status in ((disconnect, '', 'render_link_interrupted'),
                                         (surface(GAME), disconnect, 'render_link_interrupted'),
                                         (unavailable, '', 'surface_query_failed'),
                                         (surface(GAME), unavailable, 'timing_query_failed')):
            with self.subTest(status=status):
                adapter, _ = adapter_for(surfaces, clock)
                self.assertEqual(status, observe_wagame_surface(adapter.client, 'PHONE')['status'])

    def test_ambiguous_exact_sections_keep_diagnostic_pairs_but_cannot_be_sampled(self):
        output = (timing(OTHER, '999:998\n')
                  + timing(GAME, '90:91\n80:82\n90:91\n80:83\n')
                  + '\n70:71\n-----RSProcessDump-----\n'
                  + timing(GAME, '90:91\n60:61\n')
                  + 'surface [composer]:\n31:32\n')
        adapter, calls = adapter_for(surface(GAME) + surface(OTHER, visible=0), output)
        snapshot = adapter.observe_wagame_surface('PHONE')
        self.assertEqual('ambiguous_layer_section', snapshot['status'])
        self.assertEqual('initial', snapshot['boundary'])
        self.assertEqual({'name': GAME, 'node_id': 501, 'layer_id': 701, 'visible_num': 1, 'visible': True,
                          'submitter_pid': None, 'submitter_name': None, 'submitter_reason': 'queue_not_reported'},
                         snapshot['layer'])
        self.assertEqual([[90, 91], [80, 82], [80, 83], [60, 61]], snapshot['timestamp_pairs'])
        self.assertEqual('unverified', snapshot['timestamp_semantics'])
        self.assertNotIn('fps', snapshot)
        self.assertEqual([
            (('synthetic-hdc', '-t', 'PHONE', 'shell', ENUMERATE), 3),
            (('synthetic-hdc', '-t', 'PHONE', 'shell', f'hidumper -s RenderService -a "{GAME} fps"'), 3),
        ], calls)

    def test_never_queries_unobserved_unsafe_hidden_or_ambiguous_names(self):
        for output, name, status in (
                (surface(GAME), OTHER, 'layer_not_observed'),
                (surface(GAME, visible=0), GAME, 'layer_not_visible'),
                (surface(GAME, visible=None), GAME, 'layer_visibility_unknown'),
                (surface(GAME) + surface(GAME, node=502), GAME, 'ambiguous_layer'),
                (surface(GAME) + surface(OTHER), None, 'surface_selection_required'),
                (surface('composer') + surface('wagame-test;falseSurface'), None, 'no_game_surface')):
            with self.subTest(status=status):
                adapter, calls = adapter_for(output, '')
                self.assertEqual(status, adapter.observe_wagame_surface('PHONE', layer_name=name)['status'])
                self.assertEqual(1, len(calls))
        adapter, calls = adapter_for('', '')
        for name in ('composer', GAME + ' extra', 'wagame-test;falseSurface', GAME + '\n', 'wagame-a"Surface'):
            with self.subTest(name=name), self.assertRaises(ValueError):
                adapter.observe_wagame_surface('PHONE', layer_name=name)
        self.assertEqual([], calls)

    def test_reports_boundary_for_name_or_layer_identity_changes(self):
        adapter, _ = adapter_for(surface(GAME), timing(GAME))
        first = adapter.observe_wagame_surface('PHONE')
        self.assertEqual('same_observed_layer',
                         adapter.observe_wagame_surface('PHONE', previous=first)['boundary'])
        for name, node, layer in ((OTHER, 501, 701), (GAME, 502, 701), (GAME, 501, 702)):
            with self.subTest(name=name, node=node, layer=layer):
                next_adapter, _ = adapter_for(surface(name, node, layer), timing(name))
                self.assertEqual('layer_changed',
                                 next_adapter.observe_wagame_surface('PHONE', previous=first)['boundary'])
        self.assertEqual('observation_gap', adapter.observe_wagame_surface('OTHER', previous=first)['boundary'])
        self.assertEqual('observation_gap', adapter.observe_wagame_surface(
            'PHONE', previous={**first, 'status': 'timing_query_failed'})['boundary'])

    def test_rejects_incomplete_arbitrary_or_missing_timing_sections(self):
        good = CommandResult(('synthetic-hdc',), 0, timing(GAME), '')
        for result, expected in (
                (replace(good, timed_out=True), 'timing_query_failed'),
                (replace(good, output_complete=False), 'timing_query_failed'),
                (OSError('synthetic launch failure'), 'timing_query_failed'),
                (timing(OTHER) + f'{GAME}\n60:61\n', 'layer_section_missing'),
                (timing(GAME, '\n60:61\n'), 'no_timestamp_pairs'),
                (timing(GAME, 'invalid\n60:61\n'), 'no_timestamp_pairs')):
            with self.subTest(expected=expected):
                adapter, calls = adapter_for(surface(GAME), result)
                observed = adapter.observe_wagame_surface('PHONE', layer_name=GAME)
                self.assertEqual(expected, observed['status'])
                self.assertEqual([], observed['timestamp_pairs'])
                self.assertEqual(2, len(calls))
        adapter, calls = adapter_for(replace(good, output_limited=True), '')
        self.assertEqual('surface_query_failed', adapter.observe_wagame_surface('PHONE')['status'])
        self.assertEqual(1, len(calls))

    def test_cancellation_between_queries_skips_layer_timing(self):
        stop = threading.Event()
        adapter, calls = adapter_for(surface(GAME), timing(GAME), stop_after=(ENUMERATE, stop))
        result = adapter.observe_wagame_surface('PHONE', stop_event=stop)
        self.assertEqual('cancelled', result['status'])
        self.assertEqual([], result['timestamp_pairs'])
        self.assertEqual(1, len(calls))

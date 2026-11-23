"""Synthetic RenderService receipts. No device or local HDC process is opened."""
from dataclasses import replace
from pathlib import Path
import sys
import threading
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
from perfcollectharmony.adapter import HarmonyAdapter
from perfcollectharmony.hdc import CommandResult, HdcClient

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
    def test_queries_only_visible_exact_layer_and_deduplicates_pairs(self):
        output = (timing(OTHER, '999:998\n')
                  + timing(GAME, '90:91\n80:82\n90:91\n80:83\n')
                  + '\n70:71\n-----RSProcessDump-----\n'
                  + timing(GAME, '90:91\n60:61\n')
                  + 'surface [composer]:\n31:32\n')
        adapter, calls = adapter_for(surface(GAME) + surface(OTHER, visible=0), output)
        snapshot = adapter.observe_wagame_surface('PHONE')
        self.assertEqual('observed', snapshot['status'])
        self.assertEqual('initial', snapshot['boundary'])
        self.assertEqual({'name': GAME, 'node_id': 501, 'layer_id': 701, 'visible_num': 1, 'visible': True},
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

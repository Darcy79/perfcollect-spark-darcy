"""Synthetic three-phase PSS diagnostics using the existing N1 snapshot path."""

import json
from pathlib import Path
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from test_native_stream_capture import native_round
from test_wechat_cpu_screen import stat
from test_wechat_submitter import CHILD, WECHAT_PACKAGE, binding_fixture
from perfcollectharmony.hdc import CommandResult, build_pid_probe_command
from perfcollectharmony.probe import main
from perfcollectharmony.wechat_pss import PHASES, capture_phase, compare_phases


class WechatPssTests(unittest.TestCase):
    def fixture(self, directory, values):
        recording, _ = binding_fixture(directory)
        client = recording.adapter.client
        current = {'phase': 'before', 'stat_calls': {}}

        def probe(key, pid, *, timeout_s, stop_event):
            self.assertEqual('SYNTHETIC', key)
            self.assertGreater(timeout_s, 0)
            self.assertLessEqual(timeout_s, 5)
            pss, _ = values[current['phase']][pid]
            name = WECHAT_PACKAGE if pid == 123 else CHILD
            text = native_round(0, pid=pid, name=name).replace('pss=100000', f'pss={pss}')
            return CommandResult(('mock', build_pid_probe_command(pid)), 0, text + 'command exec finished!\n', '')

        def proc_stat(key, pid, *, stop_event):
            calls = current['stat_calls']
            calls[pid] = calls.get(pid, 0) + 1
            _, ticks = values[current['phase']][pid]
            if isinstance(ticks, tuple):
                ticks = ticks[(calls[pid] - 1) % 2]
            return CommandResult(('mock',), 0, stat(pid, 1, ticks), '',
                                 received_host_monotonic_ns=time.monotonic_ns())

        client.probe_pid = Mock(side_effect=probe)
        client.wechat_process_stat = Mock(side_effect=proc_stat)
        return recording, current

    def test_cli_persists_only_manual_phase_observations_and_retrospective_delta(self):
        values = {'before': {123: (100, 50), 124: (100, 60)},
                  'during': {123: (100, 50), 124: (250, 60)},
                  'after': {123: (100, 50), 124: (120, 60)}}
        with tempfile.TemporaryDirectory() as directory:
            recording, current = self.fixture(directory, values)
            adapter = recording.adapter
            original_shell = adapter.client.shell.side_effect
            adapter.client.shell.side_effect = lambda key, command, *, timeout_s: (
                recording.help if command == 'SP_daemon --help' else original_shell(key, command, timeout_s=timeout_s))
            phases = iter(PHASES)

            def advance(_):
                current['phase'] = next(phases)

            output = Path(directory) / 'diagnostic'
            with (patch('perfcollectharmony.probe.find_hdc', return_value='never-launch-hdc'),
                  patch('perfcollectharmony.probe.HdcClient') as discovery,
                  patch('perfcollectharmony.adapter.HarmonyAdapter.bounded', return_value=adapter),
                  patch('builtins.input', side_effect=advance) as prompt):
                discovery.return_value.select_target.return_value = SimpleNamespace(connect_key='SYNTHETIC')
                self.assertEqual(0, main(['--connect-key', 'SYNTHETIC', '--wechat-pss-compare', '--output', str(output)]))

            self.assertEqual(3, prompt.call_count)
            self.assertEqual(6, adapter.client.probe_pid.call_count)
            self.assertEqual(12, adapter.client.wechat_process_stat.call_count)
            result = json.loads((output / 'wechat-pss-comparison.json').read_text(encoding='utf-8'))
            self.assertEqual(('candidate', [124], 'unattributed'),
                             (result['status'], result['candidate_pids'], result['mini_program_attribution']))
            child = result['comparisons'][1]
            self.assertEqual((150, -130, True), (child['during_minus_before_kb'], child['after_minus_during_kb'],
                                                child['exit_pss_decreased']))
            for name, phase in zip(PHASES, result['phases'], strict=True):
                self.assertEqual(phase, json.loads((output / f'{name}.json').read_text(encoding='utf-8')))
                self.assertLessEqual(phase['started_host_monotonic_ns'], phase['completed_host_monotonic_ns'])
                self.assertEqual(2, len((output / f'{name}-raw.jsonl').read_text(encoding='utf-8').splitlines()))

    def test_reused_pid_between_or_within_phases_never_supplies_a_delta(self):
        values = {'before': {123: (100, 50), 124: (100, 60)},
                  'during': {123: (250, 51), 124: (300, (60, 61))},
                  'after': {123: (120, 51), 124: (120, 61)}}
        with tempfile.TemporaryDirectory() as directory:
            recording, current = self.fixture(directory, values)
            captures = self.capture_all(recording, current)
        result = compare_phases(captures)
        self.assertEqual(('unattributed', 'entry_comparison_incomplete', []),
                         (result['status'], result['reason'], result['candidate_pids']))
        host, child = result['comparisons']
        self.assertIsNone(host['during_minus_before_kb'])
        self.assertEqual('process_instance_changed', host['entry_reason'])
        self.assertIsNone(child['during_minus_before_kb'])
        self.assertIsNone(child['after_minus_during_kb'])
        rejected = captures[1]['processes'][1]
        self.assertEqual(('process_instance_changed', None), (rejected['reason'], rejected['pss_kb']))

    def test_exit_drop_cannot_break_entry_ambiguity(self):
        values = {'before': {123: (100, 50), 124: (100, 60)},
                  'during': {123: (250, 50), 124: (200, 60)},
                  'after': {123: (100, 50), 124: (250, 60)}}
        with tempfile.TemporaryDirectory() as directory:
            recording, current = self.fixture(directory, values)
            captures = self.capture_all(recording, current)
        result = compare_phases(captures)
        self.assertEqual(('unattributed', 'multiple_pss_increase_candidates', [123, 124]),
                         (result['status'], result['reason'], result['candidate_pids']))
        self.assertEqual([True, False], [row['exit_pss_decreased'] for row in result['comparisons']])

    def capture_all(self, recording, current):
        phases = []
        for phase in PHASES:
            current['phase'] = phase
            phases.append(capture_phase(recording.adapter, 'SYNTHETIC', 'offline', phase, recording.help,
                                        record_raw=lambda _: None))
        return phases

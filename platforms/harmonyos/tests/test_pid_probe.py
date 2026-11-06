from private_recordings import LocalRecording, fixture_pid
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'src')); sys.path.insert(0, str(ROOT / 'tools'))
from perfcollectharmony.hdc import CommandResult, build_pid_probe_command
from perfcollectharmony.pid_probe import pid_probe_plan, evaluate_pid_probe
from build_contract_fixtures import synthetic_raw
from test_hosted_target import apps, PACKAGE


class PidProbeTests(unittest.TestCase):
    def test_saved_help_is_required_and_plan_never_launches(self):
        help_result = CommandResult(('recorded',), 0, '-N  times\n-PID  process\n-c  cpu\n-r  mem\n', '')
        with patch('subprocess.Popen', side_effect=AssertionError('no launch')):
            plan = pid_probe_plan(apps(), PACKAGE, 123, help_result)
            self.assertEqual('SP_daemon -N 1 -PID 123 -c -r', plan['command'])
            self.assertFalse(plan['production_enabled']); self.assertEqual('plan_only', plan['execution'])
            self.assertEqual('unknown', plan['mini_program_attribution'])
            self.assertEqual([], plan['alternative_probes'])
            alternatives = pid_probe_plan(apps(), PACKAGE, 123, help_result,
                hidumper_help_response=CommandResult(('recorded',), 0, '--cpuusage [pid] | cpu\n--mem [pid] | memory', ''))
            self.assertEqual(['hidumper --cpuusage 123', 'hidumper --mem 123'],
                             [item['command'] for item in alternatives['alternative_probes']])
            self.assertTrue(all(not item['production_enabled'] for item in alternatives['alternative_probes']))
            with self.assertRaises(ValueError): pid_probe_plan(apps(), PACKAGE, 125, help_result)
            with self.assertRaises(ValueError):
                pid_probe_plan(apps(), PACKAGE, 123, CommandResult(('bad',), 0, '-PKG example -PID 1', ''))

    def test_explicit_related_process_plan_is_not_mini_program_recognition(self):
        help_result = CommandResult(('recorded',), 0, '-N  times\n-PID  process\n-c  cpu\n-r  mem\n', '')
        plan = pid_probe_plan(apps(), PACKAGE, 124, help_result, rounds=5)
        self.assertEqual('name_prefix_only', plan['selected_process']['relationship'])
        self.assertEqual('unknown', plan['mini_program_attribution'])
        self.assertFalse(plan['production_enabled'])
        for pid, rounds in ((True, 1), (123, 10), (0, 1)):
            with self.assertRaises(ValueError): build_pid_probe_command(pid, rounds)

    def test_real_wrong_target_response_cannot_pass_pid_probe_gate(self):
        fixture = LocalRecording('real_wechat_wrong_target_20261021.json')
        # Synthetic PID-command envelope with original real PKG response: a rejection fixture only.
        response = CommandResult((build_pid_probe_command(fixture_pid('host')),), 0, fixture['stdout'], '')
        result = evaluate_pid_probe(response, pid=fixture_pid('host'), process_name='com.tencent.wechat')
        self.assertEqual('rejected', result['status'])  # 10 rounds do not match requested N=1.
        self.assertEqual(0, result['production_sample_count'])
        # Same wrong first identity with structurally valid N=1 is still rejected, never ChildProc remapped.
        from perfcollectharmony.parser import parse_rounds
        fields = parse_rounds(fixture['stdout'])[0]
        raw = '\n'.join('order:' + str(i) + ' ' + k + '=' + v for i, (k, v) in enumerate(fields.items())) + '\ncommand exec finished!\n'
        result = evaluate_pid_probe(CommandResult(response.argv, 0, raw, ''), pid=fixture_pid('host'), process_name='com.tencent.wechat')
        self.assertIn('reported_pid_or_name_mismatch', result['reason'])

    def test_synthetic_identity_consistency_is_probe_only_and_missing_stays_missing(self):
        raw = synthetic_raw(1000, 1)
        argv = (build_pid_probe_command(123),)
        result = evaluate_pid_probe(CommandResult(argv, 0, raw, ''), pid=123, process_name='com.example.app')
        self.assertEqual('identity_consistent_probe_evidence_only', result['status'])
        self.assertFalse(result['production_enabled']); self.assertEqual(0, result['production_sample_count'])
        self.assertIsNone(result['reported_fields'][0]['ProcCpuUsage'])
        timeout = evaluate_pid_probe(CommandResult(argv, -1, raw, '', timed_out=True), pid=123, process_name='com.example.app')
        self.assertEqual('rejected', timeout['status'])
        other = evaluate_pid_probe(CommandResult(('SP_daemon -N 1 -PKG com.example.app -c -r',), 0, raw, ''), pid=123, process_name='com.example.app')
        self.assertEqual('command_does_not_match_explicit_pid_probe', other['reason'])

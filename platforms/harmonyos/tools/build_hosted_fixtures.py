"""Offline host selection/lifecycle fixtures through actual bounded adapter."""
from dataclasses import asdict, replace
import argparse
import hashlib
from pathlib import Path
import sys
import threading
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'src'))
from perfcollectharmony.adapter import HarmonyAdapter
from perfcollectharmony.batch_profiles import profile_request
from perfcollectharmony.hdc import CommandResult
from perfcollectharmony.hosted_target import HostedLifecycle, collect_hosted, select_host_binding, TRANSITIONS
from perfcollectharmony.observability import CaptureObservation
from build_reliability_fixtures import FakeTransport, sample_expectations, stable_command_log
from build_bridge_fixtures import stable_projection
from build_contract_fixtures import encode

PACKAGE = 'org.example.synthetichost'
SCENARIOS = ('host_only', 'entered_before_start', *TRANSITIONS, 'first_pid_mismatch',
             'later_pid_change', 'same_pid_restart', 'timeout_second', 'disconnect_second',
             'stop_before_start', 'stop_after_batch', 'emit_failure', 'emit_false')


def hosted_case(scenario='host_only', *, profile='complete-10', wrapped=True, normalize=True,
                emit_sink=None, apps_sink=None):
    if scenario not in SCENARIOS:
        raise ValueError('unknown hosted fixture scenario')
    stop = threading.Event(); observation = CaptureObservation()
    lifecycle = HostedLifecycle('caller-scene-A')
    base = FakeTransport(scenario if scenario in ('timeout_second', 'disconnect_second') else 'normal', stop, observation)
    def runner(argv, timeout, budget):
        if argv[-1] == 'cat /proc/456/stat':
            base.commands.append({'phase': base.phase, 'argv': list(argv),
                                  'timeout_s': timeout, 'output_budget_bytes': budget})
            return CommandResult(tuple(argv), 0, '456 (synthetic process) ' +
                ' '.join(['S'] + ['0'] * 18 + ['67890']), '', output_budget_bytes=budget)
        result = base(argv, timeout, budget)
        text = result.stdout.replace('com.example.app', PACKAGE)
        command = argv[-1]
        if command == 'ps -ef':
            text += '\nu0 125 999 0 0 0 0 ' + PACKAGE + ':Native_libxwebcore0'
        if command.startswith('SP_daemon -N '):
            if scenario in TRANSITIONS and base.batches == 1:
                lifecycle.mark(scenario, 'caller-scene-B' if scenario == 'switch_mini_program' else None)
            if scenario == 'first_pid_mismatch' or (scenario == 'later_pid_change' and base.batches == 2):
                text = text.replace('ProcId=123', 'ProcId=456')
        if command == 'cat /proc/123/stat' and scenario == 'same_pid_restart' and base.batches >= 2:
            text = text.replace('12345', '54321')
        return replace(result, stdout=text)
    events = []; result = None; raised = None
    request = profile_request('hosted-' + scenario, 'PHONE', PACKAGE, profile=profile, max_batches=2)
    def emit(event):
        if event['event'] == 'sample_batch':
            if scenario == 'emit_failure':
                raise OSError('synthetic receiver refuses acknowledgement')
            if scenario == 'emit_false':
                return False
        event['execution'] = 'synthetic'
        ack = emit_sink(event) if emit_sink is not None else None
        if ack is False:
            return False
        events.append(event)
        if event['event'] == 'sample_batch' and scenario == 'stop_after_batch':
            stop.set()
        return ack
    with patch('perfcollectharmony.hdc.bounded_runner', side_effect=runner):
        adapter = HarmonyAdapter.bounded('synthetic-hdc-never-execute')
        base.phase = 'apps'
        apps = adapter.apps('PHONE')
        if apps_sink is not None:
            apps_sink(apps)
        binding = select_host_binding(apps, request.session_id, 'PHONE', PACKAGE)
        if scenario == 'entered_before_start':
            lifecycle.mark('enter_mini_program', 'caller-scene-A')
        if scenario == 'stop_before_start':
            stop.set()
        base.phase = 'collect'
        try:
            if wrapped:
                result = collect_hosted(adapter, request, binding, lifecycle, emit, stop, observation=observation)
            else:
                result = adapter.collect(request, emit, stop, observation=observation)
        except (OSError, RuntimeError) as exc:
            raised = type(exc).__name__
    expected = {**sample_expectations(events), 'scenario': scenario, 'profile': profile,
        'result': asdict(result) if result else None, 'raised': raised,
        'mini_program_attribution': 'unknown', 'command_count': len(base.commands),
        'capture_commands': base.commands, 'capture_observation': observation.snapshot(),
        'limit': 'Synthetic host only; no live WeChat or mini-program capability proof.'}
    if normalize:
        events, _ = stable_projection(events)
        expected['capture_commands'] = stable_command_log(base.commands)
        expected, _ = stable_projection(expected)
    return events, expected


def build_bundle(output):
    output = Path(output); output.mkdir(parents=True, exist_ok=False)
    files = {}; cases = {}
    for scenario in SCENARIOS:
        events, expected = hosted_case(scenario)
        files[scenario + '.events.jsonl'] = b''.join(encode(event) for event in events)
        files[scenario + '.expected.json'] = encode(expected)
        cases[scenario] = {'events': scenario + '.events.jsonl', 'expected': scenario + '.expected.json',
                          **{key: expected[key] for key in ('sample_count', 'terminal_status', 'mapped_samples_sha256')}}
    events, expected = hosted_case('switch_mini_program', profile='complete-5-experimental')
    files['short-switch.events.jsonl'] = b''.join(encode(event) for event in events)
    files['short-switch.expected.json'] = encode(expected)
    cases['short-switch'] = {'events': 'short-switch.events.jsonl', 'expected': 'short-switch.expected.json',
                            **{key: expected[key] for key in ('sample_count', 'terminal_status', 'mapped_samples_sha256')}}
    manifest = {'format': 'harmony-hosted-target-fixtures-v1', 'execution': 'synthetic',
        'device_commands_executed': False, 'cases': cases,
        'files': {name: hashlib.sha256(data).hexdigest() for name, data in files.items()},
        'source_sha256': {name: hashlib.sha256((ROOT / name).read_bytes()).hexdigest() for name in (
            'src/perfcollectharmony/hosted_target.py', 'src/perfcollectharmony/adapter.py',
            'src/perfcollectharmony/core.py', 'src/perfcollectharmony/hdc.py',
            'tools/build_hosted_fixtures.py', 'tools/build_reliability_fixtures.py')}}
    files['manifest.json'] = encode(manifest)
    for name, data in files.items():
        with (output / name).open('xb') as stream:
            stream.write(data)
    return manifest


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description='纯离线宿主绑定与场景边界夹具，不执行HDC')
    parser.add_argument('--out', required=True, type=Path)
    args = parser.parse_args()
    manifest = build_bundle(args.out)
    print('[PASS]', len(manifest['cases']), 'hosted scenarios:', args.out)

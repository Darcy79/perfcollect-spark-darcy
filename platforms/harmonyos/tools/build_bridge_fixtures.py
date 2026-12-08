"""Portable synthetic preparation/failure fixtures; never opens a device."""
from __future__ import annotations

import argparse
from dataclasses import asdict
import hashlib
import json
from pathlib import Path
import sys
import threading

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'src'))
from perfcollectharmony.adapter import HarmonyAdapter
from perfcollectharmony.core import CaptureHooks, CaptureRequest
from perfcollectharmony.hdc import CommandResult, HdcClient
from perfcollectharmony.provenance import session_provenance, process_identity
from perfcollectharmony.wireless import TcpEndpoint, ExistingTcpConfig, assess_existing_tcp
from perfcollectharmony.observability import CaptureObservation
from build_contract_fixtures import encode, synthetic_raw

SCENARIOS = {'online': None, 'unauthorized': 'device_unauthorized',
    'offline': 'device_unavailable', 'tool_missing': 'tool_missing',
    'target_disappeared': 'target_disappeared', 'budget': 'output_budget_exceeded', 'timeout': 'timeout'}
PREPARATION_BUDGETS = {
    'preflight': {'param get const.product.model': 10, 'param get const.ohos.fullname': 10,
                  'cat /proc/meminfo': 2, 'cat /sys/devices/system/cpu/present': 2, 'ram_nominal_gb': 2},
    'apps': {'ps -ef': 20, 'aa dump -l': 20},
}


def preparation_command_key(command):
    if command.startswith('{ hidumper -c base ') and 'ohos.boot.vendor.ddrsize' in command:
        return 'ram_nominal_gb'
    return command


def stable_preparation_order(rows, phase, command):
    """Synthetic preparation steps have a stable order independent of thread scheduling."""
    order = tuple(PREPARATION_BUDGETS[phase])
    def key(row):
        return preparation_command_key(command(row))
    matching = (row for row in rows if key(row) in order)
    ordered = iter(sorted(matching, key=lambda row: order.index(key(row))))
    return [next(ordered) if key(row) in order else row for row in rows]


def fake_runner(scenario, commands=None):
    def run(argv, timeout_s):
        if commands is not None:
            commands.append(list(argv))
        if scenario == 'tool_missing':
            raise FileNotFoundError('synthetic missing hdc executable')
        command = argv[-1]
        if scenario in ('budget', 'timeout'):
            return CommandResult(tuple(argv), -1, 'synthetic incomplete prefix', '',
                timed_out=scenario == 'timeout', output_limited=scenario == 'budget',
                output_budget_bytes=2097152, observed_output_bytes=2097153 if scenario == 'budget' else 27,
                output_complete=False, local_process_reaped=True,
                output_omission_reason='output_budget_exceeded' if scenario == 'budget' else 'timeout')
        if argv[-3:] == ('list', 'targets', '-v'):
            state = {'unauthorized': 'Unauthorized', 'offline': 'Offline'}.get(scenario, 'Connected')
            return CommandResult(tuple(argv), 0, 'PHONE USB ' + state + ' synthetic-device hdc\n', '')
        if scenario in ('unauthorized', 'offline'):
            return CommandResult(tuple(argv), 0, '[Fail]Unauthorized' if scenario == 'unauthorized' else '[Fail]Device not founded', '')
        if command.startswith('param get'):
            return CommandResult(tuple(argv), 0, 'synthetic-model' if command.endswith('model') else 'synthetic-os', '')
        if command == 'ps -ef':
            return CommandResult(tuple(argv), 0,
                'No such process' if scenario == 'target_disappeared' else 'u0 123 1 0 0 0 0 com.example.app\n', '')
        if command == 'aa dump -l':
            return CommandResult(tuple(argv), 0, '', '')
        if command.startswith('SP_daemon -N'):
            return CommandResult(tuple(argv), 0, 'No such process' if scenario == 'target_disappeared' else synthetic_raw(1000, 2), '')
        return CommandResult(tuple(argv), 0, '', '')
    return run


def stable_projection(value):
    """Normalize only local clock observations; keep source values unchanged."""
    pointers = []
    def visit(item, path=''):
        if isinstance(item, dict):
            result = {}
            for key, child in item.items():
                pointer = path + '/' + key.replace('~', '~0').replace('/', '~1')
                if ('host' in key and (key.endswith('monotonic_ns') or key.endswith('_host_duration_ns'))) or key in ('received_host_utc', 'host_received_utc', 'captured_at', 'observed_at', 'ended_at'):
                    result[key] = None
                    pointers.append(pointer)
                else:
                    result[key] = visit(child, pointer)
            return result
        if isinstance(item, (list, tuple)):
            return [visit(child, path + '/' + str(index)) for index, child in enumerate(item)]
        return item
    return visit(value), pointers


def bridge_fixture_files():
    files = {}; cases = {}
    for scenario, expected in SCENARIOS.items():
        commands = []
        adapter = HarmonyAdapter(HdcClient('synthetic-hdc', runner=fake_runner(scenario, commands)),
            hooks=CaptureHooks(provenance=lambda c, k, s: session_provenance(object(), k, s),
                               identity=lambda c, k, p: process_identity(object(), k, p)))
        events = []
        discovery = adapter.discover()
        preflight = adapter.preflight('PHONE', include_metadata=True)
        commands[:] = stable_preparation_order(commands, 'preflight', lambda row: row[-1])
        apps = adapter.apps('PHONE')
        commands[:] = stable_preparation_order(commands, 'apps', lambda row: row[-1])
        result = adapter.collect(CaptureRequest('bridge-' + scenario, 'PHONE', 'com.example.app',
            duration_s=0, chunk_rounds=2, max_batches=1), events.append)
        for event in events:
            event['execution'] = 'synthetic'
        payload, normalized = stable_projection({'execution': 'synthetic', 'scenario': scenario,
            'bounded_runner_executed': False, 'discover': discovery, 'preflight': preflight,
            'apps': apps, 'collect_events': events, 'collect_result': asdict(result),
            'commands': commands, 'expected_failure_code': expected})
        name = scenario + '.json'
        files[name] = encode(payload)
        cases[scenario] = {'path': name, 'sha256': hashlib.sha256(files[name]).hexdigest(),
            'expected_failure_code': expected, 'normalized_host_clock_pointers': normalized,
            'collect_status': result.status, 'sample_count': result.sample_count}
    config = ExistingTcpConfig(TcpEndpoint.parse('192.0.2.50:65512'), 'synthetic-connection-1')
    snapshot = {'status': 'complete', 'devices': [{'connect_key': config.endpoint.connect_key,
        'transport': 'tcp', 'state': 'connected', 'raw': '192.0.2.50:65512 TCP Connected synthetic hdc'}]}
    files['wireless-snapshot.json'] = encode({'execution': 'synthetic', 'input': snapshot,
        'assessment': assess_existing_tcp(config, snapshot), 'device_commands_executed': []})
    lifecycle = {}
    for name in ('normal_stop', 'timeout_after_stop', 'emit_failure', 'cleanup_failure'):
        observation = CaptureObservation(); stop = threading.Event(); events = []
        def runner(argv, timeout):
            if argv[-1].startswith('SP_daemon -N'):
                observation.request_stop(stop)
                if name == 'timeout_after_stop':
                    return fake_runner('timeout')(argv, timeout)
            return fake_runner('online')(argv, timeout)
        def cleanup():
            if name == 'cleanup_failure':
                raise OSError('synthetic cleanup failure')
        def emit(event):
            events.append(event)
            if name == 'emit_failure' and event['event'] == 'sample_batch':
                raise OSError('synthetic emit failure')
        adapter = HarmonyAdapter(HdcClient('synthetic-hdc', runner=runner), hooks=CaptureHooks(
            provenance=lambda c, k, s: session_provenance(object(), k, s),
            identity=lambda c, k, p: process_identity(object(), k, p), cleanup=cleanup))
        raised = None; result = None
        try:
            result = adapter.collect(CaptureRequest('lifecycle-' + name, 'PHONE', 'com.example.app',
                duration_s=0, chunk_rounds=2), emit, stop, observation=observation)
        except OSError as exc:
            raised = type(exc).__name__
        trace = observation.snapshot()
        command_end = trace['commands'][-1]['finished_host_monotonic_ns']
        local_end = trace['cleanup_finished_host_monotonic_ns']
        exit_time = trace['adapter_raised_host_monotonic_ns'] or trace['adapter_return_ready_host_monotonic_ns']
        lifecycle[name] = {'execution': 'synthetic', 'raised': raised,
            'result': asdict(result) if result is not None else None, 'trace': trace,
            'session_end_emitted': any(e['event'] == 'session_end' for e in events),
            'ordering_checked': trace['stop_requested_host_monotonic_ns'] <= command_end <= local_end <= exit_time,
            'timing_limit': 'Ordering only; simulated runner, not device stop latency or remote cleanup evidence.'}
    normalized_lifecycle, lifecycle_pointers = stable_projection(lifecycle)
    files['lifecycle.json'] = encode(normalized_lifecycle)
    files['manifest.json'] = encode({'format': 'harmony-bridge-fixtures-v1', 'execution': 'synthetic',
        'cases': cases, 'wireless_snapshot': {'path': 'wireless-snapshot.json',
            'sha256': hashlib.sha256(files['wireless-snapshot.json']).hexdigest()},
        'lifecycle': {'path': 'lifecycle.json', 'sha256': hashlib.sha256(files['lifecycle.json']).hexdigest(),
                      'normalized_host_clock_pointers': lifecycle_pointers},
        'evidence_contract': 'map of command name to CommandResult fields; no result means empty map plus failure',
        'limits': 'All responses fabricated. Not evidence of a phone, real timeout/kill or wireless support.'})
    return files


def build_bundle(output):
    files = bridge_fixture_files()
    output = Path(output)
    output.mkdir(parents=True, exist_ok=False)
    for name, data in files.items():
        with (output / name).open('xb') as stream:
            stream.write(data)
    return output


def main(argv=None):
    parser = argparse.ArgumentParser(description='生成桥接 synthetic 夹具；不访问设备，拒绝覆盖')
    parser.add_argument('--out', type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        build_bundle(args.out)
    except (OSError, ValueError) as exc:
        print(f'[ERROR] {exc}')
        return 2
    print(f'[PASS] synthetic bridge fixtures: {args.out}')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())

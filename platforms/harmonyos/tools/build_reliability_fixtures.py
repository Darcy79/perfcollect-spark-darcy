"""Offline v166 contract exercise through the real adapter and bounded client.

Only bounded_runner is replaced. Default device/provenance/identity/parse hooks
are exercised. No HDC executable, socket, phone or public project is opened.
"""
from __future__ import annotations

import argparse
from dataclasses import asdict
import hashlib
import json
from pathlib import Path
import sys
import threading
import time
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'src'))
from perfcollectharmony.adapter import HarmonyAdapter
from perfcollectharmony.core import CaptureRequest
from perfcollectharmony.hdc import CommandResult
from perfcollectharmony.observability import CaptureObservation
from build_bridge_fixtures import PREPARATION_BUDGETS, preparation_command_key, stable_preparation_order, stable_projection
from build_contract_fixtures import encode, synthetic_raw
from build_monitor_fixtures import fixture_files as monitor_files
from replay_cadence import run_case

SCENARIOS = (
    'normal', 'offline', 'unauthorized', 'uart', 'empty', 'list_failure',
    'wrong_target', 'process_failure', 'abilities_exception', 'metadata_exception',
    'metadata_timeout', 'label_unsupported', 'label_timeout', 'label_malformed',
    'label_exception', 'stop_before_start', 'stop_during_metadata',
    'stop_during_provenance', 'stop_during_first', 'stop_after_batch',
    'timeout_first', 'timeout_second', 'disconnect_second', 'invalid_tail', 'emit_failure',
)
LABEL_OPTIONS = dict(include_labels=True, connection_scope='synthetic-fresh-no-cache',
                     language_scope='device-current-unverified', user_scope='device-current-unverified')


class FakeTransport:
    """Allowlisted fake argv executor behind HdcClient's bounded selection."""
    def __init__(self, scenario, stop, observation):
        self.scenario, self.stop, self.observation = scenario, stop, observation
        self.phase = 'discover'
        self.commands = []
        self.batches = 0
        self.inflight_stop_observed = False

    def __call__(self, argv, timeout, budget, *, stop_event=None):
        self.commands.append({'phase': self.phase, 'argv': list(argv),
                              'timeout_s': timeout, 'output_budget_bytes': budget})
        command = argv[-1]
        name = self.scenario
        def result(text='', *, failed=False, timed_out=False):
            return CommandResult(tuple(argv), -1 if failed or timed_out else 0, text, '',
                timed_out=timed_out, output_complete=not timed_out,
                output_budget_bytes=budget, local_process_reaped=True,
                output_omission_reason='synthetic_timeout' if timed_out else None)
        if tuple(argv[-3:]) == ('list', 'targets', '-v'):
            if name == 'list_failure':
                return result('[Fail]synthetic command execution failed', failed=True)
            rows = {'offline': 'PHONE USB Offline', 'unauthorized': 'PHONE USB Unauthorized',
                    'uart': 'COM7 UART Connected', 'empty': '[Empty]'}
            return result(rows.get(name, 'PHONE USB Connected synthetic hdc'))
        if command.startswith('param get '):
            if name == 'metadata_exception':
                raise OSError('synthetic optional metadata launch failure')
            if name == 'metadata_timeout':
                return result('partial synthetic metadata', timed_out=True)
            if name == 'stop_during_metadata' and self.phase == 'collect':
                self.observation.request_stop(self.stop)
            return result('synthetic-model' if command.endswith('model') else 'synthetic-os')
        if command == 'cat /sys/devices/system/cpu/present':
            return result('0-7\n')
        if preparation_command_key(command) in (
                'cat /proc/meminfo', 'SP_daemon -deviceinfo', 'SP_daemon -screen', 'ram_nominal_gb'):
            return result()
        if command == 'hidumper -s NetsysNative':
            return result()
        if command == 'ps -ef':
            return result('[Fail]synthetic process query failure', failed=True) if name == 'process_failure' else result(
                'u0 123 1 0 0 0 0 com.example.app\nu0 124 1 0 0 0 0 com.example.other')
        if command == 'aa dump -l':
            if name == 'abilities_exception':
                raise OSError('synthetic optional ability launch failure')
            return result('AbilityRecord ID #1\nbundle name [com.example.app]\nstate #FOREGROUND')
        if command == 'bm dump -a -l':
            if name == 'label_exception':
                raise OSError('synthetic optional label launch failure')
            if name == 'label_timeout':
                return result('[', timed_out=True)
            if name == 'label_unsupported':
                return result('[Fail]unknown operation command')
            if name == 'label_malformed':
                return result('{broken-json')
            return result('[{"bundleName":"com.example.app","label":"合成测试大厅"}]')
        if command == 'version':
            if name == 'stop_during_provenance':
                self.observation.request_stop(self.stop)
            return result('Ver: 3.2.0d')
        if command == 'SP_daemon --help':
            return result('-N -PKG -f -c -r -t -net')
        if command == 'SP_daemon --version':
            return result('1.1.0')
        if command == 'cat /proc/sys/kernel/random/boot_id':
            return result('11111111-1111-1111-1111-111111111111')
        if command == 'cat /proc/123/stat':
            return result('123 (synthetic process) ' + ' '.join(['S'] + ['0'] * 18 + ['12345']))
        if command.startswith('SP_daemon -N '):
            self.batches += 1
            rounds = int(command.split()[2])
            raw = synthetic_raw(1000 + (self.batches - 1) * rounds * 1000, rounds)
            if name == 'stop_during_first' and self.batches == 1:
                self.observation.request_stop(self.stop)
                self.inflight_stop_observed = self.observation.snapshot()['command_inflight']
            if name == 'timeout_first' or (name == 'timeout_second' and self.batches == 2):
                return result(raw, timed_out=True)  # Even a valid-looking prefix must be rejected.
            if name == 'disconnect_second' and self.batches == 2:
                return result('[Fail]Device not founded')
            if name == 'invalid_tail' and self.batches == 2:
                return result(raw.replace('timestamp=20000', 'timestamp=10000'))
            return result(raw)
        raise AssertionError('Unexpected fake command: ' + repr(argv))


def sample_expectations(events):
    samples = [sample for e in events if e['event'] == 'sample_batch'
               for sample in e['payload']['samples']]
    digest = hashlib.sha256()
    for sample in samples:
        if 'battery_power_w' in sample['metrics']:
            raise AssertionError('withdrawn power metric')
        digest.update(json.dumps({'seq': sample['seq'], 'time': sample['source_timestamp'],
                                  'metrics': sample['metrics']}, sort_keys=True).encode())
    end = next((e['payload'] for e in reversed(events) if e['event'] == 'session_end'), None)
    return {'sample_count': len(samples), 'terminal_status': end['status'] if end else None,
            'terminal_reason': end['reason'] if end else None,
            'source_timestamps_ms': [s['source_timestamp']['value'] for s in samples],
            'mapped_samples_sha256': digest.hexdigest(),
            'receiver_outcome': 'terminal' if end else 'no_terminal; caller must mark failed if collect raised'}


def run_scenario(name):
    if name not in SCENARIOS:
        raise ValueError('unknown scenario')
    stop = threading.Event()
    observation = CaptureObservation()
    fake = FakeTransport(name, stop, observation)
    key = 'COM7' if name == 'uart' else 'MISSING' if name == 'wrong_target' else 'PHONE'
    events = []
    deliveries = []
    raised = None
    result = None
    # The patch covers the entire public call sequence, not individual hooks.
    with patch('perfcollectharmony.hdc.bounded_runner', side_effect=fake):
        adapter = HarmonyAdapter.bounded('synthetic-hdc-never-execute')
        discovery = adapter.discover()
        fake.phase = 'preflight'
        ready = adapter.preflight(key, include_metadata=True)
        fake.phase = 'apps'
        apps = adapter.apps(key, **LABEL_OPTIONS)
        if ready['status'] == 'ready' and apps['status'] == 'complete':
            fake.phase = 'collect'
            if name == 'stop_before_start':
                observation.request_stop(stop)
            def emit(event):
                if name == 'emit_failure' and event['event'] == 'sample_batch':
                    raise OSError('synthetic receiver refused batch before acknowledging')
                events.append(event)
                deliveries.append({'event_seq': event['event_seq'], 'event': event['event'],
                                   'emitted_host_monotonic_ns': time.monotonic_ns()})
                if name == 'stop_after_batch' and event['event'] == 'sample_batch':
                    observation.request_stop(stop)
            try:
                result = adapter.collect(CaptureRequest('reliability-' + name, key, 'com.example.app',
                    duration_s=0, max_batches=2), emit, stop, observation=observation)
            except OSError as exc:
                raised = {'type': type(exc).__name__, 'message': str(exc)}
    for event in events:
        event['execution'] = 'synthetic'
    trace = observation.snapshot()
    exit_time = trace['adapter_return_ready_host_monotonic_ns'] or trace['adapter_raised_host_monotonic_ns']
    cleanup_time = trace['cleanup_finished_host_monotonic_ns']
    ordering = (cleanup_time is not None and exit_time is not None and cleanup_time <= exit_time
                and all(c['finished_host_monotonic_ns'] <= cleanup_time for c in trace['commands']))
    payload = {'execution': 'synthetic', 'scenario': name,
        'real_adapter_and_bounded_client': True, 'native_process_runner_executed': False,
        'device_commands_executed': False, 'discover': discovery, 'preflight': ready, 'apps': apps,
        'collect_events': events, 'collect_result': asdict(result) if result else None,
        'collect_raised': raised, 'collect_skipped': result is None and raised is None,
        'observation': trace, 'commands': stable_command_log(fake.commands), 'deliveries': deliveries,
        'command_cleanup_exit_order_verified': ordering if exit_time is not None else None,
        'inflight_stop_observed_inside_fake': fake.inflight_stop_observed,
        'expected': sample_expectations(events),
        'limits': 'Fake command responses, no timing/phone/remote cleanup certification.'}
    stable, pointers = stable_projection(payload)
    return stable, pointers


def stable_command_log(commands):
    # Concurrent fake preparation reads have no meaningful launch order or
    # host scheduling delay in a portable protocol fixture.
    stable = list(commands)
    for phase, budgets in PREPARATION_BUDGETS.items():
        slots = [index for index, row in enumerate(stable)
                 if row['phase'] == phase and preparation_command_key(row['argv'][-1]) in budgets]
        ordered = stable_preparation_order([stable[index] for index in slots], phase, lambda row: row['argv'][-1])
        for index, row in zip(slots, ordered):
            stable[index] = {**row, 'timeout_s': budgets[preparation_command_key(row['argv'][-1])]}
    return stable


def batch_comparison():
    """Same 20 fake source points; count actual calls, never infer live latency."""
    comparisons = []
    for rounds in (1, 2, 5, 10):
        stop = threading.Event(); observation = CaptureObservation()
        fake = FakeTransport('normal', stop, observation); fake.phase = 'collect'
        with patch('perfcollectharmony.hdc.bounded_runner', side_effect=fake):
            result = HarmonyAdapter.bounded('synthetic-hdc-never-execute').collect(
                CaptureRequest('compare-' + str(rounds), 'PHONE', 'com.example.app',
                    duration_s=0, chunk_rounds=rounds, max_batches=20 // rounds), lambda event: None,
                stop, observation=observation)
        comparisons.append({'rounds': rounds, 'sample_count': result.sample_count,
            'command_count': len(fake.commands), 'batch_count': result.batch_count,
            'source_span_within_batch_ms': (rounds - 1) * 1000,
            'source_schedule': 'synthetic 1000ms only',
            'sp_command_count': sum(c['argv'][-1].startswith('SP_daemon -N') for c in fake.commands),
            'verified_live_first_point_delay_ms': None, 'verified_live_batch_gap_ms': None})
    return comparisons


def build_bundle(output, *, points=60):
    if type(points) is not int or not 10 <= points <= 1000 or points % 10:
        raise ValueError('points must be 10..1000 and divisible by ten')
    output = Path(output)
    output.mkdir(parents=True, exist_ok=False)
    files = {}
    cases = {}
    for name in SCENARIOS:
        payload, pointers = run_scenario(name)
        relative = 'integration/' + name + '.json'
        files[relative] = encode(payload)
        event_path = 'integration/' + name + '.events.jsonl'
        files[event_path] = b''.join(encode(e) for e in payload['collect_events'])
        cases[name] = {'details': relative, 'events': event_path, **payload['expected'],
                       'collect_skipped': payload['collect_skipped'], 'collect_raised': payload['collect_raised'],
                       'normalized_host_clock_pointers': pointers}
    schedules = [(str(hz) + 'hz', hz, {}) for hz in (1, 4, 10)] + [
        ('mixed_10hz', 10, {'mixed': True}), ('gap_4hz', 4, {'gap': True}),
        ('burst_10hz', 10, {'burst': True}), ('stop_10hz', 10, {'cancel': True}),
        ('disconnect_10hz', 10, {'disconnect': True})]
    for name, hz, options in schedules:
        events, summary = run_case(hz, points=points, **options)
        stable, pointers = stable_projection(events)
        # A repeatable protocol package intentionally omits host benchmark time.
        summary.pop('elapsed_host_ms')
        relative = 'cadence/' + name + '.events.jsonl'
        files[relative] = b''.join(encode(e) for e in stable)
        cases['cadence-' + name] = {'events': relative, **sample_expectations(stable),
            'schedule': summary, 'normalized_host_clock_pointers': pointers}
    for name, data in monitor_files().items():
        files['monitor/' + name] = data
    files['batch-comparison.json'] = encode({'execution': 'synthetic', 'cases': batch_comparison(),
        'decision': 'Keep default N=10; smaller batches multiply command/identity overhead. Live comparison required.'})
    manifest = {'format': 'harmony-reliability-v166-v1', 'execution': 'synthetic', 'cases': cases,
        'files': {path: hashlib.sha256(data).hexdigest() for path, data in files.items()},
        'source_sha256': {path: hashlib.sha256((ROOT / path).read_bytes()).hexdigest()
            for path in ('src/perfcollectharmony/adapter.py', 'src/perfcollectharmony/core.py',
                'src/perfcollectharmony/hdc.py', 'src/perfcollectharmony/sampling.py',
                'src/perfcollectharmony/provenance.py', 'src/perfcollectharmony/observability.py',
                'src/perfcollectharmony/metrics.py', 'src/perfcollectharmony/parser.py',
                'src/perfcollectharmony/device_info.py', 'src/perfcollectharmony/failures.py',
                'src/perfcollectharmony/app_discovery.py',
                'src/perfcollectharmony/app_labels.py', 'src/perfcollectharmony/sampling_rates.py',
                'src/perfcollectharmony/battery_power.py', 'tools/build_reliability_fixtures.py',
                'tools/build_contract_fixtures.py', 'tools/build_bridge_fixtures.py',
                'tools/build_monitor_fixtures.py', 'tools/replay_cadence.py')},
        'limits': 'Synthetic source schedules are not supported device rates. No UI or device validation.',
        'chip_power': {'enabled': False, 'estimation': False, 'privileged_fallback': False}}
    files['manifest.json'] = encode(manifest)
    for relative, data in files.items():
        path = output / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open('xb') as stream:
            stream.write(data)
    return manifest


def main(argv=None):
    parser = argparse.ArgumentParser(description='现行v166后端可靠性与浏览器联验夹具；不执行设备命令')
    parser.add_argument('--out', type=Path, required=True)
    parser.add_argument('--points', type=int, default=60)
    args = parser.parse_args(argv)
    manifest = build_bundle(args.out, points=args.points)
    print(f'[PASS] {len(SCENARIOS)} bounded-client scenarios, 8 cadence streams: {args.out}')
    print('[INFO] synthetic only; chip power disabled; no device/UI validation')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())

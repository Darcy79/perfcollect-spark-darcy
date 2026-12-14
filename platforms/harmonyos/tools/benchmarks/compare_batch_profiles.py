"""Generate actual-adapter N=10/N=5 synthetic comparison; never runs HDC."""
from dataclasses import asdict
import argparse
import hashlib
from pathlib import Path
import sys
import threading
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / 'src'), str(ROOT / 'tools')]
from perfcollectharmony.adapter import HarmonyAdapter
from perfcollectharmony.batch_profiles import profile_request, profile_description, collect_profile
from perfcollectharmony.observability import CaptureObservation
from build_reliability_fixtures import FakeTransport, sample_expectations
from build_bridge_fixtures import stable_projection
from build_contract_fixtures import encode


def comparison_case(profile, scenario='normal'):
    if scenario not in ('normal', 'timeout_second', 'disconnect_second', 'stop_after_batch', 'emit_failure'):
        raise ValueError('unknown comparison case')
    stop = threading.Event(); observation = CaptureObservation()
    fake = FakeTransport(scenario if scenario not in ('stop_after_batch', 'emit_failure') else 'normal', stop, observation)
    fake.phase = 'collect'; events = []; raised = None; result = None
    batches = 4 if profile == 'complete-5-experimental' else 2  # Equal 20 source points.
    request = profile_request('profile-' + profile + '-' + scenario, 'PHONE', 'com.example.app',
                              profile=profile, max_batches=batches)
    def emit(event):
        if scenario == 'emit_failure' and event['event'] == 'sample_batch':
            raise OSError('synthetic receiver refuses acknowledgement')
        event['execution'] = 'synthetic'; events.append(event)
        if scenario == 'stop_after_batch' and event['event'] == 'sample_batch':
            stop.set()
    with patch('perfcollectharmony.hdc.bounded_runner', side_effect=fake):
        try:
            result = collect_profile(HarmonyAdapter.bounded('synthetic-hdc-never-execute'),
                request.session_id, request.connect_key, request.package, emit, stop,
                profile=profile, max_batches=batches, observation=observation)
        except OSError as exc:
            raised = type(exc).__name__
    projected, pointers = stable_projection(events)
    expected = sample_expectations(events)
    expected.update({'profile': profile_description(profile, batches), 'scenario': scenario,
        'result': asdict(result) if result else None, 'raised': raised,
        'command_count': len(fake.commands), 'normalized_host_clock_pointers': pointers,
        'source_first_batch_span_ms': (request.chunk_rounds - 1) * 1000,
        'limit': 'Source schedule is synthetic. Host fake-runner speed is not device latency.'})
    return projected, expected


def build_bundle(output):
    output = Path(output); output.mkdir(parents=True, exist_ok=False)
    files = {}; cases = {}
    for profile in ('complete-10', 'complete-5-experimental'):
        for scenario in ('normal', 'timeout_second', 'disconnect_second', 'stop_after_batch', 'emit_failure'):
            events, expected = comparison_case(profile, scenario)
            name = profile + '-' + scenario
            files[name + '.events.jsonl'] = b''.join(encode(event) for event in events)
            files[name + '.expected.json'] = encode(expected)
            cases[name] = {'events': name + '.events.jsonl', 'expected': name + '.expected.json',
                           **{key: expected[key] for key in ('sample_count', 'terminal_status', 'mapped_samples_sha256')}}
    manifest = {'format': 'harmony-complete-batch-profiles-v1', 'execution': 'synthetic', 'cases': cases,
        'files': {name: hashlib.sha256(data).hexdigest() for name, data in files.items()},
        'source_sha256': {name: hashlib.sha256((ROOT / name).read_bytes()).hexdigest() for name in (
            'src/perfcollectharmony/batch_profiles.py', 'src/perfcollectharmony/adapter.py',
            'src/perfcollectharmony/core.py', 'src/perfcollectharmony/hdc.py',
            'tools/benchmarks/compare_batch_profiles.py')},
        'device_commands_executed': False, 'continuous_streaming_supported': 'unverified'}
    files['manifest.json'] = encode(manifest)
    for name, data in files.items():
        with (output / name).open('xb') as stream: stream.write(data)
    return manifest


def main(argv=None):
    parser = argparse.ArgumentParser(description='离线比较完整N=10/5路径，不执行HDC')
    parser.add_argument('--out', type=Path, required=True)
    args = parser.parse_args(argv)
    manifest = build_bundle(args.out)
    print('[PASS]', len(manifest['cases']), 'complete-batch profile cases:', args.out)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())

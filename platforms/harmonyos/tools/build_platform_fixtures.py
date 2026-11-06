"""v170 backend fixtures: labels evidence + independent source/host clocks.

All input is synthetic; no demo UI or public-project import, subprocess or HDC.
"""
from __future__ import annotations

import argparse
from dataclasses import asdict
import hashlib
from pathlib import Path
import sys
import threading
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'src'))
from perfcollectharmony.adapter import HarmonyAdapter
from perfcollectharmony.app_labels import AppLabelCache, RESOURCE_UNSUPPORTED_NOTICE
from perfcollectharmony.core import CaptureHooks, CaptureRequest
from perfcollectharmony.hdc import CommandResult
from perfcollectharmony.provenance import session_provenance, process_identity
from build_contract_fixtures import encode, synthetic_raw, normalize
from build_bridge_fixtures import stable_projection
from build_reliability_fixtures import FakeTransport, LABEL_OPTIONS
from analyze_batch_timing import analyze_events

CLOCK_CASES = ('normal', 'source_gap', 'host_backpressure', 'short_tail', 'timeout_tail',
               'disconnect_tail', 'invalid_tail', 'stop_after_batch', 'emit_failure')


def clock_case(name):
    if name not in CLOCK_CASES:
        raise ValueError('unknown clock case')
    host = [5_000_000_000]; chunk = [0]; stop = threading.Event(); events = []
    def read_chunk(client, key, package, rounds):
        index = chunk[0]; chunk[0] += 1
        start = host[0]; host[0] += (rounds * 1000 + 50) * 1_000_000
        raw = synthetic_raw(1790211570000 + index * 10000 + (5000 if name == 'source_gap' and index else 0), rounds)
        if name == 'timeout_tail' and index:
            return 'synthetic timeout', CommandResult(('synthetic',), -1, raw, '', timed_out=True,
                started_host_monotonic_ns=start, received_host_monotonic_ns=host[0], output_complete=False)
        if name == 'disconnect_tail' and index:
            raw = '[Fail]Device not founded'
        if name == 'invalid_tail' and index:
            raw = raw.replace('timestamp=1790211589000', 'timestamp=1790211580000')
        return 'synthetic complete command', CommandResult(('synthetic',), 0, raw, '',
                    started_host_monotonic_ns=start, received_host_monotonic_ns=host[0])
    def identity(client, key, pid):
        host[0] += 10_000_000  # Explicit model, not an observed device cost.
        return process_identity(object(), key, pid)
    def emit(event):
        if name == 'emit_failure' and event['event'] == 'sample_batch':
            raise OSError('synthetic receiver failure before acknowledgement')
        event['execution'] = 'synthetic'
        events.append(event)
        if event['event'] == 'sample_batch':
            if name == 'host_backpressure':
                host[0] += 1_000_000_000  # Model synchronous caller storage/backpressure only.
            if name == 'stop_after_batch':
                stop.set()
    hooks = CaptureHooks(read_device=lambda *args: {},
        provenance=lambda c, k, s: session_provenance(object(), k, s), identity=identity, read_chunk=read_chunk)
    result = None; raised = None
    try:
        result = HarmonyAdapter(object(), hooks=hooks).collect(CaptureRequest('clock-' + name,
            'synthetic-only', 'com.example.app', duration_s=15.2 if name == 'short_tail' else 0,
            chunk_rounds=10, max_batches=2), emit, stop, clock=lambda: host[0] / 1e9)
    except OSError as exc:
        raised = type(exc).__name__
    # Keep deterministic synthetic host stamps for timing analysis. Only wall
    # observations from the offline runner are normalized in these clock cases.
    stable, pointers = normalize(events)
    analysis = analyze_events(events)
    return stable, {'result': asdict(result) if result else None, 'raised': raised,
        'normalized_host_clock_pointers': pointers, 'timing_analysis': analysis,
        'host_model': {'per_command_overhead_ms': 50, 'post_batch_identity_ms': 10,
                       'emit_backpressure_ms': 1000 if name == 'host_backpressure' else 0},
        'limit': 'Synthetic host/source schedules; no real latency or clock mapping proof.'}


def build_bundle(output):
    output = Path(output); output.mkdir(parents=True, exist_ok=False)
    files = {}; cases = {}
    for name in ('normal', 'label_unsupported', 'label_timeout', 'label_malformed', 'label_exception',
                 'cache_hit', 'not_requested', 'preflight_failed', 'cancelled_before', 'cancelled_after',
                 'resource_unavailable', 'resource_reference', 'over_budget'):
        stop = threading.Event()
        from perfcollectharmony.observability import CaptureObservation
        fake = FakeTransport(name if name not in ('cache_hit', 'not_requested', 'preflight_failed',
            'cancelled_before', 'cancelled_after', 'resource_unavailable', 'resource_reference', 'over_budget')
            else 'normal', stop, CaptureObservation()); fake.phase = 'apps'
        def runner(argv, timeout, budget):
            result = fake(argv, timeout, budget)
            if argv[-1] == 'bm dump -a -l':
                if name == 'cancelled_after':
                    stop.set()
                if name == 'resource_unavailable':
                    return CommandResult(tuple(argv), 0, RESOURCE_UNSUPPORTED_NOTICE, '')
                if name == 'resource_reference':
                    return CommandResult(tuple(argv), 0, '[{"bundleName":"com.example.app","label":"$string:app_name"}]', '')
                if name == 'over_budget':
                    return CommandResult(tuple(argv), -1, 'synthetic retained prefix', '', output_limited=True,
                        output_complete=False, output_budget_bytes=budget, observed_output_bytes=budget + 1,
                        output_omission_reason='output_budget_exceeded')
            return result
        if name == 'cancelled_before':
            stop.set()
        with patch('perfcollectharmony.hdc.bounded_runner', side_effect=runner):
            adapter = HarmonyAdapter.bounded('synthetic-hdc-never-execute')
            if name == 'cache_hit':
                cache = AppLabelCache()
                adapter.apps('PHONE', label_cache=cache, **LABEL_OPTIONS)
                response = adapter.apps('PHONE', label_cache=cache, **LABEL_OPTIONS)
            else:
                response = adapter.apps('MISSING' if name == 'preflight_failed' else 'PHONE', stop,
                                        **({} if name == 'not_requested' else LABEL_OPTIONS))
        stable, pointers = stable_projection(response)
        path = 'apps/' + name + '.json'
        files[path] = encode({'execution': 'synthetic', 'response': stable})
        cases['apps-' + name] = {'path': path, 'normalized_host_clock_pointers': pointers,
                                 'command_count': len(fake.commands)}
    for name in CLOCK_CASES:
        events, detail = clock_case(name)
        path = 'timing/' + name + '.events.jsonl'
        files[path] = b''.join(encode(event) for event in events)
        files['timing/' + name + '.expected.json'] = encode(detail)
        cases[name] = {'path': path, 'expected': 'timing/' + name + '.expected.json',
            'sample_count': detail['timing_analysis']['sample_count'],
            'terminal_status': (detail['result'] or {}).get('status'),
            'mapped_samples_sha256': detail['timing_analysis']['mapped_samples_sha256']}
    manifest = {'format': 'harmony-platform-fixtures-v170-v1', 'execution': 'synthetic',
        'cases': cases, 'files': {path: hashlib.sha256(data).hexdigest() for path, data in files.items()},
        'source_sha256': {path: hashlib.sha256((ROOT / path).read_bytes()).hexdigest() for path in (
            'src/perfcollectharmony/adapter.py', 'src/perfcollectharmony/label_evidence.py',
            'src/perfcollectharmony/app_labels.py', 'src/perfcollectharmony/core.py',
            'src/perfcollectharmony/hdc.py', 'src/perfcollectharmony/metrics.py',
            'tools/build_platform_fixtures.py', 'tools/analyze_batch_timing.py',
            'tools/build_bridge_fixtures.py', 'tools/build_reliability_fixtures.py')},
        'device_commands_executed': False, 'ui_required': False,
        'limits': 'All synthetic; live names, clock mapping, delays and remote cleanup remain unverified.'}
    files['manifest.json'] = encode(manifest)
    for relative, data in files.items():
        target = output / relative; target.parent.mkdir(parents=True, exist_ok=True)
        with target.open('xb') as stream:
            stream.write(data)
    return manifest


def main(argv=None):
    parser = argparse.ArgumentParser(description='生成平台可直接联验的名称证据与时钟夹具；无设备/UI依赖')
    parser.add_argument('--out', type=Path, required=True)
    args = parser.parse_args(argv)
    manifest = build_bundle(args.out)
    print('[PASS]', len(manifest['cases']), 'synthetic apps/clock cases:', args.out)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())

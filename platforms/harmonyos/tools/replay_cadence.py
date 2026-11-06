"""Synthetic cadence/whole-batch replay and offline time/memory evidence."""
from __future__ import annotations

import argparse
from dataclasses import asdict
import hashlib
import json
from pathlib import Path
import sys
import threading
import time
import tracemalloc

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'src'))
from perfcollectharmony.adapter import HarmonyAdapter
from perfcollectharmony.core import CaptureRequest, CaptureHooks
from perfcollectharmony.hdc import CommandResult
from perfcollectharmony.provenance import session_provenance, process_identity


def raw_batch(times, *, mixed=False, offset=0):
    parts = []
    for index, timestamp in enumerate(times):
        # CPU is deliberately 1 Hz in the 10 Hz mixed input; no forward-filled values.
        cpu = '\norder:4 ProcCpuUsage=12' if not mixed or (offset + index) % 10 == 0 else ''
        memory = '\norder:5 pss=100000' if mixed and (offset + index) % 50 == 0 else ''
        parts.append(f'order:0 timestamp={timestamp}\norder:1 ProcId=123\n'
                     f'order:2 ProcAppName=com.example.app\norder:3 fps=60{cpu}{memory}')
    return '\n\n'.join(parts) + '\ncommand exec finished!\n'


def run_case(hz=1, *, points=20, gap=False, mixed=False, cancel=False, disconnect=False, burst=False, emit=None):
    if hz not in (1, 4, 10) or type(points) is not int or points < 10 or points % 10:
        raise ValueError('synthetic Hz must be 1/4/10, points a positive multiple of ten')
    period = 1000 // hz; stop = threading.Event(); chunk = 0; stored = []
    delivery_lags = []; last_delivery = None; send_periods = []
    digest = hashlib.sha256(); count = batches = 0
    requested = {'fps': period, 'cpu_process_pct': 1000 if mixed else period,
                 'mem_pss_kb': 5000 if mixed else None}
    def read_chunk(*args):
        nonlocal chunk, last_delivery
        if disconnect and chunk == 1:
            return 'synthetic disconnect', CommandResult(('synthetic',), 0, '[Fail]Device not founded', '')
        start = 1000 + chunk * 10 * period + (5000 if gap and chunk >= 1 else 0)
        times = [start + i * period for i in range(10)]
        delivery = 1000 + (points - 1) * period + 50 if burst else times[-1] + 50
        delivery_lags.extend(delivery - timestamp for timestamp in times)
        if last_delivery is not None:
            send_periods.append(delivery - last_delivery)
        last_delivery = delivery
        result = CommandResult(('synthetic',), 0, raw_batch(times, mixed=mixed, offset=chunk * 10), '',
            received_host_monotonic_ns=delivery * 1000000,
            received_host_utc=None)
        chunk += 1
        return 'synthetic whole batch; no device command', result
    def consume(event):
        nonlocal count, batches
        event['execution'] = 'synthetic'
        if event['event'] == 'sample_batch':
            samples = event['payload']['samples']
            for sample in samples:
                for key, timing in sample['metric_timing'].items():
                    timing['requested_interval_ms'] = requested.get(key)
                    if requested.get(key) is not None:
                        timing['source_probe_interval_ms'] = requested[key]
                        timing['source_probe_evidence'] = 'synthetic_schedule_only_not_device_evidence'
                digest.update(json.dumps({'seq': sample['seq'], 'time': sample['source_timestamp'],
                                          'metrics': sample['metrics']}, sort_keys=True).encode())
            count += len(samples); batches += 1
            event['payload']['synthetic_delivery_model'] = {'same_fixture_clock_only': True,
                'first_point_delay_ms': event['payload']['host_received_monotonic_ns'] // 1000000 - samples[0]['source_timestamp']['value'],
                'last_point_delay_ms': event['payload']['host_received_monotonic_ns'] // 1000000 - samples[-1]['source_timestamp']['value'],
                'source_domain_mapping_is_not_device_evidence': True}
            if cancel:
                stop.set()
        if emit is not None:
            return emit(event)
        stored.append(event)
    hooks = CaptureHooks(read_device=lambda *a: {},
        provenance=lambda c, k, s: session_provenance(object(), k, s),
        identity=lambda c, k, p: process_identity(object(), k, p), read_chunk=read_chunk)
    adapter = HarmonyAdapter(object(), hooks=hooks)
    started = time.perf_counter_ns()
    session_id = f'cadence-{hz}-{points}-' + ''.join(str(int(bool(v))) for v in (gap, mixed, cancel, disconnect, burst))
    result = adapter.collect(CaptureRequest(session_id, 'not-a-device', 'com.example.app',
        duration_s=0, chunk_rounds=10, max_batches=points // 10), consume, stop)
    summary = {'execution': 'synthetic', 'requested_hz': hz, 'device_support_proven': False,
        'default_fixture_hz': 1, 'maximum_fixture_hz': 10, 'maximum_declared_live_hz': None,
        'requested_metric_intervals_ms': requested, 'source_period_ms': period,
        'batch_size': 10, 'virtual_send_periods_ms': send_periods,
        'modeled_delivery_delay_ms': {'min': min(delivery_lags), 'max': max(delivery_lags)},
        'source_clock': 'synthetic fixture model; live SP_daemon epoch remains unverified',
        'sample_count': count, 'batch_count': batches, 'result': asdict(result),
        'mapped_samples_sha256': digest.hexdigest(), 'elapsed_host_ms': (time.perf_counter_ns() - started) / 1e6,
        'integrity': 'seq strictly increasing; source gaps preserved; missing metrics null; no interpolation',
        'duplicates': 'same event_seq exact content only; conflicts rejected by platform',
        'out_of_order': 'source rollback rejected as a whole batch; new session required'}
    return stored, summary


def main(argv=None):
    parser = argparse.ArgumentParser(description='离线 1/4/10Hz 批次回放，不访问设备')
    parser.add_argument('--out', type=Path, required=True)
    parser.add_argument('--benchmark-points', type=int, default=100)
    args = parser.parse_args(argv)
    if args.benchmark_points < 10 or args.benchmark_points > 1000 or args.benchmark_points % 10:
        parser.error('benchmark-points must be 10..1000 and divisible by ten')
    args.out.mkdir(parents=True, exist_ok=False)
    records = []
    scenarios = [(f'{hz}hz', hz, {}) for hz in (1, 4, 10)] + [
        ('mixed_10hz', 10, {'mixed': True}), ('gap_4hz', 4, {'gap': True}),
        ('burst_10hz', 10, {'burst': True}),
        ('stop_10hz', 10, {'cancel': True}), ('disconnect_10hz', 10, {'disconnect': True})]
    for name, hz, options in scenarios:
        path = args.out / (name + '.events.jsonl')
        with path.open('xb') as stream:
            tracemalloc.start()
            _, summary = run_case(hz, points=args.benchmark_points, emit=lambda e: stream.write(
                (json.dumps(e, ensure_ascii=False, separators=(',', ':')) + '\n').encode()), **options)
            _, peak = tracemalloc.get_traced_memory()
            tracemalloc.stop()
        file_hash = hashlib.sha256()
        with path.open('rb') as stream:
            for data in iter(lambda: stream.read(65536), b''):
                file_hash.update(data)
        summary.update({'case': name, 'peak_python_bytes': peak, 'path': path.name,
                        'file_sha256': file_hash.hexdigest()})
        records.append(summary)
        print(f'[PASS] {name}: {summary["sample_count"]} points, {summary["elapsed_host_ms"]:.1f} ms, peak={peak}')
    with (args.out / 'measurements.json').open('x', encoding='utf-8') as stream:
        code_hashes = {name: hashlib.sha256((ROOT / name).read_bytes()).hexdigest() for name in (
            'tools/replay_cadence.py', 'src/perfcollectharmony/adapter.py',
            'src/perfcollectharmony/sampling_rates.py', 'src/perfcollectharmony/battery_power.py')}
        json.dump({'cases': records, 'source_sha256': code_hashes,
            'limits': 'Offline Python processing measurements, not device rate, latency or rendering performance.'}, stream, indent=2)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())

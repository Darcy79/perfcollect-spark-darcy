"""Analyze adapter JSONL clock domains offline, with no device/UI imports."""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path

TIMING_ANALYSIS_CONTRACT = 'harmony-batch-clock-analysis-v1'


def interval_ms(start, end):
    return ((end - start) / 1000000 if type(start) is int and type(end) is int
            and 0 <= start <= end else None)


def analyze_events(events):
    batches = []; attempts = []; terminal = None; session_id = None
    previous_source = previous_return = None
    source_domain = None
    sample_count = 0
    digest = hashlib.sha256()
    execution = 'unknown'
    for event in events:
        current_session = event.get('session_id')
        if current_session:
            if session_id is not None and session_id != current_session:
                raise ValueError('mixed session IDs; analyze separately')
            session_id = current_session
        if event.get('execution'):
            execution = event['execution']
        payload = event.get('payload') or {}
        if event.get('event') == 'diagnostic' and (payload.get('stage') == 'first_response' or
                (payload.get('stage') == 'batch_response' and payload.get('chunk', 0) > 0)):
            result = payload.get('result') or {}
            attempts.append({'chunk': payload.get('chunk', 0), 'command': payload.get('command'),
                'command_duration_ms': interval_ms(result.get('started_host_monotonic_ns'), result.get('received_host_monotonic_ns')),
                'returncode': result.get('returncode'), 'timed_out': result.get('timed_out'),
                'output_complete': result.get('output_complete'), 'output_limited': result.get('output_limited')})
        if event.get('event') == 'session_end':
            terminal = {'status': payload.get('status'), 'reason': payload.get('reason'),
                        'sample_count': payload.get('sample_count'), 'failure': payload.get('failure')}
        if event.get('event') != 'sample_batch':
            continue
        samples = payload.get('samples')
        if payload.get('validation') != 'passed' or not isinstance(samples, list) or not samples:
            raise ValueError('non-validated or empty sample batch is not formal data')
        timestamps = []
        for sample in samples:
            stamp = sample.get('source_timestamp') or {}
            if stamp.get('unit') != 'ms' or type(stamp.get('value')) is not int or not stamp.get('clock_domain'):
                raise ValueError('missing integer-ms source time/domain; do not invent timing')
            if source_domain is None:
                source_domain = stamp['clock_domain']
            if source_domain != stamp['clock_domain']:
                raise ValueError('mixed source clock domains')
            if previous_source is not None and stamp['value'] <= previous_source:
                raise ValueError('source rollback or duplicate formal sample; do not smooth')
            if sample.get('seq') != sample_count:
                raise ValueError('formal sample sequence is not contiguous')
            timestamps.append(stamp['value']); previous_source = stamp['value']; sample_count += 1
            digest.update(json.dumps({'seq': sample['seq'], 'time': stamp,
                                      'metrics': sample['metrics']}, sort_keys=True).encode())
        result = (payload.get('raw_evidence') or {}).get('result') or {}
        start = result.get('started_host_monotonic_ns')
        end = payload.get('host_received_monotonic_ns')
        raw_end = result.get('received_host_monotonic_ns')
        consistent = end is None or raw_end is None or end == raw_end
        if not consistent:
            start = end = None
        elif end is None:
            end = raw_end
        prior = batches[-1] if batches else None
        batches.append({'batch_id': payload.get('batch_id'), 'sample_count': len(samples),
            'source_first_ms': timestamps[0], 'source_last_ms': timestamps[-1],
            'source_span_ms': timestamps[-1] - timestamps[0],
            'within_batch_source_spacings_ms': [b - a for a, b in zip(timestamps, timestamps[1:])],
            'source_boundary_spacing_ms': timestamps[0] - prior['source_last_ms'] if prior else None,
            'command_duration_ms': interval_ms(start, end),
            'host_command_return_period_ms': interval_ms(previous_return, end),
            'host_between_commands_ms': interval_ms(previous_return, start),
            'host_time_status': 'conflicting_return_observations' if not consistent else
                                'observed_command_interval' if interval_ms(start, end) is not None else 'not_observed_or_invalid',
            'adapter_offer_host_monotonic_ns': None, 'platform_received_host_monotonic_ns': None,
            'platform_durable_host_monotonic_ns': None, 'rendered_host_monotonic_ns': None,
            'unobserved_time_reason': 'not recorded by this adapter event; platform must observe its own callback and persistence',
            'cross_clock_latency_ms': None})
        previous_return = end
    if terminal is not None and terminal['sample_count'] != sample_count:
        raise ValueError('terminal count does not match published formal samples')
    return {'contract_version': TIMING_ANALYSIS_CONTRACT, 'session_id': session_id, 'execution': execution,
        'sample_count': sample_count, 'batch_count': len(batches), 'batches': batches, 'attempts': attempts,
        'terminal': terminal, 'mapped_samples_sha256': digest.hexdigest(),
        'clock_domains': {'source': source_domain, 'host': 'host_monotonic_ns', 'mapping': 'unverified'},
        'limits': 'Host command return is not batch delivery or per-point arrival. Boundary spacing is source spacing, not inferred dropped samples. No cross-clock subtraction.'}


def read_events(path):
    with path.open('rb') as stream:
        while True:
            line = stream.readline(8 * 1024 * 1024 + 1)
            if not line:
                break
            if len(line) > 8 * 1024 * 1024:
                raise ValueError('event exceeds 8 MiB; refuse rather than clip')
            yield json.loads(line)


def main(argv=None):
    parser = argparse.ArgumentParser(description='离线分析完整批次时钟与间隙；不访问设备')
    parser.add_argument('--events', type=Path, required=True)
    parser.add_argument('--out', type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        result = analyze_events(read_events(args.events))
        digest = hashlib.sha256()
        with args.events.open('rb') as stream:
            for data in iter(lambda: stream.read(65536), b''):
                digest.update(data)
        result['input_sha256'] = digest.hexdigest()
        with args.out.open('x', encoding='utf-8') as stream:
            json.dump(result, stream, ensure_ascii=False, indent=2)
    except (OSError, ValueError, RecursionError) as exc:
        print('[ERROR]', exc)
        return 2
    print('[PASS]', result['batch_count'], 'batches,', result['sample_count'], 'points; clock domains kept separate')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())

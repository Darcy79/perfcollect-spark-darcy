"""Read-only quantitative evidence review; never certifies a platform by itself."""
from __future__ import annotations

import hashlib
import json
import math
from pathlib import Path

from .data_health import summarize_capture
from .report import load_capture

D1_TARGETS = {'combinations': 2, 'repeats_per_combination': 3, 'span_seconds': 1800,
              'normal_stop_seconds': 10, 'exception_stop_seconds': 30,
              'presentation_p95_ms': 2000, 'fresh_sample_fraction': .99,
              'expected_period_ms': 1000, 'maximum_fresh_presentation_age_ms': 2000}


def test_plan():
    return {'schema_version': 1, 'purpose': 'D1 evidence collection, not an attained-support claim',
            'targets': dict(D1_TARGETS),
            'matrix': [{'combination': device, 'repeat': repeat, 'status': 'not_run',
                        'model': None, 'os': None, 'package': None, 'scenario': None, 'capture': None}
                       for device in ('A', 'B') for repeat in (1, 2, 3)],
            'manual_cases': [{'id': name, 'status': 'not_run', 'evidence': [], 'notes': None} for name in (
                'dynamic_frame_rate_same_definition_comparison', 'cpu_denominator_comparison',
                'foreground_background_frame_ownership', 'isolated_competing_app_network',
                'physical_disconnect_reconnect', 'app_exit_restart_same_pid_isolation',
                'normal_stop_and_remote_process_absence', 'exception_stop_and_remote_process_absence',
                'phone_collection_off_on_overhead')],
            'observations_template': {'capture_sha256': None, 'clock_mapping_verified': False,
                'measurement_source': None, 'presentation_samples': [],
                'normal_stop_seconds': None, 'exception_stop_seconds': None,
                'stop_observation_uncertainty_seconds': None},
            'presentation_sample_format': {'round': 0, 'latency_ms': None, 'fresh': False},
            'freshness_definition': 'one unique fresh source sample per expected 1000ms slot; presentation age <=2000ms, duplicates/stale excluded',
            'limits': ['a source-field effective rate is not time coverage or protocol packet loss',
                       'host receive-to-publish time is not sample-to-presentation latency',
                       'device incrementality, remote cleanup, accuracy and phone overhead require independent evidence'],
            'device_actions_require_current_explicit_preparation': True}


def _threshold(value, maximum):
    if type(value) not in (int, float) or not math.isfinite(value) or value < 0:
        return 'unknown'
    return 'passed' if value <= maximum else 'failed'


def evaluate_capture(path: Path, observations=None):
    before = path.stat()
    meta, _ = load_capture(path, compact=True, limit=0)
    health = summarize_capture(path, meta)
    digest = hashlib.sha256()
    with path.open('rb') as handle:
        for data in iter(lambda: handle.read(65536), b''):
            digest.update(data)
    signature = digest.hexdigest()
    if (before.st_size, before.st_mtime_ns) != (path.stat().st_size, path.stat().st_mtime_ns):
        raise ValueError('capture changed during acceptance review')
    end = meta.get('session_end') or {}
    span = (health['span_ms'] or 0) / 1000
    gates = {'complete': 'passed' if end.get('status') == 'complete' else 'failed',
             'duration': 'passed' if span >= D1_TARGETS['span_seconds'] else 'failed',
             'normal_stop': 'unknown', 'exception_stop': 'unknown',
             'presentation_p95': 'unknown', 'fresh_sample_fraction': 'unknown',
             'accuracy': 'unknown', 'remote_cleanup': 'unknown', 'phone_overhead': 'unknown'}
    measured = {'presentation_p95_ms': None, 'fresh_sample_fraction': None}
    if observations is not None:
        if observations.get('capture_sha256') != signature:
            raise ValueError('observations do not belong to this capture SHA-256')
        uncertainty = observations.get('stop_observation_uncertainty_seconds')
        if _threshold(uncertainty, math.inf) != 'unknown':
            for name in ('normal', 'exception'):
                value = observations.get(name + '_stop_seconds')
                if _threshold(value, math.inf) != 'unknown':
                    gates[name + '_stop'] = _threshold(value + uncertainty, D1_TARGETS[name + '_stop_seconds'])
        samples = observations.get('presentation_samples', [])
        if samples and observations.get('clock_mapping_verified') is True and observations.get('measurement_source'):
            slots = {}
            with path.open(encoding='utf-8') as handle:
                for line in handle:
                    if not line.strip():
                        continue
                    row = json.loads(line)
                    if row.get('event') == 'sample':
                        slots[row['round']] = (row['ts']-health['first_ts'])//D1_TARGETS['expected_period_ms']
            seen = set();latencies=[];fresh_slots=set()
            for row in samples:
                index = row.get('round');latency = row.get('latency_ms')
                if (type(index) is not int or not 0 <= index < health['sample_count'] or index in seen
                        or _threshold(latency, math.inf) == 'unknown' or type(row.get('fresh')) is not bool):
                    raise ValueError('invalid/duplicate presentation observation')
                seen.add(index);latencies.append(latency)
                if row['fresh'] and latency <= D1_TARGETS['maximum_fresh_presentation_age_ms']:
                    fresh_slots.add(slots[index])
            # Partial observations cannot prove a whole-run latency percentile.
            if len(seen) == health['sample_count']:
                latencies.sort();p95=latencies[math.ceil(.95*len(latencies))-1]
                fraction = len(fresh_slots) / (math.floor((health['span_ms'] or 0)/D1_TARGETS['expected_period_ms'])+1)
                measured={'presentation_p95_ms':p95, 'fresh_sample_fraction':fraction}
                gates['presentation_p95']=_threshold(p95,D1_TARGETS['presentation_p95_ms'])
                gates['fresh_sample_fraction']='passed' if fraction>=D1_TARGETS['fresh_sample_fraction'] else 'failed'
    device = meta.get('device') or {}
    if (before.st_size, before.st_mtime_ns) != (path.stat().st_size, path.stat().st_mtime_ns):
        raise ValueError('capture changed during acceptance review')
    return {'capture': str(path), 'capture_sha256': signature, 'combination': [device.get('model'),device.get('os')],
            'sample_count': health['sample_count'], 'span_seconds': span,
            'interval_median_ms':health['interval_median_ms'], 'interval_max_ms':health['interval_max_ms'],
            'gap_count':len(health['gap_rounds']),
            'average_samples_per_second':(health['sample_count']-1)/span if span else None,
            'source_version': (meta.get('provenance') or {}).get('sp_daemon',{}).get('value','unknown'),
            'gates':gates,'measured':measured, 'admission':'not_established',
            'reason':'matrix, dynamic accuracy, independent presentation, cleanup and phone overhead need review'}


def evaluate_matrix(results):
    groups = {}
    seen = set()
    for row in results:
        if row['capture_sha256'] in seen:
            continue
        seen.add(row['capture_sha256'])
        combination = tuple(row['combination'])
        if all(isinstance(v,str) and v and v!='unknown' for v in combination) and all(row['gates'][g]=='passed' for g in ('complete','duration')):
            groups[combination] = groups.get(combination,0)+1
    qualified = sum(count >= D1_TARGETS['repeats_per_combination'] for count in groups.values())
    return {'status':'passed' if qualified >= D1_TARGETS['combinations'] else 'not_established',
            'unique_qualifying_repeats':[{'combination':list(key),'count':count} for key,count in groups.items()],
            'admission':'not_established', 'targets':dict(D1_TARGETS)}

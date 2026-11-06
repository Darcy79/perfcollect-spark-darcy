"""Per-metric reported cadence, separate from the unknown device probe cadence."""
from __future__ import annotations

MAX_TRACKED_METRICS = 2048

def metric_timing(metrics, timestamp_ms, last_seen, requested=None):
    requested = requested or {}
    result = {}
    for key, metric in metrics.items():
        observed = metric.get('value') is not None
        previous = last_seen.get(key)
        interval = timestamp_ms - previous if observed and previous is not None else None
        result[key] = {'requested_interval_ms': requested.get(key),
            'effective_reported_interval_ms': interval, 'source_probe_interval_ms': None,
            'source_timestamp': {'value': timestamp_ms if observed else None, 'unit': 'ms',
                                 'clock_domain': 'SP_daemon_timestamp_epoch_unverified'},
            'reason': 'reported_round_spacing_does_not_prove_metric_probe_frequency',
            'history': 'previous_observation' if previous is not None else 'first_observation_or_history_evicted',
            'observation': 'reported_value' if observed else 'missing_no_interpolation'}
        if observed:
            if key not in last_seen and len(last_seen) >= MAX_TRACKED_METRICS:
                last_seen.pop(next(iter(last_seen)))
            last_seen[key] = timestamp_ms
    return result

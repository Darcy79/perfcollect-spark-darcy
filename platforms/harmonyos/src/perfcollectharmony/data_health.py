"""Read-only health summary; sample payloads are never retained by the reducer."""

from __future__ import annotations

from collections import Counter
import json
from pathlib import Path


def _summarize(factory, meta: dict) -> dict:
    count = 0
    first_ts = last_ts = previous_round = None
    histogram = Counter()
    metrics = {}
    changed = []
    expected_pid, expected_name = meta.get('pid'), meta.get('package')
    for row in factory():
        if row.get('event') != 'sample':
            continue
        proc = row.get('proc') or {}
        if count == 0:
            if expected_pid is None:
                expected_pid = proc.get('pid')
            if expected_name is None:
                expected_name = proc.get('name')
        if proc.get('pid') != expected_pid or proc.get('name') != expected_name:
            changed.append(row.get('round'))
        items = row.get('metrics') or {}
        for key in items:
            if key not in metrics:
                metrics[key] = {'valid_count': 0, 'reasons': Counter({'missing_field': count})}
        for key, stats in metrics.items():
            item = items.get(key)
            if item is not None and item.get('value') is not None:
                stats['valid_count'] += 1
            else:
                stats['reasons'][(item or {}).get('reason_code') or 'missing_field'] += 1
        ts = row.get('ts')
        if type(ts) is int:
            if first_ts is None:
                first_ts = ts
            if last_ts is not None:
                histogram[ts - last_ts] += 1
            last_ts = ts
        count += 1
    total = sum(histogram.values())
    middle = None
    if total:
        positions = ((total - 1) // 2, total // 2)
        cumulative = 0
        medians = []
        for delta, frequency in sorted(histogram.items()):
            medians.extend(delta for position in positions
                           if cumulative <= position < cumulative + frequency)
            cumulative += frequency
        middle = sum(medians) / 2 if total % 2 == 0 else medians[0]
    outliers, gaps = [], []
    previous_ts = None
    if middle is not None:
        for row in factory():
            ts = row.get('ts')
            if row.get('event') != 'sample' or type(ts) is not int:
                continue
            if previous_ts is not None:
                delta = ts - previous_ts
                if abs(delta - middle) > abs(middle) * 0.5:
                    outliers.append(row.get('round'))
                if delta > middle * 2:
                    gaps.append([previous_round, row.get('round')])
            previous_ts, previous_round = ts, row.get('round')
    return {
        'sample_count': count, 'first_ts': first_ts, 'last_ts': last_ts,
        'span_ms': last_ts - first_ts if first_ts is not None else None,
        'interval_min_ms': min(histogram) if histogram else None,
        'interval_median_ms': middle,
        'interval_max_ms': max(histogram) if histogram else None,
        'interval_outlier_rounds': outliers, 'gap_rounds': gaps,
        'metrics': {key: {'valid_count': stats['valid_count'],
                          'missing_count': count - stats['valid_count'],
                          'reason_code': dict(sorted((reason, n) for reason, n in stats['reasons'].items() if n))}
                    for key, stats in sorted(metrics.items())},
        'target_changed_rounds': changed,
    }


def summarize(samples: list[dict], meta: dict) -> dict:
    """Keep the existing in-memory input API and exact summary semantics."""
    return _summarize(lambda: iter(samples), meta)


def summarize_capture(path: Path, meta: dict) -> dict:
    """Read durable JSONL twice without retaining sample/raw payloads.

    Memory scales with distinct intervals and diagnostic round lists, rather
    than complete metric and raw-field dictionaries for every sample.
    The caller must have flushed its writer and paused appends.
    """
    def rows():
        with path.open(encoding='utf-8') as handle:
            for line in handle:
                if line.strip():
                    yield json.loads(line)
    return _summarize(rows, meta)

"""PerfCollect counts for a single SmartPerf fpsJitters round."""

import re

ALGORITHM_VERSION = 'sp-jank-100-300ms-v1'
JANK_KEYS = ('jank.sp_frame_intervals', 'jank.sp_frame_intervals_big')


def _frame_interval_reason(intervals):
    """Require the complete source list, even if the legacy mapper skipped blanks."""
    raw = intervals['raw']
    values = intervals['value']
    reason = intervals['reason_code']
    if raw is None:
        reason = reason or 'missing_field'
    elif raw.upper() == 'NA':
        reason = reason or 'unknown_na'
    elif not raw.strip():
        reason = 'empty_frame_intervals'
    elif (not re.fullmatch(r'[0-9]+(?:;;[0-9]+)*', raw)
          or not values or any(type(value) is not int or value <= 0 for value in values)):
        reason = 'invalid_frame_intervals'

    return reason


def frame_interval_fields(metrics):
    """Project only a valid, nonempty native round to the public sample."""
    intervals = metrics['frame_intervals_ns']
    if _frame_interval_reason(intervals) is not None:
        return {}
    return {'frame_intervals_ns': list(intervals['value'])}


def frame_jank_metrics(intervals):
    reason = _frame_interval_reason(intervals)
    values = intervals['value']
    definitions = zip(JANK_KEYS, ('Jank', 'BigJank'), ('#d97706', '#dc2626'),
                      (100_000_000, 300_000_000))
    return {
        key: {
            'value': None if reason else sum(value >= threshold for value in values),
            'unit': 'count', 'statistic': 'window_count', 'scope': intervals['scope'],
            'source': 'perfcollect.harmony.frame_intervals',
            'source_version': intervals['source_version'], 'algorithm_version': ALGORITHM_VERSION,
            'scope_reason': intervals['scope_reason'], 'reason_code': reason,
            'window': {'value': None, 'unit': None, 'reason': 'one_native_fpsJitters_round'},
            'view': {'version': 1, 'label': label, 'group': '卡顿', 'color': color, 'summary': ['sum']},
        }
        for key, label, color, threshold in definitions
    }

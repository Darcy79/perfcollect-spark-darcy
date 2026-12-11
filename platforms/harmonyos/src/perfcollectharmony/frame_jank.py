"""PerfCollect statistics for a single verified frame interval window."""

from collections.abc import Mapping
from math import isfinite
import re

ALGORITHM_VERSION = 'sp-jank-100-300ms-v1'
_GAME_ALGORITHM_VERSION = 'game-jank-100-300ms-v1'
JANK_KEYS = ('jank.sp_frame_intervals', 'jank.sp_frame_intervals_big')
GAME_JANK_KEYS = ('jank.game_frame_intervals', 'jank.game_frame_intervals_big')
FRAME_TIME_KEYS = ('frame_time.p50_ms', 'frame_time.p95_ms', 'frame_time.max_ms')
_FRAME_TIME_VERSION = 'nearest-rank-v1'
_SMARTPERF_FRAME_SOURCE = 'SP_daemon.fpsJitters'
_GAME_FPS_SOURCE = 'RenderService.wagame_buffer'
_GAME_FRAME_SOURCE = 'RenderService.wagame_buffer.presentTime'
_GAME_SCOPE = 'game_render_layer'
_GAME_JANK_SOURCE = 'perfcollect.harmony.game_frame_intervals'
_GAME_FRAME_REJECTION_REASONS = {
    'game_frame_observation_invalid', 'game_frame_observation_missing', 'game_frame_identity_unverified',
    'game_frame_intervals_invalid', 'game_frame_intervals_empty', 'game_frame_device_timestamp_missing',
    'game_frame_device_timestamp_invalid', 'game_frame_window_missing', 'game_frame_window_invalid',
}


def _frame_interval_reason(intervals):
    """Require the complete source list, even if the legacy mapper skipped blanks."""
    raw = intervals.get('raw')
    values = intervals.get('value')
    reason = intervals.get('reason_code')
    if raw is None:
        reason = reason or 'missing_field'
    elif not isinstance(raw, str):
        reason = 'invalid_frame_intervals'
    elif raw.upper() == 'NA':
        reason = reason or 'unknown_na'
    elif not raw.strip():
        reason = 'empty_frame_intervals'
    elif (not re.fullmatch(r'[0-9]+(?:;;[0-9]+)*', raw)
          or not isinstance(values, (list, tuple)) or not values
          or any(type(value) is not int or value <= 0 for value in values)):
        reason = 'invalid_frame_intervals'

    return reason


def frame_interval_fields(metrics):
    """Project only a valid, nonempty native round to the public sample."""
    intervals = metrics['frame_intervals_ns']
    if _frame_interval_reason(intervals) is not None:
        return {}
    return {'frame_intervals_ns': list(intervals['value'])}


def _jank_counts(keys, values, reason, *, window, **metadata):
    definitions = zip(keys, ('Jank', 'BigJank'), ('#d97706', '#dc2626'),
                      (100_000_000, 300_000_000))
    return {
        key: {
            'value': None if reason else sum(value >= threshold for value in values),
            'unit': 'count', 'statistic': 'window_count', **metadata,
            'reason_code': reason, 'window': window.copy(),
            'view': {'version': 1, 'label': label, 'group': '卡顿', 'color': color, 'summary': ['sum']},
        }
        for key, label, color, threshold in definitions
    }


def frame_jank_metrics(intervals):
    return _jank_counts(
        JANK_KEYS, intervals['value'], _frame_interval_reason(intervals),
        scope=intervals['scope'], source='perfcollect.harmony.frame_intervals',
        source_version=intervals['source_version'], algorithm_version=ALGORITHM_VERSION,
        scope_reason=intervals['scope_reason'],
        window={'value': None, 'unit': None, 'reason': 'one_native_fpsJitters_round'})


def _game_interval_reason(sample, fps, intervals):
    if fps.get('scope') != _GAME_SCOPE:
        return 'game_frame_identity_unverified'
    value = fps.get('value')
    reported_reason = fps.get('frame_interval_reason')
    if (intervals is not None or sample.get('frame_interval_observation') is not None
            or not isinstance(reported_reason, str) or not re.fullmatch(r'[a-z_]{1,64}', reported_reason)):
        reported_reason = None
    if value is None or fps.get('reason_code'):
        return reported_reason or 'game_fps_observation_missing'
    if type(value) not in (int, float) or value < 0 or (type(value) is float and not isfinite(value)):
        return 'game_fps_value_invalid'
    if value == 0:
        return 'game_fps_zero_frames'
    observation = sample.get('frame_interval_observation')
    if observation is not None and not isinstance(observation, Mapping):
        return 'game_frame_observation_invalid'
    if intervals is None:
        return reported_reason or 'game_frame_intervals_missing'
    if not isinstance(intervals, (list, tuple)) or any(type(item) is not int or item <= 0 for item in intervals):
        return 'game_frame_intervals_invalid'
    if not intervals:
        return 'game_frame_intervals_empty'
    if observation is None:
        return 'game_frame_observation_missing'
    if (observation.get('source'), observation.get('scope')) != (_GAME_FRAME_SOURCE, _GAME_SCOPE):
        return 'game_frame_identity_unverified'
    stamp = observation.get('source_timestamp')
    if stamp is None:
        return 'game_frame_device_timestamp_missing'
    if (not isinstance(stamp, Mapping) or stamp.get('unit') != 'ns'
            or stamp.get('clock_domain') != 'RenderService_present'
            or type(stamp.get('value')) is not int or not 0 < stamp['value'] < (1 << 63) - 1):
        return 'game_frame_device_timestamp_invalid'
    end = observation.get('window_end_host_monotonic_ns')
    duration = observation.get('window_duration_ns')
    if end is None or duration is None:
        return 'game_frame_window_missing'
    if type(end) is not int or type(duration) is not int or not 0 < duration <= end:
        return 'game_frame_window_invalid'
    fps_end = fps.get('observed_host_monotonic_ns', end)
    if type(fps_end) is not int or fps_end != end:
        return 'game_frame_window_invalid'
    native_window = fps.get('native_window')
    if native_window is not None and (not isinstance(native_window, Mapping)
                                      or type(native_window.get('duration_ns')) is not int
                                      or type(native_window.get('end_host_monotonic_ns')) is not int
                                      or native_window.get('duration_ns') != duration
                                      or native_window.get('end_host_monotonic_ns') != end):
        return 'game_frame_window_invalid'
    return None


def game_frame_jank_metrics(sample) -> dict:
    """Return absent game-layer Jank keys from one public sample, including legacy reports."""
    metrics = sample.get('metrics') if isinstance(sample, Mapping) else None
    fps = metrics.get('fps') if isinstance(metrics, Mapping) else None
    if not isinstance(fps, Mapping) or fps.get('source') != _GAME_FPS_SOURCE:
        return {}
    if fps.get('value') is None and fps.get('reason_code') == 'waiting_for_window':
        return {}
    keys = tuple(key for key in GAME_JANK_KEYS if key not in metrics)
    if not keys:
        return {}
    intervals = sample.get('frame_intervals_ns')
    derived = _jank_counts(
        GAME_JANK_KEYS, intervals, _game_interval_reason(sample, fps, intervals),
        scope=_GAME_SCOPE, source=_GAME_JANK_SOURCE,
        source_version=_GAME_ALGORITHM_VERSION, algorithm_version=_GAME_ALGORITHM_VERSION,
        window={'value': None, 'unit': 'ns', 'reason': 'one_native_game_frame_window'})
    return {key: {**derived[key], 'key': key, 'display_name': derived[key]['view']['label']} for key in keys}


def _saved_game_frame_rejection(metrics):
    # Recording drops malformed frame evidence before persisting the valid FPS and Jank missing reason.
    jank, big_jank = (metrics.get(key) for key in GAME_JANK_KEYS)
    if not all(isinstance(metric, Mapping) and metric.get('value') is None
               and (metric.get('source'), metric.get('scope')) == (_GAME_JANK_SOURCE, _GAME_SCOPE)
               for metric in (jank, big_jank)):
        return None
    reason = jank.get('reason_code')
    if isinstance(reason, str) and reason in _GAME_FRAME_REJECTION_REASONS and reason == big_jank.get('reason_code'):
        return reason
    return None


def harmony_frame_time_metrics(sample) -> dict:
    """Project missing percentile and maximum metrics from a single public frame window."""
    metrics = sample.get('metrics') if isinstance(sample, Mapping) else None
    if not isinstance(metrics, Mapping) or all(key in metrics for key in FRAME_TIME_KEYS):
        return {}
    fps = metrics.get('fps')
    game = isinstance(fps, Mapping) and fps.get('source') == _GAME_FPS_SOURCE
    native_window = None
    if game:
        if fps.get('value') is None and fps.get('reason_code') == 'waiting_for_window':
            return {}
        intervals = sample.get('frame_intervals_ns')
        reason = _game_interval_reason(sample, fps, intervals)
        if reason == 'game_frame_intervals_missing' and 'frame_interval_observation' not in sample:
            reason = _saved_game_frame_rejection(metrics) or reason
        source, scope = _GAME_FRAME_SOURCE, _GAME_SCOPE
        invalid = 'game_frame_intervals_invalid'
        metadata = {}
        window = {'value': None, 'unit': 'ns', 'reason': 'one_native_game_frame_window'}
        if reason is None:
            observation = sample['frame_interval_observation']
            native_window = {'duration_ns': observation['window_duration_ns'],
                             'end_host_monotonic_ns': observation['window_end_host_monotonic_ns']}
    else:
        native = metrics.get('frame_intervals_ns')
        if (not isinstance(native, Mapping) or native.get('source') != _SMARTPERF_FRAME_SOURCE
                or native.get('unit') != 'ns' or sample.get('frame_interval_observation') is not None):
            return {}
        if (isinstance(fps, Mapping) and fps.get('value') is not None
                and fps.get('source') not in (None, 'SP_daemon.fps')):
            return {}
        intervals = native.get('value')
        reason = _frame_interval_reason(native)
        source, scope = _SMARTPERF_FRAME_SOURCE, native.get('scope') or 'unknown'
        invalid = 'invalid_frame_intervals'
        metadata = {'scope_reason': native.get('scope_reason')}
        window = {'value': None, 'unit': None, 'reason': 'one_native_fpsJitters_round'}
        if reason is None:
            raw_values = native['raw'].split(';;')
            projected = sample.get('frame_intervals_ns', intervals)
            if (len(raw_values) != len(intervals)
                    or any(len(raw) > 19 or int(raw) != value for raw, value in zip(raw_values, intervals))
                    or not isinstance(projected, (list, tuple)) or len(projected) != len(intervals)
                    or any(type(value) is not int or value != original
                           for value, original in zip(projected, intervals))):
                reason = invalid

    if reason is None and any(value >= 1 << 63 for value in intervals):
        reason = invalid
    ordered = sorted(intervals) if reason is None else ()
    definition = zip(FRAME_TIME_KEYS, ('P50', 'P95', 'Max'), ('#80deea', '#ffab40', '#ef5350'), (50, 95, 100))
    return {
        key: {
            'key': key, 'display_name': label,
            'value': ordered[(percentile * len(ordered) + 99) // 100 - 1] / 1_000_000 if ordered else None,
            'unit': 'ms', 'scope': scope, 'source': source, 'source_version': _FRAME_TIME_VERSION,
            'algorithm_version': _FRAME_TIME_VERSION, 'statistic': 'window_max' if percentile == 100 else 'nearest_rank',
            'reason_code': reason, 'window': window.copy(), **metadata,
            **({'native_window': native_window.copy()} if native_window is not None and reason is None else {}),
            'view': {'version': 1, 'label': label, 'group': '帧时间', 'color': color, 'summary': []},
        }
        for key, label, color, percentile in definition if key not in metrics
    }

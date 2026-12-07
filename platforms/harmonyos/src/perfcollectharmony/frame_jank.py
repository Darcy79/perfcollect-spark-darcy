"""PerfCollect counts for a single verified frame interval window."""

from collections.abc import Mapping
from math import isfinite
import re

ALGORITHM_VERSION = 'sp-jank-100-300ms-v1'
_GAME_ALGORITHM_VERSION = 'game-jank-100-300ms-v1'
JANK_KEYS = ('jank.sp_frame_intervals', 'jank.sp_frame_intervals_big')
GAME_JANK_KEYS = ('jank.game_frame_intervals', 'jank.game_frame_intervals_big')
_GAME_FPS_SOURCE = 'RenderService.wagame_buffer'
_GAME_FRAME_SOURCE = 'RenderService.wagame_buffer.presentTime'
_GAME_SCOPE = 'game_render_layer'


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
    if value is None or fps.get('reason_code'):
        return 'game_fps_observation_missing'
    if type(value) not in (int, float) or value < 0 or (type(value) is float and not isfinite(value)):
        return 'game_fps_value_invalid'
    if value == 0:
        return 'game_fps_zero_frames'
    observation = sample.get('frame_interval_observation')
    if observation is not None and not isinstance(observation, Mapping):
        return 'game_frame_observation_invalid'
    if intervals is None:
        return 'game_frame_intervals_missing'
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
        scope=_GAME_SCOPE, source='perfcollect.harmony.game_frame_intervals',
        source_version=_GAME_ALGORITHM_VERSION, algorithm_version=_GAME_ALGORITHM_VERSION,
        window={'value': None, 'unit': 'ns', 'reason': 'one_native_game_frame_window'})
    return {key: {**derived[key], 'key': key, 'display_name': derived[key]['view']['label']} for key in keys}

"""One-shot delivery of early-bounded RenderService window rates to resource points."""
from __future__ import annotations

import threading
import time

from .render_surface import observe_wagame_surface

WECHAT_PACKAGE = 'com.tencent.wechat'
_PERIOD_S = 1.0
_MAX_WINDOW_NS = 8_000_000_000
_MAX_AGE_NS = 2_000_000_000
_TIMESTAMP_LIMIT = (1 << 63) - 1


def _window(previous, current):
    """Count only a new leading run followed by the surviving prefix of the prior buffer."""
    if current['status'] != 'observed':
        return None, (current['status'], None, None, None)
    layer = current['layer']
    identity = (layer['name'], layer['node_id'], layer['layer_id'])
    stamp = current['read_host_monotonic_ns']
    pairs = tuple(tuple(pair) for pair in current['timestamp_pairs']
                  if all(0 < column < _TIMESTAMP_LIMIT for column in pair))
    if type(stamp) is not int or not pairs:
        return None, ('no_valid_records', None, None, None)
    baseline = identity, stamp, pairs
    if previous is None or previous[0] != identity:
        return baseline, ('first_window' if previous is None else 'layer_changed', stamp, None, None)
    _, before_stamp, before = previous
    elapsed = stamp - before_stamp
    if not 0 < elapsed <= _MAX_WINDOW_NS:
        return baseline, ('invalid_window_length', stamp, None, None)
    known = set(before)
    first_shared = next((i for i, pair in enumerate(pairs) if pair in known), None)
    if first_shared is None:
        return baseline, ('no_buffer_overlap', stamp, None, None)
    remaining = pairs[first_shared:]
    if remaining != before[:len(remaining)]:
        return baseline, ('buffer_discontinuity', stamp, None, None)
    if not first_shared:
        return baseline, ('no_new_records', stamp, None, None)
    return baseline, (None, stamp, elapsed, first_shared)


def _fps_metric(reason, stamp, elapsed, count):
    metric = {
        'key': 'fps', 'display_name': '游戏图层观测 FPS', 'unit': 'fps',
        'value': count * 1e9 / elapsed if count is not None else None,
        'scope': 'game_render_layer', 'source': 'RenderService.wagame_buffer',
        'source_version': 'unknown', 'semantic_status': 'experimental',
        'statistic': 'new_records_per_host_second',
        'view': {'version': 1, 'label': '游戏图层观测 FPS', 'group': '帧率', 'color': '#4fc3f7', 'summary': []},
        'window': {'value': None, 'unit': 's', 'reason': 'variable_host_monotonic_read_window'},
        'quality': {'status': 'observed' if reason is None else 'missing', 'reason': reason},
        'reason': reason, 'reason_code': reason,
    }
    if elapsed is not None:
        metric['aggregation'] = {'weight': elapsed / 1e9}
        metric['native_window'] = {'duration_ns': elapsed, 'end_host_monotonic_ns': stamp,
                                        'new_records': count}
    return metric


class WechatGameFps:
    """At most one worker, one private baseline and one unread rate per recording."""

    def __init__(self, client, key, recording_stop, user_stop):
        self.client = client
        self.key = key
        self.recording_stop = recording_stop
        self.user_stop = user_stop
        self.closed = threading.Event()
        self.lock = threading.Lock()
        self.pending = None
        self.thread = None

    def is_set(self):
        return (self.closed.is_set() or self.recording_stop.is_set()
                or (self.user_stop is not None and self.user_stop.is_set()))

    def _run(self):
        previous = None
        while not self.is_set():
            start = time.monotonic()
            try:
                observed = observe_wagame_surface(self.client, self.key, stop_event=self)
                previous, view = _window(previous, observed)
            except (OSError, ValueError):
                previous, view = None, ('render_query_failed', None, None, None)
            with self.lock:
                if self.is_set():
                    return
                self.pending = view
            if self.closed.wait(max(0.0, _PERIOD_S - (time.monotonic() - start))):
                return

    def next_metric(self):
        if self.thread is None and not self.is_set():
            self.thread = threading.Thread(target=self._run, name='harmony-wagame-fps', daemon=True)
            self.thread.start()
        with self.lock:
            view, self.pending = self.pending, None
        if view is None:
            return _fps_metric('waiting_for_window', None, None, None)
        reason, stamp, elapsed, count = view
        if reason is None and not 0 <= time.monotonic_ns() - stamp <= _MAX_AGE_NS:
            return _fps_metric('stale_observation', None, None, None)
        return _fps_metric(reason, stamp, elapsed, count)

    def close(self):
        self.closed.set()
        if self.thread is not None:
            self.thread.join(timeout=3.0)

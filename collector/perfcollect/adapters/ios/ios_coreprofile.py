"""Validate system graphics cadence without claiming selected-process ownership."""
import math
from perfcollect.metrics.metric_registry import validate_view

MAX_FRAME_INTERVALS = 4096
MAX_SAFE_NS = 2**53 - 1
SOURCE = 'CoreProfile.KDebug.0x31800318'
KEYS = ('fps.coreprofile_system_graphics', 'jank.coreprofile_system_graphics',
        'jank.coreprofile_system_graphics_big', 'stutter.coreprofile_system_graphics')
UNITS = ('fps', 'count', 'count', 'ratio')
STATISTICS = ('interval_count_per_device_second', 'jank_interval_count',
              'big_jank_interval_count', 'jank_interval_duration_ratio')


def validate_metrics(sample, previous=None):
    metrics = sample['metrics']
    if set(metrics) != set(KEYS):
        raise ValueError('CoreProfile requires exactly four coherent metrics')
    window = sample.get('native_window')
    payload = sample.get('payload', {})
    if not isinstance(payload, dict):
        raise ValueError('Invalid CoreProfile sample payload')
    if window is None and ('frame_intervals_ns' in payload or 'frame_intervals_unavailable_reason' in payload):
        raise ValueError('CoreProfile intervals require a complete native window')
    expected = [None] * 4
    weight = None
    next_window = previous
    if window is not None:
        if not isinstance(window, dict) or window.get('clock_domain') != 'kdebug_native_ticks':
            raise ValueError('invalid CoreProfile window clock')
        def integer(key, positive=False):
            v = window.get(key)
            if type(v) is not int or not int(positive) <= v <= 2**53-1:
                raise ValueError('invalid CoreProfile integer: ' + key)
            return v
        def tick(key):
            v = window.get(key)
            if not isinstance(v, str) or not v.isascii() or not v.isdigit() or len(v)>20 or int(v)>=2**64:
                raise ValueError('invalid CoreProfile native tick: ' + key)
            return int(v)
        segment = integer('segment')
        begin, end, elapsed = tick('begin_tick'), tick('end_tick'), tick('elapsed_ticks')
        numer, denom = integer('timebase_numer', True), integer('timebase_denom', True)
        count, classified = integer('interval_count', True), integer('classified_intervals')
        # Startup intervals can have no three-interval baseline yet.
        jank, big = window.get('jank_count'), window.get('big_jank_count')
        if classified:
            jank, big = integer('jank_count'), integer('big_jank_count')
        elif jank is not None or big is not None:
            raise ValueError('unclassified window must not claim zero Jank')
        jank_ticks = tick('jank_elapsed_ticks')
        if (not begin < end or end-begin != elapsed or classified>count or
                (classified and not 0<=big<=jank<=classified) or jank_ticks>elapsed or
                (not jank and jank_ticks != 0)):
            raise ValueError('inconsistent CoreProfile window counts')
        if previous and (segment<previous[0] or (segment==previous[0] and
                (begin<previous[1] or (numer,denom)!=previous[2:]))):
            raise ValueError('overlapping or regressed CoreProfile windows')
        if 'frame_intervals_ns' in payload:
            intervals = payload['frame_intervals_ns']
            if (type(intervals) is not list or not 1 <= count == len(intervals) <= MAX_FRAME_INTERVALS or
                    any(type(ns) is not int or not 1 <= ns <= MAX_SAFE_NS for ns in intervals) or
                    abs(sum(intervals) * denom - elapsed * numer) > count * denom or
                    'frame_intervals_unavailable_reason' in payload):
                raise ValueError('CoreProfile frame intervals disagree with native window')
        elif 'frame_intervals_unavailable_reason' in payload:
            if (payload['frame_intervals_unavailable_reason'] != 'interval_budget_exceeded' or
                    (count <= MAX_FRAME_INTERVALS and elapsed * numer <= MAX_SAFE_NS * denom)):
                raise ValueError('Invalid CoreProfile frame interval budget reason')
        weight = elapsed*numer/denom
        expected = [count*1e9/weight, jank, big, jank_ticks/elapsed if classified else None]
        next_window = (segment,end,numer,denom)
    for i, key in enumerate(KEYS):
        metric = metrics[key]
        if not isinstance(metric, dict):
            raise ValueError('invalid CoreProfile metric')
        if (metric.get('source') != SOURCE or metric.get('scope') != 'system_graphics' or
                metric.get('unit') != UNITS[i] or metric.get('statistic') != STATISTICS[i] or
                metric.get('semantic_status') != 'system_graphics_event_cadence' or
                metric.get('source_version') != 'coreprofile-system-graphics-v1' or
                metric.get('native_window') != window):
            raise ValueError('invalid CoreProfile source/window semantics')
        view = validate_view(metric.get('view'))
        if view['summary'] != (['weighted_mean'] if i in (0,3) else ['sum']):
            raise ValueError('invalid CoreProfile aggregation policy')
        value = metric.get('value')
        if expected[i] is None:
            if value is not None or not isinstance(metric.get('reason'), str) or not metric['reason']:
                raise ValueError('missing CoreProfile data must have a reason, not zero')
            if metric.get('aggregation') is not None:
                raise ValueError('missing CoreProfile data must not carry a weight')
        elif (type(value) not in (int,float) or not math.isfinite(value) or
              not math.isclose(value, expected[i], rel_tol=1e-10, abs_tol=1e-12) or
              (i in (1,2) and type(value) is not int)):
            raise ValueError('CoreProfile value disagrees with native window')
        elif i in (0,3):
            aggregation = metric.get('aggregation')
            if (not isinstance(aggregation,dict) or set(aggregation)!={'weight'} or
                    type(aggregation['weight']) not in (int,float) or
                    not math.isfinite(aggregation['weight']) or
                    not math.isclose(aggregation['weight'],weight,rel_tol=1e-10)):
                raise ValueError('CoreProfile weight disagrees with native duration')
    return next_window

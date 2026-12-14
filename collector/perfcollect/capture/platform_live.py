"""Bounded display projection; durable batches remain owned by BatchReceiver."""
from collections import deque
from copy import deepcopy
import math
import json
from operator import itemgetter
from statistics import median
from uuid import uuid4

from perfcollect.metrics.frame_tails import FrameTails
from perfcollect.metrics.network_traffic import NetworkTraffic


_DISK_RATE_KEYS = {'io.process_disk_read_bytes_per_second', 'io.process_disk_write_bytes_per_second'}
_DISK_WINDOW_OBSERVATIONS = {'reason', 'value', 'clock_domain', 'clock_validation', 'counter_source'}


def chart_instance(sample):
    target = sample.get('target') or {}
    native = target.get('process_instance')
    instance = target.get('recording_process_instance') or (native.get('value') if isinstance(native, dict) else native)
    return json.dumps([target.get('app_id'), target.get('process_id'), target.get('target_generation'), instance],
                      separators=(',', ':')) if target else None


def chart_timestamp(sample):
    """Locate a delayed Sysmon settlement on its original process window."""
    stamp = sample['source_timestamp']
    metrics = sample.get('metrics', {})
    if sample.get('observation_source') == 'sysmon' and metrics.keys() == {'cpu.system_total_pct'}:
        display = metrics['cpu.system_total_pct'].get('display_timestamp')
        if (isinstance(display, dict) and display.get('clock_domain') == stamp.get('clock_domain') == 'host.perf_counter'
                and display.get('unit') == stamp.get('unit') == 'ns'
                and type(display.get('value')) is int and 0 <= display['value'] <= stamp['value']):
            return display
    return stamp


def with_harmony_frame_times(sample):
    from platform_paths import import_builtin_module
    frame = import_builtin_module('harmonyos.src.perfcollectharmony.frame_jank')
    metrics = frame.harmony_frame_time_metrics(sample)
    return {**sample, 'metrics': {**sample['metrics'], **metrics}} if metrics else sample


class HarmonyRoundTiming:
    """Compare deltas, never absolute times, of the one-second SmartPerf stream."""
    def __init__(self):
        self.previous = None

    def observe(self, sample, host_ns):
        stamp = sample.get('source_timestamp') or {}
        tick = stamp.get('value')
        if (stamp.get('unit') != 'ms' or stamp.get('clock_domain') != 'SP_daemon_timestamp_epoch_unverified'
                or type(tick) is not int or type(host_ns) is not int):
            self.previous = None
            return None
        previous, self.previous = self.previous, (tick, host_ns)
        if previous is None:
            return None
        device_ms = tick - previous[0]
        arrival_ms = (host_ns - previous[1]) / 1_000_000
        if device_ms <= 0 or arrival_ms < 0 or max(device_ms, arrival_ms) <= 3000:
            return None
        # A delay may include HDC, host scheduling or buffering. Neither clock proves RF loss.
        return {'device_ms': device_ms, 'arrival_ms': round(arrival_ms)}


class LiveSeriesWindow:
    """Immutable-by-publication arrival window shared with the HTTP status snapshot."""

    def __init__(self, stream_id, total, arrivals):
        self.stream_id = stream_id
        self.total = total
        self.arrivals = arrivals

    def response(self, generation, since):
        prefix = f'{self.stream_id}.{generation}.'
        suffix = since[len(prefix):] if since.startswith(prefix) else ''
        first = self.total - len(self.arrivals)
        start = int(suffix) if suffix.isascii() and suffix.isdecimal() and len(suffix) < 16 else -1
        matched = first <= start <= self.total
        return {
            'platform_series_cursor': prefix + str(self.total),
            'platform_series_base': since if matched else None,
            'platform_series_arrivals': self.arrivals[start-first:] if matched else self.arrivals,
        }


class LiveBatchProjection:
    def __init__(self, limit=1200, *, platform=None):
        self.platform = platform
        self.harmony_round_timing = HarmonyRoundTiming() if platform == "harmonyos" else None
        if type(limit) is not int or limit < 1:
            raise ValueError('positive point limit required')
        self.points = deque(maxlen=limit)
        self.stream_id = uuid4().hex
        self.browser_time_order_safe = True
        self.batches = 0
        self.descriptors = {}
        self.changed = set()
        self.latest = {}
        self.metric_intervals = {}
        self.metric_medians = {}
        self.metric_previous = {}
        self.numeric_counts = {}
        # Session aggregates survive display eviction and browser reconnects.
        # accept is called only for acknowledged, non-duplicate batches.
        self.aggregates = {}
        self.frame_tails = FrameTails()
        self.network_traffic = NetworkTraffic()
        self.total = 0
        self.origin = None
        self.source_intervals = deque(maxlen=120)
        self.arrival_intervals = deque(maxlen=30)
        self.previous_source = None
        self.previous_arrival = None
        self.sources = {}
        self.source_interval_sets = {}
        self.process_target = None

    def accept(self, samples, received_at, *, received_monotonic_ns=None, persist_ms=None,
               readonly_status=False, transport_received_ns=None):
        updated_intervals = set()
        for sample in samples:
            if self.platform == 'harmonyos':
                sample = with_harmony_frame_times(sample)
            network_windows = self.network_traffic.add(sample)
            intervals = sample.get('frame_intervals_ns') if 'frame_intervals_ns' in sample else (sample.get('payload') or {}).get('frame_intervals_ns')
            self.frame_tails.add(intervals)
            stamp = sample['source_timestamp']
            display_stamp = chart_timestamp(sample)
            source = sample.get('observation_source')
            scale = {'ns': .000001, 'us': .001, 'ms': 1, 's': 1000}.get(stamp['unit'])
            previous_source = self.sources.get(source) if source else self.previous_source
            if previous_source is not None and previous_source['unit'] == stamp['unit'] and previous_source.get('clock_domain') == stamp.get('clock_domain') and scale:
                delta = (stamp['value'] - previous_source['value']) * scale
                if delta > 0:
                    self.source_intervals.append(delta)
                    if source:
                        self.source_interval_sets.setdefault(source,deque(maxlen=120)).append(delta)
            self.previous_source = stamp
            if source:
                self.sources[source] = deepcopy(stamp)
            if self.origin is None:
                self.origin = sample['source_timestamp']['value']
            elif source:
                self.origin = min(self.origin,stamp['value'])
            self.total += 1
            for key, metric in sample['metrics'].items():
                window = metric.get('window')
                if isinstance(window,dict):
                    # Disk rates use the observed interval and clock evidence of each pair of counters.
                    measured_disk_rate = key in _DISK_RATE_KEYS and metric.get('unit') == 'bytes/s'
                    ignored = _DISK_WINDOW_OBSERVATIONS if measured_disk_rate else {'reason'}
                    window = {k:v for k,v in window.items() if k not in ignored}
                scope = metric.get('scope')
                target_instance = (sample.get('target') or {}).get('recording_process_instance')
                if isinstance(target_instance, str) and target_instance and scope in (
                        'wechat_host_process','wechat_host_process_unattributed','wechat_render_subprocess','wechat_process_unattributed'):
                    scope = ('wechat_host' if scope.startswith('wechat_host') else 'wechat_child', target_instance)
                signature = (metric.get('unit'), scope, metric.get('source'), metric.get('source_version')) + (
                    window,metric.get('semantic_status'),metric.get('statistic'),metric.get('scale'),
                    json.dumps(metric.get('view'), sort_keys=True, ensure_ascii=False))
                if key in self.descriptors and signature != self.descriptors[key]:
                    self.changed.add(key)
                self.descriptors[key] = signature
                previous_metric = self.latest.get(key, {})
                varied = isinstance(scope, tuple) and (previous_metric.get('attribution_varied') or
                    (previous_metric and previous_metric.get('scope') != metric.get('scope')))
                self.latest[key] = {**deepcopy(metric), 'display_observed_timestamp':deepcopy(display_stamp)}
                if varied:
                    self.latest[key]['attribution_varied'] = True
                previous = self.metric_previous.get(key)
                if previous is not None and previous['unit'] == stamp['unit'] and previous.get('clock_domain') == stamp.get('clock_domain') and scale:
                    delta = (display_stamp['value']-previous['value'])*scale
                    if delta > 0:
                        intervals = self.metric_intervals.setdefault(key,deque(maxlen=120))
                        intervals.append(delta)
                        updated_intervals.add(key)
                self.metric_previous[key] = deepcopy(display_stamp)
            values = {key: metric.get('value') if type(metric.get('value')) in (int,float)
                      and math.isfinite(metric['value']) else None
                      for key, metric in sample['metrics'].items()}
            reasons = {}
            for key,value in values.items():
                self.numeric_counts[key]=self.numeric_counts.get(key,0)+(value is not None)
                # The latest descriptor cannot explain an earlier missing window.
                if value is None and sample['metrics'][key].get('value') is None:
                    metric = sample['metrics'][key]
                    reason = metric.get('reason_code') or metric.get('reason')
                    if isinstance(reason, str) and reason:
                        reasons[key] = reason[:128]
            point={'time':display_stamp['value'], 'values':values}
            if reasons:
                point['missingReasons'] = reasons
            instance = chart_instance(sample)
            if instance is not None:
                point['instance'] = instance
            if self.harmony_round_timing:
                gap = self.harmony_round_timing.observe(sample, transport_received_ns)
                if gap:
                    point['round_gap'] = gap
                for key, field in [('fps','fps_reason'), ('frame_time.p50_ms','interval_reason')]:
                    metric = sample['metrics'].get(key) or {}
                    if metric.get('value') is None and metric.get('reason_code') not in (None, 'waiting_for_window'):
                        point[field] = metric['reason_code']
            if network_windows:
                point['network_windows'] = network_windows
            if type(point['time']) is int and abs(point['time']) > (1 << 53) - 1:
                self.browser_time_order_safe = False
            weights = {key: metric['aggregation']['weight'] for key, metric in sample['metrics'].items()
                       if isinstance(metric.get('aggregation'), dict)
                       and type(metric['aggregation'].get('weight')) in (int, float)
                       and math.isfinite(metric['aggregation']['weight']) and metric['aggregation']['weight'] > 0}
            if weights:
                point['weights'] = weights
            for key, value in values.items():
                if value is None:
                    continue
                aggregate = self.aggregates.setdefault(key, {
                    'count': 0, 'sum': 0, 'weighted_sum': 0, 'weight': 0,
                    'missing_weights': False, 'positive_count': 0})
                aggregate['count'] += 1
                aggregate['sum'] += value
                aggregate['positive_count'] += value > 0
                if key in weights:
                    aggregate['weighted_sum'] += value * weights[key]
                    aggregate['weight'] += weights[key]
                else:
                    aggregate['missing_weights'] = True
            if source:
                point['observation_source']=source
            if sample.get('observation_mode') == 'metric_update':
                point['observation_mode']='metric_update'
            self.points.append(point)
            if source and (sample.get('target') or {}).get('process_id') is not None:
                self.process_target=deepcopy(sample['target'])
        self.batches += 1
        if received_monotonic_ns is not None:
            if self.previous_arrival is not None and received_monotonic_ns > self.previous_arrival:
                self.arrival_intervals.append((received_monotonic_ns - self.previous_arrival) / 1000000)
            self.previous_arrival = received_monotonic_ns
        target = self.process_target or samples[-1].get('target') or {}
        for key in updated_intervals:
            self.metric_medians[key] = median(self.metric_intervals[key])
        aggregates = {key: value.copy() for key, value in self.aggregates.items()}
        aggregates['frame_tails'] = self.frame_tails.summary()
        aggregates['network_totals'] = self.network_traffic.totals.copy()
        arrivals = list(self.points)
        # Each latest metric is detached from its input and replaced on update.
        # The web status encoder only reads these nested values.
        return {**({'_series_window': LiveSeriesWindow(self.stream_id, self.total, arrivals)}
                   if readonly_status and (not self.sources or self.browser_time_order_safe) else {}),
                'platform_latest':dict(self.latest) if readonly_status else deepcopy(self.latest),
                'platform_session_aggregates':aggregates,
                'platform_metric_numeric_counts':dict(self.numeric_counts),
                'platform_metric_interval_ms':dict(self.metric_medians),
                'platform_batches':self.batches, 'platform_last_batch_at':received_at,
                'platform_source_interval_ms': median(self.source_intervals) if self.source_intervals else None,
                'platform_source_intervals_ms':{k:median(v) for k,v in self.source_interval_sets.items() if v},
                'platform_source_clocks':deepcopy(self.sources),
                'platform_arrival_interval_ms': median(self.arrival_intervals) if self.arrival_intervals else None,
                'platform_persist_ms': persist_ms,
                'platform_target': deepcopy({k: target[k] for k in ('app_id', 'process_id', 'process_instance') if k in target}),
                'platform_process_selection': deepcopy((samples[-1].get('hosted_target') or {}).get('user_selection')),
                'platform_origin':self.origin, 'platform_display_limit':self.points.maxlen,
                'platform_display_omitted':self.total - len(self.points),
                'platform_time_unit':samples[-1]['source_timestamp']['unit'],
                'platform_series':sorted(arrivals,key=itemgetter('time')) if self.sources else arrivals, 'platform_changed_metrics':sorted(self.changed)}


def harmony_cpu_device(device, samples):
    for sample in samples:
        obs = sample.get('cpu_count_observation')
        if not isinstance(obs, dict) or obs.get('source') != 'SP_daemon.per_core_usage_and_idle':
            continue
        count = obs.get('value')
        if type(count) is int and 0 < count <= 4096 and not (device or {}).get('cpu_count'):
            return {**(device or {}), 'cpu_count': count,
                    'fields': {**((device or {}).get('fields') or {}), 'cpu_count': deepcopy(obs)}}
    return device


def device_cpu_observation(device, samples, *, chart_templates=None):
    """Enrich same-session device metadata from an existing Sysmon CPU metric."""
    result = deepcopy(device) if isinstance(device, dict) else {}
    apply_cpu_observation(result, samples, chart_templates=chart_templates)
    return result


def apply_cpu_observation(result, samples, *, chart_templates=None):
    """Update an owned header at the first verified CPU count, including late batches."""
    for sample in samples:
        metric = sample.get('metrics', {}).get('cpu.process_percent_of_device_capacity', {})
        if chart_templates is not None and metric:
            # cpu_count and its provenance are descriptor fields, not point values.
            metric = chart_templates[metric[0]]
        count = metric.get('cpu_count')
        if (type(count) is int and 0 < count <= 4096 and
                metric.get('cpu_count_source') == 'pymobiledevice3.sysmontap.CPUCount'):
            result['cpu_count'] = count
            result.setdefault('fields', {})['cpu_count'] = deepcopy(metric.get('cpu_count_observation') or {
                'value': count, 'source': metric['cpu_count_source'],
                'availability': 'supported', 'sample_id': sample.get('sample_id')})
            return True
    return False

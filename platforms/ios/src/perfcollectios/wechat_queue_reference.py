"""Observed WeChat host queue sample rates on the owned Activity stream."""
from collections import Counter, OrderedDict
import hashlib
import time

from .frame_ownership_audit import fields
from .frame_presented_stats import pid_of, text
from .frame_queue_evidence import SAMPLE_NO_ELLIPSIS_SHA256

KEY = 'fps.wechat_host_queue_sample'
SOURCE = 'Activity.CAImageQueue.ImageQueueSample'
VIEW = {'version': 1, 'label': '微信宿主队列采样 FPS（参考）', 'group': 'FPS',
        'color': '#66bb6a', 'summary': ['mean', 'min', 'max']}
MAX_PENDING = 512
MAX_QUEUES = 32
MAX_EVENTS = 256
MAX_PACKET_POINTS = 8
MAX_ROLE_AGE_NS = 15_000_000_000
IDLE_NS = 3_000_000_000


def roles_from_snapshot(rows, identity_digest, *, host_pid=None):
    """Bind the exact bundle host and backboardd from this owned snapshot."""
    roles = {}
    for role, name, suffix in (('host', 'WeChat', '/WeChat.app/WeChat'),
                               ('system', 'backboardd', '/usr/libexec/backboardd')):
        matches = [row for row in rows if type(row) is dict and row.get('name') == name]
        if len(matches) != 1:
            return None
        row = matches[0]
        path = row.get('path') or row.get('realAppName')
        pid = row.get('pid')
        if (type(pid) is not int or not 0 < pid < 2**31 or type(path) is not str
                or (not path.endswith(suffix) if role == 'host' else path != suffix)
                or (role == 'host' and ((host_pid is not None and pid != host_pid)
                    or (host_pid is None and row.get('bundleIdentifier') != 'com.tencent.xin')
                    or row.get('bundleIdentifier') not in (None, 'com.tencent.xin')))):
            return None
        identity = identity_digest(row)
        if not identity:
            return None
        roles[role] = {'pid': pid, 'instance_sha256': identity, 'path': path}
    return roles if roles['host']['pid'] != roles['system']['pid'] else None


class QueueSampleReference:
    def __init__(self, roles):
        self.roles = roles
        self.verified_ns = time.perf_counter_ns()
        self.mapping = None
        self.pending = OrderedDict()
        self.activity = {}
        self.last_sample = {}
        self.last_queue = None
        self.segment = 0
        self.begin = None
        self.previous = None
        self.events = []
        self.points = []
        self.counts = Counter()
        self.error = None
        self.last_valid_host_ns = None
        self.last_pair_host_ns = None
        self.last_reason = None
        self.packet = None

    def refresh_roles(self, current):
        if current != self.roles:
            self.error = self.error or 'process_instance_changed_or_unavailable'
        else:
            self.verified_ns = time.perf_counter_ns()

    def fail(self, error):
        self.error = self.error or type(error).__name__

    def mapping_notice(self, mapping, seq):
        self.mapping = None
        self.pending.clear()
        self.activity.clear()
        self.last_sample.clear()
        self._interrupt('time_mapping_changed')
        if mapping and all(type(mapping.get(k)) is int and 0 < mapping[k] < 2**32
                           for k in ('numerator', 'denominator')):
            self.mapping = (seq, mapping['numerator'], mapping['denominator'])

    def begin_packet(self, payload, entry):
        self.packet = (payload, entry)
        self.packet_sha = entry.get('_payload_digest')

    @staticmethod
    def _path(path):
        return path.removeprefix('/private') if path.startswith('/private/var/') else path

    def finish_packet(self):
        _, entry = self.packet
        self.packet = None
        observed = entry['observed_host_perf_ns']
        if self.error:
            self.points = [(metric, evidence) for metric, evidence in self.points if metric['value'] is None]
            self._missing(self.error)
        elif self.last_pair_host_ns is not None and observed - self.last_pair_host_ns >= IDLE_NS:
            self.last_pair_host_ns = None
            self.pending.clear()
            self.activity.clear()
            self.last_sample.clear()
            self._interrupt('queue_idle')
        points, self.points = self.points, []
        for metric, _ in points:
            if metric['value'] is not None:
                self.last_valid_host_ns = observed
                self.counts['observed_windows'] += 1
            else:
                self.counts['missing_points'] += 1
        return points

    def _missing(self, reason):
        if self.last_valid_host_ns is None or self.last_reason == reason:
            return
        self.last_reason = reason
        self._output(None, reason, None)

    def _interrupt(self, reason):
        if self.begin is not None:
            self.segment += 1
        self.begin = self.previous = None
        self.events.clear()
        self._missing(reason)

    def _output(self, value, reason, evidence):
        if len(self.points) >= MAX_PACKET_POINTS:
            self.error = self.error or 'packet_point_budget'
            return
        queue = None
        if self.last_queue is not None:
            scope, identifier, epoch = self.last_queue
            queue = {'id_hex': identifier, 'scope_hex': scope, 'time_mapping_seq': epoch,
                     'segment': self.segment}
        metric = {'value': value, 'unit': 'fps', 'scope': 'wechat_host_queue', 'source': SOURCE,
                  'source_version': 'wechat-queue-reference-1', 'statistic': 'unique_samples_per_native_window_second',
                  'semantic_status': 'reference_not_presented_fps',
                  'availability': 'supported' if value is not None else 'temporarily_unavailable',
                  'quality': {'status': 'observed_prefix' if value is not None else 'missing'},
                  'reason': reason, 'view': VIEW, 'host': self.roles['host'], 'system': self.roles['system'],
                  'queue': queue}
        self.points.append((metric, evidence))

    def accept(self, row):
        from pymobiledevice3.services.dvt.instruments.activity_trace_tap import decode_message_arguments

        data = dict(zip(row['columns'], row['values']))
        name = text(data.get('name'))
        role = 'host' if name == 'ImageQueueInsert' else 'system'
        self.counts[f'selected_{role}_rows'] += 1
        if self.error:
            return
        if self.mapping is None:
            self.counts['missing_time_mapping'] += 1
            return
        payload, entry = self.packet
        if time.perf_counter_ns() - self.verified_ns > MAX_ROLE_AGE_NS:
            self._interrupt('process_identity_check_stale')
            return
        if name not in ('ImageQueueInsert', 'ImageQueueSample') or pid_of(data.get('process')) != self.roles[role]['pid']:
            raise ValueError('Native queue reference selection mismatch')
        path = text(data.get('process-image-path'))
        expected = self.roles[role]['path']
        if path is not None and self._path(path) != self._path(expected):
            self.error = 'emitter_image_path_mismatch'
            return
        scope, identifier, raw_tick = (data.get(key) for key in ('scope', 'identifier', 'time'))
        if not (type(scope) is bytes and 0 < len(scope) <= 16
                and type(identifier) is bytes and 0 < len(identifier) <= 16
                and type(raw_tick) is bytes and len(raw_tick) == 8):
            self.counts['invalid_identity'] += 1
            return
        epoch, numerator, denominator = self.mapping
        key = (scope.hex(), identifier.hex(), epoch)
        fmt = text(data.get('format-string'))
        named, status = {}, 'unregistered_format'
        if fmt is not None and len(fmt.encode()) <= 8192:
            if name == 'ImageQueueSample' and hashlib.sha256(fmt.encode()).hexdigest() == SAMPLE_NO_ELLIPSIS_SHA256:
                from .display_frame_evidence import SAMPLE_FORMAT
                fmt = SAMPLE_FORMAT
            named, status = fields((text(data.get('subsystem')), text(data.get('category')), name), fmt,
                                   decode_message_arguments(data.get('message')))
        if status != 'exact_profile_fields':
            self.counts[f'unsupported_{role}_format'] += 1
            if key == self.last_queue:
                self._interrupt('unsupported_active_queue_format')
            return
        generation = named['sampleGeneration' if role == 'host' else 'queueGeneration']['value']
        surface = named['surfaceID']['value']
        tick = int.from_bytes(raw_tick, 'little')
        if self.packet_sha is None:
            self.packet_sha = hashlib.sha256(payload).hexdigest()
        ref = [entry['source_seq'], row['native_row_in_payload'], self.packet_sha]
        pair_key = (*key, generation, surface)
        pair = self.pending.setdefault(pair_key, {})
        if role in pair:
            if pair[role][0] != tick:
                pair['conflict'] = True
                if key == self.last_queue:
                    self._interrupt('conflicting_duplicate')
            else:
                self.counts['duplicates'] += 1
            return
        pair[role] = (tick, ref)
        self.counts[f'typed_{role}_rows'] += 1
        if len(self.pending) > MAX_PENDING:
            self.pending.popitem(last=False)
        if 'conflict' not in pair and 'host' in pair and 'system' in pair:
            if pair['host'][0] >= pair['system'][0]:
                self.counts['sample_before_insert'] += 1
                return
            self._pair(key, generation, surface, pair, numerator, denominator, entry)

    def _pair(self, key, generation, surface, pair, numerator, denominator, entry):
        self.last_pair_host_ns = entry['observed_host_perf_ns']
        self.counts['matched_pairs'] += 1
        tick = pair['system'][0]
        width = (1_000_000_000 * denominator + numerator - 1) // numerator
        if tick + 2 * width >= 2**64:
            return
        for old, last in list(self.activity.items()):
            if tick >= last + width:
                self.activity.pop(old)
                self.last_sample.pop(old, None)
        if key not in self.activity and len(self.activity) >= MAX_QUEUES:
            self.error = 'active_queue_budget'
            return
        last = self.last_sample.get(key)
        if last is not None and (tick <= last[0] or generation != last[1] + 1):
            if key == self.last_queue:
                self._interrupt('sample_sequence_discontinuity')
            if tick <= last[0]:
                return
        self.last_sample[key] = (tick, generation)
        self.activity[key] = tick
        if len(self.activity) != 1:
            self._interrupt('ambiguous_active_queues')
            return
        if self.last_queue != key or (self.begin is not None and tick >= self.begin + 2 * width):
            self._interrupt('queue_rebuilt_or_gap')
        self.last_queue = key
        if self.begin is None:
            self.begin = tick
        if tick >= self.begin + width:
            if self.events:
                self._output(len(self.events) * 1_000_000_000 * denominator / (width * numerator), None,
                             {'begin_tick': str(self.begin), 'end_tick_exclusive': str(self.begin + width),
                              'timebase_ns_per_tick': [numerator, denominator], 'pairs': self.events,
                              'boundary': [generation, surface, str(pair['host'][0]), str(tick), pair['host'][1], pair['system'][1]]})
                self.last_reason = None
            self.events = []
            self.begin += width
        if len(self.events) >= MAX_EVENTS:
            self._interrupt('window_event_budget')
            return
        self.events.append([generation, surface, str(pair['host'][0]), str(tick), pair['host'][1], pair['system'][1]])

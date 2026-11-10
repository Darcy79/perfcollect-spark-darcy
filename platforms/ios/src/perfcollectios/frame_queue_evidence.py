"""Bounded queue-stage evidence for the independent Activity diagnostics tool."""
from collections import Counter, defaultdict
import hashlib
import json

from .frame_ownership_audit import SPECS, fields
from .frame_metric_stream import FrameMetricStream
from .frame_presented_stats import pid_of, text
from .window_fps_p95 import Frame, FrameScope

MAX_EVIDENCE_BYTES = 2 * 1024 * 1024
MAX_GROUPS = 128
MAX_MAPPINGS = 8
MAX_INSERT_WINDOWS = 256
MAX_UNKNOWN_FORMATS = 8
MAX_UNKNOWN_EXAMPLES = 2
MAX_TEMPLATE_BYTES = 2048
MAX_SCALAR_SAMPLE_BYTES = 768
# Observed in the 2026-11-10 WeChat Activity diagnostic. Same ten named
# conversions as the reviewed Sample template, with the trailing ", ..." removed.
SAMPLE_NO_ELLIPSIS_SHA256 = '1db8fba0ae7cf7edd5f00335b21d17ab2068d24abfd27ace123e1d5462e5aaf8'


class QueueEvidence:
    def __init__(self):
        self.rows = []
        self.counts = Counter()
        self.mappings = []
        self.unknown_formats = {}
        self.mapping_seq = None
        self.bytes = 0
        self.seq = None
        self.payload_sha256 = None

    def payload(self, seq, blob):
        self.seq = seq
        self.payload_sha256 = hashlib.sha256(blob).hexdigest()

    def mapping(self, seq, value):
        if value is None:
            return
        if len(self.mappings) >= MAX_MAPPINGS:
            self.counts['time_mappings_omitted'] += 1
            self.mapping_seq = None
            return
        if not (type(value['mach_continuous']) is int and 0 <= value['mach_continuous'] < 2**64 and
                all(type(value[k]) is int and 0 < value[k] < 2**32 for k in ('numerator', 'denominator'))):
            self.counts['invalid_time_mapping'] += 1
            self.mapping_seq = None
            return
        self.mappings.append({'source_seq': seq, 'device_tick': str(value['mach_continuous']),
                              'ns_numerator': value['numerator'], 'ns_denominator': value['denominator']})
        self.mapping_seq = seq

    def accept(self, row):
        from pymobiledevice3.services.dvt.instruments.activity_trace_tap import decode_message_arguments

        data = dict(zip(row['columns'], row['values']))
        name = text(data.get('name'))
        if name not in ('ImageQueueInsert', 'ImageQueueSample', 'FrameUpdate'):
            self.counts['unexpected_event'] += 1
            return
        fmt = text(data.get('format-string'))
        symbols = (text(data.get('subsystem')), text(data.get('category')), name)
        try:
            if fmt is None or len(fmt.encode('utf-8')) > 8192:
                raise ValueError('unsupported format size')
            format_sha256 = hashlib.sha256(fmt.encode('utf-8')).hexdigest()
            profile_template = fmt
            if name == 'ImageQueueSample' and format_sha256 == SAMPLE_NO_ELLIPSIS_SHA256:
                from .display_frame_evidence import SAMPLE_FORMAT
                profile_template = SAMPLE_FORMAT
            named, status = fields(symbols, profile_template, decode_message_arguments(data.get('message')))
        except (ValueError, TypeError, AttributeError, OverflowError):
            self.counts[f'{name}.invalid_arguments'] += 1
            if fmt is not None and symbols[:2] == SPECS[name][:2]:
                self._unknown_format(name, fmt, data, row['native_row_in_payload'], 'invalid_arguments')
            return
        self.counts[f'{name}.{status}'] += 1
        if status != 'exact_profile_fields':
            if symbols[:2] == SPECS[name][:2]:
                self._unknown_format(name, fmt, data, row['native_row_in_payload'], status)
            return
        tick, queue, scope = (data.get(k) for k in ('time', 'identifier', 'scope'))
        pid = pid_of(data.get('process'))
        if not (type(pid) is int and pid > 0 and type(tick) is bytes and len(tick) == 8
                and type(queue) is bytes and 0 < len(queue) <= 16
                and type(scope) is bytes and 0 < len(scope) <= 16):
            self.counts[f'{name}.unsupported_identity'] += 1
            return
        values = {key: str(field['value']) if field['domain'] == 'u64' else field['value']
                  for key, field in named.items() if key != 'contributors'}
        if 'contributors' in named:
            values['contributors_byte_count'] = len(named['contributors']['value']) // 2
        record = {'event': name, 'pid': pid, 'native_tick': str(int.from_bytes(tick, 'little')),
                  'identifier_hex': queue.hex(), 'scope_hex': scope.hex(),
                  'event_type': text(data.get('event-type')),
                  'source_seq': self.seq, 'native_row': row['native_row_in_payload'],
                  'source_payload_sha256': self.payload_sha256, 'time_mapping_seq': self.mapping_seq,
                  'format_sha256': format_sha256, 'fields': values}
        size = len(json.dumps(record, separators=(',', ':'), allow_nan=False)) + 1
        if self.bytes + size > MAX_EVIDENCE_BYTES:
            self.counts['evidence_byte_limit'] += 1
            return
        self.bytes += size
        self.rows.append(record)

    def _unknown_format(self, event, fmt, data, native_row, status):
        raw_format = fmt.encode('utf-8')
        digest = hashlib.sha256(raw_format).hexdigest()
        key = (event, digest)
        if key not in self.unknown_formats:
            if len(self.unknown_formats) >= MAX_UNKNOWN_FORMATS:
                self.counts['unknown_formats_omitted'] += 1
                return
            self.unknown_formats[key] = {
                'event': event, 'format_sha256': digest, 'format_bytes': len(raw_format),
                'format_template_prefix': raw_format[:MAX_TEMPLATE_BYTES].decode('utf-8', errors='ignore'),
                'template_truncated': len(raw_format) > MAX_TEMPLATE_BYTES, 'rows': 0, 'examples': []}
        item = self.unknown_formats[key]
        item['rows'] += 1
        if len(item['examples']) >= MAX_UNKNOWN_EXAMPLES:
            return
        scalars = []
        remaining = MAX_SCALAR_SAMPLE_BYTES
        message = data.get('message')
        for raw in message[:24] if type(message) is list else []:
            if type(raw) is not list or len(raw) != 2:
                continue
            tag, value = raw
            tag_name = text(tag)
            # Keep scalar bytes from the selected system signpost. Narrative,
            # text and nested objects are omitted.
            if (tag_name is None or any(word in tag_name.lower() for word in ('text', 'string'))
                    or type(tag) is not bytes or len(tag) > 64 or type(value) is not bytes or remaining <= 0):
                continue
            size = min(96, remaining, len(value))
            scalars.append({'tag_hex': tag.hex(), 'value_hex_prefix': value[:size].hex(), 'value_bytes': len(value)})
            remaining -= size
        identity = {}
        for name in ('identifier', 'scope'):
            value = data.get(name)
            if type(value) is bytes and 0 < len(value) <= 16:
                identity[f'{name}_hex'] = value.hex()
        tick = data.get('time')
        if type(tick) is bytes and len(tick) == 8:
            identity['native_tick'] = str(int.from_bytes(tick, 'little'))
        item['examples'].append({'source_seq': self.seq, 'native_row': native_row,
                                 'source_payload_sha256': self.payload_sha256, 'reason': status,
                                 'time_mapping_seq': self.mapping_seq, **identity,
                                 'selected_scalar_args': scalars})

    def summary(self):
        groups = {}
        seed_buckets = Counter()
        for row in self.rows:
            # FrameUpdate IDs can be per occurrence. Keep them in evidence,
            # but aggregate display updates by emitter/scope.
            group_key = (row['pid'], row['event'], row['scope_hex'],
                         row['identifier_hex'] if row['event'] != 'FrameUpdate' else None)
            if group_key not in groups:
                if len(groups) >= MAX_GROUPS:
                    continue
                groups[group_key] = []
            groups[group_key].append(row)
            if row['event'] == 'ImageQueueSample':
                values = row['fields']
                seed_buckets[(group_key, values['queueGeneration'], values['updateSeed'])] += 1
        output = []
        for (pid, event, scope, identifier), rows in groups.items():
            ticks = {r['native_tick'] for r in rows}
            distinct = {(r['time_mapping_seq'], r['native_tick'], r['event_type'], r['identifier_hex'],
                         tuple(r['fields'].items())) for r in rows}
            fields_by_group = defaultdict(set)
            for row in rows:
                for key, value in row['fields'].items():
                    if key in ('surfaceID', 'sample0Surface', 'sample1Surface', 'sample2Surface',
                               'sampleGeneration', 'queueGeneration'):
                        fields_by_group[key].add(value)
            output.append({'pid': pid, 'event': event, 'scope_hex': scope, 'identifier_hex': identifier,
                           'rows': len(rows), 'distinct_native_ticks': len(ticks),
                           'distinct_identifiers': len({r['identifier_hex'] for r in rows}),
                           'same_timestamp_and_fields_repeats': len(rows) - len(distinct),
                           'values': {k: {'count': len(v), 'first_32': sorted(v)[:32]}
                                      for k, v in fields_by_group.items()}})
        return {'stage': 'queue_event_evidence', 'ownership_verified': False, 'presentation_verified': False,
                'time_mappings': self.mappings, 'typed_row_counts': dict(self.counts),
                'groups': output, 'group_omitted_rows': len(self.rows) - sum(group['rows'] for group in output),
                'samples_per_queue_generation_seed': dict(Counter(seed_buckets.values())),
                'evidence_rows': self.rows, 'row_bytes': self.bytes,
                'unknown_format_examples': list(self.unknown_formats.values())}

    def insert_windows(self, host, expected_main_rows):
        """Project independent immutable windows from each observed queue and counter run."""
        inserts = [row for row in self.rows if row['event'] == 'ImageQueueInsert' and row['pid'] == host['pid']]
        result = {'format': 'perfcollectios-host-queue-projection-v1', 'availability': 'unknown',
                  'stage': 'enqueue', 'scope': 'host_queue', 'emitter_pid': host['pid'],
                  'source': 'Activity.ImageQueueInsert', 'windows': [], 'queues': [], 'recommended_queue': None}
        if not inserts or len(inserts) != expected_main_rows:
            result['reason'] = 'host_main_event_coverage_incomplete'
            return result
        mappings = {item['source_seq']: item for item in self.mappings}
        def group_key(row):
            return row['scope_hex'], row['identifier_hex'], row['time_mapping_seq']

        retained = dict(Counter(group_key(row) for row in inserts).most_common(MAX_GROUPS))
        groups = {}
        omitted = 0
        for row in inserts:
            key = group_key(row)
            if key not in retained:
                omitted += 1
                continue
            groups.setdefault(key, []).append(row)
        instance = hashlib.sha256(json.dumps(host['instance'], sort_keys=True).encode()).hexdigest()
        result['emitter_instance_sha256'] = instance
        result['omitted_queue_rows'] = omitted
        for (scope, ident, epoch), rows in groups.items():
            queue = {'scope_hex': scope, 'queue_identifier_hex': ident, 'time_mapping_seq': epoch,
                     'input_events': len(rows), 'sealed_windows': 0, 'reason': None}
            result['queues'].append(queue)
            mapping = mappings.get(epoch)
            if mapping is None:
                queue['reason'] = 'native_time_mapping_missing'
                continue
            numerator, denominator = mapping['ns_numerator'], mapping['ns_denominator']
            width = (1_000_000_000 * denominator + numerator - 1) // numerator
            runs, duplicates, reordered = _queue_runs(rows, width)
            queue.update(continuity_runs=len(runs), exact_repeats_removed=duplicates,
                         clock_order_rows_omitted=reordered)
            for run_index, run in enumerate(runs):
                identity = FrameScope('Activity.ImageQueueInsert', instance, scope + ':' + ident, run_index,
                                      'activity.device.mach_continuous', epoch, numerator, denominator)
                for window in _project_run(run, identity, width, host['pid'], scope, ident):
                    if len(result['windows']) >= MAX_INSERT_WINDOWS:
                        result['windows_omitted'] = True
                        break
                    queue['sealed_windows'] += 1
                    result['windows'].append(window)
            if queue['sealed_windows'] == 0:
                queue['reason'] = 'insufficient_complete_queue_window'
        if result['windows']:
            partial = omitted or result.get('windows_omitted') or any(q.get('clock_order_rows_omitted') for q in result['queues'])
            result['availability'] = 'partial' if partial else 'observed'
            recommendation = max((q for q in result['queues'] if q['sealed_windows']),
                                 key=lambda q: (q['input_events'], q['sealed_windows']))
            result['recommended_queue'] = {key: recommendation[key] for key in
                                            ('scope_hex', 'queue_identifier_hex', 'time_mapping_seq')}
            result['recommended_queue']['basis'] = 'largest_observed_enqueue_count_with_sealed_windows'
        else:
            result['reason'] = 'no_complete_unambiguous_queue_window'
        return result


def _queue_runs(rows, width):
    runs = []
    current = []
    duplicates = 0
    reordered = 0
    highest_tick = -1
    for row in rows:
        tick = int(row['native_tick'])
        generation = row['fields']['sampleGeneration']
        if current:
            previous_tick, previous = current[-1]
            previous_generation = previous['fields']['sampleGeneration']
            if tick == previous_tick and row['fields'] == previous['fields'] and row['event_type'] == previous['event_type']:
                duplicates += 1
                continue
            # sampleGeneration is an event counter in the observed production
            # trace. A reset/jump is a continuity boundary, not a new object for
            # every increment. Older traces also contain constant counters.
            if tick <= previous_tick or tick - previous_tick > 2 * width or generation - previous_generation not in (0, 1):
                runs.append(current)
                current = []
        if tick <= highest_tick:
            reordered += 1
            continue
        current.append((tick, row))
        highest_tick = tick
    if current:
        runs.append(current)
    return runs, duplicates, reordered


def _metric(value, unit, missing='insufficient_intervals'):
    return {'value': value, 'unit': unit, 'availability': 'observed' if value is not None else 'unknown',
            'reason': None if value is not None else missing}


def _project_run(run, identity, width, pid, scope, identifier):
    if len(run) < 2 or run[0][0] + width >= 2**64:
        return
    stream = EnqueueWindowStream(identity, run[0][0], width, pid, scope, identifier)
    for ordinal, (tick, row) in enumerate(run):
        reference = f"{row['source_seq']}:{row['native_row']}:{row['source_payload_sha256']}"
        yield from stream.offer(tick, ordinal, row['fields']['sampleGeneration'], reference)
    stream.stop()


class EnqueueWindowStream:
    """Incremental producer for one emitter instance, queue, clock and continuity run.

    The caller binds a verified emitter and starts a new stream after a
    continuity boundary. A later row seals a window and cannot revise it.
    """

    def __init__(self, identity, begin_tick, width, emitter_pid, scope_hex, queue_identifier_hex,
                 *, retain_ticks=False, max_frames=4096):
        self.identity = identity
        self.width = width
        self.pid = emitter_pid
        self.scope_hex = scope_hex
        self.identifier = queue_identifier_hex
        self.stream = FrameMetricStream(identity, 'insert', begin_tick, width, max_frames=max_frames)
        self.ticks = [] if retain_ticks else None
        self.deltas = []
        self.previous = self.first_counter = self.last_window_counter = self.last_counter = None
        self.last_tick = None
        self.last_ordinal = None

    def offer(self, tick, ordinal, generation, reference):
        frame = Frame(self.identity, tick, ordinal, reference)
        if type(generation) is not int or not 0 <= generation < 2**32:
            raise ValueError('Invalid enqueue counter')
        if self.last_tick is not None and (not 0 < tick - self.last_tick <= 2 * self.width or
                ordinal != self.last_ordinal + 1 or generation - self.last_counter not in (0, 1)):
            raise ValueError('Start a new enqueue continuity run')
        if not self.stream.begin_tick <= tick < self.stream.begin_tick + 3 * self.width:
            raise ValueError('Enqueue timestamp outside the bounded open-window horizon')
        if tick + self.width >= 2**64:
            raise ValueError('Enqueue timestamp too close to clock boundary')
        numerator, denominator = self.identity.ns_numerator, self.identity.ns_denominator
        output = []
        while tick >= self.stream.end_tick:
            sealed = self.stream.close_window(end_tick=self.stream.end_tick, coverage_ref=reference)
            if sealed.frame_count:
                values = sealed.diagnostic
                issue = sealed.reason if sealed.reason not in (None, 'insufficient_intervals') else None
                rate = (sealed.frame_count * 1_000_000_000 * denominator / (self.width * numerator)
                        if issue is None else None)
                interval_ms = (sorted(self.deltas)[(95 * len(self.deltas) + 99) // 100 - 1]
                               * numerator / (denominator * 1_000_000)) if self.deltas and issue is None else None
                output.append({'format': 'perfcollectios-host-queue-window-v1', 'stage': 'enqueue',
                       'scope': 'host_queue', 'source': self.identity.source, 'emitter_pid': self.pid,
                       'emitter_instance_sha256': self.identity.process_instance, 'scope_hex': self.scope_hex,
                       'queue_identifier_hex': self.identifier, 'counter_run': self.identity.object_generation,
                       'first_sample_generation': self.first_counter, 'last_sample_generation': self.last_window_counter,
                       'clock': self.identity.clock, 'time_mapping_seq': self.identity.clock_epoch,
                       'ns_numerator': numerator, 'ns_denominator': denominator,
                       'begin_tick': str(sealed.begin_tick), 'end_tick': str(sealed.end_tick),
                       'event_count': sealed.frame_count, 'interval_count': sealed.interval_count,
                       'first_event_ref': sealed.first_frame_ref, 'last_event_ref': sealed.last_frame_ref,
                       'sealed_by_later_event_ref': sealed.coverage_ref,
                       'metrics': {
                           'fps.enqueue': _metric(rate, 'fps', issue or 'insufficient_intervals'),
                           'fps.enqueue_instant_p95': _metric(values.p95_fps if values else None, 'fps',
                                                              issue or 'insufficient_intervals'),
                           'frame_time.enqueue_p95_ms': _metric(interval_ms, 'ms', issue or 'insufficient_intervals'),
                           'jank.enqueue_count': _metric(values.jank_count if values else None, 'count',
                                                         issue or 'insufficient_cadence_history'),
                           'jank.enqueue_big_count': _metric(values.big_jank_count if values else None, 'count',
                                                             issue or 'insufficient_cadence_history'),
                           'jank.enqueue_stutter_ratio': _metric(values.stutter_ratio if values else None, 'ratio',
                                                                 issue or 'insufficient_cadence_history')}})
                if self.ticks is not None:
                    output[-1]['native_enqueue_ticks'] = self.ticks
            if self.ticks is not None:
                self.ticks = []
            self.deltas = []
            self.previous = self.first_counter = self.last_window_counter = None
        if self.stream.offer(frame):
            if self.ticks is not None:
                self.ticks.append(str(tick))
            if self.previous is not None:
                self.deltas.append(tick - self.previous)
            self.previous = tick
            self.last_window_counter = generation
            if self.first_counter is None:
                self.first_counter = generation
        self.last_tick, self.last_ordinal, self.last_counter = tick, ordinal, generation
        return output

    def stop(self):
        self.stream.stop()

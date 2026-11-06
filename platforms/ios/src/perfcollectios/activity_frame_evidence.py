"""Offline ActivityTrace evidence replay; no provider, device, or network calls."""
from dataclasses import dataclass, fields, is_dataclass
import hashlib
import importlib.metadata
import json
import math
from pathlib import Path

SCHEMA = 'perfcollectios-activity-frame-evidence-v1'
SDK_VERSION = '11.32.0'
SDK_ACTIVITY_SHA256 = 'd2e5b7dfab68fcbdb5ccc1d2c28fca1dbabdbd5c8f97631bdc6ba0f953c3d431'
TARGET_GRAPHICS = {
    ('com.apple.coreanimation', 'CAMetalLayer.Stalls', 'DrawableLifetime'),
    ('com.apple.coreanimation', 'CAMetalLayer', 'ClientDrawable'),
    ('com.apple.coreanimation', 'CAImageQueue', 'ImageQueueInsert'),
}


class EvidenceError(Exception):
    def __init__(self, code, reason, *, stage='evidence', evidence=None):
        super().__init__(reason)
        self.code = code
        self.reason = reason
        self.stage = stage
        self.evidence = evidence or {}


@dataclass(frozen=True)
class Limits:
    raw_bytes: int = 16 * 1024**2
    message_bytes: int = 1024**2
    scan_rows: int = 32768
    summary_rows: int = 4096
    ledger_rows: int = 4096
    symbol_keys: int = 128
    symbol_samples: int = 4
    candidate_observations: int = 128
    association_samples: int = 256
    queue_samples: int = 128
    output_bytes: int = 8 * 1024**2
    report_reserve_bytes: int = 512 * 1024
    string_bytes: int = 1024
    parser_string_bytes: int = 8192
    parser_stack: int = 8192
    parser_tables: int = 256
    object_items: int = 64
    depth: int = 24
    index_bytes: int = 1024**2
    events_bytes: int = 16 * 1024**2

    def __post_init__(self):
        for name, upper, lower in (
            ('raw_bytes', 16 * 1024**2, 1), ('message_bytes', 1024**2, 1),
            ('scan_rows', 32768, 1), ('summary_rows', 4096, 1), ('ledger_rows', 4096, 1),
            ('symbol_keys', 128, 1), ('symbol_samples', 4, 1), ('candidate_observations', 128, 1),
            ('association_samples', 256, 1), ('queue_samples', 128, 1),
            ('output_bytes', 8 * 1024**2, 1024), ('report_reserve_bytes', 512 * 1024, 256),
            ('string_bytes', 1024, 1), ('parser_string_bytes', 8192, 1), ('parser_stack', 8192, 1),
            ('parser_tables', 256, 1), ('object_items', 64, 1), ('depth', 24, 1),
            ('index_bytes', 1024**2, 1), ('events_bytes', 16 * 1024**2, 1),
        ):
            value = getattr(self, name)
            if type(value) is not int or not lower <= value <= upper:
                raise ValueError(name + ' outside integer bounds')
        if self.report_reserve_bytes > self.output_bytes:
            raise ValueError('report_reserve_bytes exceeds output_bytes')


def _sha_bytes(value):
    return hashlib.sha256(value).hexdigest()


def _sha_file(path):
    digest = hashlib.sha256()
    with Path(path).open('rb') as stream:
        while True:
            block = stream.read(1024**2)
            if not block:
                break
            digest.update(block)
    return digest.hexdigest()


def source_hashes(source):
    source = Path(source)
    return {name: _sha_file(source / name) for name in
            ('manifest.json', 'payloads.bin', 'payloads.jsonl', 'events.jsonl')}


def _read_bytes(path, maximum, label):
    with Path(path).open('rb') as stream:
        value = stream.read(maximum + 1)
    if len(value) > maximum:
        raise EvidenceError('budget_exceeded', label + ' byte budget exceeded', stage='read')
    return value


def _json_bytes(value):
    return (json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(',', ':')) + '\n').encode('utf-8')


def _load_json(path, maximum, label):
    value = json.loads(_read_bytes(path, maximum, label).decode('utf-8'))
    if type(value) is not dict:
        raise EvidenceError('invalid_input', label + ' must be an object', stage='read')
    return value


def _parse_jsonl(raw, label, row_limit):
    rows = []
    for line in raw.splitlines():
        if not line:
            raise EvidenceError('invalid_input', label + ' contains an empty line', stage='read')
        if len(rows) >= row_limit:
            raise EvidenceError('budget_exceeded', label + ' row budget exceeded', stage='read')
        try:
            value = json.loads(line)
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise EvidenceError('invalid_input', label + ' contains invalid JSONL', stage='read') from exc
        if type(value) is not dict:
            raise EvidenceError('invalid_input', label + ' row must be an object', stage='read')
        rows.append(value)
    return rows


def _load_jsonl(path, maximum, label, row_limit):
    return _parse_jsonl(_read_bytes(path, maximum, label), label, row_limit)


def _read_confirmed(path, byte_count, maximum, label, *, lines=False, legacy=False):
    if type(byte_count) is not int or byte_count < 0:
        raise EvidenceError('invalid_durability', label + ' byte watermark must be a nonnegative integer',
                            stage='durability')
    path = Path(path)
    physical = path.stat().st_size
    if byte_count > physical or byte_count > maximum:
        raise EvidenceError('durability_out_of_bounds', label + ' confirmed prefix exceeds its physical or reader limit',
                            stage='durability', evidence={'confirmed_bytes': byte_count, 'physical_bytes': physical,
                                                          'reader_limit': maximum})
    with path.open('rb') as stream:
        raw = stream.read(byte_count)
    if len(raw) != byte_count:
        raise EvidenceError('truncated_confirmed_prefix', label + ' confirmed prefix is truncated', stage='read')
    if lines and raw and not raw.endswith(b'\n'):
        raise EvidenceError('incomplete_confirmed_line', label + ' confirmed prefix ends inside a line',
                            stage='durability')
    return raw, {'physical_bytes': physical, 'confirmed_bytes': byte_count,
                 'unconfirmed_bytes': physical - byte_count, 'unconfirmed_content_parsed': False,
                 'unconfirmed_used_as_confirmed_evidence': False,
                 'whole_file_sha256_includes_physical_tail': True,
                 'watermark_basis': 'legacy_physical_file_contract' if legacy else 'manifest_durability_v2'}


def _validate_index(rows, limits):
    expected_seq = 1
    expected_offset = 0
    total = 0
    for row in rows:
        if row.get('seq') != expected_seq:
            raise EvidenceError('noncontiguous_index', 'Payload index sequence is not continuous', stage='index')
        expected_seq += 1
        if row.get('kind') == 'data':
            ref = row.get('raw_ref')
            if type(ref) is not dict or ref.get('file') != 'payloads.bin' or ref.get('seq') != row['seq']:
                raise EvidenceError('invalid_raw_ref', 'DATA row lacks its physical payload reference', stage='index')
            offset, length = ref.get('offset'), ref.get('length')
            if type(offset) is not int or type(length) is not int or offset != expected_offset:
                raise EvidenceError('noncontiguous_index', 'DATA offsets are not continuous', stage='index')
            if length < 0 or length > limits.message_bytes:
                raise EvidenceError('budget_exceeded', 'Single payload byte budget exceeded', stage='index')
            total += length
            if total > limits.raw_bytes:
                raise EvidenceError('budget_exceeded', 'Total raw byte budget exceeded', stage='index')
            if type(ref.get('sha256')) is not str or len(ref['sha256']) != 64:
                raise EvidenceError('invalid_raw_ref', 'Payload SHA is missing', stage='index')
            expected_offset += length
        elif row.get('kind') == 'plist':
            if row.get('raw_ref') is not None or row.get('identity') != 'decoded_only_no_DTX_raw_ref':
                raise EvidenceError('identity_conflict', 'Decoded-only notice cannot claim raw DATA identity', stage='index')
        else:
            raise EvidenceError('invalid_input', 'Unknown payload index kind', stage='index')
    return total


def read_index(source, limits):
    rows = _load_jsonl(Path(source) / 'payloads.jsonl', limits.index_bytes, 'payload index', limits.summary_rows)
    return rows, _validate_index(rows, limits)


def _prepare_source(source, manifest, limits):
    durability = manifest.get('durability')
    legacy = durability is None
    if legacy:
        if 'capture_status' in manifest or 'derivation_status' in manifest:
            raise EvidenceError('missing_durability', 'Dual-status input lacks durability-v2 watermarks',
                                stage='durability')
        schema = 'legacy-v1'
        names = {'payloads.jsonl': 'index', 'payloads.bin': 'DATA', 'events.jsonl': 'event'}
        watermarks = {label: (Path(source) / name).stat().st_size for name, label in names.items()}
    else:
        if type(durability) is not dict or durability.get('schema') != 'activity-durability-v2':
            raise EvidenceError('unsupported_durability', 'Only activity-durability-v2 or legacy-v1 is supported',
                                stage='durability')
        schema = 'activity-durability-v2'
        watermarks = {}
        for name in ('confirmed_source_messages', 'confirmed_index_bytes', 'confirmed_DATA_bytes',
                     'confirmed_event_bytes'):
            value = durability.get(name)
            if type(value) is not int or value < 0:
                raise EvidenceError('invalid_durability', name + ' must be a nonnegative integer', stage='durability')
            watermarks[name] = value
        counts = manifest.get('counts')
        if type(counts) is not dict:
            raise EvidenceError('invalid_durability', 'v2 counts object is missing', stage='durability')
        for name in ('rows', 'emitted_rows'):
            value = counts.get(name)
            if type(value) is not int or value < 0:
                raise EvidenceError('count_conflict', 'v2 counts.' + name + ' must be a nonnegative integer',
                                    stage='durability')
        if counts['emitted_rows'] > counts['rows']:
            raise EvidenceError('count_conflict', 'emitted_rows exceeds confirmed rows', stage='durability')
    index_count = watermarks['confirmed_source_messages'] if not legacy else None
    index_limit = watermarks['confirmed_index_bytes'] if not legacy else watermarks['index']
    data_limit = watermarks['confirmed_DATA_bytes'] if not legacy else watermarks['DATA']
    event_limit = watermarks['confirmed_event_bytes'] if not legacy else watermarks['event']
    index_raw, index_info = _read_confirmed(Path(source) / 'payloads.jsonl', index_limit, limits.index_bytes,
                                            'payload index', lines=True, legacy=legacy)
    data_info = _read_confirmed(Path(source) / 'payloads.bin', data_limit, limits.raw_bytes, 'DATA', legacy=legacy)[1]
    event_raw, event_info = _read_confirmed(Path(source) / 'events.jsonl', event_limit, limits.events_bytes,
                                            'event summary', lines=True, legacy=legacy)
    index = _parse_jsonl(index_raw, 'payload index', limits.summary_rows)
    original = _parse_jsonl(event_raw, 'event summary', limits.summary_rows)
    raw_total = _validate_index(index, limits)
    if not legacy:
        if len(index) != index_count:
            raise EvidenceError('count_conflict', 'confirmed_source_messages differs from confirmed index rows',
                                stage='durability')
        if raw_total != data_limit:
            raise EvidenceError('durability_out_of_bounds', 'Confirmed DATA bytes differ from index extents',
                                stage='durability')
        counts = manifest['counts']
        if len(original) != counts['rows']:
            raise EvidenceError('count_conflict', 'counts.rows differs from confirmed event rows', stage='durability')
    return {'schema': schema, 'index': index, 'original': original, 'raw_total': raw_total,
            'prefixes': {'payloads.jsonl': index_info, 'payloads.bin': data_info, 'events.jsonl': event_info},
            'durability': durability if not legacy else {'schema': 'legacy-v1', 'watermarks': 'not_recorded'}}


def _native(value, limits, depth=0):
    if depth > limits.depth:
        raise EvidenceError('budget_exceeded', 'Native value depth exceeded', stage='summarize')
    if value is None or type(value) in (bool, int):
        return value
    if type(value) is float:
        return value if math.isfinite(value) else repr(value)
    if type(value) is bytes:
        if len(value) > limits.string_bytes:
            raise EvidenceError('budget_exceeded', 'Native bytes budget exceeded', stage='summarize')
        return {'type': 'bytes', 'length': len(value), 'hex': value.hex()}
    if type(value) is str:
        if len(value.encode('utf-8')) > limits.string_bytes:
            raise EvidenceError('budget_exceeded', 'Native string budget exceeded', stage='summarize')
        return value
    if type(value) in (list, tuple):
        if len(value) > limits.object_items:
            raise EvidenceError('budget_exceeded', 'Native sequence budget exceeded', stage='summarize')
        return [_native(item, limits, depth + 1) for item in value]
    if type(value) is dict:
        if len(value) > limits.object_items:
            raise EvidenceError('budget_exceeded', 'Native mapping budget exceeded', stage='summarize')
        return {str(key)[:128]: _native(item, limits, depth + 1) for key, item in value.items()}
    return {'unsupported_type': type(value).__module__ + '.' + type(value).__qualname__}


def verify_offline_sdk():
    try:
        dist = importlib.metadata.distribution('pymobiledevice3')
    except importlib.metadata.PackageNotFoundError as exc:
        raise EvidenceError('sdk_missing', 'Pinned SDK is unavailable', stage='sdk') from exc
    path = Path(dist.locate_file('pymobiledevice3/services/dvt/instruments/activity_trace_tap.py'))
    if dist.version != SDK_VERSION or _sha_file(path) != SDK_ACTIVITY_SHA256:
        raise EvidenceError('unsupported_sdk', 'ActivityTrace SDK contract differs', stage='sdk')
    return {'version': dist.version, 'activity_trace_tap_sha256': SDK_ACTIVITY_SHA256,
            'provider': None, 'device_commands': False}


class _SDKReplayParser:
    def __init__(self, limits):
        self.limits = limits
        self.sdk = verify_offline_sdk()
        from pymobiledevice3.services.dvt.instruments.activity_trace_tap import ActivityTraceTap

        class BoundedList(list):
            def __init__(self, maximum, label):
                super().__init__()
                self.maximum = maximum
                self.label = label

            def append(self, value):
                if len(self) >= self.maximum:
                    raise EvidenceError('budget_exceeded', self.label + ' exceeded', stage='parse')
                values = value if type(value) in (list, tuple) else (value,)
                for item in values:
                    if type(item) is bytes and len(item) > limits.parser_string_bytes:
                        raise EvidenceError('budget_exceeded', 'Parser byte value budget exceeded', stage='parse',
                                            evidence={'value_bytes': len(item),
                                                      'limit': limits.parser_string_bytes})
                super().append(value)

        class ReplayTap(ActivityTraceTap):
            def __init__(self):
                super().__init__(None, enable_http_archive_logging=False)
                self.stack = BoundedList(limits.parser_stack, 'Parser stack')
                self.tables = BoundedList(limits.parser_tables, 'Parser table')
                self.native = {}

            def _handle_table_reset(self, word):
                super()._handle_table_reset(word)
                self.stack = BoundedList(limits.parser_stack, 'Parser stack')

            def _handle_end_row(self, word):
                table = self.tables[word & 0xFF]
                row = self.stack[-len(table.columns):]
                native = {}
                for name in ('process', 'thread'):
                    if name in table.columns:
                        index = table.columns.index(name)
                        if index < len(row):
                            native[name] = row[index]
                self.native = native
                return super()._handle_end_row(word)

        self.tap = ReplayTap()

    def feed(self, payload):
        if len(self.tap._carry) + len(payload) > self.limits.message_bytes:
            raise EvidenceError('budget_exceeded', 'Carry/message budget exceeded', stage='parse')
        self.tap._set_current_message(self.tap._carry + payload)
        self.tap._carry = b''
        for row in self.tap._parse():
            yield row, dict(self.tap.native)


def _row_signature(row, seq):
    value = {'message_seq': seq, 'process': getattr(row, 'process', None), 'thread': getattr(row, 'thread', None)}
    raw_time = getattr(row, 'time', None)
    value['raw_time'] = {'hex': raw_time.hex()} if type(raw_time) is bytes else None
    symbols = value['symbols'] = {}
    for name in ('message_type', 'event_type', 'name', 'subsystem', 'category'):
        if hasattr(row, name):
            symbols[name] = getattr(row, name)
    return value


def _original_signature(row):
    return {'message_seq': row.get('message_seq'), 'process': row.get('process'), 'thread': row.get('thread'),
            'raw_time': {'hex': row.get('raw_time', {}).get('hex')} if type(row.get('raw_time')) is dict else None,
            'symbols': row.get('symbols', {})}


def _record_kind(row):
    event_type = getattr(row, 'event_type', None)
    if event_type is None:
        return 'log', 'log'
    return {'Begin': 'signpost_begin', 'End': 'signpost_end', 'Event': 'signpost_event'}.get(
        event_type, 'signpost_unknown'), str(event_type)


def _target_class(row):
    return (getattr(row, 'subsystem', None), getattr(row, 'category', None), getattr(row, 'name', None)) in TARGET_GRAPHICS


def _queue_id_candidate(format_string, arguments):
    first = arguments[0] if len(arguments) > 0 and type(arguments[0]) is dict else {}
    value = first.get('value')
    observed = (type(format_string) is str and
                'surfaceID=%{public, name=surfaceID}#x' in format_string and type(value) is int)
    return {
        'field': 'surfaceID',
        'value': value if observed else None,
        'argument_index': 0 if observed else None,
        'status': 'observed' if observed else 'unknown',
        'basis': 'exact_named_format_field_and_decoded_argument' if observed else 'not_observed',
        'scope': 'this_build_queue_candidate_not_unique_drawable_or_imagequeue_identity',
    }


def _format_output(value, limits):
    if type(value) is not str:
        return None, {'status': 'missing'}
    raw = value.encode('utf-8')
    if len(raw) > limits.string_bytes:
        return {'status': 'omitted_output_string_budget', 'utf8_bytes': len(raw),
                'sha256': _sha_bytes(raw)}, {'status': 'omitted_output_string_budget', 'utf8_bytes': len(raw)}
    return value, {'status': 'observed', 'utf8_bytes': len(raw)}


def _message_arguments(arguments, limits):
    result = []
    for argument in arguments:
        if type(argument) is not dict:
            result.append(_native(argument, limits))
            continue
        item = {}
        for key, value in argument.items():
            if key == 'value' and type(value) is str and len(value.encode('utf-8')) > limits.string_bytes:
                raw = value.encode('utf-8')
                item.update(value=None, value_status='omitted_output_string_budget',
                            value_utf8_bytes=len(raw), value_sha256=_sha_bytes(raw))
            else:
                item[key] = _native(value, limits)
        result.append(item)
    return result


def _ledger_row(row, native, seq, ref, order, row_in_payload, mapping_ref, limits,
                derivation_origin='offline_reconstructed'):
    from pymobiledevice3.services.dvt.instruments.activity_trace_tap import decode_message_arguments
    if not is_dataclass(row):
        raise EvidenceError('parse_error', 'SDK row is not a dataclass', stage='summarize')
    kind, phase = _record_kind(row)
    raw_time = getattr(row, 'time', None)
    identifier = getattr(row, 'identifier', None)
    scope = getattr(row, 'scope', None)
    arguments = decode_message_arguments(getattr(row, 'message', None))
    if len(arguments) > limits.object_items:
        raise EvidenceError('budget_exceeded', 'Message argument budget exceeded', stage='summarize')
    format_string = getattr(row, 'format_string', None)
    format_observation, format_output = _format_output(format_string, limits)
    candidate = _queue_id_candidate(format_string if format_output['status'] == 'observed' else None, arguments)
    if type(format_string) is str and format_output['status'] != 'observed':
        candidate['basis'] = 'format_omitted_output_budget_not_used_for_attribution'
    result = {
        'schema': 'activity-target-graphics-ledger-v1',
        'row_order': order,
        'row_in_payload': row_in_payload,
        'payload_ref': {'seq': seq},
        'field_byte_offsets': 'unknown_whole_payload_reference_only_full_ref_in_report_table',
        'derivation_origin': derivation_origin,
        'emit_status': 'not_inferred_per_row',
        'record_kind': kind,
        'event_phase': phase,
        'business_phase': 'unknown',
        'presentation_status': 'unknown',
        'process': getattr(row, 'process', None),
        'thread': getattr(row, 'thread', None),
        'native_field_presence': {name: 'observed' if name in native else 'missing'
                                  for name in ('process', 'thread')},
        'native_process': _native(native.get('process'), limits),
        'native_thread': _native(native.get('thread'), limits),
        'process_instance': 'unknown',
        'pid_reuse': 'unknown',
        'render_owner': 'unknown',
        'target_pid_match_only': True,
        'raw_time': {'hex': raw_time.hex(), 'little_endian_value': int.from_bytes(raw_time, 'little')}
                    if type(raw_time) is bytes else None,
        'time_mapping_ref': mapping_ref,
        'clock_conversion': 'not_performed',
        'symbols': {name: getattr(row, name) for name in
                    ('message_type', 'event_type', 'subsystem', 'category', 'name') if hasattr(row, name)},
        'format_string_observation': format_observation,
        'format_string_output': format_output,
        'format_string_scope': 'this_build_observation_not_official_cross_version_ABI',
        'message_arguments': _message_arguments(arguments, limits),
        'queue_id_candidate': candidate,
        'signpost_identity': None,
        'app_fps': 'not_proven',
    }
    if type(identifier) is bytes or type(scope) is bytes:
        result['signpost_identity'] = {
            'identifier': _native(identifier, limits),
            'identifier_little_endian_value': int.from_bytes(identifier, 'little') if type(identifier) is bytes else None,
            'scope': _native(scope, limits),
            'scope_little_endian_value': int.from_bytes(scope, 'little') if type(scope) is bytes else None,
            'association_basis': 'exact_native_fields_only_not_drawable_object_proof',
        }
    return result


def associate_rows(ledger, limits=None):
    limits = limits or Limits()
    active = {}
    identities = {}
    queue_groups = {}
    samples = {'pairs': [], 'unmatched': [], 'conflicts': []}
    totals = {'pairs': 0, 'unmatched': 0, 'conflicts': 0}

    def append(kind, value):
        totals[kind] += 1
        if len(samples[kind]) < limits.association_samples:
            samples[kind].append(value)

    for row in ledger:
        candidate = row.get('queue_id_candidate') or {}
        if candidate.get('status') == 'observed':
            queue_key = (row['process'], candidate['value'])
            group = queue_groups.setdefault(queue_key, {
                'process': row['process'], 'surfaceID': candidate['value'], 'rows': [], 'row_count': 0,
                'scope': 'pid_field_and_surfaceID_candidate_only',
                'unique_drawable_or_imagequeue_identity': 'unknown',
                'process_instance': 'unknown', 'pid_reuse': 'unknown',
            })
            symbols = row['symbols']
            group['row_count'] += 1
            if len(group['rows']) < limits.queue_samples:
                group['rows'].append({
                    'row_order': row['row_order'], 'payload_seq': row['payload_ref']['seq'],
                    'record_kind': row['record_kind'], 'thread': row['thread'],
                    'class': '/'.join((symbols.get('category'), symbols.get('name'))),
                })
        identity = row.get('signpost_identity')
        if identity is None:
            continue
        key_base = (row['process'], identity['scope_little_endian_value'], identity['identifier_little_endian_value'])
        symbols = row['symbols']
        identity_value = (row['thread'], symbols.get('subsystem'), symbols.get('category'), symbols.get('name'))
        if key_base in identities and identities[key_base] != identity_value:
            append('conflicts', {'kind': 'signpost_identifier_reuse_not_business_object_conflict',
                                 'row_order': row['row_order'],
                                 'previous': list(identities[key_base]), 'observed': list(identity_value),
                                 'process_instance': 'unknown', 'pid_reuse': 'unknown'})
        else:
            identities[key_base] = identity_value
        key = key_base + identity_value
        if row['record_kind'] == 'signpost_begin':
            if key in active:
                append('conflicts', {'kind': 'begin_while_active', 'row_order': row['row_order'],
                                     'active_row_order': active[key]['row_order']})
                append('unmatched', {'kind': 'replaced_begin', 'row_order': active[key]['row_order']})
            active[key] = row
        elif row['record_kind'] == 'signpost_end':
            begin = active.pop(key, None)
            if begin is None:
                append('unmatched', {'kind': 'end_without_begin', 'row_order': row['row_order']})
                continue
            duration = None
            if begin.get('raw_time') and row.get('raw_time'):
                duration = row['raw_time']['little_endian_value'] - begin['raw_time']['little_endian_value']
            append('pairs', {'begin_row_order': begin['row_order'], 'end_row_order': row['row_order'],
                             'begin_payload_seq': begin['payload_ref']['seq'], 'end_payload_seq': row['payload_ref']['seq'],
                             'raw_duration_ticks': duration,
                             'association': 'exact_signpost_fields_only',
                             'drawable_identity': 'unknown', 'presented': 'unknown', 'discarded': 'unknown'})
    for row in active.values():
        append('unmatched', {'kind': 'begin_without_end_in_saved_prefix', 'row_order': row['row_order']})
    queue_candidates = list(queue_groups.values())
    for group in queue_candidates:
        group['omitted_rows'] = group['row_count'] - len(group['rows'])
    omitted = {kind: totals[kind] - len(samples[kind]) for kind in totals}
    return {'pairs': samples['pairs'], 'unmatched': samples['unmatched'], 'conflicts': samples['conflicts'],
            'queue_candidates': queue_candidates, 'counts': totals, 'omitted_samples': omitted,
            'sample_limit_per_kind': limits.association_samples, 'queue_sample_limit': limits.queue_samples,
            'queue_candidate_rows': sum(group['row_count'] for group in queue_candidates),
            'status': 'bounded_samples_with_exact_counts_not_render_object_or_presentation_proof',
            'process_instance': 'unknown', 'pid_reuse': 'unknown'}


class _CoreAnimationInventory:
    def __init__(self, limits):
        self.limits = limits
        self.symbols = {}
        self.rows = 0
        self.overflow_rows = 0
        self.candidate_rows = 0
        self.candidate_overflow_rows = 0
        self.candidates = []

    def observe(self, row, seq, ref, order, row_in_payload, origin):
        self.rows += 1
        category = getattr(row, 'category', None)
        name = getattr(row, 'name', None)
        phase = _record_kind(row)[1]
        key = (category, name, phase)
        item = self.symbols.get(key)
        if item is None:
            if len(self.symbols) >= self.limits.symbol_keys:
                self.overflow_rows += 1
                item = None
            else:
                item = self.symbols[key] = {'count': 0, 'samples': [], 'sample_overflow_rows': 0}
        if item is not None:
            item['count'] += 1
            if len(item['samples']) < self.limits.symbol_samples:
                item['samples'].append({'row_order': order, 'row_in_payload': row_in_payload,
                                        'payload_ref': {'seq': seq}, 'derivation_origin': origin})
            else:
                item['sample_overflow_rows'] += 1
        lexical_text = ' '.join(value for value in (category, name) if type(value) is str).lower()
        terms = [term for term in ('present', 'discard', 'drawable', 'imagequeue') if term in lexical_text]
        if _target_class(row) or not terms:
            return
        self.candidate_rows += 1
        if len(self.candidates) >= self.limits.candidate_observations:
            self.candidate_overflow_rows += 1
            return
        from pymobiledevice3.services.dvt.instruments.activity_trace_tap import decode_message_arguments
        arguments = decode_message_arguments(getattr(row, 'message', None))
        if len(arguments) > self.limits.object_items:
            raise EvidenceError('budget_exceeded', 'Message argument budget exceeded', stage='summarize')
        format_string = getattr(row, 'format_string', None)
        format_observation, format_output = _format_output(format_string, self.limits)
        candidate = _queue_id_candidate(format_string if format_output['status'] == 'observed' else None, arguments)
        observation = {
            'row_order': order, 'row_in_payload': row_in_payload, 'payload_ref': {'seq': seq},
            'derivation_origin': origin, 'lexical_terms': terms,
            'semantic_status': 'lexical_name_candidate_only_not_presented_or_discarded_proof',
            'presentation_status': 'unknown', 'process_instance': 'unknown',
            'field_observation_basis': 'decoded_format_and_arguments_with_whole_payload_reference',
            'format_string_observation': format_observation, 'format_string_output': format_output,
            'message_arguments': _message_arguments(arguments, self.limits),
            'queue_id_candidate': candidate, 'signpost_identity': None,
        }
        identifier, scope = getattr(row, 'identifier', None), getattr(row, 'scope', None)
        if type(identifier) is bytes or type(scope) is bytes:
            observation['signpost_identity'] = {
                'identifier': _native(identifier, self.limits),
                'identifier_little_endian_value': int.from_bytes(identifier, 'little') if type(identifier) is bytes else None,
                'scope': _native(scope, self.limits),
                'scope_little_endian_value': int.from_bytes(scope, 'little') if type(scope) is bytes else None,
                'association_basis': 'exact_native_fields_only_not_drawable_object_proof',
            }
        self.candidates.append(observation)

    def report(self):
        symbols = []
        for (category, name, phase), item in self.symbols.items():
            symbols.append({
                'category': _format_output(category, self.limits)[0],
                'name': _format_output(name, self.limits)[0],
                'event_phase': _format_output(phase, self.limits)[0],
                'count': item['count'], 'samples': item['samples'],
                'sample_overflow_rows': item['sample_overflow_rows'],
            })
        return {'subsystem': 'com.apple.coreanimation', 'target_pid_rows': self.rows,
                'key_fields': ['category', 'name', 'event_phase'], 'key_limit': self.limits.symbol_keys,
                'sample_limit_per_key': self.limits.symbol_samples, 'retained_keys': len(symbols),
                'overflow_rows_for_unretained_keys': self.overflow_rows, 'symbols': symbols,
                'lexical_candidate_terms': ['present', 'discard', 'drawable', 'imagequeue'],
                'lexical_candidate_rows_outside_target_ledger': self.candidate_rows,
                'candidate_observation_limit': self.limits.candidate_observations,
                'candidate_observation_overflow_rows': self.candidate_overflow_rows,
                'candidate_field_observations': self.candidates,
                'semantic_status': 'symbol_and_lexical_candidates_only_not_app_frame_proof'}


class _LedgerWriter:
    def __init__(self, output, limits):
        self.output = Path(output)
        self.output.mkdir(exist_ok=False)
        self.limits = limits
        self.path = self.output / 'target-graphics-ledger.jsonl'
        self.stream = self.path.open('xb')
        self.bytes = 0
        self.rows = 0
        self.digest = hashlib.sha256()
        self.refs = {}
        self.ref_bytes = 0
        self.report_bytes = 0

    def write(self, row, ref=None):
        if self.rows >= self.limits.ledger_rows:
            raise EvidenceError('budget_exceeded', 'Ledger row budget exceeded', stage='output')
        raw = _json_bytes(row)
        ledger_limit = self.limits.output_bytes - self.limits.report_reserve_bytes
        ref_cost = 0
        if ref is not None and ref['seq'] not in self.refs:
            ref_cost = len(_json_bytes(ref))
        ref_limit = self.limits.report_reserve_bytes - min(32768, self.limits.report_reserve_bytes // 2)
        if self.bytes + len(raw) > ledger_limit or (ref_cost and self.ref_bytes + ref_cost > ref_limit):
            raise EvidenceError('budget_exceeded', 'Ledger byte or payload reference budget exceeded', stage='output',
                                evidence={'ledger_bytes': self.bytes, 'ledger_row_bytes': len(raw),
                                          'ledger_byte_limit': ledger_limit, 'payload_ref_bytes': self.ref_bytes})
        self.stream.write(raw)
        self.stream.flush()
        self.digest.update(raw)
        self.bytes += len(raw)
        self.rows += 1
        if ref_cost:
            self.refs[ref['seq']] = ref
            self.ref_bytes += ref_cost

    def report(self, value, summary):
        raw = _json_bytes(value)
        selected = value
        if len(raw) > self.limits.report_reserve_bytes or self.bytes + len(raw) > self.limits.output_bytes:
            selected = summary
            raw = _json_bytes(selected)
        if len(raw) > self.limits.report_reserve_bytes or self.bytes + len(raw) > self.limits.output_bytes:
            raise EvidenceError('budget_exceeded', 'Mandatory summary byte budget exceeded', stage='output',
                                evidence={'summary_bytes': len(raw), 'ledger_bytes': self.bytes,
                                          'report_reserve_bytes': self.limits.report_reserve_bytes})
        with (self.output / 'report.json').open('xb') as stream:
            stream.write(raw)
            stream.flush()
        self.bytes += len(raw)
        self.report_bytes = len(raw)
        return selected

    def close(self):
        self.stream.close()


def _summary_report(report, writer):
    names = ('schema', 'status', 'capture_status', 'derivation_status', 'stop_reason', 'stop_position', 'scan',
             'error', 'offline_only', 'target', 'counts', 'original_summary_rows', 'event_comparison', 'ledger',
             'raw_bytes_indexed', 'input_contract', 'durability', 'physical_prefixes', 'source_counts', 'source_capture',
             'associations', 'attribution', 'source_sha256_before', 'source_sha256_after', 'source_files_unchanged',
             'output_budget', 'report_file_status')
    summary = {name: report[name] for name in names}
    associations = report['associations']
    summary['associations'] = {'counts': associations['counts'], 'omitted_samples': associations['omitted_samples'],
                               'queue_candidate_rows': associations['queue_candidate_rows'],
                               'queue_candidate_count': len(associations['queue_candidates']),
                               'detail_status': 'all_association_samples_omitted_by_report_budget',
                               'status': associations['status']}
    inventory = report['target_coreanimation_symbols']
    summary['target_coreanimation_symbols'] = {
        'subsystem': inventory['subsystem'], 'target_pid_rows': inventory['target_pid_rows'],
        'retained_keys': inventory['retained_keys'],
        'overflow_rows_for_unretained_keys': inventory['overflow_rows_for_unretained_keys'],
        'lexical_candidate_rows_outside_target_ledger': inventory['lexical_candidate_rows_outside_target_ledger'],
        'candidate_observation_overflow_rows': inventory['candidate_observation_overflow_rows'],
        'symbols': [{key: item[key] for key in ('category', 'name', 'event_phase', 'count', 'sample_overflow_rows')}
                    for item in inventory['symbols']],
        'candidate_field_observation_count_before_summary': len(inventory['candidate_field_observations']),
        'detail_status': 'samples_and_candidate_fields_omitted_by_report_budget',
        'semantic_status': inventory['semantic_status'],
    }
    summary['payload_refs'] = [writer.refs[seq] for seq in sorted(writer.refs)]
    summary['omitted_details'] = {
        'association_samples': associations['counts'],
        'candidate_field_observations_omitted': len(inventory['candidate_field_observations']),
        'inventory_sample_refs_omitted': sum(len(item['samples']) for item in inventory['symbols']),
        'optional_fields': ['time_mappings', 'sdk', 'synthetic_device_evidence'],
    }
    summary['report_detail_status'] = 'summary_only_report_byte_budget'
    return summary


def analyze(source, target_pid, output, *, limits=None, compare_events=True):
    limits = limits or Limits()
    source = Path(source)
    if type(target_pid) is not int or not 1 <= target_pid <= 2**31 - 1:
        raise ValueError('target_pid must be a positive int32')
    before = source_hashes(source)
    manifest = _load_json(source / 'manifest.json', limits.index_bytes, 'manifest')
    prepared = _prepare_source(source, manifest, limits)
    index, original, raw_total = prepared['index'], prepared['original'], prepared['raw_total']
    legacy = prepared['schema'] == 'legacy-v1'
    writer = _LedgerWriter(output, limits)
    inventory = _CoreAnimationInventory(limits)
    parser = None
    current_ref = None
    current_order = 0
    current_row_in_payload = 0
    counts = {'payloads': 0, 'rows': 0, 'target_rows': 0, 'target_graphics_rows': 0,
              'target_graphics_rows_observed': 0, 'target_graphics_by_class': {}, 'target_record_kinds': {},
              'raw_bplist_notices': 0, 'confirmed_summary_rows_compared': 0, 'offline_reconstructed_rows': 0}
    status = 'completed'
    stop_reason = None
    stop_position = None
    error = None
    try:
        parser = _SDKReplayParser(limits)
        with (source / 'payloads.bin').open('rb') as raw_stream:
            stopped = False
            for entry in index:
                if stopped:
                    break
                if entry['kind'] != 'data':
                    continue
                ref = current_ref = entry['raw_ref']
                payload = raw_stream.read(ref['length'])
                if len(payload) != ref['length']:
                    raise EvidenceError('truncated_payload', 'Physical payload is truncated', stage='read_payload')
                if _sha_bytes(payload) != ref['sha256']:
                    raise EvidenceError('payload_sha_mismatch', 'Physical payload SHA differs', stage='read_payload')
                counts['payloads'] += 1
                if payload.startswith(b'bplist'):
                    counts['raw_bplist_notices'] += 1
                    continue
                row_in_payload = 0
                for row, native in parser.feed(payload):
                    if counts['rows'] >= limits.scan_rows:
                        status = 'partial'
                        stop_reason = 'scan_row_budget'
                        stop_position = {'payload_seq': entry['seq'], 'row_in_payload': row_in_payload + 1,
                                         'raw_ref': ref, 'scanned_rows': counts['rows']}
                        stopped = True
                        break
                    counts['rows'] += 1
                    row_in_payload += 1
                    current_order, current_row_in_payload = counts['rows'], row_in_payload
                    position = counts['rows'] - 1
                    origin = 'comparison_disabled'
                    if compare_events and position < len(original):
                        if _row_signature(row, entry['seq']) != _original_signature(original[position]):
                            raise EvidenceError('replay_mismatch', 'Replay differs from confirmed event summary prefix',
                                                stage='compare')
                        origin = 'confirmed_summary_prefix'
                        counts['confirmed_summary_rows_compared'] += 1
                    elif compare_events:
                        origin = 'offline_reconstructed'
                        counts['offline_reconstructed_rows'] += 1
                    if getattr(row, 'process', None) == target_pid:
                        counts['target_rows'] += 1
                        if getattr(row, 'subsystem', None) == 'com.apple.coreanimation':
                            inventory.observe(row, entry['seq'], ref, counts['rows'], row_in_payload, origin)
                        if _target_class(row):
                            counts['target_graphics_rows_observed'] += 1
                            ledger = _ledger_row(row, native, entry['seq'], ref, counts['rows'], row_in_payload,
                                                 manifest.get('time_mappings') or None, limits, origin)
                            writer.write(ledger, ref)
                            counts['target_graphics_rows'] += 1
                            key = '/'.join((ledger['symbols'].get('category'), ledger['symbols'].get('name')))
                            counts['target_graphics_by_class'][key] = counts['target_graphics_by_class'].get(key, 0) + 1
                            kind = ledger['record_kind']
                            counts['target_record_kinds'][kind] = counts['target_record_kinds'].get(kind, 0) + 1
            if legacy and not stopped and raw_stream.read(1):
                raise EvidenceError('unindexed_payload_bytes', 'Physical payload contains unindexed trailing bytes',
                                    stage='read_payload')
        if not stopped and compare_events and counts['rows'] < len(original):
            raise EvidenceError('replay_mismatch', 'Confirmed event summary exceeds replayed raw rows', stage='compare')
    except BaseException as exc:
        output_budget = getattr(exc, 'stage', None) == 'output' and getattr(exc, 'code', None) == 'budget_exceeded'
        if output_budget:
            status = 'partial'
            stop_reason = 'ledger_row_budget' if 'Ledger row' in str(exc) else 'ledger_byte_budget'
            stop_position = {'payload_seq': current_ref['seq'], 'row_order': current_order,
                             'row_in_payload': current_row_in_payload, 'raw_ref': current_ref,
                             'scanned_rows': counts['rows']}
            error = None
        else:
            status = 'failed'
            stage = 'output' if isinstance(exc, OSError) else getattr(exc, 'stage', 'evidence')
            if isinstance(exc, OSError):
                stop_reason = 'output_io_error'
            error = {'code': getattr(exc, 'code', 'evidence_error'), 'type': type(exc).__name__,
                     'stage': stage, 'reason': str(exc)[:1024]}
            details = dict(getattr(exc, 'evidence', {}))
            if current_ref is not None:
                details.setdefault('raw_ref', current_ref)
            if details:
                error['evidence'] = details
    writer.close()
    counts['scanned_rows'] = counts['rows']
    ledger = _load_jsonl(writer.path, limits.output_bytes, 'derived ledger', limits.ledger_rows)
    associations = associate_rows(ledger, limits)
    inventory_report = inventory.report()
    after = source_hashes(source)
    capture_status = manifest.get('capture_status') if not legacy else manifest.get('status')
    derivation_status = manifest.get('derivation_status') if not legacy else 'not_recorded_legacy_v1'
    ledger_budget_stop = stop_reason in ('ledger_row_budget', 'ledger_byte_budget')
    report = {
        'schema': SCHEMA,
        'status': status,
        'capture_status': capture_status,
        'derivation_status': derivation_status,
        'stop_reason': stop_reason,
        'stop_position': stop_position,
        'scan': {'row_limit': limits.scan_rows, 'scanned_rows': counts['rows'],
                 'all_confirmed_index_processed': status == 'completed'},
        'error': error,
        'offline_only': True,
        'provider': None,
        'device_commands': False,
        'network_calls': False,
        'target': {'pid': target_pid, 'process_instance': 'unknown', 'pid_reuse': 'unknown'},
        'counts': counts,
        'original_summary_rows': len(original),
        'event_comparison': {'enabled': compare_events, 'confirmed_prefix_only': True,
                             'original_emitted_rows': manifest.get('counts', {}).get('emitted_rows') if not legacy else None},
        'ledger': {'rows_written': writer.rows, 'bytes': writer.bytes, 'sha256': writer.digest.hexdigest(),
                   'observed_target_graphics_rows': counts['target_graphics_rows_observed'],
                   'truncated_rows': counts['target_graphics_rows_observed'] - writer.rows,
                   'all_scanned_target_graphics_rows_written': not ledger_budget_stop,
                   'all_confirmed_input_target_graphics_rows_written': status == 'completed'},
        'output_budget': {'total_bytes': limits.output_bytes, 'report_reserve_bytes': limits.report_reserve_bytes,
                          'ledger_byte_limit': limits.output_bytes - limits.report_reserve_bytes,
                          'payload_ref_bytes_reserved': writer.ref_bytes},
        'target_coreanimation_symbols': inventory_report,
        'raw_bytes_indexed': raw_total,
        'input_contract': prepared['schema'],
        'durability': prepared['durability'],
        'physical_prefixes': prepared['prefixes'],
        'source_counts': manifest.get('counts'),
        'source_capture': {'status': manifest.get('status'), 'capture_status': capture_status,
                           'derivation_status': derivation_status, 'elapsed_s': manifest.get('elapsed_s'),
                           'loss_or_drop': manifest.get('loss_or_drop', 'unknown'),
                           'real_device_validation': manifest.get('real_device_validation'),
                           'received_messages': manifest.get('pipeline', {}).get('received_messages'),
                           'unconfirmed_received_messages': manifest.get('pipeline', {}).get(
                               'unconfirmed_received_messages'),
                           'original_error': manifest.get('error'),
                           'complete_window': capture_status == 'completed'},
        'time_mappings': manifest.get('time_mappings'),
        'time_mapping_identity': 'decoded_only_notice_or_explicit_raw_notice_never_synthetic',
        'associations': associations,
        'attribution': {'target_pid_graphics_records_observed': counts['target_graphics_rows'] > 0,
                        'target_process_instance': 'unknown', 'drawable_or_imagequeue_object_identity': 'unknown',
                        'presented_or_discarded': 'unknown', 'app_fps': 'not_proven', 'app_jank': 'not_proven'},
        'source_sha256_before': before,
        'source_sha256_after': after,
        'source_files_unchanged': before == after,
        'derived_output_bytes_before_report': writer.bytes,
        'sdk': parser.sdk if parser is not None else {'status': 'not_constructed'},
        'synthetic_device_evidence': manifest.get('real_device_validation') == 'synthetic_only',
        'report_detail_status': 'bounded_details',
        'report_file_status': 'written',
    }
    ref_by_seq = {entry['seq']: entry['raw_ref'] for entry in index if entry['kind'] == 'data'}
    used_refs = set(writer.refs)
    for item in inventory_report['symbols']:
        used_refs.update(sample['payload_ref']['seq'] for sample in item['samples'])
    used_refs.update(item['payload_ref']['seq'] for item in inventory_report['candidate_field_observations'])
    report['payload_refs'] = [ref_by_seq[seq] for seq in sorted(used_refs)]
    summary = _summary_report(report, writer)
    try:
        report = writer.report(report, summary)
    except (EvidenceError, OSError) as exc:
        report['status'] = 'failed'
        report['report_file_status'] = 'not_written_output_budget' if isinstance(exc, EvidenceError) else 'write_failed'
        report['report_detail_status'] = 'write_failed'
        report['summary_error'] = {'code': getattr(exc, 'code', 'output_io_error'), 'type': type(exc).__name__,
                                   'stage': getattr(exc, 'stage', 'output'), 'reason': str(exc)[:1024]}
        if report['error'] is None:
            report['error'] = report['summary_error']
    return report

"""Offline client/system image-queue observations; equal values never prove ownership."""
from collections import Counter
from dataclasses import dataclass
import hashlib
import json
import math
from pathlib import Path
import re

from perfcollectios import activity_frame_evidence as reader

SCHEMA = 'perfcollectios-frame-object-links-v1'
READER_SHA256 = '11f8145cccb4ba707992f7696a035439c7a22ae8c45d0ab0fd0bac46ee6f340e'
SAMPLE_SOURCE = 'docs-local/ios-display-field-samples-v2-20261102.json'
HISTORICAL_PRIVATE_HEADER = 'https://github.com/avaidyam/QuartzInternal/blob/master/CoreAnimationPrivate/CAImageQueue.h'
CLIENT_SYMBOLS = {
    ('com.apple.coreanimation', 'CAImageQueue', 'ImageQueueInsert'),
    ('com.apple.coreanimation', 'CAMetalLayer.Stalls', 'DrawableLifetime'),
    ('com.apple.coreanimation', 'CAMetalLayer', 'ClientDrawable'),
    ('com.apple.FramePacing', 'FrameStats', 'CAMetalLayerMetadata'),
}
SYSTEM_SYMBOLS = {
    ('com.apple.coreanimation', 'CAImageQueue', 'ImageQueueSample'),
    ('com.apple.coreanimation', 'IOMFBServer', 'FrameUpdate'),
}
TOKEN = re.compile(r'%\{([^}]+)\}(#(?:ll)?[xX]|(?:ll|l)?[duxX]|(?:\.\d+)?[fge]|c|@|\.\*P)(?![A-Za-z])')
NAME = re.compile(r'(?:^|,)\s*name=([A-Za-z][A-Za-z0-9_]*)\s*(?:,|$)')
FIELD_RULES = {
    'surfaceID': ('#x', 'u32'),
    'serverSamplingTime': ('f', 'float'),
    'updateSeed': ('#x', 'u32'),
    'queueGeneration': ('u', 'u32'),
    'sampleGeneration': ('u', 'u32'),
    'flags': ('#x', 'u32'),
    'time': ('f', 'float'),
    'timePresentCalled': ('llu', 'u64'),
    'targetTimestamp': ('llu', 'u64'),
    'targetSamplingTimestamp': ('llu', 'u64'),
    'targetPresentationTimestamp': ('llu', 'u64'),
    'preferredLatency': ('g', 'float'),
    'delay': ('f', 'float'),
    'name': ('@', 'string'),
    'Height': ('llu', 'u64'),
    'Width': ('llu', 'u64'),
    'PixelFormat': ('#llx', 'u64'),
    'args1': ('#llx', 'u64'),
    'args2': ('#llx', 'u64'),
    'base_mct': ('llu', 'u64'),
    **{f'sample{index}Surface': ('#x', 'u32') for index in range(3)},
    **{f'sample{index}State': ('c', 'state') for index in range(3)},
}
INTEGER_SDK_TYPES = {'uint64', 'uint64-hex-lowercase'}


class LinkError(Exception):
    def __init__(self, code, reason, *, stage='evidence', evidence=None):
        super().__init__(reason)
        self.code = code
        self.reason = reason
        self.stage = stage
        self.evidence = evidence or {}


@dataclass(frozen=True)
class Limits:
    scan_rows: int = 32768
    object_keys: int = 1024
    candidate_links: int = 4096
    samples_per_key: int = 16
    format_keys: int = 32
    format_bytes: int = 8192
    string_bytes: int = 1024
    integer_bits: int = 64
    state_bits: int = 8
    identifier_bytes: int = 32
    output_bytes: int = 8 * 1024**2
    report_reserve_bytes: int = 512 * 1024

    def __post_init__(self):
        bounds = {
            'scan_rows': 32768, 'object_keys': 1024, 'candidate_links': 4096, 'samples_per_key': 16,
            'format_keys': 32, 'format_bytes': 8192, 'string_bytes': 1024, 'identifier_bytes': 32,
            'output_bytes': 8 * 1024**2, 'report_reserve_bytes': 512 * 1024,
        }
        for name, maximum in bounds.items():
            value = getattr(self, name)
            if type(value) is not int or not 1 <= value <= maximum:
                raise ValueError(name + ' outside integer bounds')
        if self.integer_bits != 64 or self.state_bits != 8:
            raise ValueError('This reader supports independent 64-bit values and 8-bit state bytes only')
        if self.report_reserve_bytes > self.output_bytes:
            raise ValueError('report_reserve_bytes exceeds output_bytes')


def _json_bytes(value):
    return (json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(',', ':')) + '\n').encode('utf-8')


def _sha_bytes(value):
    return hashlib.sha256(value).hexdigest()


def _raw_bytes(value, limits):
    if type(value) is not bytes:
        return None
    if len(value) > limits.identifier_bytes:
        raise LinkError('budget_exceeded', 'Raw identifier/time byte budget exceeded', stage='summarize')
    result = {'length': len(value), 'hex': value.hex(), 'sha256': _sha_bytes(value)}
    if len(value) <= 8:
        result['little_endian_value'] = int.from_bytes(value, 'little')
    else:
        result['little_endian_value'] = None
        result['numeric_status'] = 'not_decoded_over_64_bits_or_unknown_structure'
    return result


def named_fields(format_string, arguments, limits=Limits()):
    if type(format_string) is not str or len(format_string.encode('utf-8')) > limits.format_bytes:
        return [], 'format_missing_or_over_budget'
    if type(arguments) is not list or len(arguments) > 64:
        return [], 'arguments_missing_or_over_budget'
    prefix = format_string.split('%{public, signpost.description:', 1)[0]
    tokens = list(TOKEN.finditer(prefix))
    if len(tokens) != len(arguments) or prefix.count('%{') != len(tokens):
        return [], 'unsupported_or_ambiguous_argument_layout'
    result = []
    for index, (token, argument) in enumerate(zip(tokens, arguments)):
        match = NAME.search(token[1])
        name = match[1] if match else None
        rule = FIELD_RULES.get(name)
        if rule is None:
            continue
        conversion = token[2]
        expected_conversion, domain = rule
        if conversion != expected_conversion:
            return [], 'unsupported_field_conversion'
        if type(argument) is not dict:
            return [], 'sdk_argument_not_object'
        sdk_type = argument.get('type')
        if sdk_type is None:
            return [], 'sdk_type_missing'
        if type(sdk_type) is not str:
            return [], 'sdk_type_unknown'
        value = argument.get('value')
        if domain in ('u32', 'u64', 'state'):
            if sdk_type not in INTEGER_SDK_TYPES:
                return [], 'integer_sdk_type_mismatch'
            status = {'u32': 'integer_type_or_32bit_bounds_mismatch',
                      'u64': 'integer_type_or_64bit_bounds_mismatch',
                      'state': 'state_byte_type_or_bounds_mismatch'}[domain]
            bits = {'u32': 32, 'u64': limits.integer_bits, 'state': limits.state_bits}[domain]
            if type(value) is not int or not 0 <= value < 2**bits:
                return [], status
        elif domain == 'float':
            if sdk_type != 'fixed-decimal' or type(value) is not float:
                return [], 'float_type_or_sdk_type_mismatch'
            if not math.isfinite(value):
                return [], 'nonfinite_named_float'
        else:
            if sdk_type != 'string' or type(value) is not str:
                return [], 'named_string_type_or_sdk_type_mismatch'
            if len(value.encode('utf-8')) > limits.string_bytes:
                return [], 'named_string_missing_or_over_budget'
        item = {'field': name, 'value': value, 'argument_index': index, 'conversion': conversion,
                'source': 'exact_observed_format_named_argument'}
        if domain == 'state':
            item.update(raw_state_byte=value, raw_state_char=chr(value),
                        definition='observed_raw_state_byte_only_no_versioned_presented_or_dropped_definition')
        result.append(item)
    return result, 'observed_exact_named_fields_only'


def _symbols(row):
    return {name: getattr(row, name, None) for name in ('subsystem', 'category', 'name', 'event_type')}


def _role(row, target_pid):
    symbols = _symbols(row)
    key = (symbols['subsystem'], symbols['category'], symbols['name'])
    if row.process == target_pid and key in CLIENT_SYMBOLS:
        return 'client'
    if row.process != target_pid and key in SYSTEM_SYMBOLS:
        return 'system'
    return None


def _sample(item, field=None):
    value = {key: item[key] for key in ('role', 'process', 'row_order', 'row_in_payload', 'payload_seq', 'raw_time')}
    value['symbols'] = item['symbols']
    value['identifier'] = item['identifier']
    if field is not None:
        value['field'] = field
    return value


class _Objects:
    def __init__(self, limits):
        self.limits = limits
        self.entries = {}
        self.overflow = Counter()
        self.identifiers = {}
        self.states = {}

    def _entry(self, table, key, overflow_name):
        entry = table.get(key)
        if entry is None:
            if len(table) >= self.limits.object_keys:
                self.overflow[overflow_name] += 1
                return None
            entry = table[key] = {'count': 0, 'samples': []}
        entry['count'] += 1
        return entry

    def _sample(self, entry, item, field, maximum=None):
        maximum = self.limits.samples_per_key if maximum is None else min(maximum, self.limits.samples_per_key)
        if len(entry['samples']) < maximum:
            entry['samples'].append(_sample(item, field))

    def observe(self, item):
        fields = {field['field']: field for field in item['fields']}
        surface = fields.get('surfaceID')
        identifier = item.get('identifier')
        if identifier is not None:
            key = (identifier['sha256'], identifier['length'], item['role'], item['process'],
                   item['symbols']['name'], surface['value'] if surface else None)
            entry = self._entry(self.identifiers, key, 'identifier_observations')
            if entry is not None:
                self._sample(entry, item, surface, maximum=2)
        for field in item['fields']:
            name, value = field['field'], field['value']
            if name == 'surfaceID' and item['role'] == 'client':
                entry = self._entry(self.entries, ('client', 0, name, value), 'object_observations')
                if entry is not None:
                    self._sample(entry, item, field)
            if item['role'] == 'system' and (name == 'surfaceID' or re.fullmatch(r'sample[0-2]Surface', name)):
                entry = self._entry(self.entries, ('system', item['process'], name, value), 'object_observations')
                if entry is not None:
                    self._sample(entry, item, field)
            if item['role'] == 'system' and re.fullmatch(r'sample[0-2]State', name):
                key = (item['process'], value)
                entry = self._entry(self.states, key, 'state_observations')
                if entry is not None:
                    self._sample(entry, item, field)

    def report(self):
        objects = []
        for (role, process, field, value), entry in self.entries.items():
            objects.append({'role': role, 'process': process if role == 'system' else None,
                            'field': field, 'value': value, 'count': entry['count'], 'samples': entry['samples'],
                            'namespace_status': 'same_named_number_observation_only'})
        identifiers = []
        for (sha, length, role, process, name, surface), entry in self.identifiers.items():
            samples = entry['samples'] if name == 'CAMetalLayerMetadata' else []
            identifiers.append({'identifier_sha256': sha, 'identifier_length': length, 'role': role,
                                'process': process, 'symbol': name, 'surfaceID': surface,
                                'count': entry['count'], 'samples': samples, 'link_samples': entry['samples'],
                                'omitted_samples': entry['count'] - len(samples),
                                'declaration': 'format_declares_shared_image_queue_id_encoding_unverified'
                                               if name == 'CAMetalLayerMetadata' else 'no_queue_declaration_from_name_alone',
                                'identity_status': 'raw_bytes_preserved_no_truncation_not_unique_drawable'})
        states = []
        for (process, value), entry in self.states.items():
            states.append({'process': process, 'raw_state_byte': value, 'raw_state_char': chr(value),
                           'count': entry['count'], 'samples': entry['samples'],
                           'presentation_meaning': 'unknown_no_applicable_versioned_definition'})
        return objects, identifiers, states


def _links(objects, identifiers, limits):
    clients = {(item['field'], item['value']): item for item in objects if item['role'] == 'client'}
    systems = [item for item in objects if item['role'] == 'system']
    links = []
    overflow = 0
    for system in systems:
        client = clients.get(('surfaceID', system['value']))
        if client is None:
            continue
        if len(links) >= limits.candidate_links:
            overflow += system['count']
            continue
        samples = []
        for index in range(min(limits.samples_per_key, len(client['samples']), len(system['samples']))):
            samples.append({'client': client['samples'][index], 'system': system['samples'][index],
                            'pairing_basis': 'bounded_examples_of_equal_number_not_temporal_or_object_pairing'})
        links.append({'field': 'surfaceID', 'value': system['value'], 'system_process': system['process'],
                      'system_field': system['field'], 'client_observations': client['count'],
                      'system_observations': system['count'], 'samples': samples,
                      'level': 1, 'status': 'equal_named_number_only',
                      'same_object_namespace_verified': False, 'queue_lifecycle_verified': False,
                      'target_app_bound': False, 'presentation_verified': False})
    identifier_groups = {}
    for item in identifiers:
        key = (item['identifier_sha256'], item['identifier_length'])
        group = identifier_groups.setdefault(key, {'identifier_sha256': key[0], 'identifier_length': key[1],
                                                   'processes': set(), 'observations': 0, 'samples': []})
        group['processes'].add(item['process'])
        group['observations'] += item['count']
        group['samples'].extend(item['link_samples'][:max(0, limits.samples_per_key - len(group['samples']))])
    identifier_links = []
    for group in identifier_groups.values():
        if len(group['processes']) > 1:
            identifier_links.append({'identifier_sha256': group['identifier_sha256'],
                                     'identifier_length': group['identifier_length'],
                                     'processes': sorted(group['processes']), 'observations': group['observations'],
                                     'samples': group['samples'][:limits.samples_per_key],
                                     'status': 'same_raw_signpost_identifier_only_not_queue_or_drawable_proof'})
    matched_client = {(link['value']) for link in links}
    client_unmatched = [{'field': field, 'value': value, 'observations': item['count']}
                        for (field, value), item in clients.items() if value not in matched_client]
    return links, identifier_links, client_unmatched, overflow


class _Writer:
    def __init__(self, output, limits):
        self.output = Path(output)
        self.output.mkdir(parents=True, exist_ok=False)
        self.limits = limits
        self.streams = {}
        self.stats = {}
        self.refs = {}
        self.ref_bytes = 0
        self.report_bytes = 0
        for role in ('client', 'system'):
            path = self.output / (role + '-ledger.jsonl')
            self.streams[role] = path.open('xb')
            self.stats[role] = {'path': path, 'rows': 0, 'bytes': 0, 'digest': hashlib.sha256()}

    def write(self, role, row, ref):
        raw = _json_bytes(row)
        stat = self.stats[role]
        ref_cost = len(_json_bytes(ref)) if ref['seq'] not in self.refs else 0
        ref_limit = self.limits.report_reserve_bytes - min(32768, self.limits.report_reserve_bytes // 2)
        if sum(item['bytes'] for item in self.stats.values()) + len(raw) > self.limits.output_bytes - self.limits.report_reserve_bytes or (
                ref_cost and self.ref_bytes + ref_cost > ref_limit):
            raise LinkError('budget_exceeded', 'Dual ledger or payload reference budget exceeded', stage='output')
        self.streams[role].write(raw)
        self.streams[role].flush()
        stat['digest'].update(raw)
        stat['rows'] += 1
        stat['bytes'] += len(raw)
        if ref_cost:
            self.refs[ref['seq']] = ref
            self.ref_bytes += ref_cost

    def close(self):
        for stream in self.streams.values():
            stream.close()

    def ledger_report(self):
        return {role: {'rows': stat['rows'], 'bytes': stat['bytes'], 'sha256': stat['digest'].hexdigest(),
                       'file': role + '-ledger.jsonl'} for role, stat in self.stats.items()}

    def report(self, report, summary):
        raw = _json_bytes(report)
        selected = report
        if len(raw) > self.limits.report_reserve_bytes or self.total + len(raw) > self.limits.output_bytes:
            selected = summary
            raw = _json_bytes(selected)
        if len(raw) > self.limits.report_reserve_bytes or self.total + len(raw) > self.limits.output_bytes:
            raise LinkError('budget_exceeded', 'Mandatory summary byte budget exceeded', stage='output')
        with (self.output / 'report.json').open('xb') as stream:
            stream.write(raw)
            stream.flush()
        self.report_bytes = len(raw)
        return selected

    @property
    def total(self):
        return sum(item['bytes'] for item in self.stats.values()) + self.report_bytes


def _summary(report, writer):
    names = ('schema', 'status', 'capture_status', 'derivation_status', 'stop_reason', 'stop_position', 'scan',
             'error', 'offline_only', 'target_pid', 'counts', 'omitted', 'ledgers', 'output_budget',
             'source_sha256_before', 'source_sha256_after', 'source_files_unchanged', 'association_level',
             'verified_app_object_edges', 'actual_presentation_verified', 'app_fps', 'app_jank', 'limitations',
             'report_file_status')
    result = {name: report[name] for name in names}
    result['payload_refs'] = [writer.refs[seq] for seq in sorted(writer.refs)]
    result['omitted_details'] = {'object_observations': report['counts']['object_observations'],
                                 'candidate_links': report['counts']['candidate_links'],
                                 'identifier_links': report['counts']['identifier_links'],
                                 'state_counts': report['state_counts'],
                                 'detail_status': 'samples_links_and_formats_omitted_by_report_budget'}
    result['report_detail_status'] = 'summary_only_report_byte_budget'
    return result


def analyze(source, target_pid, output, *, limits=None):
    limits = limits or Limits()
    if type(target_pid) is not int or not 1 <= target_pid <= 2**31 - 1:
        raise ValueError('target_pid must be a positive int32')
    source, output = Path(source).resolve(), Path(output).resolve()
    if output.exists() or output == source or source in output.parents:
        raise ValueError('Exclusive output outside input required')
    writer = _Writer(output, limits)
    objects = _Objects(limits)
    counts = Counter()
    omitted = Counter()
    formats = {}
    status, stop_reason, stop_position, error = 'completed', None, None, None
    before = after = None
    manifest = {}
    current_ref = None
    current_order = current_row_in_payload = 0
    try:
        if _sha_bytes(Path(reader.__file__).read_bytes()) != READER_SHA256:
            raise LinkError('unsupported_reader', 'Reviewed offline reader SHA differs', stage='reader')
        before = reader.source_hashes(source)
        manifest = reader._load_json(source / 'manifest.json', 1024**2, 'manifest')
        prepared = reader._prepare_source(source, manifest, reader.Limits())
        parser = reader._SDKReplayParser(reader.Limits())
        stopped = False
        with (source / 'payloads.bin').open('rb') as stream:
            for entry in prepared['index']:
                if stopped:
                    break
                if entry['kind'] != 'data':
                    continue
                ref = current_ref = entry['raw_ref']
                payload = stream.read(ref['length'])
                if len(payload) != ref['length'] or _sha_bytes(payload) != ref['sha256']:
                    raise LinkError('payload_sha_mismatch', 'Confirmed payload length or SHA differs', stage='read_payload')
                counts['payloads'] += 1
                if payload.startswith(b'bplist'):
                    continue
                row_in_payload = 0
                for row, native in parser.feed(payload):
                    if counts['rows'] >= limits.scan_rows:
                        status, stop_reason = 'partial', 'scan_row_budget'
                        stop_position = {'payload_seq': entry['seq'], 'row_in_payload': row_in_payload + 1,
                                         'raw_ref': ref, 'scanned_rows': counts['rows']}
                        stopped = True
                        break
                    counts['rows'] += 1
                    row_in_payload += 1
                    current_order, current_row_in_payload = counts['rows'], row_in_payload
                    role = _role(row, target_pid)
                    if role is None:
                        continue
                    counts[role + '_rows'] += 1
                    from pymobiledevice3.services.dvt.instruments.activity_trace_tap import decode_message_arguments
                    arguments = decode_message_arguments(getattr(row, 'message', None))
                    format_string = getattr(row, 'format_string', None)
                    fields, field_status = named_fields(format_string, arguments, limits)
                    counts[role + '_' + field_status] += 1
                    format_sha = _sha_bytes(format_string.encode('utf-8')) if type(format_string) is str else None
                    if type(format_string) is str:
                        if format_sha not in formats and len(formats) < limits.format_keys:
                            formats[format_sha] = {'sha256': format_sha, 'utf8_bytes': len(format_string.encode('utf-8')),
                                                   'format': format_string, 'symbols': _symbols(row),
                                                   'source': SAMPLE_SOURCE,
                                                   'applicability': 'observed_private_format_on_this_build_only'}
                        elif format_sha not in formats:
                            omitted['format_keys'] += 1
                    item = {'role': role, 'process': row.process, 'row_order': counts['rows'],
                            'row_in_payload': row_in_payload, 'payload_seq': entry['seq'], 'symbols': _symbols(row),
                            'native_field_presence': {name: 'observed' if name in native else 'missing'
                                                      for name in ('process', 'thread')},
                            'raw_time': _raw_bytes(getattr(row, 'time', None), limits),
                            'identifier': _raw_bytes(getattr(row, 'identifier', None), limits),
                            'scope': _raw_bytes(getattr(row, 'scope', None), limits),
                            'format_sha256': format_sha, 'field_status': field_status, 'fields': fields,
                            'process_instance': 'unknown', 'pid_reuse': 'unknown',
                            'presentation_status': 'unknown'}
                    writer.write(role, item, ref)
                    objects.observe(item)
                    for field in fields:
                        if field['field'] in ('queueGeneration', 'sampleGeneration', 'updateSeed'):
                            key = role + '_' + field['field']
                            counts[key] += 1
                        if field['field'].endswith('State'):
                            counts['state_' + str(field['value'])] += 1
            if stopped:
                pass
        after = reader.source_hashes(source)
        if before != after:
            raise LinkError('source_changed', 'Source SHA changed during offline analysis', stage='read')
    except BaseException as exc:
        output_budget = getattr(exc, 'stage', None) == 'output' and getattr(exc, 'code', None) == 'budget_exceeded'
        if output_budget:
            status, stop_reason = 'partial', 'ledger_byte_budget'
            stop_position = {'payload_seq': current_ref['seq'], 'row_order': current_order,
                             'row_in_payload': current_row_in_payload, 'raw_ref': current_ref,
                             'scanned_rows': counts['rows']}
        else:
            status = 'failed'
            if stop_reason is None:
                stop_reason = 'output_io_error' if isinstance(exc, OSError) else None
            error = {'code': getattr(exc, 'code', 'evidence_error'), 'type': type(exc).__name__,
                     'stage': getattr(exc, 'stage', 'evidence'), 'reason': str(exc)[:1024],
                     'evidence': getattr(exc, 'evidence', {})}
        if after is None and before is not None:
            after = reader.source_hashes(source)
    writer.close()
    object_rows, identifier_rows, state_rows = objects.report()
    links, identifier_links, client_unmatched, link_overflow = _links(object_rows, identifier_rows, limits)
    for item in identifier_rows:
        item.pop('link_samples')
    omitted.update(objects.overflow)
    omitted['candidate_link_observations'] += link_overflow
    counts['object_observations'] = sum(item['count'] for item in object_rows)
    counts['object_keys'] = len(object_rows)
    counts['candidate_links'] = len(links)
    counts['candidate_link_system_observations'] = sum(item['system_observations'] for item in links)
    counts['identifier_links'] = len(identifier_links)
    state_counts = {str(item['raw_state_byte']): item['count'] for item in state_rows}
    ledger_report = writer.ledger_report()
    for role, item in ledger_report.items():
        item['observed_rows'] = counts[role + '_rows']
        item['truncated_rows'] = item['observed_rows'] - item['rows']
        item['all_scanned_rows_written'] = stop_reason != 'ledger_byte_budget'
        item['all_confirmed_input_rows_written'] = status == 'completed'
    report = {
        'schema': SCHEMA, 'status': status,
        'capture_status': manifest.get('capture_status', manifest.get('status')),
        'derivation_status': manifest.get('derivation_status', 'unknown'),
        'stop_reason': stop_reason, 'stop_position': stop_position,
        'scan': {'row_limit': limits.scan_rows, 'scanned_rows': counts['rows'],
                 'all_confirmed_index_processed': status == 'completed'},
        'error': error, 'offline_only': True, 'device_commands': False, 'network_calls': False,
        'target_pid': target_pid, 'target_process_instance': 'unknown', 'pid_reuse': 'unknown',
        'counts': dict(counts), 'omitted': dict(omitted), 'ledgers': ledger_report,
        'output_budget': {'total_bytes': limits.output_bytes, 'report_reserve_bytes': limits.report_reserve_bytes,
                          'ledger_byte_limit': limits.output_bytes - limits.report_reserve_bytes,
                          'payload_ref_bytes_reserved': writer.ref_bytes},
        'formats': list(formats.values()), 'object_observations': object_rows,
        'candidate_links': links, 'identifier_observations': identifier_rows,
        'identifier_links': identifier_links, 'client_surface_values_without_system_match': client_unmatched,
        'system_state_observations': state_rows, 'state_counts': state_counts,
        'generation_bridge': {'fields': ['sampleGeneration', 'queueGeneration', 'updateSeed'],
                              'status': 'observed_but_no_versioned_defined_bridge',
                              'used_for_automatic_attribution': False},
        'association_level': {'maximum_supported': 1 if links else 0,
                              'level_1': 'equal_named_number_observation',
                              'level_2_same_namespace': 'not_proven',
                              'level_3_queue_generation_lifecycle': 'not_proven',
                              'level_4_target_app_binding': 'not_proven'},
        'verified_app_object_edges': 0, 'actual_presentation_verified': False,
        'app_fps': 'not_proven', 'app_jank': 'not_proven', 'discard': 'not_proven',
        'source_window': {'capture_status': manifest.get('capture_status', manifest.get('status')),
                          'elapsed_s': manifest.get('elapsed_s'), 'loss_or_drop': manifest.get('loss_or_drop', 'unknown'),
                          'coverage': 'complete_confirmed_prefix' if status == 'completed' else 'partial_or_failed'},
        'definition_sources': {'primary': 'complete formats and decoded arguments observed in this confirmed input',
                               'sample_catalog': SAMPLE_SOURCE,
                               'historical_private_header': HISTORICAL_PRIVATE_HEADER,
                               'header_limitations': 'unofficial historical header; no applicable sample-state byte definition',
                               'state_117_100': 'raw u/d characters only; presented/dropped meanings unknown'},
        'source_sha256_before': before, 'source_sha256_after': after,
        'source_files_unchanged': before is not None and before == after,
        'limitations': ['PID and surface values may be reused; process instance and surface lifetime are unknown',
                        'Equal numbers across processes do not prove namespace, queue identity, ownership, or App binding',
                        'Multiple surfaces/queues and mismatched generations remain unbound without explicit definitions',
                        'Raw signpost identifiers are preserved by length/hash; 9-byte values are never truncated to uint64',
                        'No sample state byte is presented/dropped evidence without a version-applicable definition',
                        'Complete scan covers the confirmed saved prefix only; remote loss and cleanup remain unknown'],
        'reviewed_reader_sha256': READER_SHA256, 'reviewed_sdk': reader.verify_offline_sdk(),
        'report_detail_status': 'bounded_details', 'report_file_status': 'written',
    }
    report['payload_refs'] = [writer.refs[seq] for seq in sorted(writer.refs)]
    summary = _summary(report, writer)
    try:
        return writer.report(report, summary)
    except (LinkError, OSError) as exc:
        report['status'] = 'failed'
        report['report_file_status'] = 'not_written_output_budget' if isinstance(exc, LinkError) else 'write_failed'
        report['report_detail_status'] = 'write_failed'
        report['summary_error'] = {'code': getattr(exc, 'code', 'output_io_error'), 'type': type(exc).__name__,
                                   'stage': getattr(exc, 'stage', 'output'), 'reason': str(exc)[:1024]}
        if report['error'] is None:
            report['error'] = report['summary_error']
        return report

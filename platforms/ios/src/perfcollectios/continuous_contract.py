"""Public request validation for the versioned, not-yet-enabled iOS long session.

No device access, capture registration, or implicit storage/throughput promises.
The iOS implementation consumes the same frozen request contract.
"""
from copy import deepcopy
import math
import re

PROFILE = 'continuous_metrics_v1'
SAFE_INTEGER = 2**53 - 1
SOURCES = ('app_frames', 'sysmon', 'network', 'graphics')
PHASES = ('startup_timeout_s', 'stop_grace_s', 'derive_grace_s',
          'finalize_grace_s', 'parent_reap_grace_s')
STORAGE = ('max_archive_bytes', 'max_data_bytes', 'min_free_bytes',
           'finalization_reserve_bytes', 'segment_max_data_bytes',
           'segment_max_messages', 'segment_target_duration_s', 'max_segments')
LIMITS = ('max_source_messages', 'max_wire_bytes', 'max_wire_fragments',
          'max_selected_rows', 'max_native_event_rows', 'max_windows', 'max_points')
FRESHNESS = ('warn_observation_to_ack_s', 'max_observation_to_ack_s',
             'max_oldest_pending_age_s', 'max_backlog_data_bytes', 'violation_grace_s')


def _fields(value, fields, name):
    if type(value) is not dict or set(value) != set(fields):
        raise ValueError(name + ': missing or unknown fields')


def _integer(value, name):
    if type(value) is not int or not 0 < value <= SAFE_INTEGER:
        raise ValueError(name + ': expected positive JSON-safe integer')


def validate_request(request):
    """Reject ambiguous limits before opening a device; return an owned copy."""
    _fields(request, ('profile', 'continuous'), 'request')
    if request['profile'] != PROFILE:
        raise ValueError('unsupported continuous profile')
    config = request['continuous']
    _fields(config, ('schema_version', 'run_id', 'mode', 'duration_s', *PHASES,
                     'storage', 'limits', 'freshness', 'sources'), 'continuous')
    if type(config['schema_version']) is not int or config['schema_version'] != 1:
        raise ValueError('unsupported continuous schema')
    run_id = config['run_id']
    if (not isinstance(run_id, str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._-]{0,95}', run_id)
            or '..' in run_id):
        raise ValueError('invalid run_id')
    if config['mode'] not in ('capture', 'receive_diagnostic'):
        raise ValueError('invalid capture mode')
    for name in ('duration_s', *PHASES):
        _integer(config[name], name)
    for section, fields in (('storage', STORAGE), ('limits', LIMITS)):
        _fields(config[section], fields, section)
        for name in fields:
            _integer(config[section][name], section + '.' + name)
    storage, limits = config['storage'], config['limits']
    if storage['max_data_bytes'] + storage['finalization_reserve_bytes'] >= storage['max_archive_bytes']:
        raise ValueError('archive must also budget derived evidence and finalization')
    if storage['segment_max_data_bytes'] > storage['max_data_bytes']:
        raise ValueError('segment exceeds session DATA budget')
    if storage['segment_max_messages'] > limits['max_source_messages']:
        raise ValueError('segment exceeds session message budget')
    if storage['segment_max_data_bytes'] * storage['max_segments'] < storage['max_data_bytes']:
        raise ValueError('segment count cannot hold planned DATA budget')
    if storage['segment_max_messages'] * storage['max_segments'] < limits['max_source_messages']:
        raise ValueError('segment count cannot hold planned message budget')
    if limits['max_wire_bytes'] < storage['max_data_bytes']:
        raise ValueError('wire budget cannot be smaller than DATA budget')
    if limits['max_points'] < limits['max_windows']:
        raise ValueError('point budget cannot be smaller than frame window budget')
    # Current core C selected_rows is an unsigned 32-bit field.
    if limits['max_selected_rows'] > 2**32 - 1:
        raise ValueError('selected-row budget exceeds native field width')
    _fields(config['freshness'], FRESHNESS, 'freshness')
    fresh = config['freshness']
    for name in FRESHNESS:
        value = fresh[name]
        if name == 'max_backlog_data_bytes':
            _integer(value, name)
        elif type(value) not in (int, float) or not 0 < value <= SAFE_INTEGER or not math.isfinite(value):
            raise ValueError(name + ': expected finite positive duration')
    if fresh['warn_observation_to_ack_s'] > fresh['max_observation_to_ack_s']:
        raise ValueError('freshness warning exceeds hard deadline')
    if fresh['max_backlog_data_bytes'] > storage['max_data_bytes']:
        raise ValueError('backlog exceeds DATA budget')
    _fields(config['sources'], SOURCES, 'sources')
    for source, policy in config['sources'].items():
        _fields(policy, ('enabled', 'required', 'interval_ms'), source)
        if type(policy['enabled']) is not bool or type(policy['required']) is not bool:
            raise ValueError(source + ': enabled/required must be boolean')
        if policy['required'] and not policy['enabled']:
            raise ValueError(source + ': required source is disabled')
        if source in ('app_frames', 'sysmon') and not (policy['enabled'] and policy['required']):
            raise ValueError(source + ': required for the multi-metric long session')
        if source == 'app_frames':
            if policy['interval_ms'] is not None:
                raise ValueError('app_frames is event-driven')
        else:
            _integer(policy['interval_ms'], source + '.interval_ms')
            if policy['interval_ms'] > 60_000:
                raise ValueError(source + ': interval exceeds one minute')
    parent = config['duration_s'] + sum(config[name] for name in PHASES)
    if parent > SAFE_INTEGER:
        raise ValueError('parent deadline exceeds JSON-safe range')
    return deepcopy(request)


def parent_deadline_seconds(request):
    """Whole capture-worker deadline, not the separate target-preparation phase."""
    config = validate_request(request)['continuous']
    return config['duration_s'] + sum(config[name] for name in PHASES)

"""Read-only RenderService observations for named WeChat game surfaces."""
from __future__ import annotations

import re
import time

_GAME_SURFACE = r'wagame-[A-Za-z0-9_.-]{1,180}Surface'
_SURFACE_NAME = re.compile(_GAME_SURFACE)
_SURFACE_ROW = re.compile(r'\s*surface \[(' + _GAME_SURFACE + r')\]\s+'
                          r'NodeId\[([0-9]{1,20})\]\s+LayerId\[([0-9]{1,20})\]\s*:\s*')
_GAME_HEADER = re.compile(r'^[ \t]*surface\s*\[[ \t]*wagame-', re.M | re.I)
_VISIBLE_NUM = re.compile(r'\bvisibleNum\s*=\s*([0-9]{1,10})(?=\s*(?:,|$))')
_PAIR = re.compile(r'([0-9]{1,20})[ \t]*:[ \t]*([0-9]{1,20})')
_LINK_INTERRUPTED = re.compile(
    r'^[ \t]*(?:\[(?:fail|error)\][ \t]*)?(?:device disconnected|target is disconnected)\b',
    re.I | re.M)


def validate_game_surface_name(name):
    if not isinstance(name, str) or _SURFACE_NAME.fullmatch(name) is None:
        raise ValueError('expected the complete wagame surface name observed by RenderService')


def _surface_layers(stdout):
    layers = []
    lines = stdout.splitlines()
    for index, line in enumerate(lines):
        match = _SURFACE_ROW.fullmatch(line)
        if not match:
            continue
        details = lines[index + 1] if index + 1 < len(lines) else ''
        counts = _VISIBLE_NUM.findall(details)
        visible_num = int(counts[0]) if len(counts) == 1 else None
        layers.append({'name': match[1], 'node_id': int(match[2]), 'layer_id': int(match[3]),
                       'visible_num': visible_num, 'visible': None if visible_num is None else visible_num > 0})
    return layers


def _surface_queue(stdout, layer):
    """Read identity and explicit producer only inside this layer's BufferQueue block."""
    section = False
    queues = []
    for line in stdout.splitlines():
        if re.match(r'^\s*(?:surface \[|-----)', line):
            if section:
                break
            header = _SURFACE_ROW.fullmatch(line)
            if header and (header[1], int(header[2]), int(header[3])) == (
                    layer['name'], layer['node_id'], layer['layer_id']):
                section = True
            continue
        if section:
            queues.append(line)
    starts = [i for i, line in enumerate(queues) if re.match(r'^\s*BufferQueue\s*:', line)]
    if len(starts) != 1:
        return None, None, 'queue_not_reported' if not starts else 'ambiguous_queue'
    start = starts[0]
    metadata = queues[start].split(':', 1)[1].strip()
    if not metadata:
        start += 1
        metadata = queues[start].strip() if start < len(queues) else ''
    if not re.match(r'^default-size\s*=', metadata):
        return None, None, 'queue_not_reported'
    ids = re.findall(r'(?:^|,[ \t]*)uniqueId\s*=\s*([0-9]{1,20})(?=\s*(?:,|$))', metadata)
    if len(ids) != 1 or int(ids[0]) <= 0:
        return None, None, 'queue_not_reported'
    # Future firmware may put producerPid in the queue properties or on its next field line.
    fields = [metadata]
    for line in queues[start + 1:]:
        item = re.fullmatch(r'\s*producerPid\s*[:=]\s*[0-9]{1,10}\s*,?\s*', line)
        if not item:
            break
        fields.append(line)
    pids = re.findall(r'(?:^|,[ \t]*)[ \t]*producerPid\s*[:=]\s*([0-9]{1,10})(?=\s*(?:,|$))', '\n'.join(fields), re.M)
    if len(pids) > 1:
        return ids[0], None, 'ambiguous_producer'
    pid = int(pids[0]) if pids else 0
    return ids[0], pid or None, None if pid else 'not_reported'


def _timestamp_pairs(stdout, name):
    """Accept only contiguous numeric records owned by an exact section heading."""
    heading = f'surface [{name}]:'
    sections = 0
    active = False
    pairs = {}
    raw_pairs = []
    clean_end = stdout.endswith(('\n', '\r'))
    for raw_line in stdout.splitlines():
        line = raw_line.strip()
        if active:
            pair = _PAIR.fullmatch(line)
            if pair:
                item = (int(pair[1]), int(pair[2]))
                pairs.setdefault(item)
                raw_pairs.append(item)
                continue
            active = False
            if line and not (line.startswith('surface [') or line.startswith('-----')):
                clean_end = False
        if line == heading:
            sections += 1
            active = True
    unique = sections == 1
    return bool(sections), [list(pair) for pair in pairs], raw_pairs if unique else None, (
        unique and bool(raw_pairs) and clean_end)


def _boundary(previous, connect_key, layer):
    if previous is None:
        return 'initial'
    before = previous.get('layer')
    if previous.get('connect_key') != connect_key or previous.get('status') != 'observed' or not before:
        return 'observation_gap'
    if any(before.get(key) != layer[key] for key in ('name', 'node_id', 'layer_id')):
        return 'layer_changed'
    return 'same_observed_layer'


def _query(client_method, connect_key, args, *, stop_event, deadline_s, durations, phase):
    options = {'stop_event': stop_event}
    if deadline_s is not None:
        remaining = deadline_s - time.monotonic()
        if remaining <= 0:
            return None
        options['timeout_s'] = min(3, remaining)
    started_ns = time.monotonic_ns()
    try:
        return client_method(connect_key, *args, **options)
    finally:
        durations[phase] = time.monotonic_ns() - started_ns


def _read_timestamps(client, connect_key, layer_name, *, stop_event, deadline_s, durations):
    timing = _query(client.render_service_surface_timing, connect_key, (layer_name,), stop_event=stop_event,
                    deadline_s=deadline_s, durations=durations, phase='timestamps')
    if stop_event is not None and stop_event.is_set():
        return {'status': 'cancelled'}
    if timing is None:
        return {'status': 'recheck_deadline_elapsed'}
    if _LINK_INTERRUPTED.match(timing.stdout) or _LINK_INTERRUPTED.search(timing.stderr):
        return {'status': 'render_link_interrupted'}
    if not timing.ok:
        return {'status': 'timing_query_failed'}
    found, pairs, frame_records, complete = _timestamp_pairs(timing.stdout, layer_name)
    status = ('ambiguous_layer_section' if pairs and frame_records is None else
              'observed' if pairs else 'no_timestamp_pairs' if found else 'layer_section_missing')
    return {'timestamp_pairs': pairs, 'read_host_monotonic_ns': timing.received_host_monotonic_ns,
            'frame_records': frame_records, 'frame_records_complete': complete, 'status': status}


def read_wagame_surface_timestamps(client, connect_key, layer_name, *, stop_event, deadline_s):
    """Read a previously observed exact name; this provides no fresh layer or queue identity."""
    if not isinstance(connect_key, str) or not connect_key or deadline_s is None:
        raise ValueError('explicit HDC connect key and deadline required')
    validate_game_surface_name(layer_name)
    durations = {'enumeration': None, 'timestamps': None}
    if stop_event is not None and stop_event.is_set():
        return {'status': 'cancelled', 'command_durations_ns': durations}
    result = _read_timestamps(client, connect_key, layer_name, stop_event=stop_event,
                              deadline_s=deadline_s, durations=durations)
    return {**result, 'command_durations_ns': durations}


def observe_wagame_surface(client, connect_key, *, layer_name=None, previous=None, stop_event=None, deadline_s=None):
    """Enumerate once, then query at most one unambiguous name from this enumeration."""
    if not isinstance(connect_key, str) or not connect_key:
        raise ValueError('explicit HDC connect key required')
    if layer_name is not None:
        validate_game_surface_name(layer_name)
    result = {'connect_key': connect_key, 'status': 'cancelled', 'layers': [],
              'read_host_monotonic_ns': None,
              'layer': None, 'boundary': None, 'timestamp_pairs': [],
              'command_durations_ns': {'enumeration': None, 'timestamps': None},
              'timestamp_semantics': 'unverified'}
    if stop_event is not None and stop_event.is_set():
        return result

    durations = result['command_durations_ns']
    surfaces = _query(client.render_service_surfaces, connect_key, (), stop_event=stop_event,
                      deadline_s=deadline_s, durations=durations, phase='enumeration')
    if stop_event is not None and stop_event.is_set():
        return result
    if surfaces is None:
        return {**result, 'status': 'recheck_deadline_elapsed'}
    if _LINK_INTERRUPTED.match(surfaces.stdout) or _LINK_INTERRUPTED.search(surfaces.stderr):
        return {**result, 'status': 'render_link_interrupted'}
    if not surfaces.ok:
        return {**result, 'status': 'surface_query_failed'}

    layers = _surface_layers(surfaces.stdout)
    result['layers'] = layers
    visible = [layer for layer in layers if layer['visible'] is True]
    result['enumeration'] = {
        'empty_output': not surfaces.stdout.strip(),
        'game_headers': sum(1 for _ in _GAME_HEADER.finditer(surfaces.stdout)),
        'parsed_game_layers': len(layers), 'visible_game_layers': len(visible),
        'unknown_visibility_layers': sum(layer['visible'] is None for layer in layers),
    }
    if layer_name is None:
        if len(visible) != 1:
            return {**result, 'status': 'surface_selection_required' if layers else 'no_game_surface'}
        layer_name = visible[0]['name']
    candidates = [layer for layer in layers if layer['name'] == layer_name]
    if not candidates:
        return {**result, 'status': 'layer_not_observed'}
    if len(candidates) != 1:
        return {**result, 'status': 'ambiguous_layer'}
    layer = candidates[0]
    queue, producer, reason = _surface_queue(surfaces.stdout, layer)
    layer.update(submitter_pid=producer, submitter_name=None, submitter_reason=reason or 'name_not_checked')
    if layer['visible'] is not True:
        return {**result, 'status': 'layer_not_visible' if layer['visible'] is False
                else 'layer_visibility_unknown'}
    if stop_event is not None and stop_event.is_set():
        return result
    result.update(layer=layer, boundary=_boundary(previous, connect_key, layer), buffer_queue_id=queue)
    return {**result, **_read_timestamps(client, connect_key, layer_name, stop_event=stop_event,
                                       deadline_s=deadline_s, durations=durations)}

"""Read-only RenderService observations for named WeChat game surfaces."""
from __future__ import annotations

import re

_GAME_SURFACE = r'wagame-[A-Za-z0-9_.-]{1,180}Surface'
_SURFACE_NAME = re.compile(_GAME_SURFACE)
_SURFACE_ROW = re.compile(r'\s*surface \[(' + _GAME_SURFACE + r')\]\s+'
                          r'NodeId\[([0-9]{1,20})\]\s+LayerId\[([0-9]{1,20})\]\s*:\s*')
_VISIBLE_NUM = re.compile(r'\bvisibleNum\s*=\s*([0-9]{1,10})(?=\s*(?:,|$))')
_PAIR = re.compile(r'([0-9]{1,20})[ \t]*:[ \t]*([0-9]{1,20})')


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


def _timestamp_pairs(stdout, name):
    """Accept only contiguous numeric records owned by an exact section heading."""
    heading = f'surface [{name}]:'
    found = active = False
    pairs = {}
    for raw_line in stdout.splitlines():
        line = raw_line.strip()
        if active:
            pair = _PAIR.fullmatch(line)
            if pair:
                pairs.setdefault((int(pair[1]), int(pair[2])))
                continue
            active = False
        if line == heading:
            found = active = True
    return found, [list(pair) for pair in pairs]


def _boundary(previous, connect_key, layer):
    if previous is None:
        return 'initial'
    before = previous.get('layer')
    if previous.get('connect_key') != connect_key or previous.get('status') != 'observed' or not before:
        return 'observation_gap'
    if any(before.get(key) != layer[key] for key in ('name', 'node_id', 'layer_id')):
        return 'layer_changed'
    return 'same_observed_layer'


def observe_wagame_surface(client, connect_key, *, layer_name=None, previous=None, stop_event=None):
    """Enumerate once, then query at most one unambiguous name from this enumeration."""
    if not isinstance(connect_key, str) or not connect_key:
        raise ValueError('explicit HDC connect key required')
    if layer_name is not None:
        validate_game_surface_name(layer_name)
    result = {'connect_key': connect_key, 'status': 'cancelled', 'layers': [],
              'read_host_monotonic_ns': None,
              'layer': None, 'boundary': None, 'timestamp_pairs': [],
              'timestamp_semantics': 'unverified'}
    if stop_event is not None and stop_event.is_set():
        return result
    surfaces = client.render_service_surfaces(connect_key, stop_event=stop_event)
    if stop_event is not None and stop_event.is_set():
        return result
    if not surfaces.ok:
        return {**result, 'status': 'surface_query_failed'}

    layers = _surface_layers(surfaces.stdout)
    result['layers'] = layers
    if layer_name is None:
        visible = [layer for layer in layers if layer['visible'] is True]
        if len(visible) != 1:
            return {**result, 'status': 'surface_selection_required' if layers else 'no_game_surface'}
        layer_name = visible[0]['name']
    candidates = [layer for layer in layers if layer['name'] == layer_name]
    if not candidates:
        return {**result, 'status': 'layer_not_observed'}
    if len(candidates) != 1:
        return {**result, 'status': 'ambiguous_layer'}
    layer = candidates[0]
    if layer['visible'] is not True:
        return {**result, 'status': 'layer_not_visible' if layer['visible'] is False
                else 'layer_visibility_unknown'}
    if stop_event is not None and stop_event.is_set():
        return result
    result.update(layer=layer, boundary=_boundary(previous, connect_key, layer))
    timing = client.render_service_surface_timing(connect_key, layer_name, stop_event=stop_event)
    if stop_event is not None and stop_event.is_set():
        return result
    if not timing.ok:
        return {**result, 'status': 'timing_query_failed'}
    found, pairs = _timestamp_pairs(timing.stdout, layer_name)
    return {**result, 'timestamp_pairs': pairs, 'read_host_monotonic_ns': timing.received_host_monotonic_ns,
            'status': (
        'observed' if pairs else 'no_timestamp_pairs' if found else 'layer_section_missing')}

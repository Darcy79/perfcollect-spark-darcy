"""Portable metric view declarations, owned by adapters and saved with samples.

Registration does not rename units, infer scope, or calculate derived metrics.
Legacy observations without a view remain valid.
"""
from copy import deepcopy
import math
import re


def validate_view(view):
    if not isinstance(view, dict) or set(view) != {'version', 'label', 'group', 'color', 'summary'}:
        raise ValueError('invalid metric view fields')
    if type(view['version']) is not int or view['version'] != 1:
        raise ValueError('unsupported metric view version')
    for field in ('label', 'group'):
        if not isinstance(view[field], str) or not 0 < len(view[field]) <= 120:
            raise ValueError('invalid metric view text')
    if not isinstance(view['color'], str) or not re.fullmatch(r'#[0-9a-fA-F]{6}', view['color']):
        raise ValueError('invalid metric color')
    if not isinstance(view['summary'], list) or len(view['summary']) > 3 or any(
            s not in ('mean', 'min', 'max', 'sum', 'weighted_mean') for s in view['summary']) or len(set(view['summary'])) != len(view['summary']):
        raise ValueError('invalid metric summary')
    return deepcopy(view)


class MetricRegistry:
    """An adapter-local registry; no process-global mutable registrations."""
    def __init__(self):
        self._metrics = {}

    def register(self, key, *, unit, scope, source, semantic_status, quality,
                 label, group, color='#4fc3f7', summary=(), statistic='gauge'):
        if not isinstance(key, str) or not re.fullmatch(r'[A-Za-z][A-Za-z0-9_.-]{0,127}', key):
            raise ValueError('invalid metric key')
        if key in self._metrics:
            raise ValueError('metric already registered')
        if len(self._metrics) >= 64:
            raise ValueError('metric registration limit')
        fields = dict(unit=unit, scope=scope, source=source, semantic_status=semantic_status,
                      quality=quality, statistic=statistic)
        if any(not isinstance(v, str) or not 0 < len(v) <= 512 for v in fields.values()):
            raise ValueError('explicit metric semantics required')
        fields['view'] = validate_view(dict(version=1, label=label, group=group,
                                            color=color, summary=list(summary)))
        self._metrics[key] = fields

    def metric(self, key, value, *, reason=None):
        if value is not None and (type(value) not in (int, float) or not math.isfinite(value)):
            raise ValueError('finite metric value or None required')
        return {**deepcopy(self._metrics[key]), 'value': value, 'reason': reason}


def event_samples(event):
    """Read current batches and the existing auxiliary temperature envelope.

    This compatibility mapping does not admit arbitrary diagnostic samples.
    Source validation and durable ACK accounting remain with BatchReceiver.
    """
    payload = event.get('payload') or {}
    if event.get('event') == 'sample_batch' or (event.get('event') == 'diagnostic'
            and payload.get('kind') == 'ios_temperature_point_v1'):
        return payload.get('samples', [])
    return []

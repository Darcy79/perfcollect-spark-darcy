"""Optional bulk bm labels. No resource-id guessing or per-app command loop."""
from __future__ import annotations

from collections import OrderedDict
from copy import deepcopy
import hashlib
import json
import math
import re
import threading
import time

from .failures import classify_failure

MAX_LABEL_BYTES = 512 * 1024
LABEL_PROTOCOL = 'bm-dump-all-labels-json-v1'
RESOURCE_UNSUPPORTED_NOTICE = 'warning: dump label failed due to the device not supporting bundle resource!'
# Device-returned label identities can have numeric segments. This is NOT a
# command-target validator; sampling.PACKAGE_RE deliberately remains separate.
LABEL_BUNDLE_RE = re.compile(r'[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z0-9_]+)+')


def is_label_bundle_name(value):
    """Bounded ASCII identity for read-only label projection/matching only."""
    return isinstance(value,str) and len(value)<=256 and LABEL_BUNDLE_RE.fullmatch(value) is not None


def parse_labels(text):
    """Compatibility projection; unresolved resources remain None, never guessed."""
    return parse_label_details(text)['labels']


def parse_label_details(text):
    if len(text.encode('utf-8')) > MAX_LABEL_BYTES:
        raise ValueError('label byte budget exceeded')
    try:
        rows = json.loads(text.removeprefix('\ufeff'))
    except (ValueError, RecursionError) as exc:
        raise ValueError('label_response_unrecognized') from exc
    if not isinstance(rows, list) or len(rows) > 4096:
        raise ValueError('label record budget/shape invalid')
    labels = {}; issues = {}
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError('label entry must be an object')
        package, label = row.get('bundleName'), row.get('label')
        if not is_label_bundle_name(package) or package in labels:
            raise ValueError('invalid/duplicate label package')
        reference = None; resource_id = None
        if isinstance(label, str) and (label.startswith(('$string:', '@string:', '@string/', '$r(')) or
                re.fullmatch(r'@(?:0x[0-9a-fA-F]+|[0-9]+)', label)):
            reason = 'unresolved_resource_reference'
            reference = label[:256]
        elif type(label) is int or (label is None and type(row.get('labelId')) is int):
            reason = 'unresolved_resource_id'
            resource_id = label if type(label) is int else row['labelId']
        elif label is None:
            reason = 'label_not_returned'
        elif not isinstance(label, str):
            reason = 'label_type_unrecognized'
        elif not label.strip():
            reason = 'label_empty'
        elif len(label) > 256:
            reason = 'label_length_exceeded'
        elif '\ufffd' in label:
            reason = 'label_contains_replacement_character'
        elif any(ord(c) < 32 or ord(c) == 127 for c in label):
            reason = 'label_contains_control_character'
        else:
            reason = None
        labels[package] = label if reason is None else None
        issues[package] = {'reason': reason, 'resource_reference': reference, 'resource_id': resource_id}
    return {'labels': labels, 'issues': issues}


def diagnose_label_response(response):
    """Explain only observed transport/text; this is not retail capability proof."""
    base = {'protocol': LABEL_PROTOCOL, 'labels': {}, 'issues': {},
            'status': 'unavailable', 'reason': None, 'parse_error': None,
            'legacy_reason': 'label_missing_or_unresolved',
            'response_sha256': response_digest(response.stdout),
            'response_output_complete': response.output_complete and not response.timed_out and not response.output_limited,
            'record_count': None, 'resolved_count': 0}
    if not response.ok:
        code = classify_failure(result=response)['code']
        text = response.combined_output.lower()
        detail = ('label_command_unsupported' if code == 'unknown_failure' and
                  any(token in text for token in ('unknown operation command', 'unrecognized option', 'invalid option')) else code)
        return {**base, 'reason': detail, 'legacy_reason': code}
    try:
        parsed = parse_label_details(response.stdout)
    except ValueError as exc:
        text = response.stdout.strip().lower()
        if RESOURCE_UNSUPPORTED_NOTICE in text:
            detail = 'bundle_resource_reported_unsupported'
        elif any(token in text for token in ('unknown operation command', 'unknown option', 'unrecognized option', 'invalid option')):
            detail = 'label_command_unsupported'
        elif str(exc) == 'label byte budget exceeded':
            detail = 'label_response_byte_budget_exceeded'
        elif not text:
            detail = 'label_response_empty'
        elif '\ufffd' in text:
            detail = 'label_response_contains_replacement_character'
        else:
            detail = 'label_response_schema_unrecognized'
        return {**base, 'reason': detail, 'legacy_reason': str(exc), 'parse_error': str(exc)}
    count = len(parsed['labels'])
    resolved = sum(label is not None for label in parsed['labels'].values())
    return {**base, **parsed, 'status': 'resolved' if resolved == count and count else 'partial' if resolved else 'unresolved',
            'reason': 'empty_label_array' if not count else 'some_labels_unresolved' if resolved < count else None,
            'record_count': count, 'resolved_count': resolved}


class AppLabelCache:
    def __init__(self, ttl_seconds=60, max_entries=8, *, clock=time.monotonic):
        if not math.isfinite(ttl_seconds) or ttl_seconds <= 0 or type(max_entries) is not int or not 1 <= max_entries <= 32:
            raise ValueError('finite positive TTL and 1..32 entries required')
        self.ttl_seconds, self.max_entries, self._clock = ttl_seconds, max_entries, clock
        self._entries = OrderedDict(); self._lock = threading.Lock()

    @staticmethod
    def key(scope, key, language, user):
        if not all(isinstance(v, str) and v for v in (scope, key, language, user)):
            raise ValueError('connection scope, key, language and user scope required')
        return scope, key, language, user

    def get(self, scope, key, language, user):
        cache_key = self.key(scope, key, language, user)
        with self._lock:
            entry = self._entries.pop(cache_key, None)
            if entry is None or self._clock() - entry[0] >= self.ttl_seconds:
                return None
            self._entries[cache_key] = entry
            return deepcopy(entry[1])

    def put(self, scope, key, language, user, value):
        cache_key = self.key(scope, key, language, user)
        with self._lock:
            self._entries[cache_key] = (self._clock(), deepcopy(value))
            self._entries.move_to_end(cache_key)
            while len(self._entries) > self.max_entries:
                self._entries.popitem(last=False)

    def invalidate(self, scope=None):
        with self._lock:
            for key in list(self._entries):
                if scope is None or key[0] == scope:
                    del self._entries[key]


def label_projection(apps, labels=None, *, language=None, reason='label_query_not_requested', digest=None,
                     diagnostics=None):
    labels = labels or {}
    result = []
    for app in apps:
        package = app['package']; label = labels.get(package)
        detail = (diagnostics or {}).get('issues', {}).get(package, {})
        detail_reason = (detail.get('reason') if package in labels else
                         'package_not_in_label_response' if (diagnostics or {}).get('record_count') is not None else
                         (diagnostics or {}).get('reason') or reason)
        result.append({**app, 'label': label, 'display_name': label or package,
            'label_metadata': {'value': label, 'source': 'bm dump -a -l' if label else None,
                'reason': None if label else reason if not labels else 'label_missing_or_unresolved',
                'language_scope': language, 'device_language_verified': False,
                'response_sha256': digest, 'retail_support': 'unverified',
                'detail_reason': None if label else detail_reason,
                'query_status': (diagnostics or {}).get('status', 'not_requested'),
                'protocol': LABEL_PROTOCOL, 'resource_reference': detail.get('resource_reference'),
                'resource_id': detail.get('resource_id'), 'resource_resolution_attempted': False}})
    return result


def response_digest(text):
    return hashlib.sha256(text.encode('utf-8')).hexdigest()

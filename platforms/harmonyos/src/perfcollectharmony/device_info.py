"""Optional metadata projection and explicit bounded cache; no implicit probes."""
from __future__ import annotations

from collections import OrderedDict
from copy import deepcopy
import math
import hashlib
import threading
import time

from .failures import classify_failure


def field(value, source, reason=None):
    return {'value': value, 'source': source, 'reason': reason}


def target_metadata(target):
    transport = target.transport if target.transport in ('usb', 'tcp', 'uart') else None
    return {'model': field(None, None, 'metadata_not_requested'),
            'os': field(None, None, 'metadata_not_requested'),
            'transport': field(transport, 'hdc list targets -v' if transport else None,
                               None if transport else 'transport_not_reported'),
            'logical_identity': field(target.connect_key, 'hdc_connect_key',
                                      'connection_identifier_not_physical_device_identity'),
            'physical_identity': field(None, None, 'cross_transport_identity_not_verified')}


def resolve_metadata(base, responses):
    result = deepcopy(base)
    for name, response in responses.items():
        if name not in ('model', 'os'):
            continue
        value = response.stdout.strip() if response.ok else ''
        result[name] = field(value or None, 'device_param_response',
            None if value else 'empty_response' if response.ok else classify_failure(result=response)['code'])
        result[name]['returned_stdout_sha256'] = hashlib.sha256(response.stdout.encode('utf-8')).hexdigest()
        result[name]['observed_host_monotonic_ns'] = response.received_host_monotonic_ns
    return result


class DeviceInfoCache:
    """Caller-owned scope + exact target line, TTL/capacity; never caches readiness.

    Reconnect must invalidate or change scope even if the connect key is reused.
    Capture identity/version observations never use this display metadata cache.
    """
    def __init__(self, ttl_seconds=30, max_entries=16, *, clock=time.monotonic):
        if not math.isfinite(ttl_seconds) or ttl_seconds <= 0:
            raise ValueError('ttl_seconds must be finite and positive')
        if type(max_entries) is not int or not 1 <= max_entries <= 128:
            raise ValueError('max_entries must be 1..128')
        self.ttl_seconds = ttl_seconds
        self.max_entries = max_entries
        self._clock = clock
        self._entries = OrderedDict()
        self._lock = threading.Lock()

    @staticmethod
    def key(scope, target):
        if not isinstance(scope, str) or not scope:
            raise ValueError('explicit connection scope required for cached metadata')
        return (scope, target.connect_key, target.state, target.transport, target.raw)

    def get(self, scope, target):
        key = self.key(scope, target)
        with self._lock:
            record = self._entries.pop(key, None)
            if record is None or self._clock() - record[0] >= self.ttl_seconds:
                return None
            self._entries[key] = record
            value = deepcopy(record[1])
            value['cache'] = {'status': 'hit', 'age_seconds': self._clock() - record[0],
                              'scope': scope, 'readiness_is_cached': False}
            return value

    def put(self, scope, target, value):
        key = self.key(scope, target)
        with self._lock:
            self._entries[key] = (self._clock(), deepcopy(value))
            self._entries.move_to_end(key)
            while len(self._entries) > self.max_entries:
                self._entries.popitem(last=False)

    def invalidate(self, scope=None):
        with self._lock:
            if scope is None:
                self._entries.clear()
            else:
                for key in list(self._entries):
                    if key[0] == scope:
                        del self._entries[key]

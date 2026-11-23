"""Optional metadata projection and explicit bounded cache; no implicit probes."""
from __future__ import annotations

from collections import OrderedDict
from copy import deepcopy
import math
import re
import hashlib
import threading
import time

from .failures import classify_failure


def field(value, source, reason=None):
    return {'value': value, 'source': source, 'reason': reason}


HARDWARE_FIELDS = ('ram_total_bytes', 'cpu_hardware', 'screen_resolution')
OPTIONAL_METADATA_FIELDS = ('model', 'os') + HARDWARE_FIELDS
HARDWARE_SOURCES = {
    'ram_total_bytes': '/proc/meminfo:MemTotal',
    'cpu_hardware': '/proc/cpuinfo:Hardware',
    'screen_resolution': 'SP_daemon -screen:activeMode',
}


def _hardware_values(response):
    """Only complete, successful sections; never infer hardware from model/storage."""
    result = {}
    for name, section in zip(HARDWARE_FIELDS, ('meminfo', 'cpuinfo', 'screen')):
        value = None
        reason = 'field_not_reported'
        if not response.ok:
            reason = classify_failure(result=response)['code']
        else:
            matches = re.findall(r'^__PCH_META_' + section + r'_BEGIN__\r?\n(.*?)'
                r'^__PCH_META_' + section + r'_END__:([0-9]+)\r?$',
                response.stdout, re.M | re.S)
            if len(matches) != 1:
                reason = 'metadata_section_missing_or_ambiguous'
            elif matches[0][1] != '0':
                reason = 'metadata_section_failed'
            else:
                text = matches[0][0]
                if name == 'ram_total_bytes':
                    rows = re.findall(r'^MemTotal:[ \t]*([0-9]{1,18})[ \t]+kB[ \t]*\r?$', text, re.M)
                    if len(rows) == 1 and int(rows[0]) > 0:
                        value = int(rows[0]) * 1024
                elif name == 'cpu_hardware':
                    rows = re.findall(r'^Hardware[ \t]*:[ \t]*([^\r\n]+)', text, re.M)
                    if len(rows) == 1:
                        candidate = rows[0].strip()
                        if (0 < len(candidate) <= 256 and all(ord(c) >= 32 for c in candidate)
                                and candidate.lower() not in ('unknown', 'default', 'none', 'null', 'na', 'n/a')):
                            value = candidate
                else:
                    rows = re.findall(r'^activeMode:[ \t]*([0-9]{1,5})x([0-9]{1,5})'
                                      r'(?:[ \t]*,[ \t]*refreshrate=[0-9.]+)?[ \t]*\r?$', text, re.M)
                    if len(rows) == 1 and all(0 < int(n) <= 65535 for n in rows[0]):
                        value = str(int(rows[0][0])) + '×' + str(int(rows[0][1]))
                if value is None:
                    reason = 'field_missing_invalid_or_ambiguous'
        result[name] = field(value, HARDWARE_SOURCES[name], None if value is not None else reason)
        result[name]['returned_stdout_sha256'] = hashlib.sha256(response.stdout.encode('utf-8')).hexdigest()
        result[name]['observed_host_monotonic_ns'] = response.received_host_monotonic_ns
    result['ram_total_bytes'].update(unit='bytes', scope='device',
        semantics='kernel-reported total usable RAM; excludes reserved memory; not marketed capacity')
    result['screen_resolution'].update(unit='px', scope='current_active_screen_mode')
    return result


def network_state_from_netsys(stdout):
    """Resolve the default network within the connection manager's own records."""
    lines = stdout.splitlines()
    managers = [index for index, line in enumerate(lines)
                if re.fullmatch(r'\s*Netsys connect manager\s*:\s*', line, re.I)]
    if len(managers) != 1:
        return None
    defaults = []
    entries = []
    for line in lines[managers[0] + 1:]:
        default = re.fullmatch(r'\s*default\s+NetId\s*:\s*([0-9]{1,10})\s*', line, re.I)
        if default:
            defaults.append(int(default[1]))
            continue
        entry = re.fullmatch(r'\s*NetId\s*:\s*([0-9]{1,10})\s+interfaces\s*:\s*\{([^{}]*)\}\s*', line, re.I)
        if not entry:
            if (re.match(r'\s*default\s+NetId\b', line, re.I)
                    or re.match(r'\s*NetId\s*:[^{}]*\binterfaces\b', line, re.I)):
                return None
            break
        entries.append((int(entry[1]), entry[2]))
    if len(defaults) != 1 or defaults[0] == 0:
        return None
    matching = [names for net_id, names in entries if net_id == defaults[0]]
    if len(matching) != 1:
        return None
    names = [name.strip() for name in matching[0].rstrip().removesuffix(',').split(',')]
    if all(re.fullmatch(r'wlan[0-9]+', name) for name in names):
        return {'state': 'wifi_associated', 'display_label': 'Wi-Fi'}
    if all(re.fullmatch(r'rmnet[A-Za-z0-9_.-]*', name) for name in names):
        return {'state': 'cellular', 'display_label': '移动网络'}
    return None


def target_metadata(target):
    transport = target.transport if target.transport in ('usb', 'tcp', 'uart') else None
    return {**{name: field(None, None, 'metadata_not_requested') for name in HARDWARE_FIELDS},
            'model': field(None, None, 'metadata_not_requested'),
            'os': field(None, None, 'metadata_not_requested'),
            'transport': field(transport, 'hdc list targets -v' if transport else None,
                               None if transport else 'transport_not_reported'),
            'logical_identity': field(target.connect_key, 'hdc_connect_key',
                                      'connection_identifier_not_physical_device_identity'),
            'physical_identity': field(None, None, 'cross_transport_identity_not_verified')}


def resolve_metadata(base, responses):
    result = deepcopy(base)
    for name in OPTIONAL_METADATA_FIELDS:
        if name not in responses and not (name in HARDWARE_FIELDS and 'hardware' in responses):
            result[name] = field(None, None, 'metadata_response_not_returned')
    for name, response in responses.items():
        if name == 'hardware':
            result.update(_hardware_values(response))
            continue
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

"""Optional metadata projection and explicit bounded cache; no implicit probes."""
from __future__ import annotations

from collections import OrderedDict
from copy import deepcopy
from dataclasses import replace
import math
import re
import hashlib
import threading
import time

from .failures import classify_failure


def field(value, source, reason=None):
    return {'value': value, 'source': source, 'reason': reason}


HARDWARE_FIELDS = ('ram_total_bytes', 'ram_nominal_gb', 'cpu_hardware', 'screen_resolution', 'cpu_count')
RAM_NOMINAL_BOOT_KEY = 'ohos.boot.vendor.ddrsize'
CPU_PRESENT_PATH = '/sys/devices/system/cpu/present'
_MAX_CPU_ID = 8191
_CPU_RANGE = re.compile(r'(0|[1-9][0-9]{0,3})(?:-(0|[1-9][0-9]{0,3}))?')
OPTIONAL_METADATA_FIELDS = ('model', 'os') + HARDWARE_FIELDS
HARDWARE_SOURCES = {
    'ram_total_bytes': '/proc/meminfo:MemTotal',
    'ram_nominal_gb': f'hidumper -c base:{RAM_NOMINAL_BOOT_KEY}',
    'cpu_hardware': 'const.product.soc_model',
    'screen_resolution': 'SP_daemon -screen:activeMode',
    'cpu_count': CPU_PRESENT_PATH,
}


def _count_present_cpus(text):
    """Count the ordered, disjoint CPU IDs in one sysfs cpulist line."""
    line = text[:-2] if text.endswith('\r\n') else text.removesuffix('\n')
    previous_end = -1
    count = 0
    for entry in line.split(','):
        match = _CPU_RANGE.fullmatch(entry)
        if match is None:
            return None
        start, end = int(match[1]), int(match[2] or match[1])
        if not previous_end < start <= end <= _MAX_CPU_ID or (match[2] is not None and start == end):
            return None
        count += end - start + 1
        previous_end = end
    return count


def deviceinfo_fields(response):
    """Project only unique, validated hardware fields before publishing command evidence."""
    if not response.ok:
        return {}
    result = {}
    for name, pattern in (
            ('cpu_hardware', r'^[ \t]*deviceTypeName[ \t]*[:=][ \t]*([^\r\n]+)'),
            ('screen_resolution', r'^[ \t]*(activeMode[ \t]*[:=][^\r\n]*)')):
        rows = re.findall(pattern, response.stdout, re.M | re.I)
        if len(rows) != 1:
            continue
        projected = replace(response, stdout=rows[0].strip(), stderr='',
                            retained_stdout_bytes_sha256=None, retained_stderr_bytes_sha256=None)
        if _hardware_value(name, projected)['value'] is not None:
            result[name] = projected
    return result


def _hardware_value(name, response):
    value = None
    reason = classify_failure(result=response)['code'] if not response.ok else 'field_missing_invalid_or_ambiguous'
    if response.ok:
        text = response.stdout
        if name == 'ram_total_bytes':
            rows = re.findall(r'^MemTotal:[ \t]*([0-9]{1,18})[ \t]+kB[ \t]*\r?$', text, re.M)
            if len(rows) == 1 and int(rows[0]) > 0:
                value = int(rows[0]) * 1024
        elif name == 'ram_nominal_gb':
            match = re.fullmatch(re.escape(RAM_NOMINAL_BOOT_KEY) + r'=([1-9]|[1-5][0-9]|6[0-4])(?:\r?\n)?', text)
            if match is not None:
                value = int(match[1])
        elif name == 'cpu_count':
            value = _count_present_cpus(text)
        elif name == 'cpu_hardware':
            candidate = text.strip()
            if (re.fullmatch(r'[\w][\w .+()/\-]{0,127}', candidate) and any(c.isalpha() for c in candidate)
                    and candidate.lower() not in ('unknown', 'default', 'none', 'null', 'na', 'n/a', 'aarch64', 'arm64',
                                                  'arm64-v8a', 'armeabi-v7a', 'x86', 'x86_64')):
                value = candidate
        else:
            rows = re.findall(r'^[ \t]*activeMode[ \t]*[:=][ \t]*([0-9]{1,5})[ \t]*[xX×][ \t]*([0-9]{1,5})'
                              r'(?:[ \t]*,[ \t]*refreshrate[ \t]*[:=][ \t]*[0-9]+(?:\.[0-9]+)?)?[ \t]*\r?$',
                              text, re.M | re.I)
            if len(rows) == 1 and all(0 < int(n) <= 65535 for n in rows[0]):
                value = f'{int(rows[0][0])}×{int(rows[0][1])}'
    source = HARDWARE_SOURCES[name]
    if response.argv[-1:] == ('SP_daemon -deviceinfo',):
        source = 'SP_daemon -deviceinfo:' + ('deviceTypeName' if name == 'cpu_hardware' else 'activeMode')
    result = field(value, source, None if value is not None else reason)
    if name == 'ram_total_bytes':
        result.update(unit='bytes', scope='device',
                      semantics='kernel-reported total usable RAM; excludes reserved memory; not marketed capacity')
    if name == 'screen_resolution':
        result.update(unit='px', scope='current_active_screen_mode')
    if name == 'cpu_count':
        result.update(unit='logical_cpus', scope='device', semantics='kernel-reported present logical CPUs')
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
        response = responses.get(name)
        if response is None:
            result[name] = field(None, None, 'metadata_response_not_returned')
            continue
        if name in HARDWARE_FIELDS:
            result[name] = _hardware_value(name, response)
            if name == 'ram_nominal_gb' and result[name]['value'] is not None:
                usable = result['ram_total_bytes']['value']
                if usable is not None and not 0 <= result[name]['value'] * 1024**3 - usable < 4 * 1024**3:
                    result[name].update(value=None, reason='nominal_ram_inconsistent_with_memtotal')
        else:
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

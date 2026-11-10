"""Bounded projection for the independent DeviceInfo probe."""
import asyncio
import re
import time

MAX_REPLY_FIELDS = 128
MAX_INTERFACES = 32
_BSD_INTERFACE = re.compile(r'(?:en|lo|pdp_ip|utun|ipsec|awdl|llw|ap|bridge|gif|stf|anpi|vmenet|eth|tap|tun|p2p)\d{1,4}', re.ASCII)
_DEVICE_INFO_CPU_COUNTS = frozenset({'numberOfCpus', 'numberOfPhysicalCpus'})
_HARDWARE_INTS = frozenset({
    'CPUCount', 'cpuCount', 'LogicalCPUs', 'logicalCPUs', 'PhysicalCPUs', 'physicalCPUs',
    'NumberOfProcessors', 'numberOfProcessors', 'MemorySize', 'memorySize', 'PhysicalMemory',
    'physicalMemory', 'PhysicalMemorySize', 'physicalMemorySize', 'PageSize', 'pageSize',
    'hw.ncpu', 'hw.activecpu', 'hw.logicalcpu', 'hw.physicalcpu', 'hw.memsize', 'hw.pagesize',
})
_HARDWARE_MODEL = frozenset({'Model', 'model', 'ModelIdentifier', 'ProductType', 'HardwareModel', 'hw.machine', 'hw.model'})
_SYSTEM_VERSION = frozenset({'OSVersion', 'osVersion', 'ProductVersion', 'SystemVersion', 'systemVersion'})
_SYSTEM_BUILD = frozenset({'OSBuild', 'osBuild', 'BuildVersion', 'ProductBuildVersion'})
_FIELD_NAME = re.compile(r'[A-Za-z][A-Za-z0-9_.-]{0,63}', re.ASCII)
_CANDIDATE_FIELD = re.compile(r'(?:hw[._]|(?:[A-Za-z0-9]*)(?:cpu|processor|memory|memsize|pagesize|ram)(?:[A-Za-z0-9_.-]*)$)',
                              re.ASCII | re.IGNORECASE)


def _kind(label, interface):
    if type(label) is not str or len(label) > 64:
        return 'unknown'
    known = {'Wi-Fi': 'wifi', 'WiFi': 'wifi', 'Loopback': 'loopback',
             'Ethernet': 'ethernet', 'Cellular': 'cellular', 'WWAN': 'cellular'}
    if label in known:
        return known[label]
    if label in (f'Ethernet Adaptor ({interface})', f'Ethernet Adapter ({interface})'):
        return 'ethernet'
    return 'unknown'


def _network(reply):
    interfaces = []
    for name in sorted(name for name in reply if type(name) is str and _BSD_INTERFACE.fullmatch(name)):
        if len(interfaces) == MAX_INTERFACES:
            break
        interfaces.append({'interface': name, 'reported_kind': _kind(reply[name], name)})
    return {'scope': 'device_interface_inventory', 'interfaces': interfaces,
            'omitted_fields': len(reply) - len(interfaces)}


def _hardware(reply):
    fields = {}
    for name in sorted(_DEVICE_INFO_CPU_COUNTS & reply.keys()):
        value = reply[name]
        if type(value) is int and 1 <= value <= 4096:
            fields[name] = {'native_value': value, 'native_type': 'int', 'unit_status': 'unverified'}
    for name in sorted(_HARDWARE_INTS & reply.keys()):
        value = reply[name]
        if type(value) is int and 0 < value <= 2**53 - 1:
            fields[name] = {'native_value': value, 'native_type': 'int', 'unit_status': 'unverified'}
    for name in sorted(_HARDWARE_MODEL & reply.keys()):
        value = reply[name]
        if type(value) is str and len(value) <= 32 and re.fullmatch(r'(?:iPhone|iPad)\d{1,3},\d{1,3}|[A-Z]\d{2,5}[A-Z]{1,3}', value, re.ASCII):
            fields[name] = {'native_value': value, 'native_type': 'str'}
    # Discover hardware schema candidates without copying unknown field values.
    types = {}
    for name in sorted(k for k in reply if type(k) is str and _FIELD_NAME.fullmatch(k)):
        if name not in fields and _CANDIDATE_FIELD.match(name) and len(types) < 24:
            kind = type(reply[name])
            types[name] = kind.__name__ if kind in (bool, int, float, str, bytes, dict, list, type(None)) else 'other'
    return {'scope': 'device_hardware_observation', 'native_fields': fields,
            'candidate_field_types': types, 'omitted_fields': len(reply) - len(fields)}


def _system(reply):
    fields = {}
    for names, pattern in ((_SYSTEM_VERSION, r'\d{1,3}\.\d{1,3}(?:\.\d{1,3})?'),
                           (_SYSTEM_BUILD, r'\d{1,4}[A-Z]\d{1,8}[a-z]?')):
        for name in sorted(names & reply.keys()):
            value = reply[name]
            if type(value) is str and len(value) <= 32 and re.fullmatch(pattern, value, re.ASCII):
                fields[name] = value
    return {'scope': 'device_os_observation', 'native_fields': fields,
            'omitted_fields': len(reply) - len(fields)}


async def read_device_info_snapshot(info, guard, *, include_system=False, timeout=3, queries=None):
    """Read one reply per selector on an already-open DeviceInfo channel."""
    if type(timeout) not in (int, float) or not 0 < timeout <= 4 or type(include_system) is not bool:
        raise ValueError('Invalid DeviceInfo snapshot options')
    if queries is None:
        queries = []
    operations = [('networkInformation', info.network_information, _network),
                  ('hardwareInformation', info.hardware_information, _hardware)]
    if include_system:
        operations.append(('systemInformation', info.system_information, _system))
    blocked = False
    for selector, method, project in operations:
        if blocked:
            queries.append({'selector': selector, 'status': 'skipped', 'reason': 'prior_selector_timeout'})
            continue
        started = time.perf_counter_ns()
        query = {'selector': selector}
        try:
            async with asyncio.timeout(timeout):
                reply = await guard(method())
            if type(reply) is not dict:
                query.update(status='invalid_reply', reason='expected_mapping')
            elif len(reply) > MAX_REPLY_FIELDS:
                query.update(status='invalid_reply', reason='reply_field_budget')
            else:
                query.update(status='observed', field_count=len(reply), projection=project(reply))
        except TimeoutError:
            blocked = True
            query.update(status='timeout')
        except Exception as exc:
            error_type = type(exc).__name__
            blocked = getattr(exc, 'code', None) == 'timeout'
            status = ('timeout' if blocked else 'unsupported' if error_type == 'UnrecognizedSelectorError'
                      else 'failed')
            query.update(status=status, error_type=error_type)
        query['observed_host_perf_ns'] = time.perf_counter_ns()
        query['elapsed_ns'] = query['observed_host_perf_ns'] - started
        queries.append(query)
    return queries

"""Existing TCP assessment and explicit HarmonyOS wireless preparation."""
from __future__ import annotations

from dataclasses import asdict, dataclass
import hashlib
import hmac
import ipaddress
import math
import re
import time
from .failures import classify_failure
from .hdc import HdcError


USB_WIRELESS_PORT = 65512
_WLAN_IPV4_COMMAND = 'ip -o -4 addr show up scope global'
_IP_NOT_AVAILABLE = re.compile(r'(?:(?:[^\s:]+/)?(?:sh|bash):\s*(?:[0-9]+:\s*)?)?'
                               r'ip:\s*(?:inaccessible or not found|not found|command not found)')
_IFCONFIG_HEADER = re.compile(r'^([A-Za-z0-9_.@-]+):?\s+(.*)$')
_IFCONFIG_INET = re.compile(r'^\s+inet\s+(?:addr:\s*)?(\S+)(?=\s|$)')
_MODE_ACK = re.compile(r'Set device run mode successful\.?')
_CONNECT_ACK = re.compile(r'(?:Connect OK\.?|\[Info\]Target is connected, repeat (?:operation|opration)\.?)')
_IDENTITY = re.compile(r'[0-9a-f]{64}')
_READY = ('ready', 'connected')
_MAX_ONLINE_ENDPOINTS = 4


class _PreparationInterrupted(Exception):
    pass


def _bm_identity(response):
    # Match the existing backend's digest of the last lowercase bm get -u line.
    lines = response.stdout.strip().splitlines() if response.ok else []
    value = lines[-1].strip().lower() if lines else ''
    if _IDENTITY.fullmatch(value) and len(set(value)) > 1:
        return hashlib.sha256(value.encode('ascii')).hexdigest()
    return None


def _usable_ipv4(address):
    return not (address.is_unspecified or address.is_loopback or address.is_link_local or address.is_multicast
                or address.is_reserved)


def _wlan_ipv4(response):
    if not response.ok:
        return None
    addresses = set()
    for line in response.stdout.splitlines():
        match = re.match(r'^\s*[0-9]+:\s+wlan[0-9]+(?:@[^\s]+)?\s+inet\s+(\S+)\s+(.*)$', line)
        if match is None:
            continue
        attributes = match[2].split()
        if {'tentative', 'dadfailed'} & set(attributes):
            continue
        if not re.search(r'(?:^|\s)scope global(?:\s|$)', match[2]) or '/' not in match[1]:
            continue
        try:
            address = ipaddress.IPv4Interface(match[1]).ip
        except ValueError:
            return None
        if _usable_ipv4(address):
            addresses.add(str(address))
    return next(iter(addresses)) if len(addresses) == 1 else None


def _ip_not_available(response):
    return (not response.timed_out and not response.output_limited and response.output_complete
            and any(_IP_NOT_AVAILABLE.fullmatch(line.strip())
                    for line in response.combined_output.splitlines()))


def _ifconfig_wlan_ipv4(response):
    if not response.ok:
        return None
    blocks = []
    lines = []
    for line in response.stdout.splitlines():
        if line and not line[0].isspace():
            lines = []
            match = _IFCONFIG_HEADER.fullmatch(line)
            if match and re.fullmatch(r'wlan[0-9]+', match[1]):
                blocks.append((match[2], lines))
        else:
            lines.append(line)

    addresses = set()
    for header, body in blocks:
        flags = re.match(r'flags=[0-9]+<([^>]+)>', header)
        up = (any(flag.strip() == 'UP' for flag in flags[1].split(',')) if flags else
              any(re.match(r'^\s+UP(?:\s|$)', line) for line in body))
        if not up:
            continue
        for line in body:
            match = _IFCONFIG_INET.match(line)
            if match is None:
                continue
            try:
                address = ipaddress.IPv4Address(match[1])
            except ValueError:
                return None
            if _usable_ipv4(address):
                addresses.add(str(address))
    return next(iter(addresses)) if len(addresses) == 1 else None


@dataclass(frozen=True)
class TcpEndpoint:
    host: str
    port: int

    def __post_init__(self):
        ipaddress.ip_address(self.host)
        if '%' in self.host or type(self.port) is not int or not 1 <= self.port <= 65535:
            raise ValueError('literal IP and explicit port 1..65535 required; scoped addresses are not supported')

    @classmethod
    def parse(cls, text):
        if not isinstance(text, str) or text != text.strip():
            raise ValueError('endpoint must be an exact IP:port string')
        if text.startswith('['):
            close = text.find(']')
            if close < 0 or text[close + 1:close + 2] != ':':
                raise ValueError('IPv6 requires [address]:port')
            host, port = text[1:close], text[close + 2:]
            if ipaddress.ip_address(host).version != 6:
                raise ValueError('brackets are for IPv6 only')
        else:
            if text.count(':') != 1:
                raise ValueError('explicit IP:port required; no default port')
            host, port = text.split(':')
        if not port.isascii() or not port.isdecimal():
            raise ValueError('numeric port required')
        return cls(host, int(port))

    @property
    def connect_key(self):
        host = str(ipaddress.ip_address(self.host))
        return f'[{host}]:{self.port}' if ':' in host else f'{host}:{self.port}'


def prepare_usb_wireless(client, serial, expected_identity, *, port=USB_WIRELESS_PORT,
                         timeout_s=20, stop_event=None):
    """Run only after explicit USB-to-Wi-Fi action, with no active capture."""
    mode_switch_attempted = False
    stage = 'input'

    def finish(reason, *, source=None, connect_key=None):
        return {'status': ('ready' if connect_key is not None else 'cancelled' if reason == 'cancelled'
                           else 'manual_required'), 'reason': reason, 'stage': stage,
                'connect_key': connect_key, 'source': source, 'identity_verified': connect_key is not None,
                'mode_switch_attempted': mode_switch_attempted, 'new_session_required': True,
                'fallback': 'manual_wireless_debugging_ip_port' if connect_key is None else None}

    if (not isinstance(serial, str) or not serial or serial.startswith('-') or any(c.isspace() for c in serial)
            or not isinstance(expected_identity, str) or not _IDENTITY.fullmatch(expected_identity)
            or type(port) is not int or not 1 <= port <= 65535
            or type(timeout_s) not in (int, float) or not 0 < timeout_s <= 30):
        return finish('invalid_preparation_input')
    if not getattr(client, 'output_budget_bytes', None):
        return finish('bounded_client_required')
    deadline = time.monotonic() + timeout_s

    def budget():
        if stop_event is not None and stop_event.is_set():
            raise _PreparationInterrupted('cancelled')
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise _PreparationInterrupted('preparation_timeout')
        return remaining

    def call(method, *args, limit):
        result = method(*args, timeout_s=min(limit, budget()))
        budget()
        return result

    def identity_for(key):
        return _bm_identity(call(client.shell, key, 'bm get -u', limit=2))

    try:
        stage = 'usb_target'
        receipt, targets = call(client.list_targets, limit=3)
        if not receipt.ok:
            return finish('target_listing_failed')
        usb = [target for target in targets if target.connect_key == serial]
        if len(usb) != 1 or usb[0].transport != 'usb' or usb[0].state not in _READY:
            return finish('selected_usb_target_unavailable')

        stage = 'usb_identity'
        identity = identity_for(serial)
        if identity is None or not hmac.compare_digest(identity, expected_identity):
            return finish('usb_identity_unavailable' if identity is None else 'usb_identity_mismatch')

        stage = 'wlan_ipv4'
        receipt = call(client.shell, serial, _WLAN_IPV4_COMMAND, limit=2)
        host = _wlan_ipv4(receipt)
        if host is None and _ip_not_available(receipt):
            stage = 'wlan_ipv4_ifconfig'
            host = _ifconfig_wlan_ipv4(call(client.shell, serial, 'ifconfig', limit=2))
        if host is None:
            return finish('wlan_ipv4_unavailable_or_ambiguous')
        endpoint = TcpEndpoint(host, port)

        stage = 'existing_tcp_identity'
        online = set()
        for target in targets:
            if target.transport != 'tcp' or target.state not in _READY:
                continue
            try:
                candidate = TcpEndpoint.parse(target.connect_key)
            except ValueError:
                continue
            if candidate.host != host:
                continue
            if candidate.connect_key in online:
                return finish('ambiguous_tcp_target')
            online.add(candidate.connect_key)
        if len(online) > _MAX_ONLINE_ENDPOINTS:
            return finish('ambiguous_tcp_target')
        endpoint_conflict = None
        for key in sorted(online, key=lambda key: (key != endpoint.connect_key, key)):
            current = identity_for(key)
            if current is not None and hmac.compare_digest(current, expected_identity):
                return finish(None, source='existing_tcp', connect_key=key)
            if key == endpoint.connect_key:
                endpoint_conflict = 'tcp_identity_unavailable' if current is None else 'tcp_identity_mismatch'
        if endpoint_conflict:
            return finish(endpoint_conflict)

        stage = 'usb_tmode'
        budget()
        mode_switch_attempted = True
        mode = call(client.run, '-t', serial, 'tmode', 'port', str(port), limit=3)
        if not mode.ok or not _MODE_ACK.fullmatch(mode.stdout.strip()):
            return finish('tmode_failed_or_unacknowledged')
        stage = 'tcp_connect'
        connected = call(client.connect_tcp, endpoint, limit=5)
        if not connected.ok or not _CONNECT_ACK.fullmatch(connected.stdout.strip()):
            return finish('tcp_connect_failed_or_unacknowledged')

        stage = 'tcp_target'
        receipt, targets = call(client.list_targets, limit=3)
        matched = [target for target in targets if target.connect_key == endpoint.connect_key]
        if not receipt.ok or len(matched) != 1 or matched[0].transport != 'tcp' or matched[0].state not in _READY:
            return finish('expected_tcp_target_unavailable')
        stage = 'tcp_identity'
        identity = identity_for(endpoint.connect_key)
        if identity is None or not hmac.compare_digest(identity, expected_identity):
            return finish('tcp_identity_unavailable' if identity is None else 'tcp_identity_mismatch')
        return finish(None, source='usb_tmode_tconn', connect_key=endpoint.connect_key)
    except _PreparationInterrupted as exc:
        return finish(str(exc))
    except (OSError, HdcError):
        return finish('hdc_command_unavailable')


@dataclass(frozen=True)
class ExistingTcpConfig:
    endpoint: TcpEndpoint
    connection_scope: str

    def __post_init__(self):
        if not isinstance(self.endpoint, TcpEndpoint) or not isinstance(self.connection_scope, str) or not self.connection_scope:
            raise ValueError('explicit endpoint and connection scope required')


def assess_existing_tcp(config: ExistingTcpConfig, discovery, *, previous_scope=None):
    """Assess an already collected discovery snapshot; does not verify a phone.

    A TCP label proves only the HDC logical channel, never Wi-Fi or physical
    identity. Loss/reconnect requires an explicit new session, never fallback.
    """
    base = {'phase': 'W0', 'execution': 'pure_snapshot_assessment',
            'connect_key': config.endpoint.connect_key, 'connection_scope': config.connection_scope,
            'configuration_supported': False, 'auto_reconnect': False,
            'physical_link': None, 'physical_link_reason': 'tcp_does_not_prove_wifi',
            'physical_identity': None, 'identity_reason': 'cross_transport_identity_unverified_no_merge',
            'device_capability': 'unverified', 'reconnect_policy': 'manual_new_session'}
    if previous_scope is not None and previous_scope != config.connection_scope:
        return {**base, 'status': 'new_session_required', 'reason': 'connection_scope_changed'}
    if discovery.get('status') != 'complete':
        return {**base, 'status': discovery.get('status', 'failed'),
                'reason': 'discovery_not_complete', 'failure': discovery.get('failure')}
    matches = [t for t in discovery.get('devices', []) if t['connect_key'] == config.endpoint.connect_key]
    if len(matches) > 1:
        return {**base, 'status': 'rejected', 'reason': 'ambiguous_duplicate_connect_key'}
    if not matches or matches[0]['state'] not in ('ready', 'connected'):
        return {**base, 'status': 'unavailable', 'reason': 'existing_target_absent_or_unavailable'}
    target = matches[0]
    if target.get('transport') != 'tcp':
        return {**base, 'status': 'rejected', 'reason': 'tcp_not_reported_by_hdc'}
    return {**base, 'status': 'existing_target_observed', 'reason': 'explicit_hdc_tcp_snapshot_only',
            'transport_source': 'hdc list targets -v', 'raw_target_line': target.get('raw', '')}


class TcpConnector:
    """W1 opt-in; never switches mode, scans, pairs, retries or falls back to USB.

    Cancellation is checked before/after synchronous calls, not an immediate
    interrupt. A timed-out/cancelled tconn may already have changed connection
    state. Do not auto-remove it or resume an old capture.
    """
    def __init__(self, client, *, enabled=False, timeout_s=10, caches=()):
        if type(enabled) is not bool or not math.isfinite(timeout_s) or not 0 < timeout_s <= 30:
            raise ValueError('explicit bool enabled and timeout 0..30 seconds required')
        self.client, self.enabled, self.timeout_s = client, enabled, timeout_s
        self.caches = tuple(caches)

    def describe(self):
        return {'phase': 'W1_offline_implementation', 'enabled': self.enabled,
            'operation': 'explicit_endpoint_tconn_then_target_list', 'pairing': False,
            'mode_switch': False, 'auto_reconnect': False, 'usb_fallback': False,
            'retail_support': 'unverified', 'physical_link': None,
            'capture_capability': 'unknown', 'timeout_s': self.timeout_s,
            'verified_stop_upper_bound_seconds': None}

    def invalidate(self, scope):
        for cache in self.caches:
            cache.invalidate(scope)

    def connect(self, config: ExistingTcpConfig, stop_event=None, *, session_active=False):
        if not isinstance(config, ExistingTcpConfig):
            raise ValueError('validated ExistingTcpConfig required')
        base = {'connect_key': config.endpoint.connect_key, 'connection_scope': config.connection_scope,
            'evidence': {}, 'new_session_required': True, 'physical_identity': None,
            'identity_reason': 'usb_tcp_identity_unverified_no_merge', 'wifi_verified': False,
            'capture_capability': 'unknown', 'retail_support': 'unverified'}
        if not self.enabled:
            return {**base, 'status': 'disabled', 'reason': 'explicit_opt_in_required'}
        if session_active:
            return {**base, 'status': 'rejected', 'reason': 'stop_active_session_before_connection_change'}
        if getattr(self.client, 'output_budget_bytes', None) is None:
            return {**base, 'status': 'rejected', 'reason': 'bounded_client_required'}
        if stop_event is not None and stop_event.is_set():
            return {**base, 'status': 'cancelled', 'reason': 'cancelled_before_command', 'connection_state': 'not_observed'}
        self.invalidate(config.connection_scope)
        evidence = {}
        try:
            response = self.client.connect_tcp(config.endpoint, timeout_s=self.timeout_s)
            evidence['connect'] = asdict(response)
            if stop_event is not None and stop_event.is_set():
                return {**base, 'status': 'cancelled', 'reason': 'cancelled_after_synchronous_command',
                        'evidence': evidence, 'connection_state': 'unknown_may_be_connected'}
            if not response.ok:
                return {**base, 'status': 'failed', 'failure': classify_failure(result=response),
                        'evidence': evidence, 'connection_state': 'unknown'}
            if not _CONNECT_ACK.fullmatch(response.stdout.strip()):
                return {**base, 'status': 'failed', 'reason': 'unrecognized_connect_acknowledgement', 'evidence': evidence}
            result, targets = self.client.list_targets()
            evidence['targets'] = asdict(result)
            if stop_event is not None and stop_event.is_set():
                return {**base, 'status': 'cancelled', 'reason': 'cancelled_after_target_verification', 'evidence': evidence,
                        'connection_state': 'unknown_may_be_connected'}
            if not result.ok:
                return {**base, 'status': 'failed', 'failure': classify_failure(result=result), 'evidence': evidence}
            assessment = assess_existing_tcp(config, {'status': 'complete', 'devices': [asdict(t) for t in targets]})
            return {**base, 'status': 'connected_target_observed' if assessment['status'] == 'existing_target_observed' else 'failed',
                    'reason': assessment['reason'], 'evidence': evidence, 'assessment': assessment}
        except OSError as exc:
            return {**base, 'status': 'failed', 'failure': classify_failure(exception=exc),
                    'evidence': evidence, 'connection_state': 'unknown'}

    def observe(self, config, discovery):
        result = assess_existing_tcp(config, discovery)
        if result['status'] != 'existing_target_observed':
            self.invalidate(config.connection_scope)
        return result

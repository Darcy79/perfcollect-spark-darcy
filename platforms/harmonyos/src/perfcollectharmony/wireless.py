"""Pure W0 assessment and explicit, default-disabled W1 connector. No pairing."""
from __future__ import annotations

from dataclasses import dataclass
import ipaddress
import math
import re
from dataclasses import asdict
from .failures import classify_failure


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
            if not re.fullmatch(r'(?:Connect OK\.?|\[Info\]Target is connected, repeat (?:operation|opration)\.?)', response.stdout.strip()):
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

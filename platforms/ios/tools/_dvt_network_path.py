"""Short, redacted Instruments networking observation for a single process."""
import asyncio
import hashlib
import math
from pathlib import Path

from _dvt_device_snapshot import _BSD_INTERFACE, _network, MAX_INTERFACES, MAX_REPLY_FIELDS

WINDOW_S = 5
MAX_NOTIFICATIONS = 256
MAX_CONNECTIONS = 128
FORMAT = 'perfcollectios-dvt-network-path-v1'
_SDK_SHA256 = '694ee7259a301ac583d9173be3a3af910903337fd5c14168935db20b9a99d436'


def _uint(value, *, minimum=0):
    return type(value) is int and minimum <= value < 2**64


class NetworkObservation:
    def __init__(self, pid):
        self.pid = pid
        self.interfaces = {}
        self.connections = {}
        self.previous = {}
        self.active = set()
        self.counts = [0, 0, 0]
        self.invalid = [0, 0, 0]
        self.notifications = 0
        self.other = 0
        self.problem = None
        self.done = asyncio.Event()
        self.accepting = False

    def fail(self, reason):
        if self.problem is None:
            self.problem = reason
        self.done.set()

    def observe(self, message):
        if not self.accepting or self.problem is not None:
            return
        if self.notifications == MAX_NOTIFICATIONS:
            self.fail('notification_budget')
            return
        self.notifications += 1
        if (not isinstance(message, (list, tuple)) or len(message) != 2 or
                type(message[0]) is not int or not 0 <= message[0] <= 2 or
                not isinstance(message[1], (list, tuple))):
            self.other += 1
            return
        kind, payload = message
        self.counts[kind] += 1
        if len(payload) != (2, 8, 11)[kind]:
            self.invalid[kind] += 1
            return
        if kind == 0:
            self._interface(payload)
        elif kind == 1:
            self._connection(payload)
        else:
            self._update(payload)

    def _interface(self, payload):
        index, name = payload
        if not _uint(index, minimum=1) or type(name) is not str or not 1 <= len(name) <= 32:
            self.invalid[0] += 1
            return
        # Remember that an index is used even for an interface we cannot safely show.
        if index in self.interfaces and self.interfaces[index] != name:
            self.fail('conflicting_interface_index')
        elif index not in self.interfaces and len(self.interfaces) == MAX_INTERFACES:
            self.fail('interface_budget')
        else:
            self.interfaces[index] = name

    def _connection(self, payload):
        # Fields 0 and 1 are socket addresses. Do not access or parse them.
        index, pid, serial = payload[2], payload[3], payload[6]
        if not all(_uint(value, minimum=1) for value in (index, pid, serial)):
            self.invalid[1] += 1
            return
        identity = (pid, index)
        if serial in self.connections and self.connections[serial] != identity:
            self.fail('conflicting_connection_serial')
        elif serial not in self.connections and len(self.connections) == MAX_CONNECTIONS:
            self.fail('connection_budget')
        else:
            self.connections[serial] = identity

    def _update(self, payload):
        rx, tx, serial, stamp = payload[1], payload[3], payload[9], payload[10]
        if not all(_uint(value) for value in (rx, tx, serial, stamp)):
            self.invalid[2] += 1
            return
        connection = self.connections.get(serial)
        if connection is None or connection[0] != self.pid or connection[1] not in self.interfaces:
            return
        previous = self.previous.get(serial)
        if previous is not None:
            old_rx, old_tx, old_stamp = previous
            if stamp <= old_stamp:
                return
            if rx >= old_rx and tx >= old_tx and (rx > old_rx or tx > old_tx):
                self.active.add(serial)
        self.previous[serial] = (rx, tx, stamp)

    def project(self, inventory, *, same_instance):
        kinds = {row['interface']: row['reported_kind'] for row in inventory}
        active = {self.interfaces[self.connections[serial][1]] for serial in self.active}
        active_interfaces = [{'interface': name, 'reported_kind': kinds.get(name, 'unknown')}
                             for name in sorted(active) if _BSD_INTERFACE.fullmatch(name)]
        seen = {row['reported_kind'] for row in active_interfaces} & {'wifi', 'cellular'}
        path = 'unknown'
        reason = self.problem or ('process_instance_unverified' if not same_instance else None)
        if reason is None and any(self.invalid):
            reason = 'unsupported_event_fields'
        if reason is None:
            if seen == {'wifi', 'cellular'}:
                path = 'mixed'
            elif seen:
                path = next(iter(seen))
            else:
                reason = 'no_classified_active_interface' if active else 'no_target_counter_growth'
        event_types = ('interface', 'connection', 'update')
        return {'scope': 'observed_target_process_connections', 'path': path, 'reason': reason,
                'active_interfaces': active_interfaces if same_instance and not self.problem else [],
                'event_counts': dict(zip(event_types, self.counts)),
                'invalid_event_counts': dict(zip(event_types, self.invalid)),
                'other_notifications': self.other, 'notifications': self.notifications}


def _instance(rows, pid, name, date_type):
    if not isinstance(rows, list) or len(rows) > 4096:
        return None
    matches = [row for row in rows if isinstance(row, dict) and type(row.get('pid')) is int and row['pid'] == pid]
    if len(matches) != 1 or matches[0].get('name') != name:
        return None
    row = matches[0]
    identity = {}
    for key in ('uniqueID', 'startAbsTime'):
        value = row.get(key)
        if _uint(value, minimum=1):
            identity[key] = value
    date = row.get('startDate')
    if isinstance(date, date_type) and math.isfinite(date.timestamp) and date.timestamp > 0:
        identity['startDate'] = date.timestamp
    return identity or None


def prepare_network_monitor():
    from pymobiledevice3.dtx import dtx_on_dispatch, dtx_on_notification
    from pymobiledevice3.dtx.ns_types import NSDate
    from pymobiledevice3.dtx_service import DtxService
    from pymobiledevice3.services.dvt.instruments import network_monitor

    with Path(network_monitor.__file__).open('rb') as source:
        digest = hashlib.sha256(source.read(16 * 1024 + 1)).hexdigest()
    if digest != _SDK_SHA256:
        raise ValueError('Unsupported networking service source')

    def monitor(dvt, observation):
        class ObservationService(network_monitor.NetworkMonitorService):
            @dtx_on_notification
            async def _on_notification(self, payload):
                observation.observe(payload)

            @dtx_on_dispatch
            async def _on_dispatch(self, selector, *args):
                observation.observe((selector, args))

            def on_closed(self, reason=''):
                if observation.accepting:
                    observation.fail('network_channel_closed')
                super().on_closed(reason)

        class Monitor(DtxService[ObservationService]):
            pass

        return Monitor(dvt)

    return monitor, NSDate


async def read_network_path(info, dvt, monitor_factory, date_type, budget, call, pid, name, result):
    obs = NetworkObservation(pid)
    result.update(network_path=obs.project([], same_instance=False), process_instance_matched=False,
                  monitor_cleanup='not_started')
    raw = await call(info.network_information(), 'network_inventory', 3)
    if not isinstance(raw, dict) or len(raw) > MAX_REPLY_FIELDS:
        result['network_path']['reason'] = 'interface_inventory_unavailable'
        result['status'] = 'partial'
        return
    inventory = _network(raw)['interfaces']
    del raw
    result['interface_inventory'] = inventory
    rows = await call(info.service.running_processes(), 'process_before', 3)
    before = _instance(rows, pid, name, date_type)
    del rows
    if before is None:
        result['status'] = 'partial'
        return
    monitor = monitor_factory(dvt, obs)
    await call(monitor.connect(), 'network_channel', 2)
    wire_before = budget.wire_bytes
    try:
        obs.accepting = True
        result['monitor_cleanup'] = 'pending'
        await call(monitor.service.start_monitoring(), 'network_start', 2)
        result['network_monitor_started'] = True

        async def receive_window():
            try:
                await asyncio.wait_for(obs.done.wait(), WINDOW_S)
            except TimeoutError:
                pass

        await call(receive_window(), 'network_window', WINDOW_S + 1)
    finally:
        obs.accepting = False
        try:
            await call(monitor.service.stop_monitoring(), 'network_stop', 2)
            result['monitor_cleanup'] = 'stopped'
        except Exception as exc:
            result.update(monitor_cleanup='failed', monitor_cleanup_error_type=type(exc).__name__)
            obs.fail('network_stop_unconfirmed')
        finally:
            result['monitor_dtx_wire_bytes'] = budget.wire_bytes - wire_before
    if result['monitor_cleanup'] != 'stopped':
        result['network_path'] = obs.project(inventory, same_instance=False)
        return
    rows = await call(info.service.running_processes(), 'process_after', 3)
    same_instance = _instance(rows, pid, name, date_type) == before
    result.update(process_instance_matched=same_instance, network_path=obs.project(inventory, same_instance=same_instance))
    result['status'] = 'partial' if obs.problem or any(obs.invalid) or not same_instance else 'complete'

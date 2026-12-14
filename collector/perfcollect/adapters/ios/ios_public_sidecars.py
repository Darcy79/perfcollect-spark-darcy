"""Tail the SDK's committed local journals independently of the DVT worker ACK."""
from collections import deque
import time

from perfcollect.adapters.ios.ios_continuous_contract import SIDECAR_POINT_LIMITS
from perfcollect.adapters.ios.ios_network_state import validate as validate_network_state


class SidecarTail:
    def __init__(self, name, reader, directory, publish):
        self.name = name
        self.reader = reader
        self.directory = directory
        self.publish = publish
        self.cursor = reader.Cursor()
        self.pending = deque()
        self.future = None
        self.next_read = 0
        self.published = 0
        self.read_error = None

    def _publish_one(self):
        point = self.pending[0]
        seq = point['point_seq']
        if type(seq) is not int or seq != self.published or seq >= SIDECAR_POINT_LIMITS[self.name]:
            raise ValueError(f'Invalid {self.name} public sequence')
        if self.name == 'network_state':
            validate_network_state(point, seq)
        if self.publish(point) is not True:
            raise ValueError(f'{self.name} receiver rejected point')
        self.published += 1
        self.pending.popleft()

    def _take_read(self):
        self.cursor, points = self.future.result()
        self.pending.extend(points)
        self.future = None

    def poll(self, pool):
        # Only the public owner writes events. Reader tasks never touch IPC or
        # public state. One bounded batch per source can be outstanding.
        if self.read_error is not None:
            return
        if self.future is not None and self.future.done():
            try:
                self._take_read()
            except Exception as exc:
                self.read_error = exc
                return
        if self.pending:
            self._publish_one()
        elif self.future is None and time.monotonic() >= self.next_read:
            self.future = pool.submit(self.reader.read_committed_points, self.directory, self.cursor)
            self.next_read = time.monotonic() + 0.5

    def finish(self):
        if self.read_error is not None:
            raise self.read_error
        if self.future is not None:
            self._take_read()
        while self.pending:
            self._publish_one()
        if not self.directory.exists() and self.published == 0:
            return
        seal = self.reader.verify_seal(self.directory)
        if seal is None:
            raise ValueError(f'{self.name} terminal seal missing')
        while self.cursor != seal[1]:
            self.cursor, points = self.reader.read_committed_points(self.directory, self.cursor, through=seal[1])
            if not points:
                raise ValueError(f'{self.name} terminal prefix incomplete')
            self.pending.extend(points)
            while self.pending:
                self._publish_one()


def public_tails(root, directory, temperature, network):
    from platform_paths import use_backend_source
    if temperature is not None or network is not None:
        use_backend_source(root, 'perfcollectios')
    tails = []
    if temperature is not None:
        from perfcollectios import temperature_sidecar
        tails.append(SidecarTail('temperature', temperature_sidecar, directory / 'temperature', temperature))
    if network is not None:
        from perfcollectios import network_state_sidecar
        tails.append(SidecarTail('network_state', network_state_sidecar, directory / 'network-state', network))
    return tails

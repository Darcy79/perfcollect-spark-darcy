"""Bounded offline stream-design prototype; never used by the batch collector.

Decoded rounds are provisional, even before a finish marker. Iterator close is
tested locally; it does not establish cancellation of a blocked HDC read or
termination of a remote SP_daemon. Both need a retail-device experiment.
"""
from __future__ import annotations

from .parser import ORDER_LINE


class IncrementalError(ValueError):
    pass


class IncrementalRounds:
    def __init__(self, *, max_bytes=8*1024*1024, max_line_bytes=65536, max_round_bytes=1024*1024):
        if any(type(v) is not int or v <= 0 for v in (max_bytes, max_line_bytes, max_round_bytes)):
            raise ValueError('positive byte budgets required')
        self.max_bytes, self.max_line_bytes, self.max_round_bytes = max_bytes, max_line_bytes, max_round_bytes
        self.total = 0
        self.buffer = b''
        self.current = None
        self.round_bytes = 0
        self.next_order = 0
        self.finished = self.cancelled = False
        self.rounds = 0

    def _emit(self):
        if self.current is None:
            raise IncrementalError('finish marker without a round')
        item = {'status': 'provisional', 'fields': self.current}
        self.current = None
        self.round_bytes = 0
        self.rounds += 1
        return item

    def _line(self, raw):
        if len(raw) > self.max_line_bytes:
            raise IncrementalError('line byte budget exceeded')
        try:
            line = raw.decode('utf-8').strip()
        except UnicodeDecodeError as exc:
            raise IncrementalError('invalid UTF-8 stream') from exc
        if not line:
            return []
        if self.finished:
            raise IncrementalError('nonempty output after finish marker')
        if line == 'command exec finished!':
            item = self._emit()
            self.finished = True
            return [item]
        match = ORDER_LINE.fullmatch(line)
        if match is None:
            raise IncrementalError('unrecognized stream line')
        order, key, value = match.groups()
        items = []
        if int(order) == 0:
            if self.current is not None:
                items.append(self._emit())
            self.current = {}
            self.next_order = 0
        if self.current is None or int(order) != self.next_order or key in self.current:
            raise IncrementalError('field order/duplicate key invalid')
        self.round_bytes += len(raw)
        if self.round_bytes > self.max_round_bytes:
            raise IncrementalError('round byte budget exceeded')
        self.current[key] = value.strip()
        self.next_order += 1
        return items

    def feed(self, data: bytes, *, on_round=None):
        if self.cancelled:
            raise IncrementalError('decoder already cancelled')
        self.total += len(data)
        if self.total > self.max_bytes:
            raise IncrementalError('stream byte budget exceeded')
        self.buffer += data
        items = []
        lines = self.buffer.split(b'\n')
        self.buffer = lines.pop()
        for raw in lines:
            ready = self._line(raw)
            if on_round is None:
                items.extend(ready)
            else:
                for item in ready: on_round(item)
        if len(self.buffer) > self.max_line_bytes:
            raise IncrementalError('line byte budget exceeded')
        return items

    def finish(self, *, on_round=None):
        items = []
        if self.cancelled:
            raise IncrementalError('decoder cancelled, no completed capture')
        if self.buffer:
            items.extend(self._line(self.buffer))
            self.buffer = b''
        if not self.finished or not self.rounds:
            raise IncrementalError('EOF without a complete finish marker')
        if on_round is not None:
            for item in items: on_round(item)
            return []
        return items

    def cancel(self):
        self.cancelled = True
        self.buffer = b''
        self.current = None


def preview_stream(source, *, raw_sink, on_round, stop_event, **budgets):
    """Save received bytes before parsing and close an owned source on all paths.

    This cooperative reader cannot promise interruption while next(source)
    blocks. No process is spawned and no device command is run here.
    """
    decoder = IncrementalRounds(**budgets)
    received = 0
    try:
        iterator = iter(source)
        while not stop_event.is_set():
            try:
                data = next(iterator)
            except StopIteration:
                for item in decoder.finish():
                    on_round(item)
                return {'status': 'preview_complete', 'provisional_rounds': decoder.rounds,
                        'received_bytes': received, 'device_incremental_capability': 'unverified'}
            received += len(data)
            raw_sink(data)
            if stop_event.is_set():
                break
            for item in decoder.feed(data):
                on_round(item)
        decoder.cancel()
        return {'status': 'cancelled', 'provisional_rounds': decoder.rounds,
                'received_bytes': received, 'device_incremental_capability': 'unverified'}
    finally:
        close = getattr(source, 'close', None)
        if close is not None:
            close()

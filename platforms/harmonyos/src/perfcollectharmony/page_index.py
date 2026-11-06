"""Bounded sparse byte indexes for fully validated historical captures."""

from __future__ import annotations

from collections import OrderedDict
from copy import deepcopy
import json
from pathlib import Path
from threading import Lock

from .report import ReportError, load_capture, load_view_page, project_sample, report_state, VIEW_META_KEYS

VIEW_KEYS = VIEW_META_KEYS


def _signature(path):
    stat = path.stat()
    return (stat.st_mtime_ns, stat.st_ctime_ns, stat.st_size, stat.st_ino)


class PageIndexCache:
    """Cache metadata and every 500th sample position, never raw samples.

    A shared checkpoint budget bounds all indexes. Oversized files use the
    validated streaming loader instead. The lock coalesces simultaneous builds.
    """

    def __init__(self, *, capacity=8, checkpoint_budget=4096, stride=500):
        if any(type(v) is not int or v <= 0 for v in (capacity, checkpoint_budget, stride)):
            raise ValueError('index budgets must be positive integers')
        self.capacity = capacity
        self.checkpoint_budget = checkpoint_budget
        self.stride = stride
        self._entries = OrderedDict()
        self._lock = Lock()

    def load(self, path: Path, *, offset=0, limit=500):
        if type(offset) is not int or offset < 0 or type(limit) is not int or not 1 <= limit <= 1000:
            raise ValueError('offset 必须非负，limit 必须为 1–1000')
        path = path.resolve()
        with self._lock:
            signature = _signature(path)
            entry = self._entries.pop(path, None)
            if entry is None or entry['signature'] != signature:
                checkpoints = []
                overflow = False

                def remember(row, position):
                    nonlocal overflow
                    if row['round'] % self.stride == 0:
                        if len(checkpoints) < self.checkpoint_budget:
                            checkpoints.append(position)
                        else:
                            overflow = True

                meta, _ = load_capture(path, compact=True, limit=0,
                                       _on_sample_position=remember)
                if _signature(path) != signature:
                    raise ReportError('读取期间采集文件发生变化，请重试')
                if overflow:
                    page = load_view_page(path, offset=offset, limit=limit)
                    if _signature(path) != signature:
                        raise ReportError("读取期间采集文件发生变化，请重试")
                    return page
                entry = {'signature': signature, 'checkpoints': checkpoints,
                         'first_ts': meta['_first_ts'], 'total': meta['_total_count'],
                         'meta': {key: meta.get(key) for key in VIEW_KEYS}}
            total = entry['total']
            points = []
            if offset < total:
                checkpoint = offset // self.stride
                round_number = checkpoint * self.stride
                with path.open('rb') as handle:
                    handle.seek(entry['checkpoints'][checkpoint])
                    for line in handle:
                        if not line.strip():
                            continue
                        row = json.loads(line)
                        if row.get('event') != 'sample':
                            continue
                        if row.get('round') != round_number:
                            raise ReportError('分页索引与采集文件不符')
                        if round_number >= offset:
                            points.append(project_sample(row, entry['first_ts']))
                            if len(points) >= limit:
                                break
                        round_number += 1
                if len(points) != min(limit, total - offset):
                    raise ReportError('分页样本数与已校验记录不符')
            if _signature(path) != signature:
                raise ReportError('读取期间采集文件发生变化，请重试')
            self._entries[path] = entry
            while (len(self._entries) > self.capacity or
                   sum(len(e['checkpoints']) for e in self._entries.values()) > self.checkpoint_budget):
                self._entries.popitem(last=False)
            meta = deepcopy(entry['meta'])
            if meta.get('capture_mode') == 'session':
                meta['report_result'] = report_state(path)
            return {'meta': meta, 'points': points,
                    'page': {'offset': offset, 'limit': limit, 'total': total,
                             'has_next': offset + len(points) < total}}

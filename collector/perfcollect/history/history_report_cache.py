"""Per-service report reuse. Only metadata operations run under the cache lock."""
from collections import OrderedDict
from concurrent.futures import Future
from dataclasses import dataclass
import json
import os
import sys
import threading

from perfcollect.metrics.network_traffic import android_network_chart_rows


def _version(st):
    return st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns


def _json_size(value):
    """Conservative charge for small raw JSON trees, including keys and containers."""
    todo = [value]
    size = 0
    while todo:
        item = todo.pop()
        size += sys.getsizeof(item)
        if isinstance(item, dict):
            todo.extend(item)
            todo.extend(item.values())
        elif isinstance(item, list):
            todo.extend(item)
    return size


@dataclass
class _Entry:
    version: tuple
    value: object
    points: int
    size: int


class ReportCache:
    """One shared byte budget for independent views. In-flight work has its own limit."""
    def __init__(self, *, max_bytes=32 * 1024 * 1024, max_entries=50, max_points=50000):
        self.max_bytes = max_bytes
        self.max_entries = max_entries
        self.max_points = max_points
        self.entries = OrderedDict()
        self.bytes_used = self.points = 0
        self._lock = threading.Lock()
        self._pending = {}
        self._readers = threading.BoundedSemaphore(2)

    def _remove(self, key):
        entry = self.entries.pop(key, None)
        if entry is not None:
            self.bytes_used -= entry.size
            self.points -= entry.points

    def invalidate(self, path):
        path = os.path.normcase(path)
        with self._lock:
            for key in list(self.entries):
                if key[0] == path:
                    self._remove(key)
            # Existing readers may finish for their callers, but cannot republish.
            for key in list(self._pending):
                if key[0] == path:
                    del self._pending[key]

    def _store(self, key, entry):
        self._remove(key)
        if entry.size > self.max_bytes:
            return
        self.entries[key] = entry
        self.bytes_used += entry.size
        self.points += entry.points
        # One long trace may exceed the point count, never the memory budget.
        while (self.bytes_used > self.max_bytes or len(self.entries) > self.max_entries
               or (self.points > self.max_points and len(self.entries) > 1)):
            self._remove(next(iter(self.entries)))

    def _load(self, path, st, view, build):
        key = (os.path.normcase(path), view)
        version = _version(st)
        with self._lock:
            entry = self.entries.get(key)
            if entry is not None and entry.version == version:
                self.entries.move_to_end(key)
                return entry.value
            if entry is not None:
                self._remove(key)
            current = self._pending.get(key)
            owner = current is None or current[0] != version
            if owner:
                # A newer version takes the right to publish immediately, even
                # if the earlier reader already passed its final stat check.
                current = self._pending[key] = (version, Future())
        future = current[1]
        if not owner:
            return future.result()
        try:
            with self._readers:
                value, points, cost = build()
                if cost:
                    try:
                        unchanged = _version(os.stat(path)) == version
                    except OSError:
                        unchanged = False
                    if unchanged:
                        with self._lock:
                            if self._pending.get(key) is current:
                                self._store(key, _Entry(version, value, points, cost))
            future.set_result(value)
            return value
        except BaseException as error:
            future.set_exception(error)
            raise
        finally:
            with self._lock:
                if self._pending.get(key) is current:
                    del self._pending[key]

    def read(self, path, st, chart_view=False):
        from platform_capture import read_report_rows

        def raw():
            rows = read_report_rows(path)
            header = rows[0] if rows else {}
            # Full exports and evidence can contain very large native observations.
            # Only small, standalone legacy documents merit retaining a Python tree.
            keep = (st.st_size <= 256 * 1024 and not header.get('format')
                    and not header.get('event_capacity_profile')
                    and header.get('fps_window_mode') != 'preserved')
            return rows, len(rows), _json_size(rows) if keep else 0

        if not chart_view:
            return self._load(path, st, 'raw', raw)

        from perfcollect.history.history_chart_cache import MIN_REPORT, harmony_chart_key, report_key
        if chart_view == 'compact' and st.st_size >= MIN_REPORT:
            with open(path, 'rb') as stream:
                meta = json.loads(stream.readline(8 * 1024 * 1024 + 2))
            from perfcollect.adapters.builtin_platforms import legacy_chart_is_self_contained
            if legacy_chart_is_self_contained(meta):
                def android():
                    rows = android_network_chart_rows(read_report_rows(path))
                    body = json.dumps(rows, ensure_ascii=False).encode('utf-8')
                    return body, len(rows), sys.getsizeof(body)
                return self._load(path, st, 'android', android)
            platform = meta.get('platform')
            if platform in ('ios', 'harmonyos') and meta.get('format') == 'perfcollect-platform-v1':
                digest = report_key(path)
                chart_key = digest
                ram = None
                if platform == 'harmonyos':
                    from perfcollect.devices.device_specs import history_ram
                    ram = history_ram(meta)
                    chart_key = harmony_chart_key(digest, ram or meta.get('device_info') or {})
                else:
                    from perfcollect.adapters.ios.ios_history_threads import history_key
                    chart_key = history_key(path, digest, None if meta.get('continuous_request') else meta.get('session_id'))

                def platform_body():
                    return _platform_body(path, platform, digest, chart_key, ram), 0, 0
                return self._load(path, st, chart_key, platform_body)

        def uncached():
            rows = read_report_rows(path, verify_evidence=False, chart_view=chart_view)
            return android_network_chart_rows(rows), 0, 0
        return self._load(path, st, chart_view, uncached)


def _platform_body(path, platform, key, chart_key, ram):
    """Keep the existing disk cache as the sole persistent copy of platform bodies."""
    from perfcollect.history.history_chart_cache import lookup, projection_digest, publish_body
    from platform_capture import read_events, read_report_rows
    from perfcollect.reports.platform_export import history_chart_body
    cached = lookup(chart_key)
    if cached is not None:
        return cached
    digest = projection_digest()
    events = read_events(path, digest=digest)
    if platform == 'harmonyos':
        from perfcollect.reports.report_zip import remember_history_evidence
        events = remember_history_evidence(events, key, digest)
    elif platform == 'ios':
        from perfcollect.adapters.ios.ios_history_threads import chart_events
        events = chart_events(path, events)
    body, complete = history_chart_body(events, confirmed_ram=ram)
    if digest.digest() == key:
        return publish_body(chart_key, body, complete)
    return read_report_rows(path, verify_evidence=False, chart_view='compact')

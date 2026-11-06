"""Read-only inventory of local capture runs and their reports."""

from __future__ import annotations

import json
from pathlib import Path
import re
import threading
from copy import deepcopy

from .report import report_state


RUN_ID = re.compile(r"^[0-9]{8}_[0-9]{6}$")


def run_file_path(output: Path, run_id: str, filename: str) -> Path:
    if not RUN_ID.fullmatch(run_id):
        raise ValueError("无效的采集记录 ID")
    if filename not in {"capture.jsonl", "capture.html"}:
        raise ValueError("无效的采集文件名")
    root = output.resolve()
    candidate = (root / run_id / filename).resolve()
    if not candidate.is_relative_to(root):
        raise ValueError("采集文件路径超出数据目录")
    return candidate


def report_path(output: Path, run_id: str) -> Path:
    return run_file_path(output, run_id, "capture.html")


def _read_run(capture: Path) -> dict[str, object]:
    info: dict[str, object] = {
        "run_id": capture.parent.name, "package": None, "sample_count": 0,
        "status": "incomplete", "has_report": capture.with_suffix(".html").is_file(),
    }
    declared_rounds = None
    capture_mode = None
    try:
        with capture.open(encoding="utf-8") as handle:
            for line in handle:
                if not line.strip():
                    continue
                row = json.loads(line)
                if not isinstance(row, dict):
                    raise ValueError("JSONL 行不是对象")
                if row.get("event") == "meta":
                    info["package"] = row.get("package")
                    declared_rounds = row.get("rounds")
                    capture_mode = row.get("capture_mode")
                elif row.get("event") == "sample":
                    info["sample_count"] = int(info["sample_count"]) + 1
                elif row.get("event") == "end":
                    info["status"] = row.get("status") or "invalid"
                    info["reason"] = row.get("reason")
        # M1 bounded captures have no end row but declare a fixed count.
        if (info["status"] == "incomplete" and capture_mode != "session" and
                declared_rounds == info["sample_count"]):
            info["status"] = "complete"
    except (OSError, ValueError, TypeError, json.JSONDecodeError):
        info["status"] = "invalid"
    info["report_result"] = report_state(capture)
    return info


def _signature(capture: Path) -> tuple:
    values = []
    for path in (capture, capture.with_suffix('.html'), capture.with_name('report_error.json')):
        try:
            stat = path.stat()
            values.append((stat.st_mtime_ns, stat.st_size, stat.st_ctime_ns, stat.st_ino))
        except OSError:
            values.append(None)
    return tuple(values)


class RunCatalog:
    """Server-owned bounded metadata cache; no sample/raw payloads are cached.

    Keep the newest runs rather than cycling every entry when inventory exceeds
    capacity. A lock coalesces concurrent list requests. Changing files are not
    admitted until the before/after signatures agree.
    """
    def __init__(self, output: Path, capacity: int = 128):
        if type(capacity) is not int or capacity < 1:
            raise ValueError('capacity 必须为正整数')
        self.output = output
        self.capacity = capacity
        self._entries = {}
        self._lock = threading.Lock()

    def list(self, active: dict[str, object] | None = None) -> list[dict[str, object]]:
        with self._lock:
            candidates = _candidates(self.output)
            admitted = set(candidates[:self.capacity])
            self._entries = {key: value for key, value in self._entries.items() if key in admitted}
            runs = []
            active_id = None
            if (isinstance(active, dict) and active.get('phase') in ('starting', 'running', 'stopping')
                    and isinstance(active.get('run_id'), str) and RUN_ID.fullmatch(active['run_id'])
                    and isinstance(active.get('package'), str)
                    and type(active.get('sample_count')) is int and active['sample_count'] >= 0):
                active_id = active['run_id']
            for capture in candidates:
                if capture.parent.name == active_id:
                    # Controller progress is published only after writer flush/fsync.
                    # Never admit a live shortcut as a validated on-disk cache entry.
                    self._entries.pop(capture, None)
                    runs.append({'run_id': active_id, 'package': active['package'],
                                 'sample_count': active['sample_count'], 'status': 'incomplete',
                                 'has_report': capture.with_suffix('.html').is_file(),
                                 'report_result': report_state(capture)})
                    continue
                signature = _signature(capture)
                cached = self._entries.get(capture)
                if cached is not None and cached[0] == signature:
                    info = cached[1]
                else:
                    info = _read_run(capture)
                    if capture in admitted and signature == _signature(capture):
                        self._entries[capture] = (signature, info)
                    else:
                        self._entries.pop(capture, None)
                runs.append(deepcopy(info))
            return runs


def _candidates(output: Path) -> list[Path]:
    if not output.is_dir():
        return []
    captures = []
    for directory in output.iterdir():
        if directory.is_symlink() or not directory.is_dir() or not RUN_ID.fullmatch(directory.name):
            continue
        capture = directory / 'capture.jsonl'
        if not capture.is_symlink() and capture.is_file():
            captures.append(capture)
    return sorted(captures, key=lambda path: path.parent.name, reverse=True)


def list_runs(output: Path) -> list[dict[str, object]]:
    """Uncached read API retained for callers outside the Web server."""
    return [_read_run(capture) for capture in _candidates(output)]

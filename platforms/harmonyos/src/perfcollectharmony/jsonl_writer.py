"""Atomically publish one capture.jsonl file without replacing prior runs."""

from __future__ import annotations

from datetime import datetime
import json
import os
from pathlib import Path
import tempfile
from typing import Mapping, Sequence


def write_capture(
    output: Path, meta: Mapping[str, object], samples: Sequence[Mapping[str, object]],
    *, run_id: str | None = None,
) -> Path:
    run_id = run_id or datetime.now().strftime("%Y%m%d_%H%M%S")
    if not (len(run_id) == 15 and run_id[:8].isdigit() and run_id[8] == "_"
            and run_id[9:].isdigit()):
        raise ValueError("run_id 格式必须为 YYYYMMDD_HHMMSS")
    run_dir = output / run_id
    run_dir.mkdir(parents=True, exist_ok=False)
    path = run_dir / "capture.jsonl"
    temp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", newline="\n", dir=run_dir,
            prefix=".capture-", suffix=".tmp", delete=False,
        ) as handle:
            temp_path = Path(handle.name)
            for row in (meta, *samples):
                handle.write(json.dumps(row, ensure_ascii=False, separators=(",", ":")))
                handle.write("\n")
        os.replace(temp_path, path)
    finally:
        if temp_path is not None:
            temp_path.unlink(missing_ok=True)
    return path


class SessionJsonlWriter:
    """One-owner, append-as-you-go writer for a capture session.

    This first Harmony session has one producer, so a background queue would add
    concurrency without a second writer to coordinate. Every accepted row is
    flushed and synced before the next device chunk starts.
    """

    def __init__(self, output: Path, *, run_id: str | None = None) -> None:
        run_id = run_id or datetime.now().strftime("%Y%m%d_%H%M%S")
        if not (len(run_id) == 15 and run_id[:8].isdigit() and run_id[8] == "_"
                and run_id[9:].isdigit()):
            raise ValueError("run_id 格式必须为 YYYYMMDD_HHMMSS")
        self.run_dir = output / run_id
        self.path = self.run_dir / "capture.jsonl"
        self._handle = None

    def __enter__(self) -> "SessionJsonlWriter":
        self.run_dir.mkdir(parents=True, exist_ok=False)
        self._handle = self.path.open("x", encoding="utf-8", newline="\n")
        return self

    def write(self, row: Mapping[str, object]) -> None:
        if self._handle is None:
            raise RuntimeError("JSONL writer 尚未打开")
        line = json.dumps(row, ensure_ascii=False, separators=(",", ":"))
        self._handle.write(line + "\n")
        self._handle.flush()
        os.fsync(self._handle.fileno())

    def __exit__(self, exc_type, exc_value, traceback) -> None:
        if self._handle is not None:
            self._handle.close()
            self._handle = None

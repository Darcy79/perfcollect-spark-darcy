"""One-capture-at-a-time lifecycle shared by CLI-independent Web controls."""

from __future__ import annotations

import math
from collections import deque
from pathlib import Path
import threading
from typing import Callable

from .hdc import HdcClient, find_hdc
from .sampling import build_command
from .session import SessionResult, run_session
from .report import project_sample


Runner = Callable[[str, float, int, str | None, str | None, threading.Event], SessionResult]


class CaptureController:
    """Own a single worker and its stop request; expose immutable status snapshots."""

    def __init__(self, output: Path, runner: Runner | None = None) -> None:
        self.output = output
        self._runner = runner or self._run_device
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._first_ts: int | None = None
        self._latest: deque[dict[str, object]] = deque(maxlen=300)
        self._status: dict[str, object] = {
            "phase": "idle", "package": None, "sample_count": 0,
            "run_id": None, "reason": None,
        }

    def _run_device(
        self, package: str, duration_s: float, chunk_rounds: int,
        connect_key: str | None, hdc: str | None, stop: threading.Event,
    ) -> SessionResult:
        client = HdcClient(find_hdc(hdc))
        target = client.select_target(connect_key)
        return run_session(client, target.connect_key, package, self.output,
                           duration_s=duration_s, chunk_rounds=chunk_rounds,
                           stop_event=stop, on_progress=self._set_progress)

    def _set_progress(
        self, sample_count: int, capture: Path, sample: dict[str, object] | None,
    ) -> None:
        with self._lock:
            self._status["sample_count"] = sample_count
            self._status["run_id"] = capture.parent.name
            if sample is not None:
                if self._first_ts is None:
                    self._first_ts = sample["ts"]
                self._latest.append(project_sample(sample, self._first_ts))

    def start(
        self, package: str, *, duration_s: float = 30, chunk_rounds: int = 10,
        connect_key: str | None = None, hdc: str | None = None,
    ) -> dict[str, object]:
        build_command(package, chunk_rounds)
        if not 1 <= chunk_rounds <= 10:
            raise ValueError("chunk_rounds 必须在 1 到 10 之间")
        if not math.isfinite(duration_s) or duration_s < 0:
            raise ValueError("duration_s 必须是有限的非负数")
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                raise RuntimeError("已有采集会话正在运行")
            self._stop = threading.Event()
            self._first_ts = None
            self._latest.clear()
            self._status = {"phase": "starting", "package": package,
                            "sample_count": 0, "run_id": None, "reason": None,
                            "chunk_rounds": chunk_rounds}
            self._thread = threading.Thread(
                target=self._work,
                args=(package, duration_s, chunk_rounds, connect_key, hdc, self._stop),
                daemon=True, name="harmony-capture",
            )
            self._thread.start()
            return dict(self._status)

    def _work(self, package, duration_s, chunk_rounds, connect_key, hdc, stop):
        with self._lock:
            self._status["phase"] = "stopping" if stop.is_set() else "running"
        try:
            result = self._runner(package, duration_s, chunk_rounds, connect_key, hdc, stop)
        except Exception as exc:
            with self._lock:
                self._status.update(phase="failed", reason=str(exc))
            return
        with self._lock:
            self._status.update(
                phase="complete" if result.status == "complete" else "failed",
                sample_count=result.sample_count,
                run_id=result.capture.parent.name,
                reason=result.reason,
                report_result={"status": "failed" if result.report_error else
                               ("complete" if result.report else "missing"),
                               "reason": result.report_error},
            )

    def stop(self) -> dict[str, object]:
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                self._stop.set()
                self._status["phase"] = "stopping"
            return dict(self._status)

    def status(self) -> dict[str, object]:
        with self._lock:
            return dict(self._status)

    def latest(self) -> dict[str, object]:
        with self._lock:
            return {"package": self._status["package"],
                    "run_id": self._status["run_id"],
                    "points": list(self._latest)}

    def wait(self, timeout: float | None = None) -> bool:
        with self._lock:
            thread = self._thread
        if thread is not None:
            thread.join(timeout)
            return not thread.is_alive()
        return True

"""One bounded, read-only progress snapshot for the desktop's exclusive setup job."""
from contextlib import contextmanager
import logging
import os
import secrets
import threading
import time


class PreparationProgress:
    """The desktop update lock serializes writers. WebView can read concurrently."""

    def __init__(self):
        self._lock = threading.Lock()
        self._job = None
        self._stage_path = None

    def begin(self, platform, operation):
        with self._lock:
            self._started = time.monotonic()
            self._job = dict(platform=platform, operation=operation, stage='check',
                             received=0, total=None)

    def update(self, stage, received=0, total=None):
        with self._lock:
            if self._job is not None:
                self._job.update(stage=stage, received=received, total=total)

    def end(self):
        with self._lock:
            self._job = self._stage_path = None

    @contextmanager
    def installer_environment(self, folder):
        # Use the existing desktop state folder and a unique name, so an old
        # child cannot update the next job, even after an installer timeout.
        path = folder / ('setup-' + secrets.token_hex(12) + '.txt')
        with self._lock:
            self._stage_path = path
        try:
            yield {**os.environ, 'PERFCOLLECT_SETUP_PROGRESS': str(path)}
        finally:
            with self._lock:
                self._stage_path = None
            try:
                path.unlink(missing_ok=True)
            except OSError:
                logging.debug('Could not remove setup stage', exc_info=True)

    def snapshot(self):
        with self._lock:
            job, path = self._job, self._stage_path
        if job is None:
            return {}
        stage = None
        if path is not None:
            try:
                with path.open('rb') as stream:
                    value = stream.read(32)
                if value in (b'check', b'runtime', b'components', b'validate'):
                    stage = value.decode('ascii')
            except OSError:
                pass  # First notification pending or PowerShell is writing.
        with self._lock:
            if job is not self._job:
                return {}
            if stage and path == self._stage_path:
                job['stage'] = stage
            return {**job, 'elapsed_ms': int((time.monotonic() - self._started) * 1000)}

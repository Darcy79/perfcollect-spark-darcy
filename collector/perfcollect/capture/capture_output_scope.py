"""Platform-neutral ownership of one output directory and its open resources."""
import os

from perfcollect.storage.capture_storage import capture_paths
from perfcollect.storage.run_lock import CaptureRunLock


class CaptureOutputScope:
    def __init__(self, output_dir, platform, run_id):
        self.paths = capture_paths(output_dir, platform, run_id)
        self._lock = CaptureRunLock(output_dir, run_id, platform)
        self._closers = []

    def __enter__(self):
        self._lock.acquire()
        try:
            os.makedirs(self.paths.run_dir, exist_ok=False)
        except BaseException:
            self._lock.release()
            raise
        return self

    def own(self, close):
        """Register immediately after opening; returned callback closes at most once."""
        pending = True

        def close_once():
            nonlocal pending
            if pending:
                pending = False
                close()

        self._closers.append(close_once)
        return close_once

    def __exit__(self, kind, error, traceback):
        failures = []
        for close in reversed(self._closers):
            try:
                close()
            except BaseException as failure:
                failures.append(failure)
        try:
            self._lock.release()
        except BaseException as failure:
            failures.append(failure)
        if error is not None:
            for failure in failures:
                error.add_note(f"Output cleanup failed: {failure!r}")
        elif failures:
            primary = failures[0]
            for failure in failures[1:]:
                primary.add_note(f"Output cleanup failed: {failure!r}")
            raise primary
        return False

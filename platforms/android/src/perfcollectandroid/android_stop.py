"""Android recording cutoff for host-completed metric publications."""
import threading
import time

from perfcollect.capture.capture_session import CaptureSession
from perfcollect.capture.target_context import TargetContext


class AndroidCaptureSession(CaptureSession):
    def __init__(self):
        super().__init__()
        self.stop_ns = None
        # Ctrl+C may reenter the request on the main thread.
        self._stop_lock = threading.RLock()

    def request_stop(self):
        with self._stop_lock:
            if self.stop_ns is None:
                self.stop_ns = time.monotonic_ns()
            super().request_stop()

    def request_shutdown(self):
        self.request_stop()
        super().request_shutdown()


class AndroidTargetContext(TargetContext):
    def __init__(self, *args, cutoff_ns, **kwargs):
        super().__init__(*args, **kwargs)
        self._cutoff_ns = cutoff_ns

    def publish_if_current(self, mailbox, key, value, sampled_at, generation,
                           recording=None, expected_identity=None):
        if key == "gpu" and value.get("error") == "gpu_stopped":
            return False
        timing = (recording or {}).get("timing", {})
        completed = timing.get("host_completed_monotonic_ns",
                               timing.get("host_received_monotonic_ns"))
        completed_ns = time.monotonic_ns() if completed is None else int(completed)
        cutoff = self._cutoff_ns()
        if cutoff is not None and completed_ns > cutoff:
            return False
        return super().publish_if_current(mailbox, key, value, sampled_at, generation,
                                          recording, expected_identity)

    def seal_publication(self):
        publication = super().seal_publication()
        cutoff = self._cutoff_ns()
        if cutoff is not None:
            publication["stop_cutoff_host_monotonic_ns"] = str(cutoff)
        return publication

    def switch_target(self, package, process_pattern, resolver, pid,
                      collectors, mailbox, before_switch=None):
        def before_publish(old_target):
            cutoff = self._cutoff_ns()
            if cutoff is not None and time.monotonic_ns() >= cutoff:
                raise RuntimeError("Android 采集已停止，不能切换目标")
            if before_switch is not None:
                before_switch(old_target)

        return super().switch_target(package, process_pattern, resolver, pid,
                                     collectors, mailbox, before_switch=before_publish)

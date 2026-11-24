"""Optional per-call lifecycle evidence; never a remote cleanup certificate."""
from __future__ import annotations

from collections import deque
from contextvars import ContextVar
from copy import deepcopy
import hashlib
import threading
import time
from .failures import classify_failure

CURRENT_OBSERVATION = ContextVar('harmony_capture_observation', default=None)


class CaptureObservation:
    """One capture, bounded command summaries, caller-owned even if emit fails.

    request_stop records a caller request. If the caller sets its own Event,
    only the later backend observation is known. Do not backdate that request.
    """
    def __init__(self, max_commands=128, *, clock_ns=time.monotonic_ns):
        if type(max_commands) is not int or not 1 <= max_commands <= 1024:
            raise ValueError('max_commands must be 1..1024')
        self._clock = clock_ns
        self._lock = threading.RLock()
        self._commands = deque(maxlen=max_commands)
        self._inflight_commands = 0
        self._stop = None
        self._request_event = None
        self._data = {'clock_domain': 'host_monotonic_ns', 'started_host_monotonic_ns': None,
            'session_id': None,
            'stop_requested_host_monotonic_ns': None, 'stop_observed_host_monotonic_ns': None,
            'adapter_return_ready_host_monotonic_ns': None, 'adapter_raised_host_monotonic_ns': None,
            'cleanup_finished_host_monotonic_ns': None, 'cleanup_status': 'not_observed',
            'command_count': 0, 'commands_omitted': 0, 'command_inflight': False,
            'outcome': None, 'error_type': None, 'remote_cleanup': 'unverified',
            'platform_durable_end': 'caller_owned', 'verified_stop_upper_bound_seconds': None}

    def begin(self, stop, *, session_id=None):
        with self._lock:
            if self._data['started_host_monotonic_ns'] is not None:
                raise ValueError('use a fresh CaptureObservation for each collect call')
            if self._request_event is not None and self._request_event is not stop:
                raise ValueError('pre-recorded request belongs to a different stop event')
            self._stop = stop
            self._data['session_id'] = session_id
            self._data['started_host_monotonic_ns'] = self._clock()
            self.observe_stop()

    def request_stop(self, stop_event):
        with self._lock:
            if self._data['started_host_monotonic_ns'] is not None and stop_event is not self._stop:
                raise ValueError('stop event differs from the observed capture')
            if self._data['outcome'] is not None:
                raise RuntimeError('capture already finished; use a new observation')
            self._request_event = stop_event
            if self._data['stop_requested_host_monotonic_ns'] is None:
                self._data['stop_requested_host_monotonic_ns'] = self._clock()
            stop_event.set()

    def observe_stop(self):
        with self._lock:
            requested = self._stop is not None and self._stop.is_set()
            if requested and self._data['stop_observed_host_monotonic_ns'] is None:
                self._data['stop_observed_host_monotonic_ns'] = self._clock()
            return requested

    def command_started(self, argv, started):
        with self._lock:
            self.observe_stop()
            self._data['command_count'] += 1
            self._inflight_commands += 1
            self._data['command_inflight'] = True
            encoded = '\0'.join(argv).encode('utf-8')
            return {'command_index': self._data['command_count'] - 1,
                    'argv_preview': [part[:512] for part in argv[:8]],
                    'argv_sha256': hashlib.sha256(encoded).hexdigest(),
                    'started_host_monotonic_ns': started}

    def command_finished(self, record, finished, result=None, exception=None):
        with self._lock:
            self.observe_stop()
            self._inflight_commands -= 1
            self._data['command_inflight'] = self._inflight_commands > 0
            if len(self._commands) == self._commands.maxlen:
                self._data['commands_omitted'] += 1
            self._commands.append({**record, 'finished_host_monotonic_ns': finished,
                'result_observed': result is not None, 'error_type': type(exception).__name__ if exception else None,
                'returncode': result.returncode if result else None,
                'timed_out': result.timed_out if result else None,
                'output_complete': result.output_complete if result else None,
                'output_limited': result.output_limited if result else None,
                'local_process_reaped': result.local_process_reaped if result else None,
                'failure': classify_failure(result=result, exception=exception)
                    if exception is not None or (result is not None and not result.ok) else None,
                'observed_output_bytes': result.observed_output_bytes if result else None,
                'retained_stdout_bytes_sha256': result.retained_stdout_bytes_sha256 if result else None,
                'retained_stderr_bytes_sha256': result.retained_stderr_bytes_sha256 if result else None,
                'remote_cleanup': 'unverified'})

    def cleanup(self, callback):
        try:
            if callback is not None:
                callback()
        except BaseException:
            with self._lock:
                self._data['cleanup_status'] = 'failed'
                self._data['cleanup_finished_host_monotonic_ns'] = self._clock()
            raise
        else:
            with self._lock:
                self._data['cleanup_status'] = 'completed' if callback else 'completed_no_custom_resources'
                self._data['cleanup_finished_host_monotonic_ns'] = self._clock()

    def finish(self, *, outcome=None, exception=None):
        with self._lock:
            self.observe_stop()
            key = 'adapter_raised_host_monotonic_ns' if exception else 'adapter_return_ready_host_monotonic_ns'
            self._data[key] = self._clock()
            self._data['outcome'] = outcome if exception is None else 'raised'
            self._data['error_type'] = type(exception).__name__ if exception else None

    def snapshot(self):
        with self._lock:
            return deepcopy({**self._data, 'commands': list(self._commands),
                'stop_request_time_reason': None if self._data['stop_requested_host_monotonic_ns'] is not None
                    else 'caller_did_not_record_request_time',
                'return_time_semantics': 'adapter wrapper before control returns; actual caller return/durability time is caller-owned'})


class ObservedStop:
    def __init__(self, observation):
        self.observation = observation

    def is_set(self):
        return self.observation.observe_stop()

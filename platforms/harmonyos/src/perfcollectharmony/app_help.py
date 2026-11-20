"""One connection's SmartPerf help query, shared by prepare and recording start."""
from dataclasses import dataclass
from threading import Condition, Thread
import time

from .hdc import CommandResult
from .pid_probe import validate_pid_help


_HELP_COMMAND = 'SP_daemon --help'
_QUERY_TIMEOUT_S = 10
_MAX_AGE_S = 300


@dataclass
class _Query:
    warmup: bool
    finished_at: float | None = None
    response: CommandResult | None = None
    error: Exception | None = None


class AppHelpSession:
    """Create a new instance for every connection, including same-device reconnects."""

    def __init__(self, client, connect_key):
        if not isinstance(connect_key, str) or not connect_key.strip():
            raise ValueError('explicit device connection key required')
        self._client = client
        self._connect_key = connect_key
        self._condition = Condition()
        self._query = None
        self._closed = False

    def start(self):
        """Start prewarming in the background. Repeated calls reuse the current query."""
        with self._condition:
            self._ensure_open()
            if self._query is None:
                self._launch(warmup=True)

    def get(self, connect_key):
        """Return the original help response, with one shared fallback after failed warmup."""
        with self._condition:
            self._ensure_open()
            if connect_key != self._connect_key:
                raise ValueError('help session belongs to a different device')
            query = self._query
            if query is None or (
                    query.finished_at is not None
                    and (query.error is not None or not self._fresh(query))):
                query = self._launch(warmup=False)
            self._wait(query)
            if query.warmup and (query.error is not None or not self._fresh(query)):
                query = self._launch(warmup=False) if self._query is query else self._query
                self._wait(query)
            if query.error is not None:
                raise query.error
            if not self._fresh(query):
                raise RuntimeError('SmartPerf help response expired while waiting')
            return query.response

    def close(self):
        """Invalidate this session and wake waiters. Any running help query remains bounded."""
        with self._condition:
            self._closed = True
            self._query = None
            self._condition.notify_all()

    def _ensure_open(self):
        if self._closed:
            raise RuntimeError('SmartPerf help session is closed')

    @staticmethod
    def _fresh(query):
        return time.monotonic() - query.finished_at < _MAX_AGE_S

    def _wait(self, query):
        self._condition.wait_for(lambda: self._closed or query.finished_at is not None)
        self._ensure_open()

    def _launch(self, *, warmup):
        query = _Query(warmup)
        Thread(target=self._fetch, args=(query,), name='harmony-smartperf-help', daemon=True).start()
        self._query = query
        return query

    def _fetch(self, query):
        with self._condition:
            if self._closed:
                return

        response = None
        error = None
        try:
            result = self._client.shell(self._connect_key, _HELP_COMMAND, timeout_s=_QUERY_TIMEOUT_S)
            if not isinstance(result, CommandResult) or tuple(result.argv) != (
                    self._client.executable, '-t', self._connect_key, 'shell', _HELP_COMMAND):
                raise ValueError('SmartPerf help response belongs to a different command or device')
            validate_pid_help(result)
            response = result
        except Exception as exc:
            error = exc

        with self._condition:
            if not self._closed:
                query.response = response
                query.error = error
                query.finished_at = time.monotonic()
                self._condition.notify_all()

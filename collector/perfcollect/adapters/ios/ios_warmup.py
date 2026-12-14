"""Single-owner prewarm lease for the selected paired route."""
from contextlib import suppress
import io
import queue
import subprocess
import threading
import time

from perfcollect.adapters.ios.ios_backend import OwnedWorkerProcess
from ios_continuous_worker import WARMUP_TTL_S

OPEN_TIMEOUT_S = 40
CLOSE_GRACE_S = 10
HANDOFF_TIMEOUT_S = 3


class IOSWarmupLease:
    def __init__(self, root, serial, check_environment, previous=None, *, endpoint=None):
        self.root = root
        self.serial = serial
        self.endpoint = dict(endpoint) if endpoint else None
        self.connection_type = 'RemotePairing' if endpoint else 'USB'
        self._opened = threading.Event()
        self._check_environment = check_environment
        self.diagnostics = io.BytesIO()
        self._lock = threading.Lock()
        self._exchange = threading.Lock()
        self._cancel = threading.Event()
        self._done = threading.Event()
        self._state = 'warming'
        self._expires = None
        self._reason = self._stage = None
        self._worker = self._terminal = None
        self._transferred = False
        self._thread = threading.Thread(target=self._supervise, args=(previous,), daemon=True,
                                        name='ios-dvt-warmup')
        self._thread.start()

    def status(self):
        with self._lock:
            # 租约刚建立时 now+租约的浮点减法可能多出 1e-14 量级，按毫秒取整避免"超出上限"
            remaining = round(max(0.0, self._expires - time.monotonic()), 3) if self._expires is not None else None
            return {'status': self._state, 'serial': self.serial, 'connection_type': self.connection_type,
                    'expires_in_s': remaining if self._state == 'ready' else None,
                    'reason': self._reason, 'stage': self._stage}

    def reusable(self, status):
        return not self._cancel.is_set() and (status['status'] == 'warming' or
            (status['status'] == 'ready' and status['expires_in_s'] > 0))

    def cancel(self):
        self._cancel.set()

    def close(self):
        self.cancel()
        if not self._done.wait(OPEN_TIMEOUT_S + CLOSE_GRACE_S + 8):
            raise RuntimeError('iOS warmup owner did not close within its watchdog')

    def _matches(self, worker, message, key):
        identity = {'serial': self.serial, 'connection_type': self.connection_type, 'paired': True,
                    'worker_pid': worker.process.pid}
        return message == {key: identity}

    def _receive(self, worker, deadline, stop=None):
        while not self._cancel.is_set() and not (stop is not None and stop.is_set()):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError('iOS warmup reply timeout')
            try:
                return worker.messages.get(timeout=min(.05, remaining))
            except queue.Empty:
                pass
        raise InterruptedError('iOS warmup cancelled')

    def _reap(self, worker, terminal=None):
        if worker.process.poll() is None:
            with suppress(OSError):
                worker.send({'stop': True})
            try:
                worker.process.wait(timeout=CLOSE_GRACE_S)
            except subprocess.TimeoutExpired:
                terminal = {'error': {'stage': 'warmup_close', 'reason': 'close_timeout'}}
        try:
            if worker.process.poll() is not None:
                deadline = time.monotonic() + .25
                while terminal is None and time.monotonic() < deadline:
                    try:
                        message = worker.messages.get(timeout=max(0, deadline - time.monotonic()))
                    except queue.Empty:
                        break
                    if message is None:
                        break
                    if isinstance(message, dict) and 'warmup_closed' in message:
                        terminal = message['warmup_closed']
        finally:
            worker.close()
        return terminal or {}

    def _supervise(self, previous):
        worker = terminal = None
        state, reason, stage = 'closed', None, None
        try:
            if previous is not None:
                previous.close()
            if self._cancel.is_set():
                return
            self._check_environment()
            if self._cancel.is_set():
                return
            args = ['--warmup', str(self.root.resolve()), self.serial]
            if self.endpoint:
                from perfcollect.adapters.ios.ios_wireless_workspace import wireless_python
                args.extend([self.endpoint['host'], str(self.endpoint['port'])])
                worker = OwnedWorkerProcess(args, self.diagnostics, python=wireless_python())
            else:
                worker = OwnedWorkerProcess(args, self.diagnostics)
            message = self._receive(worker, time.monotonic() + OPEN_TIMEOUT_S)
            if not self._matches(worker, message, 'warmup_ready'):
                terminal = message.get('warmup_closed') if isinstance(message, dict) else None
                raise RuntimeError('iOS worker did not confirm the selected warmup owner')
            with self._lock:
                self._worker = worker
                self._expires = time.monotonic() + WARMUP_TTL_S
                self._state = 'ready'
                self._opened.set()
            while True:
                with self._lock:
                    if self._transferred:
                        return
                    expired = time.monotonic() >= self._expires
                    exited = worker.process.poll() is not None
                    if self._cancel.is_set() or expired or exited:
                        self._state = 'closing'
                        break
                self._cancel.wait(.05)
            if expired:
                state, reason = 'expired', 'expired'
            elif exited and not self._cancel.is_set():
                state, reason = 'failed', 'worker_exited'
        except InterruptedError:
            pass
        except Exception as exc:
            state, reason, stage = 'failed', str(exc)[:512], 'warmup_open'
        finally:
            try:
                if worker is not None and not self._transferred:
                    terminal = self._reap(worker, terminal or self._terminal)
                    error = terminal.get('error') or {}
                    cleanup = terminal.get('cleanup') or []
                    if error:
                        state, reason, stage = 'failed', error.get('reason'), error.get('stage')
                    elif terminal.get('unsettled') or any(row.get('status') != 'closed' for row in cleanup):
                        state, reason, stage = 'failed', 'cleanup_unconfirmed', 'warmup_close'
                    elif terminal.get('reason') == 'expired':
                        state, reason = 'expired', 'expired'
                    elif terminal.get('reason') == 'dvt_unhealthy':
                        state, reason, stage = 'failed', 'dvt_unhealthy', 'warmup_lease'
                    elif terminal.get('reason') == 'closed' and reason == 'worker_exited':
                        state, reason = 'closed', None
            except Exception as exc:
                state, reason, stage = 'failed', str(exc)[:512], 'warmup_close'
            finally:
                with self._lock:
                    if not self._transferred:
                        self._state, self._reason, self._stage = state, reason, stage
                self._done.set()

    def _ready_worker(self):
        if (self._state == 'ready' and not self._cancel.is_set()
                and time.monotonic() < self._expires and self._worker.process.poll() is None):
            return self._worker
        return None

    def probe(self):
        with self._exchange:
            with self._lock:
                worker = self._ready_worker()
            if worker is None:
                return False
            try:
                worker.send({'probe': True})
                message = self._receive(worker, time.monotonic() + HANDOFF_TIMEOUT_S)
                if self._matches(worker, message, 'warmup_health'):
                    return not self._cancel.is_set()
                if isinstance(message, dict) and 'warmup_closed' in message:
                    self._terminal = message['warmup_closed']
            except (OSError, TimeoutError):
                pass
            self.cancel()
            return False

    def claim(self, request_file, stop):
        if self.endpoint:
            deadline = time.monotonic() + OPEN_TIMEOUT_S
            while (not self._done.is_set() and not stop.is_set() and time.monotonic() < deadline
                   and not self._opened.wait(.05)):
                pass
        with self._exchange:
            with self._lock:
                worker = None if stop.is_set() else self._ready_worker()
                if worker is not None:
                    self._transferred = True
                    self._state = 'claiming'
            if worker is None:
                self.close()
                return None
            message = None
            try:
                worker.send({'start': str(request_file.resolve())})
                message = self._receive(worker, time.monotonic() + HANDOFF_TIMEOUT_S, stop)
                if not self._matches(worker, message, 'warmup_claimed') or stop.is_set():
                    raise InterruptedError('iOS warmup start was not accepted')
            except (OSError, ValueError) as exc:
                terminal = message.get('warmup_closed') if isinstance(message, dict) else None
                terminal = self._reap(worker, terminal)
                error = terminal.get('error') or {}
                with self._lock:
                    self._state = 'failed'
                    self._reason = error.get('reason') or terminal.get('reason') or str(exc)[:512]
                    self._stage = error.get('stage') or 'warmup_claim'
                return None
            try:
                # After sending this ACK the child may own capture output.
                # Any later error must remain in this session.
                worker.send({'start_ack': True})
            except BaseException:
                self._reap(worker)
                raise
            with self._lock:
                self._state = 'claimed'
            return worker

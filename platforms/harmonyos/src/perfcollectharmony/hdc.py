"""Small, testable HDC process boundary.

HDC releases have historically returned exit code 0 for some command failures.
Callers therefore receive both the process return code and text-level failure detection.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
from dataclasses import dataclass, replace
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import threading
import select
import hashlib
import time
from typing import Callable, Iterable, Mapping, Sequence
from .observability import CURRENT_OBSERVATION


PROCESS_DISK_CMDLINE_MAX_BYTES = 256
PROCESS_DISK_SEGMENT_WINDOWS = 30
PROCESS_DISK_WINDOW_BYTES = 8192
PROCESS_DISK_PERIOD_S = 2
PROCESS_DISK_SEGMENT_TIMEOUT_S = 90


# 文本级失败标记。设备调试中观察到三种"退出码为 0 但其实是失败"
# 的情形：HDC 的 "[Fail]" 系列、"option pid missed"（`hidumper --help` 参数被拒）、
# "no such process"（`hidumper --net/--mem/--cpuusage/--storage` 传入不存在的 PID）。
# 末尾三条 hidumper 措辞来自该工具的常见错误输出，尚未在本机真机观察到，作为兜底保留。
FAILURE_MARKERS = (
    "permission denied",
    "access denied",
    "[fail]",
    "not match target",
    "device not founded",
    "executecommand need connect-key",
    "unknown operation command",
    "option pid missed",
    "no such process",
    "hidumper: invalid option",
    "hidumper: unknown option",
    "hidumper: unrecognized option",
)


class HdcError(RuntimeError):
    """Raised for local HDC setup or target-selection errors."""


class HdcMissingError(HdcError):
    """No installed tool was found by automatic discovery."""

    preparation_action = 'prepare_harmonyos'


@dataclass(frozen=True)
class CommandResult:
    argv: tuple[str, ...]
    returncode: int
    stdout: str
    stderr: str
    timed_out: bool = False
    started_host_monotonic_ns: int | None = None
    received_host_monotonic_ns: int | None = None
    received_host_utc: str | None = None
    output_limited: bool = False
    output_budget_bytes: int | None = None
    observed_output_bytes: int | None = None
    output_complete: bool = True
    local_process_reaped: bool | None = None
    retained_stdout_bytes_sha256: str | None = None
    retained_stderr_bytes_sha256: str | None = None
    output_omission_reason: str | None = None
    process_exit_observed_host_monotonic_ns: int | None = None

    @property
    def combined_output(self) -> str:
        return "\n".join(part for part in (self.stdout, self.stderr) if part).strip()

    @property
    def text_failure(self) -> bool:
        text = self.combined_output.lower()
        return any(marker in text for marker in FAILURE_MARKERS)

    @property
    def ok(self) -> bool:
        return (not self.timed_out and not self.output_limited and self.output_complete
                and self.returncode == 0 and not self.text_failure)


def _parallel_shell(client, connect_key, commands, *, budget_s, stop_event=None, read=None):
    """At most two read-only calls in flight, each with its own result and output cap."""
    if not isinstance(connect_key, str) or not connect_key.strip():
        raise ValueError('explicit HDC connect key required')
    read = client.shell if read is None else read
    deadline = time.monotonic() + budget_s

    def query(command, timeout_s):
        if stop_event is not None and stop_event.is_set():
            return None
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return CommandResult((client.executable, '-t', connect_key, 'shell', command), -1, '', '',
                                 timed_out=True, output_complete=False,
                                 output_omission_reason='preparation_deadline_before_command')
        try:
            return read(connect_key, command, timeout_s=min(timeout_s, remaining))
        except (OSError, HdcError) as exc:
            return exc

    with ThreadPoolExecutor(max_workers=2, thread_name_prefix='harmony-preparation') as executor:
        pending = {name: executor.submit(copy_context().run, query, command, timeout_s)
                   for name, command, timeout_s in commands}
        return {name: result for name, task in pending.items() if (result := task.result()) is not None}


def app_snapshot_results(client, connect_key, stop_event=None):
    """Independent process and ability receipts for the same explicitly selected key."""
    return _parallel_shell(client, connect_key, (('processes', 'ps -ef', 20), ('abilities', 'aa dump -l', 20)),
                           budget_s=20, stop_event=stop_event)


@dataclass(frozen=True)
class HdcTarget:
    connect_key: str
    state: str = "unknown"
    transport: str = "unknown"
    raw: str = ""

    @property
    def usable(self) -> bool:
        return self.state.lower() not in {"offline", "unauthorized", "unknown"}

    @property
    def is_uart(self) -> bool:
        if self.transport.lower() == "uart":
            return True
        return bool(
            re.fullmatch(
                r"(?i)(?:COM\d+|(?:/dev/)?tty(?:USB|ACM|S)\w*)",
                self.connect_key,
            )
        )

    @property
    def auto_selectable(self) -> bool:
        return self.usable and not self.is_uart


Runner = Callable[[Sequence[str], float], CommandResult]


def _default_runner(argv: Sequence[str], timeout_s: float) -> CommandResult:
    try:
        completed = subprocess.run(
            list(argv),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout_s,
            check=False,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        return CommandResult(
            tuple(argv), completed.returncode, completed.stdout, completed.stderr
        )
    except subprocess.TimeoutExpired as exc:
        stdout = exc.stdout.decode("utf-8", "replace") if isinstance(exc.stdout, bytes) else (exc.stdout or "")
        stderr = exc.stderr.decode("utf-8", "replace") if isinstance(exc.stderr, bytes) else (exc.stderr or "")
        return CommandResult(tuple(argv), -1, stdout, stderr, timed_out=True)


def _available_pipe_bytes(pipe):
    """Nonblocking pipe observation; Windows anonymous pipes do not support select."""
    if os.name == 'nt':
        import ctypes
        from ctypes import wintypes
        import msvcrt
        available = wintypes.DWORD()
        peek = ctypes.WinDLL('kernel32', use_last_error=True).PeekNamedPipe
        peek.argtypes = [wintypes.HANDLE, wintypes.LPVOID, wintypes.DWORD,
                         wintypes.LPVOID, ctypes.POINTER(wintypes.DWORD), wintypes.LPVOID]
        peek.restype = wintypes.BOOL
        if not peek(msvcrt.get_osfhandle(pipe.fileno()), None, 0, None,
                    ctypes.byref(available), None):
            error = ctypes.get_last_error()
            if error in (109, 232):  # broken/no-data pipe: EOF
                return -1
            raise OSError(error, 'PeekNamedPipe failed')
        return available.value
    ready, _, _ = select.select([pipe], [], [], 0)
    return 65536 if ready else 0


@dataclass
class _RecordingStartupTiming:
    preflight_completed_host_monotonic_ns: int | None = None
    popen_call_host_monotonic_ns: int | None = None
    popen_return_host_monotonic_ns: int | None = None
    first_stdout_read_host_monotonic_ns: int | None = None
    first_sample_validated_host_monotonic_ns: int | None = None


def bounded_runner(argv: Sequence[str], timeout_s: float,
                   output_budget_bytes: int = 2 * 1024 * 1024, *,
                   on_chunk=None, stop_event=None, idle_timeout_s=None, on_chunk_state=None,
                   _spool=None,_prefix_limit=65536,_stop_intent_event=None,_on_stop=None,_stop_grace_s=3,_on_poll=None,
                   _drain_on_stop=False, _before_launch=None, _startup_timing=None, _chunk_clock_ns=None):
    """Bound retained combined bytes without reader threads or an unbounded queue.

    Timeout/budget terminates only the local child. Descendants/remote processes
    are not claimed cleaned. Prefix evidence is incomplete and never valid data.
    Optional on_chunk(stream, retained_bytes, arrival_ns) is synchronous,
    experimental observation only. Defaults and HdcClient collect selection do
    not enable it. Idle is any-byte inactivity; a blocked callback cannot be
    interrupted by these local deadlines. False/exception closes/reaps locally.
    A private clock override timestamps only on_chunk, never spool or lifecycle events.
    """
    if type(output_budget_bytes) is not int or output_budget_bytes < 1:
        raise ValueError('output_budget_bytes must be a positive integer')
    if not 0 < timeout_s < float('inf'):
        raise ValueError('timeout_s must be finite and positive')
    if on_chunk is not None and not callable(on_chunk):
        raise ValueError('on_chunk must be a synchronous observer')
    if idle_timeout_s is not None and not 0 < idle_timeout_s < float('inf'):
        raise ValueError('idle_timeout_s must be finite and positive')
    if _drain_on_stop and _on_poll is not None:
        _on_poll()
    if _before_launch is not None and (stop_event is None or not stop_event.is_set()):
        _before_launch()
    if stop_event is not None and stop_event.is_set():
        if _spool is not None:
            return _spool.result(argv,-1,stop_requested=True,reason='stop_requested_before_launch')
        return CommandResult(tuple(argv), -1, '', '', output_complete=False,
            output_budget_bytes=output_budget_bytes, observed_output_bytes=0,
            output_omission_reason='stop_requested_before_launch')
    if _startup_timing is not None:
        _startup_timing.popen_call_host_monotonic_ns = time.monotonic_ns()
    process = subprocess.Popen(list(argv), stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        stdin=subprocess.DEVNULL, bufsize=0,
        creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
    if _startup_timing is not None:
        _startup_timing.popen_return_host_monotonic_ns = time.monotonic_ns()
    streams = [process.stdout, process.stderr]
    if _spool is not None:_spool.owner_pid=process.pid
    output = [bytearray(), bytearray()]
    observed = retained = 0
    limited = timed_out = False
    exceeded_quota = None
    complete = False
    deadline = time.monotonic() + timeout_s
    last_data = time.monotonic()
    stopped = idle_expired = False
    exited_at = None
    exit_observed_ns = None
    reaped = False
    stop_started=None;grace_expired=False;stop_error=None
    try:
        while True:
            if _on_poll is not None:_on_poll()
            if not stopped and stop_event is not None and stop_event.is_set():
                stopped = True
                if not _drain_on_stop:
                    break
                if process.poll() is None:
                    process.kill()
                # Continue reading the existing pipes, without accepting new points.
                drain_deadline = time.monotonic() + 2
            if (_stop_intent_event is not None and _stop_intent_event.is_set()
                    and stop_started is None and process.poll() is None):
                stop_started=time.monotonic()
                try:
                    _on_stop({'local_process_id':process.pid})
                except (OSError, ValueError) as exc:
                    # Control failure does not invalidate bytes already in the
                    # pipes. Drain within the existing grace/idle/total bounds.
                    stop_error = str(exc)[:1024] or type(exc).__name__
            if stop_started is not None and time.monotonic()-stop_started>=_stop_grace_s and process.poll() is None:
                stopped=grace_expired=True
                break
            progress = False
            for index, pipe in enumerate(streams):
                if pipe is None:
                    continue
                available = _available_pipe_bytes(pipe)
                if available < 0:
                    pipe.close(); streams[index] = None
                    continue
                if available:
                    data = os.read(pipe.fileno(), min(available, 65536))
                    if not data:
                        pipe.close(); streams[index] = None
                        continue
                    callback_stamp = _chunk_clock_ns() if _chunk_clock_ns is not None else None
                    progress = True
                    observed += len(data)
                    chunk_stamp=time.monotonic_ns();reference=None
                    if (index == 0 and _startup_timing is not None
                            and _startup_timing.first_stdout_read_host_monotonic_ns is None):
                        _startup_timing.first_stdout_read_host_monotonic_ns = chunk_stamp
                    if _spool is not None:
                        from .raw_spool import SpoolQuotaExceeded
                        try:reference=_spool.append('stdout' if index==0 else 'stderr',data,chunk_stamp)
                        except SpoolQuotaExceeded as exc:
                            exceeded_quota = exc.limit
                            limited = True
                            break
                        keep=min(len(data),max(0,_prefix_limit-retained))
                    else:
                        keep = min(len(data), output_budget_bytes - retained)
                    output[index].extend(data[:keep]); retained += keep
                    last_data = time.monotonic()
                    callback_data=data if _spool is not None else data[:keep]
                    if callback_data and on_chunk is not None:
                        if on_chunk_state is not None:
                            on_chunk_state({'received_host_monotonic_ns':chunk_stamp,
                                            **({'spool_segment':reference,'local_process_id':process.pid} if _spool is not None else {}),
                                            'local_process_running_at_read':process.poll() is None,
                                            **({'local_process_running': lambda: process.poll() is None}
                                               if _drain_on_stop else {})})
                        if on_chunk('stdout' if index == 0 else 'stderr', callback_data,
                                    chunk_stamp if callback_stamp is None else callback_stamp) is False:
                            raise RuntimeError('stream observer rejected chunk')
                    if _spool is None and keep < len(data):
                        limited = True
                        break
            now = time.monotonic()
            if limited:
                break
            if process.poll() is not None:
                exit_observed_ns = exit_observed_ns or time.monotonic_ns()
                reaped = True
                if all(pipe is None for pipe in streams):
                    complete = True
                    break
                # Bound the quiet wait for inherited handles. Successful
                # reads may spend time in synchronous ACKs while EOF is pending.
                if progress or exited_at is None:
                    exited_at = now
                elif now - exited_at >= 0.5:
                    break
            if stopped and now >= drain_deadline:
                break
            if not stopped and now >= deadline:
                timed_out = True
                break
            if not stopped and idle_timeout_s is not None and now - last_data >= idle_timeout_s:
                timed_out = idle_expired = True
                break
            if not progress:
                time.sleep(min(0.01, max(0, deadline - now)))
    finally:
        try:
            if process.poll() is None:
                process.kill()
            try:
                process.wait(timeout=2)
                exit_observed_ns = exit_observed_ns or time.monotonic_ns()
                reaped = True
            except subprocess.TimeoutExpired:
                reaped = False
        finally:
            if _spool is not None:
                _spool.local_process_reaped=reaped;_spool.exit_ns=exit_observed_ns
            for pipe in streams:
                if pipe is not None:
                    pipe.close()
    if _spool is not None:
        return _spool.result(argv,process.returncode if process.returncode is not None else -1,
            stdout_prefix=output[0].decode('utf-8','replace'),stderr_prefix=output[1].decode('utf-8','replace'),
            raw_complete=complete and not (stopped and _drain_on_stop),
            observed_output_bytes=observed,timed_out=timed_out,quota_exceeded=limited,exceeded_quota=exceeded_quota,
            stop_requested=stopped or stop_started is not None, stop_error=stop_error,
            reason=('raw_quota_exceeded' if limited else 'stop_grace_timeout' if grace_expired else
                'local_abort' if stopped else 'idle_timeout' if idle_expired else 'timeout' if timed_out else
                'pipe_eof_not_observed' if not complete else 'stop_control_failed' if stop_error else
                'graceful_stop' if stop_started is not None else 'complete'))
    return CommandResult(tuple(argv), process.returncode if process.returncode is not None else -1,
        output[0].decode('utf-8', 'replace'), output[1].decode('utf-8', 'replace'),
        timed_out=timed_out, output_limited=limited, output_budget_bytes=output_budget_bytes,
        observed_output_bytes=observed, output_complete=complete,
        local_process_reaped=reaped,
        retained_stdout_bytes_sha256=hashlib.sha256(output[0]).hexdigest(),
        retained_stderr_bytes_sha256=hashlib.sha256(output[1]).hexdigest(),
        output_omission_reason=('output_budget_exceeded' if limited else 'stop_requested' if stopped else
                               'idle_timeout' if idle_expired else 'timeout' if timed_out else
                               'pipe_eof_not_observed' if not complete else None),
        process_exit_observed_host_monotonic_ns=exit_observed_ns)


def spooled_runner(argv,timeout_s,spool_directory,*,max_raw_bytes=8*1024*1024,prefix_bytes=65536,
        on_chunk=None,on_chunk_state=None,stop_event=None,idle_timeout_s=5,
        stop_intent_event=None,on_stop=None,stop_grace_s=3,on_poll=None,drain_on_stop=False,
        before_launch=None,startup_timing=None,max_segments=None,max_index_bytes=None):
    """Opt-in disk-backed owned local transport. Remote ownership is unverified.

    on_stop sends a caller-owned graceful request once; its return is NOT exit
    proof. Keep draining until EOF/deadline, then reap this local Popen only.
    """
    from dataclasses import asdict
    from .raw_spool import RawSpool
    if type(prefix_bytes) is not int or not 0<=prefix_bytes<=65536:raise ValueError('prefix must be 0..64KiB')
    if not isinstance(timeout_s,(int,float)) or not 0<timeout_s<float('inf'):raise ValueError('finite deadline required')
    if idle_timeout_s is not None and not 0<idle_timeout_s<float('inf'):raise ValueError('finite idle deadline required')
    if not isinstance(stop_grace_s,(int,float)) or not 0<stop_grace_s<=30:raise ValueError('stop grace must be >0..30s')
    if stop_intent_event is not None and not callable(on_stop):raise ValueError('stop intent requires owned stop callback')
    if on_chunk is not None and not callable(on_chunk):raise ValueError('chunk callback required')
    spool_limits = {'max_bytes': max_raw_bytes}
    if max_segments is not None:
        spool_limits['max_segments'] = max_segments
    if max_index_bytes is not None:
        spool_limits['max_index_bytes'] = max_index_bytes
    spool=RawSpool(spool_directory,**spool_limits)
    try:
        if stop_intent_event is not None and stop_intent_event.is_set():
            result=spool.result(argv,-1,stop_requested=True,reason='stop_requested_before_launch')
        else:
            result=bounded_runner(argv,timeout_s,max_raw_bytes,on_chunk=on_chunk,on_chunk_state=on_chunk_state,
                stop_event=stop_event,idle_timeout_s=idle_timeout_s,_spool=spool,_prefix_limit=prefix_bytes,
                _stop_intent_event=stop_intent_event,_on_stop=on_stop,_stop_grace_s=stop_grace_s,_on_poll=on_poll,
                _drain_on_stop=drain_on_stop,_before_launch=before_launch,_startup_timing=startup_timing)
    except BaseException as exc:
        try:spool.finish({'raw_complete':False,'exception_type':type(exc).__name__})
        except OSError:pass  # Preserve the original failure; never return success.
        raise
    spool.finish(asdict(result))
    return result


def build_owned_n60_wrapper(request, nonce):
    """Experimental shell protocol; retail shell/proc/signal behavior needs proof.

    The collector is a direct child of this wrapper. Only the wrapper signals
    its own child, after rechecking start ticks and PPID. No global SP commands.
    """
    import shlex
    request.validate()
    if not re.fullmatch(r'[a-f0-9]{32}',nonce):raise ValueError('128-bit hexadecimal nonce required')
    command=build_pid_stream_command(request.pid,60,**request.metric_options)
    script=r'''
ident() {
  v=$(cat "/proc/$1/stat") || return 1
  rest=${v##*) }; set -- $rest
  parent=$2; shift 19
  printf '%s:%s' "$parent" "$1"
}
wrapper=$$; wrapper_id=$(ident "$wrapper") || exit 91
child=; child_id=; wait_interrupted=0
stop_owned() {
  wait_interrupted=1
  if [ -z "$child_id" ] || [ "$(ident "$child")" != "$child_id" ]; then
    printf 'PCH1 NONCE REFUSED identity\n' >&2; return
  fi
  case "$child_id" in "$wrapper":*) ;; *) printf 'PCH1 NONCE REFUSED parent\n' >&2; return;; esac
  if kill -TERM "$child"; then
    printf 'PCH1 NONCE STOP_ACCEPTED %s %s %s %s\n' "$wrapper" "$wrapper_id" "$child" "$child_id" >&2
  else printf 'PCH1 NONCE REFUSED signal\n' >&2; fi
}
trap stop_owned USR1
COMMAND &
child=$!; child_id=$(ident "$child") || exit 92
printf 'PCH1 NONCE READY %s %s %s %s\n' "$wrapper" "$wrapper_id" "$child" "$child_id" >&2
while :; do
  wait_interrupted=0
  wait "$child"; rc=$?
  if [ "$wait_interrupted" -eq 1 ] && [ "$rc" -gt 128 ]; then
    current_id=$(ident "$child")
    if [ -n "$current_id" ] && [ "$current_id" != "$child_id" ]; then
      printf 'PCH1 NONCE REFUSED identity\n' >&2; exit 95
    fi
    # Interrupted wait is not an exit receipt. Wait again for this child,
    # even if it disappeared between the trap and the identity read.
    continue
  fi
  break
done
printf 'PCH1 NONCE EXIT %s %s %s %s %s\n' "$wrapper" "$wrapper_id" "$child" "$child_id" "$rc" >&2
exit 0
'''.replace('NONCE',nonce).replace('COMMAND',command)
    return 'sh -c '+shlex.quote(script)


def build_owned_stop_command(owner):
    """Signal only the observed wrapper identity; it rechecks its own child."""
    import shlex
    values=[owner[k] for k in ('wrapper_pid','wrapper_ppid','wrapper_start','collector_pid','collector_start')]
    if any(type(v) is not int or v<1 for v in values):raise ValueError('positive owner identity required')
    pid,parent,start,_,_=values
    script=(f'v=$(cat /proc/{pid}/stat) || exit 93; rest=${{v##*) }}; set -- $rest; '
        f'p=$2; shift 19; [ "$p:$1" = "{parent}:{start}" ] || exit 94; kill -USR1 {pid}')
    return 'sh -c '+shlex.quote(script)


def run_owned_n60(client,request,nonce,spool_directory,*,on_chunk,on_chunk_state,stop_intent_event,on_owner,on_poll=None,
                  runner=None):
    """One main HDC/SP stream, optional bounded secondary control HDC command."""
    command=build_owned_n60_wrapper(request,nonce)
    def stop(_):
        owner=on_owner()
        if owner is None:raise ValueError('stop refused: collector ownership absent or changed')
        result=bounded_runner((client.executable,'-t',request.connect_key,'shell',build_owned_stop_command(owner)),5,65536)
        if not result.ok:raise OSError('owned stop control command failed; remote cleanup unknown')
    return (runner or spooled_runner)((client.executable,'-t',request.connect_key,'shell',command),
        request.timeout_s,spool_directory,on_chunk=on_chunk,on_chunk_state=on_chunk_state,
        idle_timeout_s=request.idle_timeout_s,stop_intent_event=stop_intent_event,on_stop=stop,stop_grace_s=10,on_poll=on_poll)


def _sdk_hdc_candidates(root: Path) -> Iterable[Path]:
    """Yield common HDC locations relative to an SDK or DevEco root."""
    yield root / "hdc.exe"
    yield root / "toolchains" / "hdc.exe"
    yield root / "openharmony" / "toolchains" / "hdc.exe"
    yield root / "default" / "openharmony" / "toolchains" / "hdc.exe"
    yield root / "sdk" / "default" / "openharmony" / "toolchains" / "hdc.exe"


def _hdc_candidates(environ: Mapping[str, str] | None = None) -> Iterable[Path]:
    """Yield PATH, SDK-variable and common DevEco HDC candidates."""
    env = os.environ if environ is None else environ
    for name in ("hdc", "hdc.exe", "hdc_std"):
        found = shutil.which(name, path=env.get("PATH"))
        if found:
            yield Path(found)

    for name in (
        "DEVECO_SDK_HOME",
        "OHOS_SDK_HOME",
        "HARMONYOS_SDK_HOME",
        "DEVECO_HOME",
    ):
        value = env.get(name)
        if value:
            yield from _sdk_hdc_candidates(Path(value).expanduser())

    deveco_roots: list[Path] = []
    deveco_env = env.get("DevEco Studio")
    if deveco_env:
        deveco_roots.extend(Path(part) for part in deveco_env.split(os.pathsep) if part)
    deveco_roots.extend(
        Path(part)
        for part in env.get("PATH", "").split(os.pathsep)
        if part and "deveco studio" in part.lower()
    )
    for root in deveco_roots:
        root = root.expanduser()
        if root.name.lower() == "bin":
            root = root.parent
        yield from _sdk_hdc_candidates(root)

    for name in ("ProgramFiles", "ProgramFiles(x86)"):
        value = env.get(name)
        if value:
            yield from _sdk_hdc_candidates(Path(value) / "Huawei" / "DevEco Studio")

    local_app_data = env.get("LOCALAPPDATA")
    if local_app_data:
        sdk_root = Path(local_app_data) / "Huawei" / "Sdk"
        for pattern in ("*/toolchains/hdc.exe", "*/openharmony/toolchains/hdc.exe"):
            yield from sdk_root.glob(pattern)


_WINDOWS_TOOL_MANIFEST = Path(__file__).resolve().parents[2] / 'deployment' / 'windows-tool.json'


def _managed_hdc_candidates() -> Iterable[Path]:
    local_app_data = os.environ.get('LOCALAPPDATA')
    if os.name != 'nt' or not local_app_data:
        return
    try:
        manifest = json.loads(_WINDOWS_TOOL_MANIFEST.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return
    digest = manifest.get('sha256') if isinstance(manifest, dict) else None
    if isinstance(digest, str) and re.fullmatch(r'[0-9a-fA-F]{64}', digest):
        yield Path(local_app_data) / 'PerfCollect' / 'device-tools' / 'harmonyos' / digest.lower() / 'hdc.exe'


def _validated_hdc(candidates: Iterable[Path]) -> tuple[str | None, bool]:
    seen: set[str] = set()
    installed = False
    for candidate in candidates:
        path = candidate.expanduser()
        key = os.path.normcase(os.path.abspath(path))
        if key in seen:
            continue
        seen.add(key)
        if not path.is_file():
            continue
        installed = True
        try:
            result = _default_runner((str(path), "version"), 5.0)
        except OSError:
            continue
        if result.ok:
            return str(path.resolve()), installed
    return None, installed


def find_hdc(explicit: str | os.PathLike[str] | None = None) -> str:
    """Resolve HDC from an argument, existing installations or the pinned tool cache."""
    if explicit:
        path = Path(explicit).expanduser()
        found, installed = _validated_hdc((path,))
        if found:
            return found
        if installed:
            raise HdcError(f"指定的 hdc 无法运行：{path}")
        raise HdcError(f"找不到指定的 hdc：{path}")
    found, installed = _validated_hdc(_hdc_candidates())
    if found:
        return found
    found, managed_installed = _validated_hdc(_managed_hdc_candidates())
    if found:
        return found
    if installed or managed_installed:
        raise HdcError("hdc 无法运行：版本探测失败。请检查安装或通过 --hdc 指定可用的 hdc.exe。")
    raise HdcMissingError(
        "未找到可用的 hdc。请安装 DevEco Studio/Command Line Tools，"
        "或通过 --hdc 指定 hdc.exe。"
    )


def parse_targets(output: str) -> list[HdcTarget]:
    """Parse both compact and verbose `hdc list targets` output conservatively."""
    targets: list[HdcTarget] = []
    for raw_line in output.splitlines():
        line = raw_line.strip()
        if not line or line.lower() in {"[empty]", "empty"} or line.startswith("---"):
            continue
        if line.lower().startswith(("openhar", "list of devices")):
            continue
        fields = re.split(r"\s+", line)
        connect_key = fields[0]
        if connect_key.startswith("["):
            continue
        transport = fields[1].lower() if len(fields) > 1 and fields[1].lower() in {'usb', 'tcp', 'uart'} else "unknown"
        state = "ready"
        for field in fields[1:]:
            if field.lower() in {"ready", "connected", "offline", "unauthorized", "unknown"}:
                state = field.lower()
                break
        targets.append(
            HdcTarget(
                connect_key=connect_key,
                state=state,
                transport=transport,
                raw=line,
            )
        )
    return targets


def build_pid_probe_command(pid: int, rounds: int = 1) -> str:
    """Candidate from observed help, not production capability certification."""
    if type(pid) is not int or pid <= 0 or type(rounds) is not int or rounds not in (1, 5):
        raise ValueError('explicit positive PID and finite N=1/5 probe required')
    return f'SP_daemon -N {rounds} -PID {pid} -c -r'


def build_pid_inspection_commands(pid: int) -> tuple[str, str]:
    """Candidates advertised by recorded hidumper help; no execution here."""
    if type(pid) is not int or pid <= 0:
        raise ValueError('positive explicit PID required')
    return (f'hidumper --cpuusage {pid}', f'hidumper --mem {pid}')


def build_pid_stream_command(pid: int, rounds: int, *, include_temperature=False,
        include_fps=False,include_network=False,include_gpu=False,package=None) -> str:
    if type(rounds) is not int or not 2 <= rounds <= 60:
        raise ValueError('explicit positive PID and finite 2..60 round stream window required')
    return _pid_command(pid, rounds, include_temperature=include_temperature, include_fps=include_fps,
                        include_network=include_network, include_gpu=include_gpu, package=package)


RECORDING_DEVICE_ROUND_LIMIT = 100_000


def build_pid_recording_command(pid: int, **options) -> str:
    return _pid_command(pid, RECORDING_DEVICE_ROUND_LIMIT, **options)


def _pid_command(pid, rounds, *, include_temperature=False, include_fps=False,
                 include_network=False, include_gpu=False, package=None):
    if type(pid) is not int or pid <= 0:
        raise ValueError('explicit positive PID required')
    if any(type(v) is not bool for v in (include_temperature,include_fps,include_network,include_gpu)):
        raise ValueError('optional metric flags must be boolean')
    # Retain validation for legacy explicit package arguments. The SP
    # command stays PID-only because -PID and -PKG are mutually exclusive.
    if include_fps and package is not None and (not isinstance(package,str) or len(package.encode())>256 or not
            re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)+',package)):
        raise ValueError('invalid legacy package argument for FPS request')
    return (f'SP_daemon -N {rounds} -PID {pid} -c -r'+(' -f' if include_fps else '')+
        (' -t' if include_temperature else '')+(' -net' if include_network else '')+(' -g' if include_gpu else ''))


class HdcClient:
    def __init__(self, executable: str, runner: Runner | None = None, *,
                 output_budget_bytes: int | None = None) -> None:
        if runner is not None and output_budget_bytes is not None:
            raise ValueError('select an injected runner or a bounded runner, not both')
        if output_budget_bytes is not None and (type(output_budget_bytes) is not int or output_budget_bytes < 1):
            raise ValueError('output_budget_bytes must be a positive integer')
        self.executable = executable
        self._has_injected_runner = runner is not None
        self.output_budget_bytes = output_budget_bytes
        self._runner = runner or (_default_runner if output_budget_bytes is None else
            lambda argv, timeout: bounded_runner(argv, timeout, output_budget_bytes))
        self.last_targets: tuple[HdcTarget, ...] = ()

    def run(self, *args: str, timeout_s: float = 15.0) -> CommandResult:
        started = time.monotonic_ns()
        argv = (self.executable, *args)
        observer = CURRENT_OBSERVATION.get()
        record = observer.command_started(argv, started) if observer else None
        try:
            result = self._runner(argv, timeout_s)
        except BaseException as exc:
            if observer:
                observer.command_finished(record, time.monotonic_ns(), exception=exc)
            raise
        result = replace(result, started_host_monotonic_ns=started,
                         received_host_monotonic_ns=time.monotonic_ns(),
                         received_host_utc=datetime.now(timezone.utc).isoformat())
        if observer:
            observer.command_finished(record, result.received_host_monotonic_ns, result=result)
        return result

    def version(self) -> CommandResult:
        return self.run("version", timeout_s=5.0)

    def probe_pid(self, connect_key, pid, *, timeout_s=15.0, stop_event=None):
        """One explicit manual CPU/PSS snapshot; never loops over candidates."""
        if type(self.output_budget_bytes) is not int or self.output_budget_bytes < 1:
            raise ValueError('bounded snapshot client required')
        if not isinstance(connect_key,str) or not connect_key:raise ValueError('explicit connection key required')
        if isinstance(timeout_s,bool) or not isinstance(timeout_s,(int,float)) or not 0 < timeout_s <= 15:
            raise ValueError('snapshot deadline must be >0 and <=15 seconds')
        budget=min(self.output_budget_bytes,262144)
        client=HdcClient(self.executable,runner=lambda argv,timeout:bounded_runner(
            argv,timeout,budget,stop_event=stop_event))
        return client.shell(connect_key,build_pid_probe_command(pid,1),timeout_s=timeout_s)

    def stream_pid(self, connect_key, pid, rounds, *, on_chunk, stop_event,
                   timeout_s=90, idle_timeout_s=5, runner=None,on_chunk_state=None,include_temperature=False,
                   include_fps=False,include_network=False,include_gpu=False,package=None):
        if not isinstance(connect_key, str) or not connect_key:
            raise ValueError('explicit connection key required')
        if type(self.output_budget_bytes) is not int or not 1 <= self.output_budget_bytes <= 2*1024*1024:
            raise ValueError('bounded client with at most 2 MiB required')
        command = build_pid_stream_command(pid, rounds,include_temperature=include_temperature,
            include_fps=include_fps,include_network=include_network,include_gpu=include_gpu,package=package)
        argv = (self.executable, '-t', connect_key, 'shell', command)
        return (runner or bounded_runner)(argv, timeout_s, self.output_budget_bytes,
            on_chunk=on_chunk, stop_event=stop_event, idle_timeout_s=idle_timeout_s,on_chunk_state=on_chunk_state)

    def list_targets(self, *, timeout_s: float = 10.0) -> tuple[CommandResult, list[HdcTarget]]:
        result = self.run("list", "targets", "-v", timeout_s=timeout_s)
        targets = parse_targets(result.combined_output)
        self.last_targets = tuple(targets)
        return result, targets

    def select_target(self, connect_key: str | None = None) -> HdcTarget:
        result, targets = self.list_targets()
        if not result.ok:
            raise HdcError(f"HDC 设备枚举失败：{result.combined_output or result.returncode}")
        if connect_key:
            for target in targets:
                if target.connect_key == connect_key:
                    if not target.usable:
                        raise HdcError(f"设备 {connect_key} 当前不可用：{target.state}")
                    return target
            raise HdcError(f"未找到设备：{connect_key}")
        usable = [target for target in targets if target.auto_selectable]
        if not usable:
            uart_keys = ", ".join(target.connect_key for target in targets if target.is_uart)
            if uart_keys:
                raise HdcError(
                    "未发现可自动选择的 USB/TCP 真机；"
                    f"发现 UART 目标：{uart_keys}。"
                    "如确需使用，请通过 --connect-key 明确选择。"
                )
            raise HdcError("没有可用的 HDC 设备。请检查数据线、开发者模式和调试授权。")
        if len(usable) > 1:
            keys = ", ".join(target.connect_key for target in usable)
            raise HdcError(f"检测到多个设备，请使用 --connect-key 明确选择：{keys}")
        return usable[0]

    def shell(self, connect_key: str, command: str, timeout_s: float = 15.0) -> CommandResult:
        return self.run("-t", connect_key, "shell", command, timeout_s=timeout_s)

    def app_snapshot(self, connect_key: str) -> tuple[CommandResult, CommandResult]:
        """Read running processes and ability states without changing the device."""
        responses = app_snapshot_results(self, connect_key)
        processes, abilities = responses['processes'], responses['abilities']
        for response in (processes, abilities):
            if isinstance(response, Exception):
                raise response
        return processes, abilities

    def app_labels(self, connect_key):
        return self.shell(connect_key, 'bm dump -a -l', timeout_s=10)

    def connect_tcp(self, endpoint, *, timeout_s=10):
        from .wireless import TcpEndpoint
        if not isinstance(endpoint, TcpEndpoint):
            raise ValueError('validated explicit TcpEndpoint required')
        return self.run('tconn', endpoint.connect_key, timeout_s=timeout_s)

    def _render_query(self, connect_key, command, stop_event, *, timeout_s=3, output_budget_bytes=524288):
        client = self
        if stop_event is not None and not self._has_injected_runner:
            budget = min(self.output_budget_bytes or output_budget_bytes, output_budget_bytes)
            client = HdcClient(self.executable, runner=lambda argv, timeout: bounded_runner(
                argv, timeout, budget, stop_event=stop_event))
        return client._inspection(lambda: client.shell(connect_key, command, timeout_s=timeout_s))

    def wechat_cpu_screen(self, connect_key, pids, *, stop_event):
        deadline = time.monotonic() + 2
        first = self.wechat_candidate_stats(connect_key, pids, stop_event=stop_event)
        if stop_event.is_set() or first.timed_out or not first.output_complete or first.output_limited:
            return (first,)
        if stop_event.wait(0.35):
            return (first,)
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return (first,)
        return first, self.wechat_candidate_stats(connect_key, pids, stop_event=stop_event, timeout_s=remaining)

    def wechat_process_stat(self, connect_key, pid, *, stop_event):
        if type(pid) is not int or not 0 < pid <= 2**31 - 1:
            raise ValueError('positive numeric PID required')
        return self._render_query(connect_key, f'cat /proc/{pid}/stat', stop_event,
                                  timeout_s=2, output_budget_bytes=4096)

    def stream_process_disk_io(self, connect_key, pid, *, cmdline_bytes, on_chunk, stop_event):
        """A finite read-only stream on the selected device, with stat bracketing each window."""
        if not isinstance(connect_key, str) or not connect_key.strip() or type(pid) is not int or not 0 < pid < 2**31:
            raise ValueError('explicit connect key and numeric PID required')
        if type(cmdline_bytes) is not int or not 2 <= cmdline_bytes <= PROCESS_DISK_CMDLINE_MAX_BYTES:
            raise ValueError('bounded numeric cmdline byte count required')
        proc = f'/proc/{pid}'
        select_sources = (
            'read_ok() { case "$1" in ""|*[Pp]ermission\\ denied*|*[Aa]ccess\\ denied*) return 1;; esac; }; '
            'io_unavailable() { io_kind=unavailable; case "$io" in '
            '*[Pp]ermission\\ denied*|*[Aa]ccess\\ denied*) io=permission_denied;; '
            '*) io=process_disk_storage_source_unavailable;; esac; }; '
            'read_io() { io_kind=; '
            f'if [ -z "$io_source" ]; then if io=$(cat {proc}/io 2>&1) && read_ok "$io"; '
            'then io_source=procfs; else io_source=hidumper_storage; fi; '
            f'elif [ "$io_source" = procfs ]; then io=$(cat {proc}/io 2>&1) && read_ok "$io" '
            '|| io_unavailable; fi; '
            f'if [ "$io_source" = hidumper_storage ]; then io=$(hidumper --storage {pid} 2>&1) && read_ok "$io" '
            '|| io_unavailable; fi; '
            'io_kind=${io_kind:-$io_source}; }; '
            'read_clock() { clock_kind=; '
            'if [ -z "$clock_source" ]; then if stamp=$(cat /proc/uptime 2>&1) && read_ok "$stamp"; '
            'then clock_source=uptime; else clock_source=wall_ns; fi; '
            'elif [ "$clock_source" = uptime ]; then stamp=$(cat /proc/uptime 2>&1) && read_ok "$stamp" '
            '|| { clock_kind=unavailable; stamp=; }; fi; '
            'if [ "$clock_source" = wall_ns ]; then stamp=$(date +%s%N 2>&1) && read_ok "$stamp" '
            '|| { clock_kind=unavailable; stamp=; }; fi; '
            'clock_kind=${clock_kind:-$clock_source}; }; '
        )
        # Keep the final sleep so the next healthy segment does not take an extra immediate sample.
        command = (f'{select_sources}io_source=; clock_source=; '
                   f'i=0; while [ "$i" -lt {PROCESS_DISK_SEGMENT_WINDOWS} ]; do '
                   f'before=$(cat {proc}/stat) && argv0=$(od -An -v -tx1 -N {cmdline_bytes} {proc}/cmdline)'
                   ' && read_io && read_clock || exit 1; '
                   'IFS=" " read -r cpu user nice system idle iowait irq softirq steal rest 2>/dev/null < /proc/stat || cpu=; '
                   f'after=$(cat {proc}/stat)'
                   ' && printf "%s\\n__pc_cmdline__\\n%s\\n__pc_io__\\n%s\\n%s\\n'
                   '__pc_clock__\\n%s\\n%s\\n__pc_cpu__\\n%s %s %s %s %s %s %s %s %s\\n'
                   '__pc_stat__\\n%s\\n__pc_window__\\n"'
                   ' "$before" "$argv0" "$io_kind" "$io" "$clock_kind" "$stamp"'
                   ' "$cpu" "$user" "$nice" "$system" "$idle" "$iowait" "$irq" "$softirq" "$steal" "$after" || exit 1; '
                   f'i=$((i+1)); sleep {PROCESS_DISK_PERIOD_S} || exit 1; done; '
                   'printf "__pc_segment_end__\\n"')
        budget = PROCESS_DISK_SEGMENT_WINDOWS * PROCESS_DISK_WINDOW_BYTES
        return bounded_runner((self.executable, '-t', connect_key, 'shell', command), PROCESS_DISK_SEGMENT_TIMEOUT_S,
                              min(self.output_budget_bytes or budget, budget),
                              on_chunk=on_chunk, stop_event=stop_event, idle_timeout_s=5,
                              _chunk_clock_ns=time.perf_counter_ns)

    def wechat_candidate_stats(self, connect_key, pids, *, stop_event, timeout_s=2):
        if not 0 < timeout_s <= 2:
            raise ValueError('candidate stat timeout must be >0 and <=2 seconds')
        if (not 1 <= len(pids) <= 8 or any(type(pid) is not int or not 0 < pid < 2**31 for pid in pids)
                or len(set(pids)) != len(pids)):
            raise ValueError('1..8 distinct numeric PID arguments required')
        command = 'cat ' + ' '.join(f'/proc/{pid}/stat' for pid in pids)
        return self._render_query(connect_key, command, stop_event, timeout_s=timeout_s, output_budget_bytes=32768)

    def render_service_surfaces(self, connect_key, *, stop_event=None, timeout_s=3):
        return self._render_query(connect_key, 'hidumper -s RenderService -a surface', stop_event, timeout_s=timeout_s)

    def app_ability_dump(self, connect_key, *, stop_event, timeout_s):
        """Read current ability state with a separate small deadline and output cap."""
        if not 0 < timeout_s <= 0.45:
            raise ValueError('ability observation timeout must be >0 and <=0.45 seconds')
        return self._render_query(connect_key, 'aa dump -l', stop_event, timeout_s=timeout_s, output_budget_bytes=65536)

    def render_service_surface_timing(self, connect_key, name, *, stop_event=None, timeout_s=3):
        from .render_surface import validate_game_surface_name
        validate_game_surface_name(name)
        return self._render_query(connect_key, f'hidumper -s RenderService -a "{name} fps"', stop_event,
                                  timeout_s=timeout_s)

    def device_network_snapshot(self, connect_key):
        return self._inspection(lambda: self.shell(connect_key, 'hidumper -s NetsysNative', timeout_s=2))

    def device_metadata(self, connect_key, stop_event=None):
        """Read bounded metadata and keep only approved fields from deviceinfo."""
        from .device_info import CPU_PRESENT_PATH, RAM_NOMINAL_BOOT_KEY, deviceinfo_fields

        stop = stop_event if stop_event is not None else threading.Event()
        # Scan the entire successful device response, transferring only one exact key/value.
        nominal_query = (
            "{ hidumper -c base 2>/dev/null && printf '\\n__pc_ddrsize_ok__\\n'; } | ("
            f"set -f; key='{RAM_NOMINAL_BOOT_KEY}'; found=; duplicate=; ok=; "
            'while IFS= read -r line; do '
            'if [ "$line" = __pc_ddrsize_ok__ ]; then ok=1; continue; fi; '
            'for token in $line; do case "$token" in "$key="*) '
            'if [ -n "$found" ]; then duplicate=1; else found=$token; fi;; esac; done; done; '
            '[ "$ok" = 1 ] || exit 1; [ -z "$duplicate" ] || exit 0; '
            'case "${found#*=}" in [1-9]|[1-5][0-9]|6[0-4]) printf "%s\\n" "$found";; esac)'
        )
        def read_basic(key, command, *, timeout_s):
            budget = 128 if command == nominal_query else 65536
            return self._render_query(key, command, stop, timeout_s=timeout_s, output_budget_bytes=budget)

        responses = _parallel_shell(self, connect_key, (
            ('model', 'param get const.product.model', 10),
            ('os', 'param get const.ohos.fullname', 10),
            ('ram_total_bytes', 'cat /proc/meminfo', 2),
            ('cpu_count', f'cat {CPU_PRESENT_PATH}', 2),
            ('ram_nominal_gb', nominal_query, 2),
        ), budget_s=12, stop_event=stop, read=read_basic)
        if stop.is_set():
            return responses
        deviceinfo = self._render_query(connect_key, 'SP_daemon -deviceinfo', stop, output_budget_bytes=65536)
        responses.update(deviceinfo_fields(deviceinfo))
        for name, command, timeout_s in (
                ('cpu_hardware', 'param get const.product.soc_model', 2),
                ('screen_resolution', 'SP_daemon -screen', 3)):
            if stop.is_set():
                break
            if name not in responses:
                responses[name] = self._render_query(connect_key, command, stop,
                                                     timeout_s=timeout_s, output_budget_bytes=65536)
        return responses

    def _inspection(self, call) -> CommandResult:
        try:
            return call()
        except (OSError, HdcError) as exc:
            return CommandResult((self.executable,), -1, "", f"inspection_start_failed: {exc}")

    def session_evidence(self, connect_key: str, stop_event=None) -> dict[str, CommandResult]:
        """Only current read-only responses; help is a clue, not a capability test."""
        calls = {"hdc_version": self.version,
                 "sp_help": lambda: self.shell(connect_key, "SP_daemon --help", timeout_s=10.0),
                 "sp_version": lambda: self.shell(connect_key, "SP_daemon --version", timeout_s=5.0)}
        return {name: (CommandResult((self.executable,), -1, "", "preparation_cancelled")
                       if stop_event is not None and stop_event.is_set() else self._inspection(call))
                for name, call in calls.items()}

    def process_identity(self, connect_key: str, pid: int, *, stop_event=None) -> dict[str, CommandResult]:
        if type(pid) is not int or pid <= 0:
            raise ValueError("pid must be a positive integer")
        if stop_event is not None:
            result = self._render_query(connect_key, f'cat /proc/sys/kernel/random/boot_id /proc/{pid}/stat', stop_event)
            boot, separator, stat = result.stdout.partition('\n')
            if not separator:
                result = replace(result, output_complete=False)
            return {"boot_id": replace(result, stdout=boot), "proc_stat": replace(result, stdout=stat)}
        return {"boot_id": self._inspection(lambda: self.shell(connect_key, "cat /proc/sys/kernel/random/boot_id", timeout_s=5.0)),
                "proc_stat": self._inspection(lambda: self.shell(connect_key, f"cat /proc/{pid}/stat", timeout_s=5.0))}
